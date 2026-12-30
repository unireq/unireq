"""运行时：代际（Generation）管理、每线程 adapter 池、backend 切换与关闭。

线程模型：
- Generation 是不可变配置快照（backend + verify + proxies + extra + 构造期指纹）；
- 每个线程通过 threading.local 分配单调递增的 lane_id，持有该代际下自己的 adapter；
- Generation.active 计数与选取/发布在同一把锁内线性化；retired 且 active==0 才关闭；
- 同一线程重入同一代际时使用一次性 (ephemeral) adapter，避免共享底层 session。
"""

from __future__ import annotations

import threading
from typing import Any

from ..exceptions import (
    ClientClosedError,
    ImpersonateNotSupportedError,
    UnsupportedOptionError,
)
from ..models import AdapterCapabilities, AdapterConfig, ImpersonateMode
from .registry import AdapterEntry, resolve_adapter
from .state import SessionState

_UNSET = object()


class Generation:
    """一次 backend 配置快照（代际）。"""

    __slots__ = (
        "seq",
        "backend",
        "entry",
        "config",
        "capabilities",
        "retired",
        "active",
        "adapters",
        "native_pool",
    )

    def __init__(
        self,
        seq: int,
        backend: str,
        entry: AdapterEntry,
        config: AdapterConfig,
        capabilities: AdapterCapabilities,
    ) -> None:
        self.seq = seq
        self.backend = backend
        self.entry = entry
        self.config = config
        self.capabilities = capabilities
        self.retired = False
        self.active = 0
        # lane_id -> adapter 实例
        self.adapters: dict[int, Any] = {}
        # AsyncClient 使用的原生异步 adapter 池（懒创建）
        self.native_pool: Any = None

    @property
    def adapter_cls(self) -> type:
        return self.entry.cls

    def __repr__(self) -> str:
        return f"Generation(seq={self.seq}, backend={self.backend!r}, active={self.active}, retired={self.retired})"


class AdapterHandle:
    """一次请求对某个 adapter 实例的租借句柄。"""

    __slots__ = ("_runtime", "_gen", "_adapter", "_ephemeral", "_released")

    def __init__(self, runtime: Runtime, gen: Generation, adapter: Any, ephemeral: bool) -> None:
        self._runtime = runtime
        self._gen = gen
        self._adapter = adapter
        self._ephemeral = ephemeral
        self._released = False

    @property
    def adapter(self) -> Any:
        return self._adapter

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        to_close: list[Any] = []
        if self._ephemeral:
            to_close.append(self._adapter)
            self._runtime._close_adapters_safely(to_close)
            return
        with self._runtime._lock:
            self._runtime._busy_for_thread().discard(self._gen.seq)

    def __enter__(self) -> Any:
        return self._adapter

    def __exit__(self, *exc: Any) -> None:
        self.release()


class Runtime:
    """共享运行时：持有 SessionState、当前 Generation、线程 lane 缓存。"""

    def __init__(self, state: SessionState, backend: str = "requests", impersonate: str | None = None) -> None:
        self.state = state
        self._lock = threading.RLock()
        self._seq = 0
        self._closed = False
        self._generations: set[Generation] = set()
        self._local = threading.local()
        self._lane_counter = 0
        self._current: Generation | None = None
        self._init_backend(backend, impersonate)

    # ── lane（每线程 id）──────────────────────────────────

    def _get_lane_id(self) -> int:
        lane = getattr(self._local, "lane_id", None)
        if lane is None:
            with self._lock:
                self._lane_counter += 1
                lane = self._lane_counter
            self._local.lane_id = lane
            self._local.busy = set()
        return lane

    def _busy_for_thread(self) -> set[int]:
        busy = getattr(self._local, "busy", None)
        if busy is None:
            busy = set()
            self._local.busy = busy
        return busy

    # ── 构造辅助 ─────────────────────────────────────────

    def _validate_settings(self, backend: str, entry: AdapterEntry, settings: dict[str, Any]) -> None:
        caps = entry.capabilities
        verify = settings.get("verify", True)
        if not caps.supports_verify and verify is not True:
            raise UnsupportedOptionError(f"backend {backend!r} 不支持 verify={verify!r}（仅接受 True / 默认值）")
        proxies = settings.get("proxies") or {}
        if proxies and not caps.supports_proxies:
            raise UnsupportedOptionError(f"backend {backend!r} 不支持 proxies")
        extra = settings.get("extra") or {}
        unknown = [k for k in extra if k not in caps.config_options]
        if unknown:
            raise UnsupportedOptionError(
                f"backend {backend!r} 不支持配置选项 {unknown}；允许: {sorted(caps.config_options)}"
            )

    def _build_config(
        self, backend: str, entry: AdapterEntry, profile: str | None, settings: dict[str, Any]
    ) -> AdapterConfig:
        caps = entry.capabilities
        self._validate_settings(backend, entry, settings)
        impersonate = profile if caps.impersonate == ImpersonateMode.CONSTRUCTOR else None
        return AdapterConfig(
            backend=backend,
            verify=settings.get("verify", True),
            proxies=dict(settings.get("proxies") or {}),
            impersonate=impersonate,
            options=dict(settings.get("extra") or {}),
        )

    def _instantiate(self, gen: Generation) -> Any:
        return gen.adapter_cls(gen.config)

    def _prepare_generation(
        self,
        backend: str,
        entry: AdapterEntry,
        profile: str | None,
        settings: dict[str, Any],
    ) -> tuple[Generation, Any]:
        config = self._build_config(backend, entry, profile, settings)
        caps = entry.capabilities
        with self._lock:
            self._seq += 1
            seq = self._seq
        gen = Generation(seq=seq, backend=backend, entry=entry, config=config, capabilities=caps)
        seed = self._instantiate(gen)  # 异常原样抛出（保留 ImportError 等）
        return gen, seed

    @staticmethod
    def _close_adapters_safely(adapters: list[Any]) -> None:
        for adapter in adapters:
            if adapter is None:
                continue
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def _take_adapters_locked(self, gen: Generation) -> tuple[list[Any], list[Generation]]:
        """取出并清空一个空闲代际的全部 adapter，返回 (sync_adapters, [gen])。"""
        adapters = list(gen.adapters.values())
        gen.adapters.clear()
        self._generations.discard(gen)
        return adapters, [gen]

    def _publish_locked(self, new_gen: Generation, seed: Any) -> tuple[list[Any], list[Generation]]:
        lane_id = self._get_lane_id()
        new_gen.adapters[lane_id] = seed
        old = self._current
        self._current = new_gen
        self._generations.add(new_gen)
        to_close: list[Any] = []
        idle_gens: list[Generation] = []
        if old is not None:
            old.retired = True
            if old.active == 0:
                adapters, gens = self._take_adapters_locked(old)
                to_close.extend(adapters)
                idle_gens.extend(gens)
        return to_close, idle_gens

    # ── 初始化 / 切换 ─────────────────────────────────────

    def _resolve_profile(self, backend: str, entry: AdapterEntry, impersonate: str | None) -> str | None:
        caps = entry.capabilities
        if impersonate is not None:
            if caps.impersonate == ImpersonateMode.NONE:
                raise ImpersonateNotSupportedError(f"backend {backend!r} 不支持 impersonate")
            return impersonate
        profile = self.state.impersonate_for(backend)
        if profile is not None and caps.impersonate == ImpersonateMode.NONE:
            raise ImpersonateNotSupportedError(f"backend {backend!r} 不支持 impersonate")
        return profile

    def _init_backend(self, backend: str, impersonate: str | None) -> None:
        entry = resolve_adapter(backend)
        profile = self._resolve_profile(backend, entry, impersonate)
        settings = self.state.settings_snapshot()
        gen, seed = self._prepare_generation(backend, entry, profile, settings)
        lane_id = self._get_lane_id()
        with self._lock:
            gen.adapters[lane_id] = seed
            self._current = gen
            self._generations.add(gen)
            if impersonate is not None:
                self.state.set_impersonate(backend, impersonate)

    def switch_backend(self, new_backend: str, impersonate: str | None = None) -> tuple[list[Any], list[Generation]]:
        """永久切换 backend（先建新代际再发布，失败不改任何状态）。"""
        entry = resolve_adapter(new_backend)
        caps = entry.capabilities
        with self._lock:
            current = self._current
        assert current is not None
        profile = self._resolve_profile(new_backend, entry, impersonate)

        if new_backend == current.backend:
            if caps.impersonate == ImpersonateMode.REQUEST:
                if impersonate is not None:
                    self.state.set_impersonate(new_backend, impersonate)
                return [], []
            if caps.impersonate == ImpersonateMode.NONE:
                return [], []
            # CONSTRUCTOR：指纹相同则无需重建
            if profile == current.config.impersonate:
                if impersonate is not None:
                    self.state.set_impersonate(new_backend, impersonate)
                return [], []

        settings = self.state.settings_snapshot()
        new_gen, seed = self._prepare_generation(new_backend, entry, profile, settings)
        closed_during_build = False
        to_close: list[Any] = []
        idle_gens: list[Generation] = []
        with self._lock:
            if self._closed:
                closed_during_build = True
            else:
                to_close, idle_gens = self._publish_locked(new_gen, seed)
                if impersonate is not None:
                    self.state.set_impersonate(new_backend, impersonate)
        if closed_during_build:
            self._close_adapters_safely([seed])
            raise ClientClosedError("Client 已关闭")
        return to_close, idle_gens

    def apply_impersonate(self, value: str | None) -> tuple[list[Any], list[Generation]]:
        """request(impersonate=...) 的永久指纹设置（作用于当前 backend）。"""
        if value is None:
            return [], []
        with self._lock:
            gen = self._current
        assert gen is not None
        caps = gen.capabilities
        if caps.impersonate == ImpersonateMode.NONE:
            raise ImpersonateNotSupportedError(f"backend {gen.backend!r} 不支持 impersonate")
        if caps.impersonate == ImpersonateMode.REQUEST:
            self.state.set_impersonate(gen.backend, value)
            return [], []
        # CONSTRUCTOR：需要重建代际
        if value == gen.config.impersonate:
            self.state.set_impersonate(gen.backend, value)
            return [], []
        return self.switch_backend(gen.backend, impersonate=value)

    def update_config(
        self,
        *,
        verify: Any = _UNSET,
        proxies: Any = _UNSET,
        extra: Any = _UNSET,
    ) -> tuple[list[Any], list[Generation]]:
        """更新 verify / proxies / extra 并重建当前代际（失败回滚，不改 state）。"""
        while True:
            with self._lock:
                if self._closed:
                    raise ClientClosedError("Client 已关闭")
                gen = self._current
            assert gen is not None
            settings = self.state.settings_snapshot()
            if verify is not _UNSET:
                settings["verify"] = verify
            if proxies is not _UNSET:
                settings["proxies"] = {str(k): str(v) for k, v in (proxies or {}).items()}
            if extra is not _UNSET:
                settings["extra"] = dict(extra or {})
            profile = self.state.impersonate_for(gen.backend)
            new_gen, seed = self._prepare_generation(gen.backend, gen.entry, profile, settings)
            with self._lock:
                if self._closed:
                    self._close_adapters_safely([seed])
                    raise ClientClosedError("Client 已关闭")
                if self._current is not gen:
                    # 构建期间并发的 switch_backend 已改变当前代际 → 重试
                    self._close_adapters_safely([seed])
                    continue
                to_close, idle_gens = self._publish_locked(new_gen, seed)
                if verify is not _UNSET:
                    self.state.verify = verify
                if proxies is not _UNSET:
                    self.state.proxies = proxies or {}
                if extra is not _UNSET:
                    self.state.extra = extra or {}
            return to_close, idle_gens

    # ── 请求生命周期 ──────────────────────────────────────

    def acquire_current(self) -> tuple[Generation, dict[str, Any]]:
        with self._lock:
            if self._closed:
                raise ClientClosedError("Client 已关闭")
            gen = self._current
            assert gen is not None
            gen.active += 1
        return gen, self.state.settings_snapshot()

    def acquire_generation(self, gen: Generation) -> None:
        """为已选定的代际增加 active（用于异步/临时路径）。"""
        with self._lock:
            if self._closed:
                raise ClientClosedError("Client 已关闭")
            gen.active += 1

    def release_generation(self, gen: Generation) -> tuple[list[Any], list[Generation]]:
        with self._lock:
            if gen.active > 0:
                gen.active -= 1
            if gen.retired and gen.active == 0:
                return self._take_adapters_locked(gen)
        return [], []

    def acquire_adapter(self, gen: Generation) -> AdapterHandle:
        lane_id = self._get_lane_id()
        busy = self._busy_for_thread()
        ephemeral = gen.seq in busy
        if ephemeral:
            adapter = self._instantiate(gen)  # 锁外构建
            return AdapterHandle(self, gen, adapter, ephemeral=True)
        adapter = None
        with self._lock:
            busy.add(gen.seq)
            adapter = gen.adapters.get(lane_id)
        if adapter is None:
            try:
                adapter = self._instantiate(gen)
            except Exception:
                with self._lock:
                    busy.discard(gen.seq)
                raise
            with self._lock:
                gen.adapters[lane_id] = adapter
        return AdapterHandle(self, gen, adapter, ephemeral=False)

    def close_adapters(self, adapters: list[Any]) -> None:
        """安全关闭一组同步 adapter（幂等、吞掉关闭异常）。"""
        self._close_adapters_safely(adapters)

    # ── 关闭 ─────────────────────────────────────────────

    def close(self) -> tuple[list[Any], list[Generation]]:
        with self._lock:
            self._closed = True
            idle_adapters: list[Any] = []
            idle_gens: list[Generation] = []
            for gen in list(self._generations):
                gen.retired = True
                if gen.active == 0:
                    adapters, gens = self._take_adapters_locked(gen)
                    idle_adapters.extend(adapters)
                    idle_gens.extend(gens)
        self._close_adapters_safely(idle_adapters)
        return idle_adapters, idle_gens

    # ── 属性 ─────────────────────────────────────────────

    @property
    def current_backend(self) -> str:
        with self._lock:
            assert self._current is not None
            return self._current.backend

    @property
    def current_generation(self) -> Generation:
        with self._lock:
            assert self._current is not None
            return self._current

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

"""unireq 统一入口：Client（同步）与 AsyncClient（异步）。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from typing import Any

from .._headers import Headers
from ..cookies import CookieStore
from ..exceptions import (
    ClientClosedError,
    ImpersonateNotSupportedError,
    LoopAffinityError,
    UnsupportedFeatureError,
    UnsupportedOptionError,
)
from ..models import ImpersonateMode
from .pipeline import (
    RequestSpec,
    execute_on_generation,
    execute_on_generation_async,
    execute_with_temp_adapter,
    execute_with_temp_adapter_async,
)
from .registry import AdapterEntry, resolve_adapter
from .runtime import Generation, Runtime
from .state import SessionState

# ── 请求参数解析 ─────────────────────────────────────────


def _build_request_spec(
    entry: AdapterEntry,
    method: str,
    url: str,
    kwargs: dict[str, Any],
    *,
    max_redirects: int,
) -> RequestSpec:
    caps = entry.capabilities
    kwargs = dict(kwargs)
    if kwargs.pop("stream", False):
        raise UnsupportedFeatureError("unireq 暂不支持 stream=True（仅支持 eager body）")

    headers = kwargs.pop("headers", None)
    cookies = kwargs.pop("cookies", None)
    params = kwargs.pop("params", None)
    data = kwargs.pop("data", None)
    has_json = "json" in kwargs
    json_body = kwargs.pop("json", None)
    files = kwargs.pop("files", None)
    timeout = kwargs.pop("timeout", None)
    verify = kwargs.pop("verify", None)
    proxies = kwargs.pop("proxies", None)
    allow_redirects = kwargs.pop("allow_redirects", True)
    extra = kwargs.pop("extra", None)

    options: dict[str, Any] = {}
    if extra:
        if not isinstance(extra, Mapping):
            raise TypeError("extra 必须是 dict")
        options.update(extra)
    for key, value in kwargs.items():
        if key not in caps.request_options:
            raise UnsupportedOptionError(
                f"未知/不支持的请求参数 {key!r}；当前 backend 支持的私有参数: {sorted(caps.request_options)}"
            )
        options[key] = value

    unknown = [k for k in options if k not in caps.request_options]
    if unknown:
        raise UnsupportedOptionError(f"当前 backend 不支持的请求选项 {unknown}；允许: {sorted(caps.request_options)}")
    if not caps.supports_verify and verify not in (None, True):
        raise UnsupportedOptionError(f"当前 backend 不支持 verify={verify!r}")
    if proxies and not caps.supports_proxies:
        raise UnsupportedOptionError("当前 backend 不支持 proxies")

    if has_json and data is not None:
        raise ValueError("json 与 data 不能同时使用")

    return RequestSpec(
        method=method,
        url=url,
        headers=Headers(headers) if headers else None,
        cookies=cookies,
        params=params,
        data=data,
        json_body=json_body,
        has_json=has_json,
        files=files,
        timeout=float(timeout) if timeout is not None else None,
        verify=verify,
        proxies=dict(proxies) if proxies is not None else None,
        allow_redirects=bool(allow_redirects),
        max_redirects=max_redirects,
        options=options,
    )


def _resolve_via_profile(
    runtime: Runtime, target_entry: AdapterEntry, via: str, via_impersonate: str | None
) -> str | None:
    caps = target_entry.capabilities
    profile = via_impersonate if via_impersonate is not None else runtime.state.impersonate_for(via)
    if profile is not None and caps.impersonate == ImpersonateMode.NONE:
        raise ImpersonateNotSupportedError(f"backend {via!r} 不支持 impersonate")
    return profile


def _build_temp_generation(
    runtime: Runtime,
    via: str,
    target_entry: AdapterEntry,
    profile: str | None,
    settings: dict[str, Any],
) -> Generation:
    config = runtime._build_config(via, target_entry, profile, settings)
    return Generation(-1, via, target_entry, config, target_entry.capabilities)


# ── 同步 Client ──────────────────────────────────────────


class Client:
    """unireq 统一 HTTP 客户端（同步）。

    线程安全模型：CookieStore/状态加锁共享，底层 adapter 每线程独立缓存；
    ``request()`` 可在多线程并发调用；``switch_backend()`` / 属性修改可在并发期间安全调用。
    """

    def __init__(
        self,
        backend: str = "requests",
        *,
        cookies: CookieStore | Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        proxies: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        verify: bool | str = True,
        impersonate: str | None = None,
        extra: Mapping[str, Any] | None = None,
        max_redirects: int = 30,
        **backend_options: Any,
    ) -> None:
        merged_extra = dict(extra or {})
        merged_extra.update(backend_options)
        self._state = SessionState(
            backend=backend,
            cookies=cookies,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            verify=verify,
            impersonate=impersonate,
            extra=merged_extra or None,
        )
        self._max_redirects = int(max_redirects)
        self._runtime = Runtime(self._state, backend=backend, impersonate=impersonate)

    # ── 核心请求 ─────────────────────────────────────────

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        kwargs = dict(kwargs)
        impersonate = kwargs.pop("impersonate", None)
        via = kwargs.pop("via", None)
        via_impersonate = kwargs.pop("via_impersonate", None)
        runtime = self._runtime

        # 永久指纹修改（只作用于当前 backend）
        if impersonate is not None:
            to_close, _idle = runtime.apply_impersonate(impersonate)
            runtime.close_adapters(to_close)

        if via is None:
            gen = runtime.current_generation
            spec = _build_request_spec(gen.entry, method, url, kwargs, max_redirects=self._max_redirects)
            gen, settings = runtime.acquire_current()
            try:
                return execute_on_generation(runtime, gen, settings, spec)
            finally:
                to_close, _idle = runtime.release_generation(gen)
                runtime.close_adapters(to_close)

        # via：单次临时切换 backend（via_impersonate 无 via 时已在上方被忽略）
        target_entry = resolve_adapter(via)
        spec = _build_request_spec(target_entry, method, url, kwargs, max_redirects=self._max_redirects)
        target_caps = target_entry.capabilities
        via_profile = _resolve_via_profile(runtime, target_entry, via, via_impersonate)

        cur_gen = runtime.current_generation
        same_backend = (
            via == cur_gen.backend
            and cur_gen.entry.cls is target_entry.cls
            and target_caps.impersonate in (ImpersonateMode.REQUEST, ImpersonateMode.NONE)
        )
        if same_backend:
            cur_gen, settings = runtime.acquire_current()
            try:
                if target_caps.impersonate == ImpersonateMode.REQUEST:
                    spec.impersonate = via_profile
                return execute_on_generation(runtime, cur_gen, settings, spec)
            finally:
                to_close, _idle = runtime.release_generation(cur_gen)
                runtime.close_adapters(to_close)

        # 其他情况：构建一次性临时 adapter（不进池、不影响当前代际）
        cur_gen, settings = runtime.acquire_current()
        try:
            build_settings = runtime.state.settings_snapshot()
            temp_gen = _build_temp_generation(runtime, via, target_entry, via_profile, build_settings)
            temp_adapter = runtime._instantiate(temp_gen)
            try:
                effective = via_profile if target_caps.impersonate == ImpersonateMode.REQUEST else None
                return execute_with_temp_adapter(runtime, temp_gen, temp_adapter, settings, spec, impersonate=effective)
            finally:
                runtime.close_adapters([temp_adapter])
        finally:
            to_close, _idle = runtime.release_generation(cur_gen)
            runtime.close_adapters(to_close)

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> Any:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> Any:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> Any:
        return self.request("DELETE", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> Any:
        return self.request("HEAD", url, **kwargs)

    def options(self, url: str, **kwargs: Any) -> Any:
        return self.request("OPTIONS", url, **kwargs)

    # ── 切换与关闭 ───────────────────────────────────────

    def switch_backend(self, new_backend: str, impersonate: str | None = None) -> None:
        to_close, _idle = self._runtime.switch_backend(new_backend, impersonate)
        self._runtime.close_adapters(to_close)

    def close(self) -> None:
        to_close, _idle = self._runtime.close()
        self._runtime.close_adapters(to_close)

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ── 属性 ─────────────────────────────────────────────

    @property
    def current_backend(self) -> str:
        return self._runtime.current_backend

    @property
    def cookies(self) -> CookieStore:
        return self._state.cookies

    @cookies.setter
    def cookies(self, value: CookieStore | Mapping[str, str]) -> None:
        self._state.cookies = value if isinstance(value, CookieStore) else CookieStore(value)

    @property
    def headers(self) -> Headers:
        return self._state.headers

    @headers.setter
    def headers(self, value: Mapping[str, str] | Headers) -> None:
        self._state.headers = value

    @property
    def proxies(self) -> dict[str, str]:
        return self._state.proxies

    @proxies.setter
    def proxies(self, value: Mapping[str, str]) -> None:
        to_close, _idle = self._runtime.update_config(proxies=value)
        self._runtime.close_adapters(to_close)

    @property
    def verify(self) -> bool | str:
        return self._state.verify

    @verify.setter
    def verify(self, value: bool | str) -> None:
        to_close, _idle = self._runtime.update_config(verify=value)
        self._runtime.close_adapters(to_close)

    @property
    def extra(self) -> dict[str, Any]:
        return self._state.extra

    @extra.setter
    def extra(self, value: Mapping[str, Any]) -> None:
        to_close, _idle = self._runtime.update_config(extra=value)
        self._runtime.close_adapters(to_close)

    @property
    def timeout(self) -> float:
        return self._state.timeout

    @timeout.setter
    def timeout(self, value: float) -> None:
        self._state.timeout = value

    def __repr__(self) -> str:
        return (
            f"Client(backend={self.current_backend!r}, "
            f"cookies={list(self._state.cookies.get_dict().keys())}, "
            f"timeout={self._state.timeout})"
        )


# ── 异步辅助：原生异步 adapter 池 ─────────────────────────


async def _aclose_adapter(adapter: Any) -> None:
    try:
        aclose = getattr(adapter, "aclose", None)
        if callable(aclose):
            await aclose()
            return
        close = getattr(adapter, "close", None)
        if callable(close):
            close()
    except Exception:
        pass


class NativePool:
    """绑定单个事件循环/代际的原生异步 adapter 池（独占租约）。"""

    def __init__(self, gen: Generation, max_size: int) -> None:
        self.gen = gen
        self._max_size = max(1, int(max_size))
        self._sem = asyncio.Semaphore(self._max_size)
        self._idle: list[Any] = []
        self._all: list[Any] = []
        self._lock = asyncio.Lock()
        self._closed = False

    def adopt(self, adapter: Any) -> None:
        """收编构建期已创建的 seed adapter 作为池内空闲实例（同步调用，仅在首次创建池时使用）。"""
        self._idle.append(adapter)
        self._all.append(adapter)

    async def acquire(self) -> Any:
        await self._sem.acquire()
        async with self._lock:
            if self._closed:
                self._sem.release()
                raise ClientClosedError("原生异步 adapter 池已关闭")
            if self._idle:
                return self._idle.pop()
            adapter = self.gen.adapter_cls(self.gen.config)
            self._all.append(adapter)
            return adapter

    async def release(self, adapter: Any) -> None:
        close_now = False
        async with self._lock:
            if self._closed:
                if adapter in self._all:
                    try:
                        self._all.remove(adapter)
                    except ValueError:
                        pass
                close_now = True
            else:
                self._idle.append(adapter)
        self._sem.release()
        if close_now:
            await _aclose_adapter(adapter)

    async def aclose(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            adapters = list(self._all)
            self._all.clear()
            self._idle.clear()
        for adapter in adapters:
            await _aclose_adapter(adapter)


# ── 异步 Client ──────────────────────────────────────────


class AsyncClient:
    """unireq 统一 HTTP 客户端（异步）。

    - 原生异步 adapter（如 curl_cffi）走 ``asend`` + 独占租约池；
    - 同步 adapter（requests/tls_client/cycronet/第三方同步 adapter）自动通过
      线程卸载（``run_in_executor``）获得异步能力，整个逻辑请求在单个 worker 线程内完成；
    - 一个 AsyncClient 绑定首次使用的事件循环，跨 loop 调用抛 LoopAffinityError。
    """

    def __init__(
        self,
        backend: str = "requests",
        *,
        cookies: CookieStore | Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        proxies: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        verify: bool | str = True,
        impersonate: str | None = None,
        extra: Mapping[str, Any] | None = None,
        max_redirects: int = 30,
        executor: Any = None,
        max_native_adapters: int = 8,
        **backend_options: Any,
    ) -> None:
        merged_extra = dict(extra or {})
        merged_extra.update(backend_options)
        self._state = SessionState(
            backend=backend,
            cookies=cookies,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            verify=verify,
            impersonate=impersonate,
            extra=merged_extra or None,
        )
        self._max_redirects = int(max_redirects)
        self._executor = executor
        self._max_native_adapters = max(1, int(max_native_adapters))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[asyncio.Task] = set()
        self._runtime = Runtime(self._state, backend=backend, impersonate=impersonate)

    # ── loop / task 管理 ────────────────────────────────

    def _check_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise LoopAffinityError("AsyncClient 已绑定其他事件循环；每个事件循环请使用独立的 AsyncClient")
        return loop

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)

    async def _aclose_idle_generations(self, idle_gens: list[Generation]) -> None:
        for gen in idle_gens or []:
            pool = getattr(gen, "native_pool", None)
            if pool is not None:
                gen.native_pool = None
                await pool.aclose()

    async def _close_adapters_async(self, adapters: list[Any] | None) -> None:
        """关闭一组 adapter：原生异步 adapter 走 aclose，其余走同步 close。"""
        sync_adapters: list[Any] = []
        for adapter in adapters or []:
            caps = getattr(adapter, "capabilities", None)
            if caps is not None and getattr(caps, "native_async", False):
                await _aclose_adapter(adapter)
            else:
                sync_adapters.append(adapter)
        if sync_adapters:
            self._runtime.close_adapters(sync_adapters)

    def _schedule_dispose(self, to_close: list[Any], idle_gens: list[Generation]) -> None:
        """同步属性 setter 触发的旧代际清理：在运行中的 loop 上调度异步清理。"""
        pools = []
        for gen in idle_gens or []:
            pool = getattr(gen, "native_pool", None)
            if pool is not None:
                gen.native_pool = None
                pools.append(pool)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self._loop is None or running is self._loop):
            if self._loop is None:
                self._loop = running

            async def _cleanup() -> None:
                await self._close_adapters_async(to_close)
                for pool in pools:
                    await pool.aclose()

            task = running.create_task(_cleanup())
            self._track_task(task)
            return
        # 无运行中的事件循环：同步关闭非原生 adapter（原生 adapter 依赖 loop，跳过）
        self._runtime.close_adapters(to_close or [])
        self._runtime.close_adapters(pools)

    async def _release_generation_async(self, gen: Generation) -> None:
        to_close, idle_gens = self._runtime.release_generation(gen)
        await self._close_adapters_async(to_close)
        await self._aclose_idle_generations(idle_gens)

    @staticmethod
    def _is_native(gen: Generation) -> bool:
        return bool(gen.capabilities.native_async)

    def _ensure_native_pool(self, gen: Generation) -> NativePool:
        pool = gen.native_pool
        if pool is None:
            pool = NativePool(gen, self._max_native_adapters)
            with self._runtime._lock:
                initial = list(gen.adapters.values())
                gen.adapters.clear()
            for adapter in initial:
                pool.adopt(adapter)
            gen.native_pool = pool
        return pool

    # ── 执行路径 ─────────────────────────────────────────

    async def _run_offloaded_request(self, gen: Generation, settings: dict[str, Any], spec: RequestSpec) -> Any:
        loop = asyncio.get_running_loop()
        runtime = self._runtime
        flags = {"started": False, "abandoned": False}
        lock = threading.Lock()

        def worker() -> Any:
            with lock:
                if flags["abandoned"]:
                    return None
                flags["started"] = True
            try:
                return execute_on_generation(runtime, gen, settings, spec)
            finally:
                to_close, _idle = runtime.release_generation(gen)
                runtime.close_adapters(to_close)

        try:
            if self._executor is not None:
                fut = loop.run_in_executor(self._executor, worker)
            else:
                fut = loop.run_in_executor(None, worker)
        except BaseException:
            with lock:
                flags["abandoned"] = True
            to_close, _idle = runtime.release_generation(gen)
            runtime.close_adapters(to_close)
            raise
        try:
            return await fut
        except asyncio.CancelledError:
            with lock:
                if not flags["started"]:
                    flags["abandoned"] = True
                    to_close, _idle = runtime.release_generation(gen)
                    runtime.close_adapters(to_close)
            raise

    async def _native_request_inner(self, gen: Generation, settings: dict[str, Any], spec: RequestSpec) -> Any:
        runtime = self._runtime
        adapter = None
        pool = self._ensure_native_pool(gen)
        try:
            adapter = await pool.acquire()
            return await execute_on_generation_async(runtime, gen, adapter, settings, spec)
        finally:
            if adapter is not None:
                await pool.release(adapter)
            await self._release_generation_async(gen)

    async def _run_native_request(self, gen: Generation, settings: dict[str, Any], spec: RequestSpec) -> Any:
        inner = asyncio.create_task(self._native_request_inner(gen, settings, spec))
        self._track_task(inner)
        return await asyncio.shield(inner)

    async def _run_temp_native_async(
        self,
        temp_gen: Generation,
        settings: dict[str, Any],
        spec: RequestSpec,
        profile: str | None,
    ) -> Any:
        runtime = self._runtime

        async def inner() -> Any:
            adapter = None
            try:
                adapter = temp_gen.adapter_cls(temp_gen.config)
                effective = profile if temp_gen.capabilities.impersonate == ImpersonateMode.REQUEST else None
                return await execute_with_temp_adapter_async(
                    runtime, temp_gen, adapter, settings, spec, impersonate=effective
                )
            finally:
                if adapter is not None:
                    await _aclose_adapter(adapter)

        task = asyncio.create_task(inner())
        self._track_task(task)
        return await asyncio.shield(task)

    async def _run_temp_offloaded(
        self,
        temp_gen: Generation,
        settings: dict[str, Any],
        spec: RequestSpec,
        profile: str | None,
    ) -> Any:
        runtime = self._runtime
        loop = asyncio.get_running_loop()

        def worker() -> Any:
            adapter = None
            try:
                adapter = runtime._instantiate(temp_gen)
                effective = profile if temp_gen.capabilities.impersonate == ImpersonateMode.REQUEST else None
                return execute_with_temp_adapter(runtime, temp_gen, adapter, settings, spec, impersonate=effective)
            finally:
                if adapter is not None:
                    runtime.close_adapters([adapter])

        if self._executor is not None:
            return await loop.run_in_executor(self._executor, worker)
        return await loop.run_in_executor(None, worker)

    # ── 核心请求 ─────────────────────────────────────────

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self._check_loop()
        kwargs = dict(kwargs)
        impersonate = kwargs.pop("impersonate", None)
        via = kwargs.pop("via", None)
        via_impersonate = kwargs.pop("via_impersonate", None)
        runtime = self._runtime

        if impersonate is not None:
            to_close, idle_gens = runtime.apply_impersonate(impersonate)
            await self._close_adapters_async(to_close)
            await self._aclose_idle_generations(idle_gens)

        if via is None:
            gen = runtime.current_generation
            spec = _build_request_spec(gen.entry, method, url, kwargs, max_redirects=self._max_redirects)
            gen, settings = runtime.acquire_current()
            if self._is_native(gen):
                return await self._run_native_request(gen, settings, spec)
            return await self._run_offloaded_request(gen, settings, spec)

        # via
        target_entry = resolve_adapter(via)
        spec = _build_request_spec(target_entry, method, url, kwargs, max_redirects=self._max_redirects)
        target_caps = target_entry.capabilities
        via_profile = _resolve_via_profile(runtime, target_entry, via, via_impersonate)

        cur_gen = runtime.current_generation
        same_backend = (
            via == cur_gen.backend
            and cur_gen.entry.cls is target_entry.cls
            and target_caps.impersonate in (ImpersonateMode.REQUEST, ImpersonateMode.NONE)
        )
        if same_backend:
            cur_gen, settings = runtime.acquire_current()
            if target_caps.impersonate == ImpersonateMode.REQUEST:
                spec.impersonate = via_profile
            if self._is_native(cur_gen):
                return await self._run_native_request(cur_gen, settings, spec)
            return await self._run_offloaded_request(cur_gen, settings, spec)

        build_settings = runtime.state.settings_snapshot()
        temp_gen = _build_temp_generation(runtime, via, target_entry, via_profile, build_settings)
        settings = build_settings
        if target_caps.native_async:
            return await self._run_temp_native_async(temp_gen, settings, spec, via_profile)
        return await self._run_temp_offloaded(temp_gen, settings, spec, via_profile)

    async def get(self, url: str, **kwargs: Any) -> Any:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        return await self.request("POST", url, **kwargs)

    async def put(self, url: str, **kwargs: Any) -> Any:
        return await self.request("PUT", url, **kwargs)

    async def patch(self, url: str, **kwargs: Any) -> Any:
        return await self.request("PATCH", url, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> Any:
        return await self.request("DELETE", url, **kwargs)

    async def head(self, url: str, **kwargs: Any) -> Any:
        return await self.request("HEAD", url, **kwargs)

    async def options(self, url: str, **kwargs: Any) -> Any:
        return await self.request("OPTIONS", url, **kwargs)

    # ── 切换与关闭 ───────────────────────────────────────

    async def switch_backend(self, new_backend: str, impersonate: str | None = None) -> None:
        self._check_loop()
        to_close, idle_gens = self._runtime.switch_backend(new_backend, impersonate)
        await self._close_adapters_async(to_close)
        await self._aclose_idle_generations(idle_gens)

    async def aclose(self) -> None:
        self._check_loop()
        to_close, idle_gens = self._runtime.close()
        await self._close_adapters_async(to_close)
        await self._aclose_idle_generations(idle_gens)
        pending = [t for t in list(self._tasks) if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    # ── 属性 ─────────────────────────────────────────────

    @property
    def current_backend(self) -> str:
        return self._runtime.current_backend

    @property
    def cookies(self) -> CookieStore:
        return self._state.cookies

    @cookies.setter
    def cookies(self, value: CookieStore | Mapping[str, str]) -> None:
        self._state.cookies = value if isinstance(value, CookieStore) else CookieStore(value)

    @property
    def headers(self) -> Headers:
        return self._state.headers

    @headers.setter
    def headers(self, value: Mapping[str, str] | Headers) -> None:
        self._state.headers = value

    @property
    def proxies(self) -> dict[str, str]:
        return self._state.proxies

    @proxies.setter
    def proxies(self, value: Mapping[str, str]) -> None:
        to_close, idle_gens = self._runtime.update_config(proxies=value)
        self._schedule_dispose(to_close, idle_gens)

    @property
    def verify(self) -> bool | str:
        return self._state.verify

    @verify.setter
    def verify(self, value: bool | str) -> None:
        to_close, idle_gens = self._runtime.update_config(verify=value)
        self._schedule_dispose(to_close, idle_gens)

    @property
    def extra(self) -> dict[str, Any]:
        return self._state.extra

    @extra.setter
    def extra(self, value: Mapping[str, Any]) -> None:
        to_close, idle_gens = self._runtime.update_config(extra=value)
        self._schedule_dispose(to_close, idle_gens)

    @property
    def timeout(self) -> float:
        return self._state.timeout

    @timeout.setter
    def timeout(self, value: float) -> None:
        self._state.timeout = value

    def __repr__(self) -> str:
        return (
            f"AsyncClient(backend={self.current_backend!r}, "
            f"cookies={list(self._state.cookies.get_dict().keys())}, "
            f"timeout={self._state.timeout})"
        )

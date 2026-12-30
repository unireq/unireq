"""backend 注册表：内置 adapter + 显式注册 + entry_points 自动发现。

优先级：显式 ``register_adapter`` > entry_points(group="unireq.adapters") > 内置 adapter。
所有 adapter 类都以懒加载方式使用（模块内只 import 本包，底层库在 adapter 构造时 import）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from ..adapters import (
    Adapter,
    CurlCffiAdapter,
    CycronetAdapter,
    RequestsAdapter,
    SafarierAdapter,
    TlsClientAdapter,
)
from ..exceptions import UnsupportedBackendError
from ..models import AdapterCapabilities

ENTRY_POINT_GROUP = "unireq.adapters"


@dataclass(frozen=True)
class AdapterEntry:
    cls: type
    source: str  # "explicit" | "entry_point" | "builtin"

    @property
    def capabilities(self) -> AdapterCapabilities:
        caps = getattr(self.cls, "capabilities", None)
        if isinstance(caps, AdapterCapabilities):
            return caps
        return AdapterCapabilities()


_BUILTIN_ADAPTERS: dict[str, type] = {
    "requests": RequestsAdapter,
    "curl_cffi": CurlCffiAdapter,
    "tls_client": TlsClientAdapter,
    "cycronet": CycronetAdapter,
    "safarier": SafarierAdapter,
}
_EXPLICIT_ADAPTERS: dict[str, type] = {}
_EP_LOADED_ADAPTERS: dict[str, type] = {}
_EP_MAP: dict[str, Any] | None = None
_LOCK = threading.RLock()


def _validate_adapter_cls(name: str, cls: Any) -> None:
    if not isinstance(cls, type) or not issubclass(cls, Adapter):
        raise TypeError(f"backend {name!r} 的 adapter 必须继承 unireq.adapters.Adapter，实际为 {cls!r}")
    if getattr(cls, "api_version", None) != 2:
        raise TypeError(f"backend {name!r} 的 adapter {cls.__name__} api_version 必须为 2")
    caps = getattr(cls, "capabilities", None)
    if not isinstance(caps, AdapterCapabilities):
        raise TypeError(f"backend {name!r} 的 adapter {cls.__name__}.capabilities 必须是 AdapterCapabilities")
    if caps.native_async and cls.asend is Adapter.asend:
        raise TypeError(f"backend {name!r} 的 adapter {cls.__name__} 声明了 native_async=True 但未实现 asend()")


def register_adapter(name: str, adapter_cls: type) -> None:
    """显式注册一个自定义 backend（优先级高于 entry_points 与内置）。

    示例::

        from unireq import register_adapter
        from unireq.adapters import Adapter
        register_adapter("my_backend", MyAdapter)
    """
    if not isinstance(name, str) or not name:
        raise ValueError("backend 名称必须是非空字符串")
    _validate_adapter_cls(name, adapter_cls)
    with _LOCK:
        _EXPLICIT_ADAPTERS[name] = adapter_cls


def unregister_adapter(name: str) -> None:
    """移除显式注册的 backend（主要用于测试）。"""
    with _LOCK:
        _EXPLICIT_ADAPTERS.pop(name, None)


def _get_entry_points() -> dict[str, Any]:
    global _EP_MAP
    with _LOCK:
        if _EP_MAP is not None:
            return _EP_MAP
        mapping: dict[str, Any] = {}
        try:
            from importlib.metadata import entry_points

            try:
                eps = entry_points(group=ENTRY_POINT_GROUP)
            except TypeError:  # pragma: no cover - 老版本 importlib.metadata
                eps = entry_points().get(ENTRY_POINT_GROUP, [])  # type: ignore[attr-defined]
            for ep in eps:
                mapping[ep.name] = ep
        except Exception:
            mapping = {}
        _EP_MAP = mapping
        return mapping


def reset_entry_point_cache() -> None:
    """清空 entry_points 缓存（主要用于测试）。"""
    global _EP_MAP
    with _LOCK:
        _EP_MAP = None
        _EP_LOADED_ADAPTERS.clear()


def resolve_adapter(name: str) -> AdapterEntry:
    """按优先级解析 backend 名称，返回 AdapterEntry；不存在抛 UnsupportedBackendError。"""
    if not isinstance(name, str) or not name:
        raise UnsupportedBackendError(f"未知 backend: {name!r}")

    with _LOCK:
        if name in _EXPLICIT_ADAPTERS:
            cls = _EXPLICIT_ADAPTERS[name]
            _validate_adapter_cls(name, cls)
            return AdapterEntry(cls=cls, source="explicit")
        if name in _EP_LOADED_ADAPTERS:
            cls = _EP_LOADED_ADAPTERS[name]
            _validate_adapter_cls(name, cls)
            return AdapterEntry(cls=cls, source="entry_point")

    ep_map = _get_entry_points()
    if name in ep_map:
        # entry point 的 import 在锁外执行；导入失败保留原始异常向上传播
        cls = ep_map[name].load()
        _validate_adapter_cls(name, cls)
        with _LOCK:
            _EP_LOADED_ADAPTERS[name] = cls
        return AdapterEntry(cls=cls, source="entry_point")

    with _LOCK:
        if name in _BUILTIN_ADAPTERS:
            cls = _BUILTIN_ADAPTERS[name]
            _validate_adapter_cls(name, cls)
            return AdapterEntry(cls=cls, source="builtin")

    available = sorted(set(_BUILTIN_ADAPTERS) | set(_EXPLICIT_ADAPTERS) | set(ep_map))
    raise UnsupportedBackendError(f"未知 backend: {name!r}，可用值: {available}")


def list_backends() -> list[str]:
    """列出当前可用的 backend 名称（含 entry_points 声明的）。"""
    with _LOCK:
        names = set(_BUILTIN_ADAPTERS) | set(_EXPLICIT_ADAPTERS) | set(_EP_LOADED_ADAPTERS)
    names |= set(_get_entry_points())
    return sorted(names)

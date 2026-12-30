"""Client 共享状态层：线程安全地保存 headers / cookies / proxies / timeout / verify / 每 backend 指纹。"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from .._headers import Headers
from ..cookies import CookieStore


class SessionState:
    """跨 backend、跨线程共享的可变配置与 Cookie 容器。

    - ``cookies`` 是线程安全的 :class:`CookieStore`（整个 Client 唯一权威 Cookie 来源）；
    - 标量配置（headers/proxies/timeout/verify/extra）读写都加锁，读取返回副本；
    - ``impersonate`` 指纹按 backend 独立存储（不跨 backend 继承）。
    """

    def __init__(
        self,
        *,
        backend: str = "requests",
        cookies: CookieStore | Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        proxies: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        verify: bool | str = True,
        impersonate: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.cookies = CookieStore(cookies)
        self._headers = Headers(headers or {})
        self._proxies: dict[str, str] = {str(k): str(v) for k, v in (proxies or {}).items()}
        self._timeout = 30.0 if timeout is None else float(timeout)
        self._verify = verify
        self._extra: dict[str, Any] = dict(extra or {})
        self._impersonate_profiles: dict[str, str] = {}
        if impersonate is not None:
            self._impersonate_profiles[backend] = impersonate

    # ── headers ──────────────────────────────────────────

    @property
    def headers(self) -> Headers:
        with self._lock:
            return self._headers.copy()

    @headers.setter
    def headers(self, value: Mapping[str, str] | Headers) -> None:
        with self._lock:
            self._headers = Headers(value or {})

    # ── proxies ──────────────────────────────────────────

    @property
    def proxies(self) -> dict[str, str]:
        with self._lock:
            return dict(self._proxies)

    @proxies.setter
    def proxies(self, value: Mapping[str, str]) -> None:
        with self._lock:
            self._proxies = {str(k): str(v) for k, v in (value or {}).items()}

    # ── timeout ──────────────────────────────────────────

    @property
    def timeout(self) -> float:
        with self._lock:
            return self._timeout

    @timeout.setter
    def timeout(self, value: float) -> None:
        with self._lock:
            self._timeout = float(value)

    # ── verify ───────────────────────────────────────────

    @property
    def verify(self) -> bool | str:
        with self._lock:
            return self._verify

    @verify.setter
    def verify(self, value: bool | str) -> None:
        with self._lock:
            self._verify = value

    # ── extra（后端私有配置选项）──────────────────────────

    @property
    def extra(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._extra)

    @extra.setter
    def extra(self, value: Mapping[str, Any]) -> None:
        with self._lock:
            self._extra = dict(value or {})

    # ── 每 backend 的 impersonate 指纹 ────────────────────

    def impersonate_for(self, backend: str) -> str | None:
        with self._lock:
            return self._impersonate_profiles.get(backend)

    def set_impersonate(self, backend: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._impersonate_profiles.pop(backend, None)
            else:
                self._impersonate_profiles[backend] = value

    # ── 快照 ─────────────────────────────────────────────

    def settings_snapshot(self) -> dict[str, Any]:
        """返回请求级设置快照（headers 为独立副本）。"""
        with self._lock:
            return {
                "headers": self._headers.copy(),
                "timeout": self._timeout,
                "verify": self._verify,
                "proxies": dict(self._proxies),
                "extra": dict(self._extra),
            }

    def config_snapshot(self) -> dict[str, Any]:
        """返回配置级设置快照（verify/proxies/extra）。"""
        with self._lock:
            return {
                "verify": self._verify,
                "proxies": dict(self._proxies),
                "extra": dict(self._extra),
            }

    def snapshot(self) -> dict[str, Any]:
        """兼容 v0.1 的 snapshot() 字段结构。"""
        with self._lock:
            return {
                "cookies": self.cookies.get_dict(),
                "headers": self._headers.to_dict(),
                "proxies": dict(self._proxies),
                "timeout": self._timeout,
                "impersonate": None,
            }

    def __repr__(self) -> str:
        with self._lock:
            return (
                f"SessionState(cookies={list(self.cookies.get_dict().keys())}, "
                f"headers={list(self._headers.keys())}, timeout={self._timeout})"
            )

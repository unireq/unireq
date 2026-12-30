"""基于 tls_client（bogdanfinn/tls-client Python binding）的 v2 适配器。

注意：tls_client 未在当前环境安装时不会被导入（adapter 构造时才 import）。
该适配器为构造期指纹（ImpersonateMode.CONSTRUCTOR）——更换指纹需重建 adapter
（由 Client 的代际切换机制自动完成）。
"""

from __future__ import annotations

from typing import Any

from .._headers import Headers
from ..models import (
    AdapterCapabilities,
    AdapterConfig,
    AdapterResponse,
    ImpersonateMode,
    PreparedRequest,
    ResponseHead,
)
from .base import Adapter, OnHeaders

DEFAULT_CLIENT_IDENTIFIER = "chrome_120"


def _headers_from_tls_client_response(resp: Any) -> Headers:
    headers = Headers()
    src = getattr(resp, "headers", None)
    has_set_cookie = False
    if src is not None:
        try:
            items = src.items()
        except Exception:
            items = []
        for name, value in items:
            if str(name).lower() == "set-cookie":
                has_set_cookie = True
            headers.add(str(name), value)
    if not has_set_cookie:
        cookies = getattr(resp, "cookies", None)
        if isinstance(cookies, dict):
            for name, value in cookies.items():
                headers.add("Set-Cookie", f"{name}={value}")
    return headers


def _elapsed_seconds(resp: Any) -> float | None:
    for attr in ("elapsed_time", "elapsed"):
        value = getattr(resp, attr, None)
        if value is None:
            continue
        try:
            if hasattr(value, "total_seconds"):
                return float(value.total_seconds())
            return float(value)
        except Exception:
            continue
    return None


class TlsClientAdapter(Adapter):
    name = "tls_client"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.CONSTRUCTOR,
        native_async=False,
        supports_verify=False,
        supports_proxies=True,
    )

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        import tls_client

        self._tls_client = tls_client
        self._client_identifier = config.impersonate or DEFAULT_CLIENT_IDENTIFIER
        self._session = tls_client.Session(client_identifier=self._client_identifier)
        self._clear_cookies()

    def _clear_cookies(self) -> None:
        cookies = getattr(self._session, "cookies", None)
        if cookies is not None and hasattr(cookies, "clear"):
            try:
                cookies.clear()
            except Exception:
                pass

    @staticmethod
    def _pick_proxy(url: str, proxies: dict[str, str]) -> str | None:
        if not proxies:
            return None
        lower = url.lower()
        if lower.startswith("https://") and proxies.get("https"):
            return proxies["https"]
        if lower.startswith("http://") and proxies.get("http"):
            return proxies["http"]
        for key in ("https", "http", "all"):
            if proxies.get(key):
                return proxies[key]
        return next(iter(proxies.values()), None)

    def send(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        self._clear_cookies()
        proxies = request.proxies if request.proxies is not None else self._config.proxies
        kwargs: dict[str, Any] = {
            "method": request.method.upper(),
            "url": request.url,
            "headers": request.headers.to_dict(),
            "allow_redirects": False,
            "timeout_seconds": int(request.timeout) if request.timeout is not None else 30,
        }
        if request.body is not None:
            kwargs["data"] = request.body
        proxy = self._pick_proxy(request.url, dict(proxies or {}))
        if proxy:
            kwargs["proxy"] = proxy
        options = dict(self._config.options)
        options.update(request.options)
        for key, value in options.items():
            if key not in ("method", "url", "allow_redirects", "timeout_seconds"):
                kwargs[key] = value
        resp = self._session.execute_request(**kwargs)
        head = ResponseHead(
            status_code=int(getattr(resp, "status_code", 0)),
            headers=_headers_from_tls_client_response(resp),
            url=getattr(resp, "url", None) or request.url,
            reason=getattr(resp, "reason", "") or "",
        )
        if on_headers is not None:
            on_headers(head)
        content = getattr(resp, "content", None)
        if content is None:
            content = getattr(resp, "body", b"") or b""
            if isinstance(content, str):
                content = content.encode("utf-8")
        return AdapterResponse(
            head=head,
            content=content,
            encoding=getattr(resp, "encoding", None),
            elapsed=_elapsed_seconds(resp),
            raw=resp,
        )

    def close(self) -> None:
        session = getattr(self, "_session", None)
        if session is not None:
            close = getattr(session, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

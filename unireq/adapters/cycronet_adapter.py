"""基于 cycronet 库的 v2 适配器（实验性，依赖库未安装时不可用）。

限制说明（如实声明 capability）:
- 不支持 impersonate / verify；
- 响应 Set-Cookie 尽量从响应头或 ``resp.cookies`` 还原；
- 不访问 cycronet 的私有属性（v0.1 曾写 ``_client._client``，已移除）。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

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


def _headers_from_cycronet_response(resp: Any) -> Headers:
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
        cookie_items = []
        if isinstance(cookies, dict):
            cookie_items = list(cookies.items())
        elif cookies is not None and hasattr(cookies, "items"):
            try:
                cookie_items = list(cookies.items())
            except Exception:
                cookie_items = []
        for name, value in cookie_items:
            headers.add("Set-Cookie", f"{name}={value}")
    return headers


class CycronetAdapter(Adapter):
    name = "cycronet"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.NONE,
        native_async=False,
        supports_verify=False,
        supports_proxies=True,
        config_options=frozenset({"cycronet_options"}),
    )

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        import cycronet

        client_options = config.options.get("cycronet_options") or {}
        if not isinstance(client_options, dict):
            client_options = {}
        client = cycronet.CronetClient(**dict(client_options))
        self._session = cycronet.Session(client, uuid4().hex)

    def send(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        kwargs: dict[str, Any] = {
            "headers": request.headers.to_dict(),
            "timeout": request.timeout if request.timeout is not None else 30,
            "allow_redirects": False,
        }
        proxies = request.proxies if request.proxies is not None else self._config.proxies
        if proxies:
            kwargs["proxies"] = dict(proxies)
        if request.body is not None:
            kwargs["data"] = request.body
        resp = self._session.request(request.method, request.url, **kwargs)
        head = ResponseHead(
            status_code=int(getattr(resp, "status_code", 0)),
            headers=_headers_from_cycronet_response(resp),
            url=getattr(resp, "url", None) or request.url,
            reason=getattr(resp, "reason", "") or "",
        )
        if on_headers is not None:
            on_headers(head)
        content = getattr(resp, "content", None)
        if content is None:
            text = getattr(resp, "text", "")
            content = text.encode("utf-8", errors="replace") if isinstance(text, str) else b""
        elif isinstance(content, str):
            content = content.encode("utf-8", errors="replace")
        elapsed = getattr(resp, "elapsed", None)
        try:
            elapsed = float(elapsed.total_seconds()) if hasattr(elapsed, "total_seconds") else elapsed
        except Exception:
            elapsed = None
        return AdapterResponse(
            head=head,
            content=content,
            encoding=getattr(resp, "encoding", None),
            elapsed=elapsed,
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

"""基于 requests 库的 v2 适配器。"""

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


def headers_from_requests_response(resp: Any) -> Headers:
    """从 requests.Response 提取 Headers，尽量保留多个 Set-Cookie。"""
    headers = Headers()
    raw_headers = getattr(getattr(resp, "raw", None), "headers", None)
    set_cookies: list[str] | None = None
    if raw_headers is not None and hasattr(raw_headers, "getlist"):
        try:
            set_cookies = raw_headers.getlist("Set-Cookie")
        except Exception:
            set_cookies = None
    for name, value in resp.headers.items():
        if name.lower() == "set-cookie":
            continue
        headers.add(name, value)
    if set_cookies:
        for value in set_cookies:
            if value:
                headers.add("Set-Cookie", value)
    elif resp.headers.get("set-cookie"):
        headers.add("Set-Cookie", resp.headers.get("set-cookie"))
    return headers


def _elapsed_seconds(resp: Any) -> float | None:
    elapsed = getattr(resp, "elapsed", None)
    if elapsed is None:
        return None
    try:
        return float(elapsed.total_seconds())
    except Exception:
        return None


class RequestsAdapter(Adapter):
    """基于 requests 库的适配器（同步）。AsyncClient 自动线程卸载。"""

    name = "requests"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.NONE,
        native_async=False,
        supports_verify=True,
        supports_proxies=True,
        config_options=frozenset({"requests_options"}),
        request_options=frozenset({"requests_options"}),
    )

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        import requests

        self._requests = requests
        self._session = requests.Session()
        self._session.cookies.clear()

    def send(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        self._session.cookies.clear()
        kwargs: dict[str, Any] = {
            "headers": request.headers.to_dict(),
            "timeout": request.timeout if request.timeout is not None else 30,
            "allow_redirects": False,
            "stream": True,
        }
        verify = request.verify if request.verify is not None else self._config.verify
        kwargs["verify"] = verify
        proxies = request.proxies if request.proxies is not None else self._config.proxies
        if proxies:
            kwargs["proxies"] = dict(proxies)
        if request.body is not None:
            kwargs["data"] = request.body

        options = dict(self._config.options)
        options.update(request.options)
        req_opts = options.get("requests_options")
        if isinstance(req_opts, dict):
            # 允许后端私有参数透传，但不能覆盖单跳契约
            allowed = {k: v for k, v in req_opts.items() if k not in ("allow_redirects", "stream")}
            kwargs.update(allowed)

        resp = self._session.request(request.method, request.url, **kwargs)
        head = ResponseHead(
            status_code=resp.status_code,
            headers=headers_from_requests_response(resp),
            url=resp.url or request.url,
            reason=getattr(resp, "reason", "") or "",
        )
        try:
            if on_headers is not None:
                on_headers(head)
            content = resp.content  # stream=True 下读取完整响应体
            return AdapterResponse(
                head=head,
                content=content,
                encoding=getattr(resp, "encoding", None),
                elapsed=_elapsed_seconds(resp),
                raw=resp,
            )
        finally:
            self._session.cookies.clear()

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

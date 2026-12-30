"""基于 curl_cffi 库的 v2 适配器（支持请求级 impersonate 与原生异步）。"""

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

_REQUEST_OPTION_KEYS = frozenset({"http_version", "ja3", "extra_fp", "akamai"})
_CONFIG_OPTION_KEYS = frozenset({"curl_options", "http_version", "ja3", "extra_fp", "akamai"})


def _headers_from_curl(resp: Any) -> Headers:
    headers = Headers()
    src = getattr(resp, "headers", None)
    if src is None:
        return headers
    if hasattr(src, "multi_items"):
        try:
            items = src.multi_items()
        except Exception:
            items = []
        for item in items:
            if not item:
                continue
            name, value = item[0], item[1]
            if name is not None and value is not None:
                headers.add(name, value)
    else:
        try:
            for name, value in src.items():
                headers.add(name, value)
        except Exception:
            pass
    return headers


def _session_kwargs(config: AdapterConfig) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    for key in _CONFIG_OPTION_KEYS:
        if key in config.options:
            kwargs[key] = config.options[key]
    return kwargs


def _request_kwargs(
    config: AdapterConfig,
    request: PreparedRequest,
    *,
    stream: bool,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "headers": request.headers.to_dict(),
        "timeout": request.timeout if request.timeout is not None else 30,
        "allow_redirects": False,
        "stream": stream,
    }
    verify = request.verify if request.verify is not None else config.verify
    kwargs["verify"] = verify
    proxies = request.proxies if request.proxies is not None else config.proxies
    if proxies:
        kwargs["proxies"] = dict(proxies)
    if request.body is not None:
        kwargs["data"] = request.body
    if request.impersonate:
        kwargs["impersonate"] = request.impersonate
    for key in _REQUEST_OPTION_KEYS:
        if key in request.options:
            kwargs[key] = request.options[key]
    return kwargs


def _elapsed_seconds(resp: Any) -> float | None:
    elapsed = getattr(resp, "elapsed", None)
    if elapsed is None:
        return None
    try:
        return float(elapsed.total_seconds())
    except Exception:
        return None


class CurlCffiAdapter(Adapter):
    """基于 curl_cffi 的适配器。

    - ``impersonate`` 为请求级参数（ImpersonateMode.REQUEST）；
    - 同时实现同步 ``send`` 与原生异步 ``asend``（AsyncClient 使用 AsyncSession）。
    """

    name = "curl_cffi"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.REQUEST,
        native_async=True,
        native_async_concurrent=False,
        supports_verify=True,
        supports_proxies=True,
        config_options=_CONFIG_OPTION_KEYS,
        request_options=_REQUEST_OPTION_KEYS,
    )

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        self._sync_session: Any = None
        self._async_session: Any = None

    # ── 同步 ─────────────────────────────────────────────

    def _get_sync_session(self) -> Any:
        if self._sync_session is None:
            from curl_cffi import requests as curl_requests

            self._sync_session = curl_requests.Session(**_session_kwargs(self._config))
        return self._sync_session

    def send(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        session = self._get_sync_session()
        try:
            session.cookies.clear()
        except Exception:
            pass
        kwargs = _request_kwargs(self._config, request, stream=True)
        resp = session.request(request.method, request.url, **kwargs)
        head = ResponseHead(
            status_code=int(resp.status_code),
            headers=_headers_from_curl(resp),
            url=resp.url or request.url,
            reason=getattr(resp, "reason", "") or "",
        )
        try:
            if on_headers is not None:
                on_headers(head)
            content = b"".join(resp.iter_content())
            return AdapterResponse(
                head=head,
                content=content,
                encoding=getattr(resp, "encoding", None),
                elapsed=_elapsed_seconds(resp),
                raw=resp,
            )
        finally:
            try:
                session.cookies.clear()
            except Exception:
                pass

    def close(self) -> None:
        if self._sync_session is not None:
            try:
                self._sync_session.close()
            except Exception:
                pass
            self._sync_session = None

    # ── 原生异步 ─────────────────────────────────────────

    async def _get_async_session(self) -> Any:
        if self._async_session is None:
            from curl_cffi import requests as curl_requests

            self._async_session = curl_requests.AsyncSession(**_session_kwargs(self._config))
        return self._async_session

    async def asend(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        session = await self._get_async_session()
        try:
            session.cookies.clear()
        except Exception:
            pass
        kwargs = _request_kwargs(self._config, request, stream=False)
        resp = await session.request(request.method, request.url, **kwargs)
        head = ResponseHead(
            status_code=int(resp.status_code),
            headers=_headers_from_curl(resp),
            url=resp.url or request.url,
            reason=getattr(resp, "reason", "") or "",
        )
        if on_headers is not None:
            on_headers(head)
        try:
            session.cookies.clear()
        except Exception:
            pass
        return AdapterResponse(
            head=head,
            content=resp.content or b"",
            encoding=getattr(resp, "encoding", None),
            elapsed=_elapsed_seconds(resp),
            raw=resp,
        )

    async def aclose(self) -> None:
        if self._async_session is not None:
            try:
                await self._async_session.close()
            except Exception:
                pass
            self._async_session = None
        self.close()

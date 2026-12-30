"""核心请求流水线：请求序列化、Cookie 注入、单跳发送、重定向跟随、Cookie 提交。

v2 适配器只负责单跳传输；Cookie 与重定向全部由本模块统一管理，保证跨 backend 语义一致。
"""

from __future__ import annotations

import json as _json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from .._headers import Headers
from ..exceptions import TooManyRedirectsError, UnsupportedOptionError
from ..models import AdapterCapabilities, ImpersonateMode, PreparedRequest, ResponseHead
from ..response import Response
from .runtime import AdapterHandle, Generation, Runtime

_SENSITIVE_CROSS_ORIGIN_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization", "host"})


@dataclass
class RequestSpec:
    """Client 解析后的请求描述（单次逻辑请求）。"""

    method: str
    url: str
    headers: Headers | None = None
    cookies: Any = None
    params: Any = None
    data: Any = None
    json_body: Any = None
    has_json: bool = False
    files: Any = None
    timeout: float | None = None
    verify: Any = None
    proxies: dict[str, str] | None = None
    allow_redirects: bool = True
    max_redirects: int = 30
    impersonate: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


# ── 请求序列化辅助 ────────────────────────────────────────


def _merge_params(url: str, params: Any) -> str:
    if not params:
        return url
    if isinstance(params, Mapping):
        items: list[tuple[str, Any]] = []
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                items.extend((str(k), x) for x in v if x is not None)
            else:
                items.append((str(k), v))
        encoded = urlencode(items, doseq=True)
    elif isinstance(params, (str, bytes)):
        encoded = params.decode("utf-8") if isinstance(params, bytes) else params
    else:
        items = []
        for k, v in params:
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                items.extend((str(k), x) for x in v if x is not None)
            else:
                items.append((str(k), v))
        encoded = urlencode(items, doseq=True)
    if not encoded:
        return url
    parts = urlsplit(url)
    query = f"{parts.query}&{encoded}" if parts.query else encoded
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _parse_cookie_header(value: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for segment in value.split(";"):
        if "=" not in segment:
            continue
        k, _, v = segment.partition("=")
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def _encode_multipart(data: Any, files: Any) -> tuple[bytes, str]:
    boundary = "----unireq" + secrets.token_hex(12)
    chunks: list[bytes] = []

    def _add_field(name: str, value: Any) -> None:
        if value is None:
            return
        disposition = f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
        chunks.append(f"--{boundary}\r\n{disposition}".encode())
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")

    if isinstance(data, Mapping):
        for name, value in data.items():
            if isinstance(value, (list, tuple)):
                for item in value:
                    _add_field(str(name), item)
            else:
                _add_field(str(name), value)
    elif data:
        for name, value in data:
            _add_field(str(name), value)

    for field_name, file_spec in (files or {}).items():
        filename = str(field_name)
        content_type = "application/octet-stream"
        content: Any = file_spec
        if isinstance(file_spec, tuple):
            if len(file_spec) >= 2:
                filename = str(file_spec[0])
                content = file_spec[1]
                if len(file_spec) >= 3 and file_spec[2]:
                    content_type = str(file_spec[2])
            elif len(file_spec) == 1:
                content = file_spec[0]
        if hasattr(content, "read"):
            content = content.read()
        if isinstance(content, str):
            content = content.encode("utf-8")
        elif not isinstance(content, (bytes, bytearray)):
            content = str(content).encode("utf-8")
        safe_name = filename.replace('"', "%22")
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        chunks.append(head)
        chunks.append(bytes(content))
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _serialize_body(spec: RequestSpec) -> tuple[bytes | None, str | None]:
    if spec.files:
        body, content_type = _encode_multipart(spec.data, spec.files)
        return body, content_type
    if spec.has_json:
        return _json.dumps(spec.json_body).encode("utf-8"), "application/json"
    data = spec.data
    if data is None:
        return None, None
    if isinstance(data, bytes):
        return data, None
    if isinstance(data, bytearray):
        return bytes(data), None
    if isinstance(data, str):
        return data.encode("utf-8"), None
    if isinstance(data, Mapping) or isinstance(data, (list, tuple)):
        items: list[tuple[str, Any]] = []
        iterable = data.items() if isinstance(data, Mapping) else data
        for k, v in iterable:
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                items.extend((str(k), x) for x in v if x is not None)
            else:
                items.append((str(k), v))
        return urlencode(items, doseq=True).encode("utf-8"), "application/x-www-form-urlencoded"
    if hasattr(data, "read"):
        content = data.read()
        if isinstance(content, str):
            content = content.encode("utf-8")
        return content, None
    raise TypeError(f"不支持的 data 类型: {type(data).__name__}")


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, host, port


# ── v2 执行流程（同步/异步共用同一状态机）──────────────────


class _V2Flow:
    """一次逻辑请求（含全部重定向跳）的状态机，驱动 sync/async 两种发送。"""

    def __init__(
        self,
        runtime: Runtime,
        settings: dict[str, Any],
        spec: RequestSpec,
        impersonate: str | None,
        capabilities: AdapterCapabilities | None = None,
    ) -> None:
        self.runtime = runtime
        self.settings = settings
        self.spec = spec
        self.impersonate = impersonate
        self.manages_cookies = bool(getattr(capabilities, "manages_cookies", False))
        self.manages_redirects = bool(getattr(capabilities, "manages_redirects", False))

        self.cur_method = spec.method.upper()
        self.cur_url = _merge_params(spec.url, spec.params)
        self.cur_origin = _origin(self.cur_url)

        self.carry_headers = Headers(settings["headers"])
        if spec.headers:
            self.carry_headers.update(spec.headers)

        self.manual_cookies: dict[str, str] = {}
        explicit_cookie_header = self.carry_headers.pop("cookie", None)
        if explicit_cookie_header:
            self.manual_cookies.update(_parse_cookie_header(explicit_cookie_header))
        if spec.cookies:
            if isinstance(spec.cookies, Mapping):
                self.manual_cookies.update({str(k): str(v) for k, v in spec.cookies.items()})
            elif isinstance(spec.cookies, str):
                self.manual_cookies.update(_parse_cookie_header(spec.cookies))
        if self.manages_cookies and self.manual_cookies:
            raise UnsupportedOptionError("当前 backend 由浏览器/外部会话管理 Cookie，不支持 cookies 参数或 Cookie 头")
        if self.manages_redirects and not spec.allow_redirects:
            raise UnsupportedOptionError("当前 backend 由浏览器自动跟随重定向，不支持 allow_redirects=False")

        body, auto_content_type = _serialize_body(spec)
        if auto_content_type and "content-type" not in self.carry_headers:
            self.carry_headers["Content-Type"] = auto_content_type
        if body is not None and "content-length" not in self.carry_headers:
            self.carry_headers["Content-Length"] = str(len(body))

        self.cur_body = body
        self.timeout = spec.timeout if spec.timeout is not None else settings["timeout"]
        self.proxies_override = dict(spec.proxies) if spec.proxies is not None else None
        self.verify_override = spec.verify
        self.options = dict(spec.options)
        self.history: list[Response] = []
        self.redirects = 0

    def build_hop(self) -> tuple[PreparedRequest, Callable[[ResponseHead], None], dict[str, Any]]:
        hop_headers = Headers(self.carry_headers)
        if not self.manages_cookies:
            cookie_header = self.runtime.state.cookies.header_for(self.cur_url, extra=self.manual_cookies)
            if cookie_header:
                hop_headers["Cookie"] = cookie_header
        prepared = PreparedRequest(
            method=self.cur_method,
            url=self.cur_url,
            headers=hop_headers,
            body=self.cur_body,
            timeout=self.timeout,
            proxies=self.proxies_override,
            verify=self.verify_override,
            impersonate=self.impersonate,
            options=self.options,
        )
        box: dict[str, Any] = {"committed": False, "head": None, "cookies": ()}
        url = self.cur_url

        def on_headers(head: ResponseHead, _url: str = url, _box: dict = box) -> None:
            if _box["committed"]:
                return
            _box["committed"] = True
            _box["head"] = head
            if self.manages_cookies:
                _box["cookies"] = ()
            else:
                _box["cookies"] = tuple(
                    self.runtime.state.cookies.apply_set_cookies(_url, head.headers.get_all("Set-Cookie"))
                )

        return prepared, on_headers, box

    def handle_response(
        self,
        prepared: PreparedRequest,
        box: dict[str, Any],
        adapter_resp: Any,
    ) -> Response | None:
        """处理一跳响应：提交 Cookie、构造 Response；需要重定向时更新状态返回 None。"""
        head = box["head"] or adapter_resp.head
        if not box["committed"]:
            box["committed"] = True
            box["head"] = head
            if self.manages_cookies:
                box["cookies"] = ()
            else:
                box["cookies"] = tuple(
                    self.runtime.state.cookies.apply_set_cookies(prepared.url, head.headers.get_all("Set-Cookie"))
                )

        resp = Response(
            status_code=head.status_code,
            headers=head.headers,
            content=adapter_resp.content,
            url=head.url or prepared.url,
            request=prepared,
            history=tuple(self.history),
            reason=head.reason,
            encoding=adapter_resp.encoding,
            elapsed=adapter_resp.elapsed,
            raw=adapter_resp.raw,
            cookies=box["cookies"],
        )

        if self.manages_redirects:
            return resp
        if not (self.spec.allow_redirects and resp.is_redirect):
            return resp

        if self.redirects >= self.spec.max_redirects:
            raise TooManyRedirectsError(f"超过最大重定向次数 {self.spec.max_redirects}: {prepared.url}", response=resp)

        location = head.headers.get("location")
        if not location:
            return resp
        next_url = urljoin(prepared.url, location)

        next_method = prepared.method
        if head.status_code == 303 and prepared.method != "HEAD":
            next_method = "GET"
        elif head.status_code in (301, 302) and prepared.method not in ("GET", "HEAD"):
            next_method = "GET"

        next_body = self.cur_body
        if next_method != prepared.method and next_method == "GET":
            next_body = None
            for hname in ("content-length", "content-type", "transfer-encoding"):
                self.carry_headers.pop(hname, None)

        next_origin = _origin(next_url)
        if next_origin != self.cur_origin:
            for hname in list(self.carry_headers.keys()):
                if hname.lower() in _SENSITIVE_CROSS_ORIGIN_HEADERS:
                    self.carry_headers.pop(hname, None)
            self.manual_cookies.clear()
            self.cur_origin = next_origin

        self.history.append(resp)
        self.redirects += 1
        self.cur_method = next_method
        self.cur_url = next_url
        self.cur_body = next_body
        return None


def _effective_impersonate(
    runtime: Runtime,
    gen: Generation,
    spec: RequestSpec,
    override: str | None,
) -> str | None:
    if spec.impersonate is not None:
        return spec.impersonate
    if override is not None:
        return override
    if gen.capabilities.impersonate == ImpersonateMode.REQUEST:
        return runtime.state.impersonate_for(gen.backend)
    return None


def _execute_v2(
    adapter: Any,
    gen: Generation,
    settings: dict[str, Any],
    spec: RequestSpec,
    runtime: Runtime,
    impersonate: str | None,
) -> Response:
    flow = _V2Flow(runtime, settings, spec, impersonate, gen.capabilities)
    while True:
        prepared, on_headers, box = flow.build_hop()
        adapter_resp = adapter.send(prepared, on_headers=on_headers)
        resp = flow.handle_response(prepared, box, adapter_resp)
        if resp is not None:
            return resp


async def _execute_v2_async(
    adapter: Any,
    gen: Generation,
    settings: dict[str, Any],
    spec: RequestSpec,
    runtime: Runtime,
    impersonate: str | None,
) -> Response:
    flow = _V2Flow(runtime, settings, spec, impersonate, gen.capabilities)
    while True:
        prepared, on_headers, box = flow.build_hop()
        adapter_resp = await adapter.asend(prepared, on_headers=on_headers)
        resp = flow.handle_response(prepared, box, adapter_resp)
        if resp is not None:
            return resp


def execute_on_generation(
    runtime: Runtime,
    gen: Generation,
    settings: dict[str, Any],
    spec: RequestSpec,
) -> Response:
    """在当前代际上执行一次逻辑请求（同步）。"""
    impersonate = _effective_impersonate(runtime, gen, spec, None)
    handle: AdapterHandle = runtime.acquire_adapter(gen)
    try:
        return _execute_v2(handle.adapter, gen, settings, spec, runtime, impersonate)
    finally:
        handle.release()


async def execute_on_generation_async(
    runtime: Runtime,
    gen: Generation,
    adapter: Any,
    settings: dict[str, Any],
    spec: RequestSpec,
) -> Response:
    """在原生异步 adapter 上执行一次逻辑请求。"""
    impersonate = _effective_impersonate(runtime, gen, spec, None)
    return await _execute_v2_async(adapter, gen, settings, spec, runtime, impersonate)


def execute_with_temp_adapter(
    runtime: Runtime,
    gen: Generation,
    adapter: Any,
    settings: dict[str, Any],
    spec: RequestSpec,
    *,
    impersonate: str | None = None,
) -> Response:
    """使用一次性 adapter（via / 临时指纹）执行一次逻辑请求（同步）。"""
    effective = _effective_impersonate(runtime, gen, spec, impersonate)
    return _execute_v2(adapter, gen, settings, spec, runtime, effective)


async def execute_with_temp_adapter_async(
    runtime: Runtime,
    gen: Generation,
    adapter: Any,
    settings: dict[str, Any],
    spec: RequestSpec,
    *,
    impersonate: str | None = None,
) -> Response:
    """使用一次性原生异步 adapter 执行一次逻辑请求。"""
    effective = _effective_impersonate(runtime, gen, spec, impersonate)
    return await _execute_v2_async(adapter, gen, settings, spec, runtime, effective)

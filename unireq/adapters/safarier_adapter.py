"""基于 Safarier（macOS 原生 Safari/WebKit 多环境浏览器）的浏览器型适配器。

工作原理
========
Safarier 对外提供 CLI 自动化接口（`safarier agent open/eval ...`）与本地 Unix Socket
JSON 协议。本适配器通过 CLI 驱动指定 profile 的真实 Safari 页面：

1. 首次请求（或目标 origin 变化）时调用
   ``safarier agent open <profile> <scheme://host[:port]/> --background``，
   由 Safarier 启动/复用 profile 并把页面导航到目标 origin；
2. 调用 ``safarier agent eval <profile> <js>`` 在页面上下文执行异步 ``fetch()``，
   拿到 status/headers/body（base64）并返回给 unireq 核心。

因此这是**浏览器型 backend**，与 requests/curl_cffi 等本地 HTTP 库的语义差异如实声明在
capabilities 中（核心流水线据此让出 Cookie 与重定向管理权）：

- ``manages_cookies=True``：Cookie（含 HttpOnly）由 Safarier profile 的 WebKit 数据存储
  管理，随 ``credentials: 'include'`` 自动携带；JS 读不到 ``Set-Cookie``，因此不会写入
  unireq 的 ``CookieStore``，也不支持 ``cookies=`` 参数或显式 ``Cookie`` 头；
- ``manages_redirects=True``：重定向由浏览器自动跟随（``redirect: 'follow'``），
  ``Response.history`` 为空，不支持 ``allow_redirects=False``；
- ``supports_verify=False`` / ``supports_proxies=False`` / ``impersonate=NONE``：
  证书校验、代理与浏览器指纹都由 Safarier profile 自身配置管理（真实 Safari 网络栈）；
- 受浏览器同源策略约束：请求 URL 必须与当前页面（已被导航到的目标 origin）同源，
  CORS 规则由浏览器执行；
- 请求体经 CLI 参数传入脚本（受 macOS 参数长度限制），响应体经 Unix Socket
  ``evalResultJSON`` 回传（Safarier 协议单条消息上限 8 MiB，base64 后约 6 MB 原始数据）。

配置选项（通过 ``Client(backend="safarier", ...)`` 的 extra/关键字参数传入）：
- ``profile``（必填）：Safarier profile 的 UUID 或名称；
- ``safarier_binary``：Safarier 可执行路径，默认
  ``/Applications/Safarier.app/Contents/MacOS/Safarier``；也可传命令前缀列表
  （例如测试用的 ``[sys.executable, "fake_safarier_cli.py"]``）；
- ``safarier_navigate``：``"origin"``（默认，自动导航到目标 origin）或 ``"none"``
  （假定页面已由人工/外部打开）。
"""

from __future__ import annotations

import base64
import json
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .._headers import Headers
from ..exceptions import UniReqError, UnsupportedOptionError
from ..models import (
    AdapterCapabilities,
    AdapterConfig,
    AdapterResponse,
    ImpersonateMode,
    PreparedRequest,
    ResponseHead,
)
from .base import Adapter, OnHeaders

DEFAULT_SAFARIER_BINARY = "/Applications/Safarier.app/Contents/MacOS/Safarier"

_CONFIG_OPTION_KEYS = frozenset({"profile", "safarier_binary", "safarier_navigate"})

# 浏览器 fetch 不允许脚本设置的请求头（会被浏览器按 forbidden header 处理或忽略），
# 在生成 JS 前剔除，避免无谓报错。
_FORBIDDEN_REQUEST_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "proxy-authorization",
        "proxy-connection",
        "cookie",
        "origin",
        "referer",
    }
)

# 按 (命令行前缀, profile) 串行化同一 profile 的「导航 + eval」序列，避免多线程/多实例
# 同时操作同一个 Safarier profile 的标签页。不同 profile 可并发。
_PROFILE_LOCKS: dict[str, threading.RLock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()


def _profile_lock(binary: list[str], profile: str) -> threading.RLock:
    key = "\0".join(binary) + "\0" + profile
    with _PROFILE_LOCKS_GUARD:
        lock = _PROFILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROFILE_LOCKS[key] = lock
        return lock


def _origin_url(url: str) -> str:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise UnsupportedOptionError(f"safarier backend 仅支持 http/https URL: {url!r}")
    netloc = parts.netloc
    return f"{scheme}://{netloc}/"


def _normalize_binary(value: Any) -> list[str]:
    if value is None:
        return [DEFAULT_SAFARIER_BINARY]
    if isinstance(value, str):
        if not value.strip():
            raise UnsupportedOptionError("safarier_binary 不能为空")
        return [value]
    if isinstance(value, (list, tuple)) and value and all(isinstance(v, str) and v for v in value):
        return list(value)
    raise UnsupportedOptionError("safarier_binary 必须是可执行路径字符串或非空命令前缀列表")


def _build_eval_script(payload: dict[str, Any]) -> str:
    payload_json = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return (
        f"const __sfrReq = {payload_json};\n"
        "const __sfrInit = {\n"
        "  method: __sfrReq.method,\n"
        "  headers: new Headers(__sfrReq.headers),\n"
        "  credentials: 'include',\n"
        "  redirect: 'follow',\n"
        "  cache: 'no-store',\n"
        "};\n"
        "if (__sfrReq.bodyBase64) {\n"
        "  const __sfrRaw = atob(__sfrReq.bodyBase64);\n"
        "  const __sfrBytes = new Uint8Array(__sfrRaw.length);\n"
        "  for (let i = 0; i < __sfrRaw.length; i++) __sfrBytes[i] = __sfrRaw.charCodeAt(i);\n"
        "  __sfrInit.body = __sfrBytes;\n"
        "}\n"
        "const __sfrResp = await fetch(__sfrReq.url, __sfrInit);\n"
        "const __sfrBuf = new Uint8Array(await __sfrResp.arrayBuffer());\n"
        "let __sfrBin = '';\n"
        "const __sfrChunk = 0x8000;\n"
        "for (let i = 0; i < __sfrBuf.length; i += __sfrChunk) {\n"
        "  __sfrBin += String.fromCharCode.apply(null, __sfrBuf.subarray(i, i + __sfrChunk));\n"
        "}\n"
        "const __sfrHeaderPairs = [];\n"
        "__sfrResp.headers.forEach((value, name) => __sfrHeaderPairs.push([name, value]));\n"
        "return {\n"
        "  status: __sfrResp.status,\n"
        "  statusText: __sfrResp.statusText,\n"
        "  url: __sfrResp.url,\n"
        "  headers: __sfrHeaderPairs,\n"
        "  bodyBase64: btoa(__sfrBin),\n"
        "};\n"
    )


class SafarierAdapter(Adapter):
    """Safarier 浏览器型适配器（macOS；测试可用 fake CLI 桥模拟）。"""

    name = "safarier"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.NONE,
        native_async=False,
        supports_verify=False,
        supports_proxies=False,
        manages_cookies=True,
        manages_redirects=True,
        config_options=_CONFIG_OPTION_KEYS,
        request_options=frozenset(),
    )

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        options = dict(config.options)
        profile = options.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise UnsupportedOptionError(
                "safarier backend 需要配置 profile（Safarier profile 的 UUID 或名称），"
                "例如 Client(backend='safarier', profile='Test Space')"
            )
        self._profile = profile
        self._binary = _normalize_binary(options.get("safarier_binary"))
        navigate = str(options.get("safarier_navigate", "origin")).strip().lower()
        if navigate not in ("origin", "none"):
            raise UnsupportedOptionError("safarier_navigate 仅支持 'origin'（默认）或 'none'")
        self._navigate = navigate
        self._loaded_origin: str | None = None

    # ── CLI 调用 ─────────────────────────────────────────

    def _run_cli(self, args: list[str], timeout: float) -> str:
        command = [*self._binary, "agent", *args]
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise
        except OSError as exc:
            raise UniReqError(f"Safarier CLI 启动失败: {command!r}: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise UniReqError(f"Safarier CLI 调用失败（exit={proc.returncode}）: {detail}")
        return proc.stdout

    @staticmethod
    def _parse_eval_output(stdout: str) -> dict[str, Any]:
        text = (stdout or "").strip()
        if not text:
            raise UniReqError("Safarier eval 没有输出")
        data: Any
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            last_line = text.splitlines()[-1].strip()
            try:
                data = json.loads(last_line)
            except json.JSONDecodeError as exc:
                raise UniReqError(f"Safarier eval 输出不是合法 JSON: {text[:200]!r}") from exc
        if not isinstance(data, dict):
            raise UniReqError(f"Safarier eval 返回 {type(data).__name__}，预期 JSON 对象")
        return data

    def _build_request_payload(self, request: PreparedRequest, body: bytes | None, timeout: float) -> dict[str, Any]:
        headers: dict[str, str] = {}
        for name, value in request.headers.multi_items():
            if name.lower() in _FORBIDDEN_REQUEST_HEADERS:
                continue
            headers[name] = value
        payload: dict[str, Any] = {
            "method": request.method.upper(),
            "url": request.url,
            "headers": headers,
        }
        if body:
            payload["bodyBase64"] = base64.b64encode(body).decode("ascii")
        # timeout 仅用于说明/预留：Safarier eval 内部有 15s CLI 响应上限
        payload["timeoutMs"] = int(max(1.0, timeout) * 1000)
        return payload

    # ── Adapter 契约 ─────────────────────────────────────

    def send(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        method = request.method.upper()
        origin = _origin_url(request.url)
        body = request.body
        if method in ("GET", "HEAD"):
            body = None  # 浏览器 fetch 不允许 GET/HEAD 携带 body
        timeout = float(request.timeout) if request.timeout is not None else 30.0
        if timeout <= 0:
            timeout = 30.0

        payload = self._build_request_payload(request, body, timeout)
        script = _build_eval_script(payload)

        lock = _profile_lock(self._binary, self._profile)
        with lock:
            started = time.perf_counter()
            if self._navigate != "none" and self._loaded_origin != origin:
                # 首次使用 / origin 变化：由 Safarier 启动或复用 profile 并导航到目标 origin
                self._run_cli(
                    ["open", self._profile, origin, "--background"],
                    timeout=max(timeout, 30.0),
                )
                self._loaded_origin = origin
            stdout = self._run_cli(["eval", self._profile, script], timeout=timeout)
            elapsed = time.perf_counter() - started

        result = self._parse_eval_output(stdout)
        headers = Headers()
        raw_headers = result.get("headers")
        if isinstance(raw_headers, list):
            for item in raw_headers:
                if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] is not None:
                    headers.add(str(item[0]), item[1])

        raw_body_b64 = result.get("bodyBase64")
        if isinstance(raw_body_b64, str) and raw_body_b64:
            try:
                content = base64.b64decode(raw_body_b64)
            except (ValueError, TypeError) as exc:
                raise UniReqError(f"Safarier eval 返回的 bodyBase64 无法解码: {exc}") from exc
        else:
            content = b""

        try:
            status_code = int(result.get("status", 0))
        except (TypeError, ValueError):
            status_code = 0

        head = ResponseHead(
            status_code=status_code,
            headers=headers,
            url=str(result.get("url") or request.url),
            reason=str(result.get("statusText") or ""),
        )
        if on_headers is not None:
            on_headers(head)
        return AdapterResponse(
            head=head,
            content=content,
            encoding=None,
            elapsed=elapsed,
            raw=result,
        )

    def close(self) -> None:
        # 无本地长连接资源；清空已导航 origin 记录（下次请求会重新导航）
        self._loaded_origin = None

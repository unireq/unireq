"""统一响应门面：屏蔽各后端 Response 对象差异。"""

from __future__ import annotations

import codecs
import json as _json
from collections.abc import Iterable, Mapping
from typing import Any

from ._headers import Headers
from .cookies import Cookie
from .exceptions import HTTPStatusError

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _charset_from_content_type(value: str | None) -> str | None:
    if not value:
        return None
    for part in value.split(";"):
        if "=" not in part:
            continue
        key, _, val = part.partition("=")
        if key.strip().lower() == "charset":
            enc = val.strip().strip('"').strip("'")
            if enc:
                return enc
    return None


def _detect_bom_encoding(content: bytes) -> str | None:
    if content.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if content.startswith(codecs.BOM_UTF16_LE) or content.startswith(codecs.BOM_UTF16_BE):
        return "utf-16"
    return None


class ResponseCookies(Mapping):
    """本跳响应 Set-Cookie 的只读视图（兼容 requests 的 get_dict / 映射读取）。"""

    def __init__(self, cookies: Iterable[Cookie] | Mapping[str, str] | None = None):
        self._data: dict[str, str] = {}
        if cookies is None:
            return
        if isinstance(cookies, Mapping):
            self._data.update({str(k): str(v) for k, v in cookies.items()})
        else:
            for c in cookies:
                self._data[c.name] = c.value

    def get_dict(self) -> dict[str, str]:
        return dict(self._data)

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"ResponseCookies({self._data!r})"


class Response:
    """unireq 统一响应对象。

    主要字段：``status_code`` / ``headers`` / ``content`` / ``text`` / ``json()`` /
    ``cookies`` / ``url`` / ``ok`` / ``history`` / ``raise_for_status()`` / ``raw``。
    """

    def __init__(
        self,
        status_code: int,
        headers: Headers | Mapping[str, str] | Iterable[tuple[str, str]],
        content: bytes = b"",
        url: str = "",
        *,
        request: Any = None,
        history: tuple[Response, ...] = (),
        reason: str = "",
        encoding: str | None = None,
        elapsed: float | None = None,
        raw: Any = None,
        cookies: Iterable[Cookie] | Mapping[str, str] | None = None,
    ):
        self.status_code = int(status_code)
        self.headers = headers if isinstance(headers, Headers) else Headers(headers)
        self.content: bytes = content or b""
        self.url = url
        self.request = request
        self.history: tuple[Response, ...] = tuple(history)
        self.reason = reason
        self.elapsed = elapsed
        self.raw = raw
        self._encoding: str | None = encoding
        self._text_cache: str | None = None
        self._cookies = cookies
        self._closed = False

    # ── 状态判定 ─────────────────────────────────────────

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    @property
    def is_redirect(self) -> bool:
        return self.status_code in REDIRECT_STATUSES and "location" in self.headers

    @property
    def is_permanent_redirect(self) -> bool:
        return self.status_code in (301, 308) and "location" in self.headers

    # ── 编码 / 文本 ──────────────────────────────────────

    @property
    def encoding(self) -> str | None:
        if self._encoding:
            return self._encoding
        return _charset_from_content_type(self.headers.get("content-type"))

    @encoding.setter
    def encoding(self, value: str | None) -> None:
        self._encoding = value
        self._text_cache = None

    def _resolve_text(self) -> str:
        candidates: list[tuple[str, str]] = []
        if self._encoding:
            candidates.append((self._encoding, "replace"))
        header_charset = _charset_from_content_type(self.headers.get("content-type"))
        if header_charset:
            candidates.append((header_charset, "replace"))
        bom = _detect_bom_encoding(self.content)
        if bom:
            candidates.append((bom, "replace"))
        for enc, errors in candidates:
            try:
                return self.content.decode(enc, errors=errors)
            except (LookupError, UnicodeDecodeError):
                continue
        # 严格 UTF-8 检测
        try:
            return self.content.decode("utf-8")
        except UnicodeDecodeError:
            pass
        # 可选 charset_normalizer（不新增硬依赖）
        try:
            from charset_normalizer import from_bytes  # type: ignore

            best = from_bytes(self.content).best()
            if best is not None and best.encoding:
                return self.content.decode(best.encoding, errors="replace")
        except Exception:
            pass
        return self.content.decode("windows-1252", errors="replace")

    @property
    def text(self) -> str:
        if self._text_cache is None:
            self._text_cache = self._resolve_text()
        return self._text_cache

    def json(self, **kwargs: Any) -> Any:
        return _json.loads(self.text, **kwargs)

    # ── cookies ──────────────────────────────────────────

    @property
    def cookies(self) -> ResponseCookies:
        if isinstance(self._cookies, ResponseCookies):
            return self._cookies
        self._cookies = ResponseCookies(self._cookies)
        return self._cookies

    # ── 异常 ─────────────────────────────────────────────

    def raise_for_status(self) -> None:
        if 400 <= self.status_code < 600:
            method = getattr(self.request, "method", "") if self.request is not None else ""
            request_url = getattr(self.request, "url", "") if self.request is not None else ""
            message = f"{self.status_code} {self.reason or ''} for url: {self.url or request_url}".strip()
            if method:
                message = f"{method} {message}"
            raise HTTPStatusError(message, response=self)

    # ── 兼容 requests 的常用方法与上下文管理 ──────────────

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def apparent_encoding(self) -> str | None:
        return self.encoding

    def __repr__(self) -> str:
        return f"<Response [{self.status_code}] url={self.url!r}>"

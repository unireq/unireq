"""域/路径感知的 Cookie 存储，跨 backend 共享的唯一权威 Cookie 来源。

特性：
- 支持 RFC 6265 的 domain-match / host-only / path-match / secure 语义；
- 兼容 v0.1 与 requests / curl_cffi 的扁平用法：``get_dict()`` /
  ``set(name, value, domain=..., path=...)`` / ``update(dict)``；
- 解析 ``Set-Cookie``（含 ``Max-Age`` 优先于 ``Expires``、过期删除语义）；
- 线程安全（内部 RLock，批量操作原子化）。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True)
class Cookie:
    """一条规范化后的 Cookie。

    ``domain is None`` 表示 v0.1 兼容的“全局 Cookie”（扁平 dict 语义），
    对任意主机、任意路径都匹配；其它情况按 RFC 6265 规则匹配。
    """

    name: str
    value: str
    domain: str | None = None
    host_only: bool = False
    path: str = "/"
    secure: bool = False
    expires: float | None = None
    http_only: bool = False
    same_site: str | None = None

    @property
    def key(self) -> tuple[str, str | None, str, bool]:
        return (self.name, self.domain, self.path, self.host_only)

    def is_expired(self, now: float | None = None) -> bool:
        if self.expires is None:
            return False
        if now is None:
            now = time.time()
        return self.expires <= now


# ── URL / 匹配辅助函数 ────────────────────────────────────


def normalize_domain(domain: str | None) -> str | None:
    if not domain:
        return None
    d = domain.strip().lower().lstrip(".")
    return d or None


def _split_url(url: str) -> tuple[str, str, str]:
    """返回 (scheme, host, path)，host 为小写主机名（IPv6 去掉方括号）。"""
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    return scheme, host, path


def _default_path(url_path: str) -> str:
    if not url_path or not url_path.startswith("/"):
        return "/"
    if url_path.count("/") == 1:
        return "/"
    return url_path[: url_path.rfind("/")]


def domain_match(host: str, domain: str) -> bool:
    """RFC 6265 domain-match：host 等于 domain，或 host 是其子域。"""
    if not host or not domain:
        return False
    if host == domain:
        return True
    return host.endswith("." + domain)


def path_match(request_path: str, cookie_path: str) -> bool:
    """RFC 6265 path-match。"""
    if not request_path:
        request_path = "/"
    if not cookie_path:
        return True
    if request_path == cookie_path:
        return True
    if cookie_path.endswith("/"):
        return request_path.startswith(cookie_path)
    return request_path.startswith(cookie_path + "/")


def _cookie_matches_request(cookie: Cookie, scheme: str, host: str, request_path: str) -> bool:
    if cookie.secure and scheme not in ("https", "wss"):
        return False
    if cookie.domain is not None:
        if cookie.host_only:
            if host != cookie.domain:
                return False
        elif not domain_match(host, cookie.domain):
            return False
    # domain is None：全局兼容 Cookie，跳过域匹配但仍校验 path
    return path_match(request_path, cookie.path)


def _to_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.timestamp()
        return dt.timestamp()
    return None


# ── Set-Cookie 解析 ──────────────────────────────────────


def _parse_set_cookie(url: str, header: str) -> tuple[str, Cookie | tuple[str, str, str, bool]] | None:
    """解析单条 Set-Cookie。

    返回 ``("set", Cookie)``、``("delete", key形描述)`` 或 ``None``（非法/被拒绝）。
    删除描述为 ``Cookie`` 对象（其 value 无意义），由 CookieStore 按关联规则删除。
    """
    if not header or ";" == header.strip()[:1]:
        return None
    segments = header.split(";")
    name_part = segments[0]
    if "=" not in name_part:
        return None
    raw_name, _, raw_value = name_part.partition("=")
    name = raw_name.strip()
    if not name:
        return None
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]

    attrs: dict[str, str | bool] = {}
    for seg in segments[1:]:
        if not seg.strip():
            continue
        key, sep, val = seg.partition("=")
        lkey = key.strip().lower()
        if not sep:
            attrs[lkey] = True
        else:
            v = val.strip()
            if len(v) >= 2 and v[0] == v[-1] == '"':
                v = v[1:-1]
            attrs[lkey] = v

    scheme, host, url_path = _split_url(url)
    if not host:
        return None

    # Domain
    domain_attr = attrs.get("domain")
    if isinstance(domain_attr, str) and domain_attr.strip():
        domain = normalize_domain(domain_attr)
        if domain is None or not domain_match(host, domain):
            return None
        # 兜底防止设置顶级单标签域 Cookie（例如 Domain=com）
        if "." not in domain and domain != host:
            return None
        host_only = False
    else:
        domain = host
        host_only = True

    # Path
    path_attr = attrs.get("path")
    if isinstance(path_attr, str) and path_attr.startswith("/"):
        path = path_attr
    else:
        path = _default_path(url_path)

    secure = bool(attrs.get("secure", False))
    http_only = bool(attrs.get("httponly", False))
    same_site_attr = attrs.get("samesite")
    same_site = same_site_attr.lower() if isinstance(same_site_attr, str) else None

    now = time.time()
    # Max-Age 优先于 Expires
    max_age_attr = attrs.get("max-age")
    max_age: int | None = None
    if isinstance(max_age_attr, str):
        try:
            max_age = int(max_age_attr.strip())
        except ValueError:
            max_age = None

    expires: float | None = None
    is_delete = False
    if max_age is not None:
        if max_age <= 0:
            is_delete = True
        else:
            expires = now + max_age
    else:
        expires_attr = attrs.get("expires")
        if isinstance(expires_attr, str):
            ts = _to_timestamp(expires_attr)
            if ts is not None:
                if ts <= now:
                    is_delete = True
                else:
                    expires = ts

    cookie = Cookie(
        name=name,
        value=value,
        domain=domain,
        host_only=host_only,
        path=path,
        secure=secure,
        expires=expires,
        http_only=http_only,
        same_site=same_site,
    )
    if is_delete:
        return ("delete", cookie)
    return ("set", cookie)


# ── CookieStore ──────────────────────────────────────────


class CookieStore(MutableMapping):
    """线程安全的 Cookie 存储。"""

    def __init__(self, initial: CookieStore | Mapping[str, str] | Iterable[Cookie] | None = None):
        self._lock = threading.RLock()
        self._cookies: dict[tuple[str, str | None, str, bool], Cookie] = {}
        if initial is not None:
            self.update(initial)

    # ── 内部辅助（需持锁）────────────────────────────────

    def _prune_locked(self, now: float | None = None) -> None:
        if now is None:
            now = time.time()
        expired = [k for k, c in self._cookies.items() if c.expires is not None and c.expires <= now]
        for k in expired:
            del self._cookies[k]

    def _delete_matching_locked(
        self,
        name: str,
        host: str | None = None,
        domain: str | None = None,
        path: str | None = None,
    ) -> int:
        """删除与条件关联的 Cookie。

        - ``domain is None``：删除所有同名 Cookie（用户 delete(name) 语义）；
        - 指定 domain 时：删除同名且域精确匹配 / host-only 匹配请求主机 / 全局兼容 Cookie 的项。
        """
        removed = 0
        for key in list(self._cookies):
            c = self._cookies[key]
            if c.name != name:
                continue
            if path is not None and not (c.path == path or path_match(path, c.path) or path_match(c.path, path)):
                continue
            if domain is not None:
                if c.domain is None:
                    pass  # 全局兼容 cookie 也删
                elif c.domain == domain:
                    pass
                elif host is not None and c.host_only and c.domain == host:
                    pass
                else:
                    continue
            del self._cookies[key]
            removed += 1
        return removed

    def _set_locked(self, cookie: Cookie) -> None:
        self._cookies[cookie.key] = cookie

    # ── 写入 API ─────────────────────────────────────────

    def set(
        self,
        name: str,
        value: str,
        domain: str | None = None,
        path: str = "/",
        *,
        secure: bool = False,
        expires: Any = None,
        max_age: int | None = None,
        host_only: bool = False,
        http_only: bool = False,
        same_site: str | None = None,
    ) -> None:
        """设置一条 Cookie。

        - ``domain=None``/空串：v0.1 兼容的全局 Cookie（任意主机匹配）；
        - ``max_age <= 0``：等价于删除同名同域同路径 Cookie。
        """
        now = time.time()
        norm_domain = normalize_domain(domain)
        if norm_domain is None:
            host_only = False
        norm_path = path if path and path.startswith("/") else "/"
        key = (name, norm_domain, norm_path, bool(host_only))
        with self._lock:
            self._prune_locked(now)
            if max_age is not None:
                if max_age <= 0:
                    self._cookies.pop(key, None)
                    return
                ts: float | None = now + max_age
            else:
                ts = _to_timestamp(expires)
            if ts is not None and ts <= now:
                self._cookies.pop(key, None)
                return
            self._cookies[key] = Cookie(
                name=name,
                value=str(value),
                domain=norm_domain,
                host_only=bool(host_only),
                path=norm_path,
                secure=secure,
                expires=ts,
                http_only=http_only,
                same_site=same_site,
            )

    def delete(self, name: str, domain: str | None = None, path: str | None = None) -> int:
        with self._lock:
            self._prune_locked()
            norm_domain = normalize_domain(domain)
            return self._delete_matching_locked(name, domain=norm_domain, path=path)

    def clear(self) -> None:
        with self._lock:
            self._cookies.clear()

    def update(self, other: Any = (), /, **kwargs: str) -> None:
        with self._lock:
            if isinstance(other, CookieStore):
                for cookie in other.snapshot():
                    self._set_locked(cookie)
            elif isinstance(other, Mapping):
                for k, v in other.items():
                    self.set(str(k), str(v))
            elif isinstance(other, Iterable):
                for k, v in other:
                    self.set(str(k), str(v))
            for k, v in kwargs.items():
                self.set(str(k), str(v))

    # ── 读取 API ─────────────────────────────────────────

    def get_dict(self, domain: str | None = None, path: str | None = None) -> dict[str, str]:
        """扁平 name -> value 视图（同名按 全局 < 域名 < 更长路径 的优先级后者覆盖）。"""
        with self._lock:
            self._prune_locked()
            cookies = list(self._cookies.values())

        if domain is not None:
            host = normalize_domain(domain) or ""
            cookies = [
                c
                for c in cookies
                if c.domain is None or (c.domain == host if c.host_only else domain_match(host, c.domain))
            ]
        if path is not None:
            cookies = [c for c in cookies if path_match(path, c.path)]

        cookies.sort(key=lambda c: (c.domain is not None, len(c.path), c.path))
        flat: dict[str, str] = {}
        for c in cookies:
            flat[c.name] = c.value
        return flat

    def header_for(self, url: str, *, extra: Mapping[str, str] | None = None) -> str | None:
        """生成该 URL 对应的 ``Cookie`` 请求头。"""
        scheme, host, path = _split_url(url)
        with self._lock:
            self._prune_locked()
            matched = [c for c in self._cookies.values() if _cookie_matches_request(c, scheme, host, path)]
        # 更长的 path 优先；域名 Cookie 优先于全局兼容 Cookie
        matched.sort(key=lambda c: (-len(c.path), 0 if c.domain is not None else 1, c.domain or "", c.name))
        ordered: dict[str, str] = {}
        for c in matched:
            if c.name not in ordered:
                ordered[c.name] = c.value
        if extra:
            for k, v in extra.items():
                if v is not None:
                    ordered[str(k)] = str(v)
        if not ordered:
            return None
        return "; ".join(f"{k}={v}" for k, v in ordered.items())

    def apply_set_cookies(self, url: str, header_values: str | Iterable[str]) -> list[Cookie]:
        """解析并应用一个响应的全部 Set-Cookie 头。

        返回成功写入的 Cookie 列表（不包含删除项）。
        """
        if isinstance(header_values, str):
            values: list[str] = [header_values]
        else:
            values = [v for v in header_values if v]
        applied: list[Cookie] = []
        with self._lock:
            self._prune_locked()
            for header in values:
                parsed = _parse_set_cookie(url, header)
                if parsed is None:
                    continue
                action, payload = parsed
                if action == "set":
                    cookie = payload  # type: ignore[assignment]
                    self._set_locked(cookie)
                    applied.append(cookie)
                else:
                    cookie = payload  # type: ignore[assignment]
                    self._delete_matching_locked(
                        cookie.name,
                        host=_split_url(url)[1],
                        domain=cookie.domain,
                        path=cookie.path,
                    )
        return applied

    def snapshot(self) -> tuple[Cookie, ...]:
        with self._lock:
            self._prune_locked()
            return tuple(self._cookies.values())

    def copy(self) -> CookieStore:
        return CookieStore(self.snapshot())

    # ── Mapping 兼容 ─────────────────────────────────────

    def __getitem__(self, name: str) -> str:
        return self.get_dict()[name]

    def __setitem__(self, name: str, value: str) -> None:
        self.set(name, value)

    def __delitem__(self, name: str) -> None:
        if self.delete(name) == 0:
            raise KeyError(name)

    def __iter__(self) -> Iterator[str]:
        return iter(self.get_dict())

    def __len__(self) -> int:
        return len(self.get_dict())

    def __repr__(self) -> str:
        return f"CookieStore({self.get_dict()!r})"

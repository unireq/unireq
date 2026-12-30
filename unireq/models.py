"""适配器契约（v2）相关的数据模型。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ._headers import Headers


class ImpersonateMode(str, Enum):
    """适配器对 impersonate（浏览器/TLS 指纹）的支持方式。"""

    NONE = "none"  # 不支持指纹，显式设置会报错
    REQUEST = "request"  # 每次请求可指定（如 curl_cffi 的 impersonate 参数）
    CONSTRUCTOR = "constructor"  # 只能在构造 adapter 时指定（如 tls_client 的 client_identifier）


@dataclass(frozen=True)
class AdapterCapabilities:
    """适配器能力声明，驱动 Client 的选项校验与路由。"""

    impersonate: ImpersonateMode = ImpersonateMode.NONE
    native_async: bool = False
    native_async_concurrent: bool = False
    supports_verify: bool = True
    supports_proxies: bool = True
    # 浏览器型后端（如 safarier）：Cookie 与重定向由外部浏览器/会话管理，
    # 核心流水线将跳过 Cookie 注入/Set-Cookie 解析与重定向跟随。
    manages_cookies: bool = False
    manages_redirects: bool = False
    # 允许的请求级/配置级后端私有 option 键名（通过 extra=... 传入）
    request_options: frozenset[str] = frozenset()
    config_options: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AdapterConfig:
    """构建 adapter 时的不可变配置快照（决定一个代际 Generation）。"""

    backend: str
    verify: bool | str = True
    proxies: Mapping[str, str] = field(default_factory=dict)
    impersonate: str | None = None
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedRequest:
    """核心构造好的一跳（单跳）请求，供 adapter 原样发送。"""

    method: str
    url: str
    headers: Headers
    body: bytes | None = None
    timeout: float | None = None
    proxies: Mapping[str, str] | None = None
    verify: bool | str | None = None
    impersonate: str | None = None
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResponseHead:
    """响应头信息（响应体之前即可获得）。"""

    status_code: int
    headers: Headers
    url: str
    reason: str = ""


@dataclass(frozen=True)
class AdapterResponse:
    """适配器单跳传输的完整返回（eager body）。"""

    head: ResponseHead
    content: bytes = b""
    encoding: str | None = None
    elapsed: float | None = None
    raw: Any = None


HeadersCallback = Callable[[ResponseHead], None]

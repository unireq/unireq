from ._headers import Headers
from .adapters import Adapter
from .cookies import Cookie, CookieStore
from .core import (
    AsyncClient,
    Client,
    SessionState,
    list_backends,
    register_adapter,
    resolve_adapter,
    unregister_adapter,
)
from .exceptions import (
    BackendSwitchError,
    ClientClosedError,
    HTTPStatusError,
    ImpersonateNotSupportedError,
    LoopAffinityError,
    TooManyRedirectsError,
    UniReqError,
    UnsupportedBackendError,
    UnsupportedFeatureError,
    UnsupportedOptionError,
)
from .models import (
    AdapterCapabilities,
    AdapterConfig,
    AdapterResponse,
    ImpersonateMode,
    PreparedRequest,
    ResponseHead,
)
from .response import Response, ResponseCookies

__all__ = [
    # 客户端
    "Client",
    "AsyncClient",
    # 响应与状态
    "Response",
    "ResponseCookies",
    "Headers",
    "Cookie",
    "CookieStore",
    "SessionState",
    # 扩展接口
    "Adapter",
    "AdapterCapabilities",
    "AdapterConfig",
    "AdapterResponse",
    "ImpersonateMode",
    "PreparedRequest",
    "ResponseHead",
    "register_adapter",
    "unregister_adapter",
    "resolve_adapter",
    "list_backends",
    # 异常
    "UniReqError",
    "UnsupportedBackendError",
    "BackendSwitchError",
    "ImpersonateNotSupportedError",
    "UnsupportedOptionError",
    "UnsupportedFeatureError",
    "HTTPStatusError",
    "TooManyRedirectsError",
    "LoopAffinityError",
    "ClientClosedError",
]

__version__ = "0.3.0"

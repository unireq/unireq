"""unireq 异常体系。

所有异常都继承自 :class:`UniReqError`，方便调用方统一捕获；
同时尽量继承内置异常类型（ValueError / RuntimeError / TypeError）以兼容旧用法。
"""


class UniReqError(Exception):
    """unireq 基础异常"""


class UnsupportedBackendError(UniReqError, ValueError):
    """使用了未注册的 backend"""


class BackendSwitchError(UniReqError, RuntimeError):
    """切换 backend 时发生错误（如构建失败）"""


class ImpersonateNotSupportedError(UniReqError, RuntimeError):
    """当前 backend 不支持 impersonate，或使用了不支持的 impersonate 能力"""


class UnsupportedOptionError(UniReqError, ValueError):
    """传入了当前 backend 不支持的选项（如 verify / 私有 extra 选项）"""


class UnsupportedFeatureError(UniReqError, NotImplementedError):
    """使用了 unireq 尚未支持的特性（如流式响应 stream=True）"""


class HTTPStatusError(UniReqError, RuntimeError):
    """``Response.raise_for_status()`` 在 4xx/5xx 时抛出"""

    def __init__(self, message: str, *, response=None):
        super().__init__(message)
        self.response = response


class TooManyRedirectsError(UniReqError, RuntimeError):
    """重定向次数超过 ``max_redirects``"""

    def __init__(self, message: str, *, response=None):
        super().__init__(message)
        self.response = response


class LoopAffinityError(UniReqError, RuntimeError):
    """AsyncClient 绑定的 event loop 与当前调用 loop 不一致"""


class ClientClosedError(UniReqError, RuntimeError):
    """Client / AsyncClient 已关闭后继续发起请求"""

"""适配器契约 v2：单跳 HTTP 传输抽象。

设计要点（详见 README「扩展自定义 backend」）:
- 适配器只负责发送**一跳**请求（禁止后端自动重定向 / 禁止持有持久 cookie jar）；
- Cookie 由核心统一注入 ``PreparedRequest.headers``，``Set-Cookie`` 由核心解析；
- 原生异步适配器实现 ``asend`` 并声明 ``capabilities.native_async = True``；
  同步适配器无需实现 ``asend``，AsyncClient 会自动通过线程卸载获得异步能力。
"""

from __future__ import annotations

import abc
from collections.abc import Callable

from ..models import (
    AdapterCapabilities,
    AdapterConfig,
    AdapterResponse,
    PreparedRequest,
    ResponseHead,
)

OnHeaders = Callable[[ResponseHead], None] | None


class Adapter(abc.ABC):
    """所有 v2 适配器的抽象基类。"""

    api_version = 2
    name: str = ""
    capabilities: AdapterCapabilities = AdapterCapabilities()

    def __init__(self, config: AdapterConfig) -> None:
        self._config = config

    @property
    def config(self) -> AdapterConfig:
        return self._config

    @abc.abstractmethod
    def send(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        """发送单跳请求并返回完整响应（eager body）。

        实现要求：
        1. 必须关闭底层库的自动重定向（如 ``allow_redirects=False``），3xx 原样返回；
        2. 不得依赖底层库的持久 cookie jar（核心已在请求头注入 ``Cookie``）；
        3. 拿到响应头后、读取响应体前调用 ``on_headers(head)``（如底层库支持）；
        4. 传输异常原样抛出，不要包装成其它异常类型。
        """

    def close(self) -> None:  # noqa: B027 - 默认为空实现（无本地资源的适配器可省略）
        """释放底层资源，必须幂等。"""

    async def asend(self, request: PreparedRequest, on_headers: OnHeaders = None) -> AdapterResponse:
        raise NotImplementedError(
            f"{self.__class__.__name__} 未实现原生异步 asend；"
            "若 capabilities.native_async 为 False，AsyncClient 会自动线程卸载执行 send()"
        )

    async def aclose(self) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(backend={self._config.backend!r})"

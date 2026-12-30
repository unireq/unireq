"""测试用假 adapter（不访问网络）。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any, ClassVar

from unireq._headers import Headers
from unireq.adapters import Adapter
from unireq.models import (
    AdapterCapabilities,
    AdapterConfig,
    AdapterResponse,
    ImpersonateMode,
    PreparedRequest,
    ResponseHead,
)


def ok_response(
    request: PreparedRequest,
    status_code: int = 200,
    body: bytes = b'{"ok": true}',
    headers: dict[str, str] | list[tuple[str, str]] | None = None,
) -> AdapterResponse:
    h = Headers(headers or {"Content-Type": "application/json"})
    if "content-type" not in h:
        h["Content-Type"] = "application/json"
    head = ResponseHead(status_code=status_code, headers=h, url=request.url, reason="OK")
    return AdapterResponse(head=head, content=body, raw=request)


def default_behavior(adapter: Any, request: PreparedRequest, on_headers: Any) -> AdapterResponse:
    resp = ok_response(request)
    if on_headers is not None:
        on_headers(resp.head)
    return resp


class FakeAdapter(Adapter):
    """可脚本化的 v2 同步假 adapter（默认 impersonate=REQUEST）。"""

    name = "fake"
    capabilities = AdapterCapabilities(impersonate=ImpersonateMode.REQUEST)
    behavior: ClassVar[Callable[[Any, PreparedRequest, Any], AdapterResponse]] = default_behavior
    instances: ClassVar[list[FakeAdapter]] = []
    build_hook: ClassVar[Callable[[AdapterConfig], Any] | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.instances = []

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        self._lock = threading.Lock()
        self.threads: set[int] = set()
        self.requests: list[PreparedRequest] = []
        self.closed = False
        self.close_count = 0
        if type(self).build_hook is not None:
            type(self).build_hook(config)
        type(self).instances.append(self)

    def send(self, request: PreparedRequest, on_headers: Any = None) -> AdapterResponse:
        with self._lock:
            self.threads.add(threading.current_thread().ident)
            self.requests.append(request)
        return type(self).behavior(self, request, on_headers)

    def close(self) -> None:
        self.closed = True
        self.close_count += 1

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.behavior = default_behavior
        cls.build_hook = None


class FakeConstructorAdapter(FakeAdapter):
    """构造期指纹型 adapter（模拟 tls_client）。"""

    name = "fake_ctor"
    capabilities = AdapterCapabilities(impersonate=ImpersonateMode.CONSTRUCTOR)


class FakeNoImpersonateAdapter(FakeAdapter):
    name = "fake_none"
    capabilities = AdapterCapabilities(impersonate=ImpersonateMode.NONE)


class FakeNativeAdapter(FakeAdapter):
    """原生异步假 adapter。"""

    name = "fake_native"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.REQUEST,
        native_async=True,
        native_async_concurrent=False,
    )
    async_behavior: ClassVar[Callable[[Any, PreparedRequest, Any], Any] | None] = None
    aclosed = False

    async def asend(self, request: PreparedRequest, on_headers: Any = None) -> AdapterResponse:
        with self._lock:
            self.threads.add(threading.current_thread().ident)
            self.requests.append(request)
        if type(self).async_behavior is not None:
            result = type(self).async_behavior(self, request, on_headers)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return type(self).behavior(self, request, on_headers)

    async def aclose(self) -> None:
        self.aclosed = True
        await super().aclose()

    @classmethod
    def reset(cls) -> None:
        super().reset()
        cls.async_behavior = None
        cls.aclosed = False


class BrokenAdapter(Adapter):
    name = "broken"
    capabilities = AdapterCapabilities(impersonate=ImpersonateMode.NONE)

    def __init__(self, config: AdapterConfig) -> None:
        super().__init__(config)
        raise ImportError("missing backend library")

    def send(self, request: PreparedRequest, on_headers: Any = None) -> AdapterResponse:
        raise AssertionError("should never send")


class BadCapabilityAdapter(Adapter):
    name = "bad_caps"
    capabilities = AdapterCapabilities(native_async=True)

    def send(self, request: PreparedRequest, on_headers: Any = None) -> AdapterResponse:
        return ok_response(request)

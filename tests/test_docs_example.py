"""验证 README 中的最小自定义 adapter 示例模式可运行。"""

import asyncio
import unittest

from unireq import (
    Adapter,
    AdapterConfig,
    AdapterResponse,
    AsyncClient,
    Client,
    Headers,
    register_adapter,
    unregister_adapter,
)
from unireq.models import AdapterCapabilities, PreparedRequest, ResponseHead


class _RawResponse:
    def __init__(self, status, header_items, body):
        self.status = status
        self.header_items = header_items
        self.body = body


class MyTransport:
    def __init__(self, proxies):
        self.proxies = proxies
        self.closed = False

    def send(self, method, url, headers, body, timeout):
        assert method in ("GET", "POST")
        return _RawResponse(
            200,
            [("Content-Type", "application/json"), ("Set-Cookie", "demo=1; Path=/")],
            b'{"ok": true}',
        )

    def close(self):
        self.closed = True


class MyAdapter(Adapter):
    name = "my_backend"
    capabilities = AdapterCapabilities()

    def __init__(self, config: AdapterConfig):
        super().__init__(config)
        self.client = MyTransport(proxies=dict(config.proxies))

    def send(self, request: PreparedRequest, on_headers=None) -> AdapterResponse:
        raw = self.client.send(
            request.method,
            request.url,
            headers=request.headers.to_dict(),
            body=request.body,
            timeout=request.timeout,
        )
        head = ResponseHead(
            status_code=raw.status,
            headers=Headers(raw.header_items),
            url=request.url,
        )
        if on_headers is not None:
            on_headers(head)
        return AdapterResponse(head=head, content=raw.body, raw=raw)

    def close(self) -> None:
        self.client.close()


class DocsExampleTest(unittest.TestCase):
    def setUp(self):
        register_adapter("my_backend", MyAdapter)

    def tearDown(self):
        unregister_adapter("my_backend")

    def test_sync_and_async_usage(self):
        with Client(backend="my_backend") as c:
            resp = c.get("https://example.com/")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"ok": True})
            self.assertEqual(c.cookies.get_dict().get("demo"), "1")

        async def run():
            async with AsyncClient(backend="my_backend") as c:
                resp = await c.get("https://example.com/")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(c.cookies.get_dict().get("demo"), "1")

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

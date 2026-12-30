import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from tests.support.fakes import (
    BrokenAdapter,
    FakeAdapter,
    FakeConstructorAdapter,
    FakeNativeAdapter,
    default_behavior,
    ok_response,
)
from unireq import AsyncClient, register_adapter, unregister_adapter
from unireq._headers import Headers
from unireq.exceptions import ClientClosedError, LoopAffinityError
from unireq.models import AdapterResponse, ResponseHead

FAKE_CLASSES = [FakeAdapter, FakeConstructorAdapter, FakeNativeAdapter]


class AsyncClientTest(unittest.TestCase):
    def setUp(self):
        for cls in FAKE_CLASSES:
            cls.reset()
        register_adapter("fake", FakeAdapter)
        register_adapter("fake_ctor", FakeConstructorAdapter)
        register_adapter("fake_native", FakeNativeAdapter)
        register_adapter("broken", BrokenAdapter)

    def tearDown(self):
        for name in ("fake", "fake_ctor", "fake_native", "broken"):
            unregister_adapter(name)
        for cls in FAKE_CLASSES:
            cls.reset()

    def test_sync_adapter_offload_concurrent_no_cross_thread(self):
        async def main():
            async with AsyncClient(backend="fake") as c:
                results = await asyncio.gather(*[c.get(f"http://e.com/{i}") for i in range(50)])
                self.assertEqual(len(results), 50)
                self.assertTrue(all(r.status_code == 200 for r in results))
                used = [a for a in FakeAdapter.instances if a.requests]
                self.assertTrue(used)
                threads = []
                for adapter in used:
                    self.assertEqual(len(adapter.threads), 1)
                    threads.append(next(iter(adapter.threads)))
                self.assertEqual(len(threads), len(set(threads)))
                self.assertEqual(sum(len(a.requests) for a in used), 50)

        asyncio.run(main())

    def test_custom_executor(self):
        loop_ref: dict = {}

        async def main():
            ex = ThreadPoolExecutor(max_workers=3)
            loop_ref["executor"] = ex
            try:
                async with AsyncClient(backend="fake", executor=ex) as c:
                    results = await asyncio.gather(*[c.get(f"http://e.com/{i}") for i in range(20)])
                    self.assertTrue(all(r.status_code == 200 for r in results))
                    used = [a for a in FakeAdapter.instances if a.requests]
                    self.assertLessEqual(len(used), 3)
                    for adapter in used:
                        self.assertEqual(len(adapter.threads), 1)
            finally:
                ex.shutdown(wait=True)

        asyncio.run(main())

    def test_cancel_sync_adapter_still_commits_cookie_and_releases(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def behavior(adapter, request, on_headers):
            head = ResponseHead(200, Headers([("Set-Cookie", "c=1; Path=/")]), request.url)
            on_headers(head)
            started.set()
            release.wait(5)
            finished.set()
            return AdapterResponse(head, b"done")

        FakeAdapter.behavior = staticmethod(behavior)

        async def main():
            async with AsyncClient(backend="fake") as c:
                task = asyncio.create_task(c.get("http://e.com/slow"))
                await asyncio.to_thread(started.wait, 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                # cookie 在阻塞前已经提交
                self.assertEqual(c.cookies.get_dict().get("c"), "1")
                release.set()
                await asyncio.to_thread(finished.wait, 2)
                # 释放后后续请求可用（代际 active 已释放、adapter 未提前关闭）
                resp = await c.get("http://e.com/next")
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(FakeAdapter.instances[0].closed)

        asyncio.run(main())

    def test_sync_adapter_exception_propagates(self):
        def boom(adapter, request, on_headers):
            raise RuntimeError("offload boom")

        FakeAdapter.behavior = staticmethod(boom)

        async def main():
            async with AsyncClient(backend="fake") as c:
                with self.assertRaises(RuntimeError):
                    await c.get("http://e.com/")
                FakeAdapter.behavior = staticmethod(default_behavior)
                resp = await c.get("http://e.com/after")
                self.assertEqual(resp.status_code, 200)

        asyncio.run(main())

    def test_native_pool_limit_and_exclusive_lease(self):
        active_by_adapter: dict[int, int] = {}
        max_by_adapter: dict[int, int] = {}

        async def async_behavior(adapter, request, on_headers):
            aid = id(adapter)
            active_by_adapter[aid] = active_by_adapter.get(aid, 0) + 1
            max_by_adapter[aid] = max(max_by_adapter.get(aid, 0), active_by_adapter[aid])
            await asyncio.sleep(0.01)
            resp = ok_response(request)
            on_headers(resp.head)
            active_by_adapter[aid] -= 1
            return resp

        FakeNativeAdapter.async_behavior = staticmethod(async_behavior)

        async def main():
            async with AsyncClient(backend="fake_native", max_native_adapters=2) as c:
                results = await asyncio.gather(*[c.get(f"http://e.com/{i}") for i in range(20)])
                self.assertTrue(all(r.status_code == 200 for r in results))
                self.assertLessEqual(len(FakeNativeAdapter.instances), 2)
                self.assertGreaterEqual(len(FakeNativeAdapter.instances), 1)
                self.assertTrue(all(v == 1 for v in max_by_adapter.values()), max_by_adapter)

        asyncio.run(main())

    def test_cancel_native_releases_lease_and_commits_cookie(self):
        gate: dict = {}

        async def async_behavior(adapter, request, on_headers):
            head = ResponseHead(200, Headers([("Set-Cookie", "nc=1; Path=/")]), request.url)
            on_headers(head)
            await gate["event"].wait()
            return AdapterResponse(head, b"native-done")

        FakeNativeAdapter.async_behavior = staticmethod(async_behavior)

        async def main():
            gate["event"] = asyncio.Event()
            async with AsyncClient(backend="fake_native", max_native_adapters=1) as c:
                task = asyncio.create_task(c.get("http://e.com/slow"))
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(c.cookies.get_dict().get("nc"), "1")
                gate["event"].set()
                FakeNativeAdapter.async_behavior = None
                resp = await asyncio.wait_for(c.get("http://e.com/next"), 2)
                self.assertEqual(resp.status_code, 200)

        asyncio.run(main())

    def test_loop_affinity(self):
        c = AsyncClient(backend="fake")

        async def first():
            resp = await c.get("http://e.com/1")
            self.assertEqual(resp.status_code, 200)

        asyncio.run(first())

        async def second():
            with self.assertRaises(LoopAffinityError):
                await c.get("http://e.com/2")

        asyncio.run(second())
        # 清理
        to_close, _idle = c._runtime.close()
        c._runtime.close_adapters(to_close)

    def test_switch_backend_native_closes_idle_adapter(self):
        async def main():
            async with AsyncClient(backend="fake_native", max_native_adapters=1) as c:
                await c.get("http://e.com/1")
                native = FakeNativeAdapter.instances[0]
                await c.switch_backend("fake")
                self.assertTrue(native.aclosed)
                resp = await c.get("http://e.com/2")
                self.assertEqual(resp.status_code, 200)
                await c.switch_backend("fake_native")
                resp2 = await c.get("http://e.com/3")
                self.assertEqual(resp2.status_code, 200)

        asyncio.run(main())

    def test_switch_backend_build_failure_rollback(self):
        async def main():
            async with AsyncClient(backend="fake") as c:
                with self.assertRaises(ImportError):
                    await c.switch_backend("broken")
                self.assertEqual(c.current_backend, "fake")
                resp = await c.get("http://e.com/ok")
                self.assertEqual(resp.status_code, 200)

        asyncio.run(main())

    def test_switch_backend_waits_old_native_active(self):
        gate: dict = {}

        async def async_behavior(adapter, request, on_headers):
            head = ResponseHead(200, Headers(), request.url)
            on_headers(head)
            await gate["event"].wait()
            return AdapterResponse(head, b"done")

        FakeNativeAdapter.async_behavior = staticmethod(async_behavior)

        async def main():
            gate["event"] = asyncio.Event()
            async with AsyncClient(backend="fake_native", max_native_adapters=1) as c:
                task = asyncio.create_task(c.get("http://e.com/slow"))
                await asyncio.sleep(0.05)
                native = FakeNativeAdapter.instances[0]
                await c.switch_backend("fake")
                self.assertFalse(native.aclosed)  # 仍有活跃请求
                resp = await c.get("http://e.com/new")
                self.assertEqual(resp.status_code, 200)
                gate["event"].set()
                await task
                for _ in range(100):
                    if native.aclosed:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(native.aclosed)

        asyncio.run(main())

    def test_aclose_waits_active_and_rejects_new(self):
        gate: dict = {}
        started: dict = {}

        async def async_behavior(adapter, request, on_headers):
            head = ResponseHead(200, Headers(), request.url)
            on_headers(head)
            started["event"].set()
            await gate["event"].wait()
            return AdapterResponse(head, b"done")

        FakeNativeAdapter.async_behavior = staticmethod(async_behavior)

        async def main():
            gate["event"] = asyncio.Event()
            started["event"] = asyncio.Event()
            c = AsyncClient(backend="fake_native", max_native_adapters=1)
            task = asyncio.create_task(c.get("http://e.com/slow"))
            await started["event"].wait()
            close_task = asyncio.create_task(c.aclose())
            await asyncio.sleep(0.05)
            self.assertFalse(close_task.done())
            gate["event"].set()
            await close_task
            await task
            with self.assertRaises(ClientClosedError):
                await c.get("http://e.com/after")
            self.assertTrue(FakeNativeAdapter.instances[0].aclosed)
            await c.aclose()  # 幂等

        asyncio.run(main())

    def test_via_mixed_native_and_sync(self):
        async def main():
            async with AsyncClient(backend="fake_native", max_native_adapters=1) as c:
                resp = await c.get("http://e.com/1", via="fake")
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(FakeAdapter.instances[-1].requests)
                # 当前 backend 仍是 native 且可用
                resp2 = await c.get("http://e.com/2")
                self.assertEqual(resp2.status_code, 200)

            async with AsyncClient(backend="fake") as c2:
                resp3 = await c2.get("http://e.com/3", via="fake_native")
                self.assertEqual(resp3.status_code, 200)
                temp_native = FakeNativeAdapter.instances[-1]
                self.assertTrue(temp_native.aclosed)
                resp4 = await c2.get("http://e.com/4")
                self.assertEqual(resp4.status_code, 200)

        asyncio.run(main())

    def test_via_impersonate_async(self):
        async def main():
            async with AsyncClient(backend="fake_native", max_native_adapters=1) as c:
                await c.get("http://e.com/1", via="fake_native", via_impersonate="tmp")
                req = FakeNativeAdapter.instances[0].requests[-1]
                self.assertEqual(req.impersonate, "tmp")
                await c.get("http://e.com/2")
                req2 = FakeNativeAdapter.instances[0].requests[-1]
                self.assertIsNone(req2.impersonate)

        asyncio.run(main())


if __name__ == "__main__":
    unittest.main()

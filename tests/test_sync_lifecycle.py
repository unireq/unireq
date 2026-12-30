import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from tests.support.fakes import (
    BrokenAdapter,
    FakeAdapter,
    FakeConstructorAdapter,
    FakeNoImpersonateAdapter,
    default_behavior,
)
from unireq import Client, register_adapter, unregister_adapter
from unireq._headers import Headers
from unireq.exceptions import (
    ClientClosedError,
    UnsupportedFeatureError,
    UnsupportedOptionError,
)
from unireq.models import (
    AdapterCapabilities,
    AdapterResponse,
    ImpersonateMode,
    ResponseHead,
)


class Fake2Adapter(FakeAdapter):
    name = "fake2"


class FakeOptionsAdapter(FakeAdapter):
    name = "fake_opts"
    capabilities = AdapterCapabilities(
        impersonate=ImpersonateMode.REQUEST,
        supports_verify=False,
        supports_proxies=False,
        config_options=frozenset({"mycfg"}),
        request_options=frozenset({"myopt"}),
    )


FAKE_CLASSES = [
    FakeAdapter,
    Fake2Adapter,
    FakeConstructorAdapter,
    FakeNoImpersonateAdapter,
    FakeOptionsAdapter,
]


class _Base(unittest.TestCase):
    def setUp(self):
        for cls in FAKE_CLASSES:
            cls.reset()
        register_adapter("fake", FakeAdapter)
        register_adapter("fake2", Fake2Adapter)
        register_adapter("fake_ctor", FakeConstructorAdapter)
        register_adapter("fake_none", FakeNoImpersonateAdapter)
        register_adapter("fake_opts", FakeOptionsAdapter)
        register_adapter("broken", BrokenAdapter)

    def tearDown(self):
        for name in ("fake", "fake2", "fake_ctor", "fake_none", "fake_opts", "broken"):
            unregister_adapter(name)
        for cls in FAKE_CLASSES:
            cls.reset()


class SyncRequestTest(_Base):
    def test_basic_request_and_headers(self):
        c = Client(backend="fake", headers={"X-Base": "1"}, cookies={"seed": "v"})
        try:
            resp = c.get("http://example.com/path", params={"q": "1"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"ok": True})
            self.assertTrue(resp.ok)
            adapter = FakeAdapter.instances[-1]
            req = adapter.requests[0]
            self.assertEqual(req.url, "http://example.com/path?q=1")
            self.assertEqual(req.headers.get("X-Base"), "1")
            self.assertEqual(req.headers.get("Cookie"), "seed=v")
            self.assertEqual(req.method, "GET")
        finally:
            c.close()

    def test_cookie_roundtrip_and_deletion(self):
        def behavior(adapter, request, on_headers):
            if request.url.endswith("/set"):
                head = ResponseHead(
                    200,
                    Headers(
                        [
                            ("Set-Cookie", "a=1; Path=/"),
                            ("Set-Cookie", "b=2; Path=/; HttpOnly"),
                        ]
                    ),
                    request.url,
                )
                on_headers(head)
                return AdapterResponse(head=head, content=b"ok")
            if request.url.endswith("/delete"):
                head = ResponseHead(200, Headers([("Set-Cookie", "a=; Path=/; Max-Age=0")]), request.url)
                on_headers(head)
                return AdapterResponse(head=head, content=b"ok")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            c.get("http://example.com/set")
            self.assertEqual(c.cookies.get_dict(), {"a": "1", "b": "2"})
            r = c.get("http://example.com/echo")
            cookie1 = FakeAdapter.instances[0].requests[-1].headers.get("Cookie")
            self.assertIn("a=1", cookie1)
            self.assertIn("b=2", cookie1)
            self.assertEqual(r.cookies.get_dict(), {})
            c.get("http://example.com/delete")
            c.get("http://example.com/echo")
            cookie2 = FakeAdapter.instances[0].requests[-1].headers.get("Cookie")
            self.assertNotIn("a=1", cookie2)
            self.assertIn("b=2", cookie2)
        finally:
            c.close()

    def test_request_serialization(self):
        c = Client(backend="fake")
        try:
            c.post("http://e.com/p", data={"a": "1", "b": ["x", "y"]})
            req = FakeAdapter.instances[0].requests[-1]
            self.assertEqual(req.body, b"a=1&b=x&b=y")
            self.assertEqual(req.headers.get("Content-Type"), "application/x-www-form-urlencoded")
            self.assertEqual(req.headers.get("Content-Length"), str(len(req.body)))

            c.post("http://e.com/p", json={"k": "v"})
            req = FakeAdapter.instances[0].requests[-1]
            self.assertEqual(json.loads(req.body.decode()), {"k": "v"})
            self.assertEqual(req.headers.get("Content-Type"), "application/json")

            c.post("http://e.com/p", data="raw-text")
            req = FakeAdapter.instances[0].requests[-1]
            self.assertEqual(req.body, b"raw-text")

            c.post("http://e.com/p", files={"f": ("a.txt", b"hello", "text/plain")}, data={"d": "v"})
            req = FakeAdapter.instances[0].requests[-1]
            self.assertIn(b"hello", req.body)
            self.assertIn(b'filename="a.txt"', req.body)
            self.assertIn(b'name="d"', req.body)
            self.assertTrue(req.headers.get("Content-Type").startswith("multipart/form-data; boundary="))

            with self.assertRaises(ValueError):
                c.post("http://e.com/p", data="x", json={"a": 1})
            with self.assertRaises(UnsupportedFeatureError):
                c.get("http://e.com/p", stream=True)
            with self.assertRaises(UnsupportedOptionError):
                c.get("http://e.com/p", unknown_kwarg=1)
        finally:
            c.close()

    def test_on_headers_commit_before_body_error(self):
        def behavior(adapter, request, on_headers):
            head = ResponseHead(200, Headers([("Set-Cookie", "early=1; Path=/")]), request.url)
            on_headers(head)
            raise RuntimeError("body read failed")

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            with self.assertRaises(RuntimeError):
                c.get("http://example.com/")
            self.assertEqual(c.cookies.get_dict().get("early"), "1")
        finally:
            c.close()

    def test_cookie_commit_when_adapter_skips_on_headers(self):
        def behavior(adapter, request, on_headers):
            head = ResponseHead(200, Headers([("Set-Cookie", "late=1; Path=/")]), request.url)
            return AdapterResponse(head=head, content=b"ok")

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            c.get("http://example.com/")
            self.assertEqual(c.cookies.get_dict().get("late"), "1")
        finally:
            c.close()

    def test_unsupported_options_validation(self):
        with self.assertRaises(UnsupportedOptionError):
            Client(backend="fake", extra={"nope": 1})
        with self.assertRaises(UnsupportedOptionError):
            Client(backend="fake_opts", verify=False)
        with self.assertRaises(UnsupportedOptionError):
            Client(backend="fake_opts", proxies={"http": "http://p"})

        c = Client(backend="fake_opts", verify=True, extra={"mycfg": "x"})
        try:
            with self.assertRaises(UnsupportedOptionError):
                c.get("http://e.com/", verify=False)
            with self.assertRaises(UnsupportedOptionError):
                c.get("http://e.com/", proxies={"http": "http://p"})
            with self.assertRaises(UnsupportedOptionError):
                c.get("http://e.com/", extra={"bad": 1})
            c.get("http://e.com/", myopt="v")
            adapter = FakeOptionsAdapter.instances[0]
            self.assertEqual(adapter.config.options.get("mycfg"), "x")
            self.assertEqual(adapter.requests[-1].options.get("myopt"), "v")
        finally:
            c.close()


class ThreadIsolationTest(_Base):
    def test_each_adapter_used_by_single_thread(self):
        c = Client(backend="fake")
        worker_threads: set[int] = set()

        def task(i: int) -> None:
            worker_threads.add(threading.get_ident())
            for _ in range(3):
                c.get(f"http://example.com/{i}")

        try:
            with ThreadPoolExecutor(max_workers=12) as ex:
                list(ex.map(task, range(48)))
            total_requests = sum(len(a.requests) for a in FakeAdapter.instances)
            self.assertEqual(total_requests, 48 * 3)
            used = [a for a in FakeAdapter.instances if a.requests]
            self.assertLessEqual(len(used), 12)
            for adapter in used:
                self.assertEqual(len(adapter.threads), 1)
                self.assertTrue(adapter.threads <= worker_threads)
            # 每个工作线程只对应一个 adapter
            adapter_threads = [next(iter(a.threads)) for a in used]
            self.assertEqual(len(adapter_threads), len(set(adapter_threads)))
        finally:
            c.close()


class LifecycleTest(_Base):
    def test_switch_backend_failure_rollback(self):
        c = Client(backend="fake")
        try:
            c.get("http://example.com/ok")
            with self.assertRaises(ImportError):
                c.switch_backend("broken")
            self.assertEqual(c.current_backend, "fake")
            resp = c.get("http://example.com/ok")
            self.assertEqual(resp.status_code, 200)
            # 旧 adapter 未被关闭
            self.assertFalse(FakeAdapter.instances[0].closed)
        finally:
            c.close()

    def test_switch_backend_during_active_request(self):
        started = threading.Event()
        release = threading.Event()

        def behavior(adapter, request, on_headers):
            if request.url.endswith("/block"):
                started.set()
                release.wait(5)
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        result: dict = {}

        def run():
            try:
                result["resp"] = c.get("http://example.com/block")
            except Exception as exc:  # pragma: no cover
                result["err"] = exc

        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(started.wait(2))
        c.switch_backend("fake2")
        self.assertEqual(c.current_backend, "fake2")
        old_adapter = FakeAdapter.instances[0]
        self.assertFalse(old_adapter.closed)  # 旧代际仍有活跃请求，不能关闭
        c.get("http://example.com/new")
        self.assertEqual(len(Fake2Adapter.instances), 1)
        self.assertEqual(len(Fake2Adapter.instances[0].requests), 1)
        release.set()
        t.join(5)
        self.assertNotIn("err", result)
        self.assertEqual(result["resp"].status_code, 200)
        self.assertTrue(old_adapter.closed)
        c.close()

    def test_close_rejects_new_requests_and_defers(self):
        started = threading.Event()
        release = threading.Event()

        def behavior(adapter, request, on_headers):
            if request.url.endswith("/block"):
                started.set()
                release.wait(5)
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        errors: list = []

        def run():
            try:
                c.get("http://example.com/block")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(started.wait(2))
        c.close()
        with self.assertRaises(ClientClosedError):
            c.get("http://example.com/after-close")
        self.assertFalse(FakeAdapter.instances[0].closed)
        release.set()
        t.join(5)
        self.assertEqual(errors, [])
        self.assertTrue(FakeAdapter.instances[0].closed)
        c.close()  # 幂等

    def test_properties_copy_and_replace(self):
        c = Client(backend="fake", headers={"X-Old": "1"})
        try:
            h = c.headers
            h["X-Mut"] = "1"
            self.assertNotIn("X-Mut", c.headers)
            c.headers = {"X-New": "2"}
            c.get("http://e.com/")
            req = FakeAdapter.instances[0].requests[-1]
            self.assertEqual(req.headers.get("X-New"), "2")
            self.assertIsNone(req.headers.get("X-Old"))

            c.cookies = {"n": "v"}
            self.assertEqual(c.cookies.get_dict(), {"n": "v"})

            before = len(FakeAdapter.instances)
            c.timeout = 5
            self.assertEqual(c.timeout, 5)
            self.assertEqual(len(FakeAdapter.instances), before)  # timeout 不换代际
        finally:
            c.close()

    def test_config_setters_rebuild_generation(self):
        c = Client(backend="fake", proxies={"http": "http://p1"})
        try:
            self.assertEqual(FakeAdapter.instances[0].config.proxies, {"http": "http://p1"})
            old = FakeAdapter.instances[0]
            c.proxies = {"http": "http://p2"}
            self.assertTrue(old.closed)
            new = FakeAdapter.instances[-1]
            self.assertEqual(new.config.proxies, {"http": "http://p2"})
            self.assertIsNot(old, new)

            # verify/proxies 校验失败时不改 state/代际
            c2 = Client(backend="fake_opts")
            try:
                with self.assertRaises(UnsupportedOptionError):
                    c2.verify = False
                self.assertTrue(c2.verify)
                with self.assertRaises(UnsupportedOptionError):
                    c2.proxies = {"http": "http://p"}
                self.assertEqual(c2.proxies, {})
                with self.assertRaises(UnsupportedOptionError):
                    c2.extra = {"bogus": 1}
                self.assertEqual(c2.extra, {})
            finally:
                c2.close()
        finally:
            c.close()

    def test_extra_option_config(self):
        c = Client(backend="fake_opts", extra={"mycfg": "val"})
        try:
            self.assertEqual(FakeOptionsAdapter.instances[0].config.options, {"mycfg": "val"})
            old = FakeOptionsAdapter.instances[0]
            c.extra = {"mycfg": "val2"}
            self.assertTrue(old.closed)
            self.assertEqual(FakeOptionsAdapter.instances[-1].config.options, {"mycfg": "val2"})
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()

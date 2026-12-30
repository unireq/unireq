import unittest

from tests.support.fakes import FakeAdapter, default_behavior
from unireq import Client, register_adapter, unregister_adapter
from unireq._headers import Headers
from unireq.exceptions import TooManyRedirectsError
from unireq.models import AdapterResponse, ResponseHead


class RedirectCookieTest(unittest.TestCase):
    def setUp(self):
        FakeAdapter.reset()
        register_adapter("fake", FakeAdapter)

    def tearDown(self):
        unregister_adapter("fake")
        FakeAdapter.reset()

    def test_redirect_follows_and_commits_cookies_per_hop(self):
        def behavior(adapter, request, on_headers):
            if request.url.endswith("/start"):
                head = ResponseHead(
                    302,
                    Headers([("Location", "/next"), ("Set-Cookie", "sid=abc; Path=/")]),
                    request.url,
                )
                on_headers(head)
                return AdapterResponse(head, b"")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            resp = c.get("http://example.com/start")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.url, "http://example.com/next")
            self.assertEqual(len(resp.history), 1)
            self.assertEqual(resp.history[0].status_code, 302)
            self.assertEqual(resp.history[0].cookies.get_dict(), {"sid": "abc"})
            adapter = FakeAdapter.instances[0]
            self.assertEqual(len(adapter.requests), 2)
            self.assertNotIn("Cookie", adapter.requests[0].headers)
            self.assertEqual(adapter.requests[1].headers.get("Cookie"), "sid=abc")
        finally:
            c.close()

    def test_redirect_cookie_deletion_propagates(self):
        def behavior(adapter, request, on_headers):
            if request.url.endswith("/del-start"):
                head = ResponseHead(
                    302,
                    Headers([("Location", "/del-next"), ("Set-Cookie", "sid=; Path=/; Max-Age=0")]),
                    request.url,
                )
                on_headers(head)
                return AdapterResponse(head, b"")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            c.cookies.set("sid", "abc")
            c.get("http://example.com/del-start")
            adapter = FakeAdapter.instances[0]
            self.assertEqual(adapter.requests[0].headers.get("Cookie"), "sid=abc")
            self.assertNotIn("Cookie", adapter.requests[1].headers)
            self.assertEqual(c.cookies.get_dict(), {})
        finally:
            c.close()

    def test_cross_origin_strips_sensitive_headers_and_manual_cookies(self):
        def behavior(adapter, request, on_headers):
            if request.url.startswith("http://a.example.com/start"):
                head = ResponseHead(302, Headers([("Location", "http://b.example.com/target")]), request.url)
                on_headers(head)
                return AdapterResponse(head, b"")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(
            backend="fake",
            headers={"Authorization": "Bearer token", "X-Keep": "1"},
        )
        c.cookies.set("dom", "v", domain="a.example.com")
        try:
            c.get("http://a.example.com/start", cookies={"manual": "m"})
            adapter = FakeAdapter.instances[0]
            first = adapter.requests[0]
            self.assertEqual(first.headers.get("Authorization"), "Bearer token")
            self.assertIn("dom=v", first.headers.get("Cookie"))
            self.assertIn("manual=m", first.headers.get("Cookie"))

            second = adapter.requests[1]
            self.assertEqual(second.url, "http://b.example.com/target")
            self.assertIsNone(second.headers.get("Authorization"))
            self.assertIsNone(second.headers.get("Cookie"))
            self.assertEqual(second.headers.get("X-Keep"), "1")
        finally:
            c.close()

    def test_method_rewrite_by_status(self):
        cases = {
            "301": ("GET", None),
            "302": ("GET", None),
            "303": ("GET", None),
            "307": ("POST", b'{"x": 1}'),
            "308": ("POST", b'{"x": 1}'),
        }

        def behavior(adapter, request, on_headers):
            for code in cases:
                if request.url.endswith(f"/redir{code}"):
                    head = ResponseHead(int(code), Headers([("Location", f"/final{code}")]), request.url)
                    on_headers(head)
                    return AdapterResponse(head, b"")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            for code, (expected_method, expected_body) in cases.items():
                c.post(f"http://example.com/redir{code}", json={"x": 1})
                adapter = FakeAdapter.instances[0]
                final = adapter.requests[-1]
                self.assertEqual(final.url, f"http://example.com/final{code}")
                self.assertEqual(final.method, expected_method, msg=f"status {code}")
                self.assertEqual(final.body, expected_body, msg=f"status {code}")
        finally:
            c.close()

    def test_303_head_stays_head(self):
        def behavior(adapter, request, on_headers):
            if request.url.endswith("/r"):
                head = ResponseHead(303, Headers([("Location", "/f")]), request.url)
                on_headers(head)
                return AdapterResponse(head, b"")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            c.head("http://example.com/r")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].method, "HEAD")
        finally:
            c.close()

    def test_relative_location_and_allow_redirects_false(self):
        def behavior(adapter, request, on_headers):
            if request.url.endswith("/dir/start"):
                head = ResponseHead(302, Headers([("Location", "../target")]), request.url)
                on_headers(head)
                return AdapterResponse(head, b"")
            return default_behavior(adapter, request, on_headers)

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            resp = c.get("http://example.com/dir/start")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].url, "http://example.com/target")
            self.assertEqual(resp.url, "http://example.com/target")

            resp2 = c.get("http://example.com/dir/start", allow_redirects=False)
            self.assertEqual(resp2.status_code, 302)
            self.assertEqual(resp2.history, ())
        finally:
            c.close()

    def test_too_many_redirects(self):
        def behavior(adapter, request, on_headers):
            head = ResponseHead(302, Headers([("Location", "/loop")]), request.url)
            on_headers(head)
            return AdapterResponse(head, b"")

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake", max_redirects=2)
        try:
            with self.assertRaises(TooManyRedirectsError) as ctx:
                c.get("http://example.com/loop")
            self.assertIsNotNone(ctx.exception.response)
            self.assertEqual(len(FakeAdapter.instances[0].requests), 3)  # 1 次初始 + 2 次重定向
        finally:
            c.close()

    def test_second_hop_failure_keeps_first_hop_cookie(self):
        def behavior(adapter, request, on_headers):
            if request.url.endswith("/start"):
                head = ResponseHead(
                    302,
                    Headers([("Location", "/boom"), ("Set-Cookie", "first=1; Path=/")]),
                    request.url,
                )
                on_headers(head)
                return AdapterResponse(head, b"")
            raise RuntimeError("hop2 failed")

        FakeAdapter.behavior = staticmethod(behavior)
        c = Client(backend="fake")
        try:
            with self.assertRaises(RuntimeError):
                c.get("http://example.com/start")
            self.assertEqual(c.cookies.get_dict().get("first"), "1")
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()

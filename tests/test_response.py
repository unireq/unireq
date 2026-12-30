import codecs
import unittest

from unireq._headers import Headers
from unireq.cookies import Cookie
from unireq.exceptions import HTTPStatusError
from unireq.models import PreparedRequest
from unireq.response import Response, ResponseCookies


def _make(status=200, headers=None, content=b"", url="http://x/", **kwargs):
    return Response(status, Headers(headers or {}), content, url, **kwargs)


class ResponseTest(unittest.TestCase):
    def test_basic_fields(self):
        resp = _make(200, {"Content-Type": "application/json"}, b'{"a": 1}')
        self.assertTrue(resp.ok)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"a": 1})
        self.assertEqual(resp.text, '{"a": 1}')
        self.assertEqual(resp.headers.get("content-type"), "application/json")
        self.assertFalse(resp.is_redirect)

    def test_charset_from_header(self):
        resp = _make(200, {"Content-Type": "text/plain; charset=gbk"}, "中文".encode("gbk"))
        self.assertEqual(resp.text, "中文")
        self.assertEqual(resp.encoding.lower(), "gbk")

    def test_utf8_fallback_without_header(self):
        resp = _make(200, {}, "你好".encode())
        self.assertEqual(resp.text, "你好")

    def test_bom_detection(self):
        content = codecs.BOM_UTF8 + "hi 中文".encode()
        resp = _make(200, {}, content)
        self.assertEqual(resp.text, "hi 中文")

    def test_explicit_encoding_override(self):
        resp = _make(200, {}, "中文".encode("gbk"))
        resp.encoding = "gbk"
        self.assertEqual(resp.text, "中文")

    def test_raise_for_status(self):
        with self.assertRaises(HTTPStatusError) as ctx:
            _make(404, {}, b"nf", url="http://x/404").raise_for_status()
        self.assertIsInstance(ctx.exception.response, Response)
        self.assertIn("404", str(ctx.exception))
        # 3xx 不抛
        _make(302, {"Location": "/a"}).raise_for_status()

    def test_redirect_detection(self):
        self.assertTrue(_make(302, {"Location": "/next"}).is_redirect)
        self.assertTrue(_make(301, {"Location": "/next"}).is_permanent_redirect)
        self.assertFalse(_make(302).is_redirect)

    def test_cookies_view(self):
        cookies = [Cookie("a", "1"), Cookie("b", "2"), Cookie("a", "3")]
        resp = _make(200, {}, cookies=cookies)
        self.assertIsInstance(resp.cookies, ResponseCookies)
        self.assertEqual(resp.cookies.get_dict(), {"a": "3", "b": "2"})
        self.assertEqual(resp.cookies["b"], "2")
        self.assertIn("a", resp.cookies)
        self.assertEqual(len(resp.cookies), 2)

    def test_request_attribute_and_context(self):
        req = PreparedRequest("GET", "http://x/", Headers())
        resp = _make(200, {}, request=req)
        self.assertIs(resp.request, req)
        with resp as r:
            self.assertIs(r, resp)
        self.assertTrue(resp._closed)

    def test_histroy_is_tuple(self):
        resp = _make(200, {}, history=())
        self.assertIsInstance(resp.history, tuple)


if __name__ == "__main__":
    unittest.main()

import asyncio
import importlib.util
import unittest

from tests.support.http_server import LocalServer
from unireq import AsyncClient, Client
from unireq.exceptions import HTTPStatusError, UniReqError

HAS_REQUESTS = importlib.util.find_spec("requests") is not None
HAS_CURL_CFFI = importlib.util.find_spec("curl_cffi") is not None
HAS_TLS_CLIENT = importlib.util.find_spec("tls_client") is not None
HAS_CYCRONET = importlib.util.find_spec("cycronet") is not None


@unittest.skipUnless(HAS_REQUESTS, "requests not installed")
class RequestsBackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer()
        cls.server.__enter__()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.__exit__(None, None, None)

    def test_get_post_params_and_json(self):
        with Client(backend="requests") as c:
            resp = c.get(f"{self.base}/echo", params={"q": "1"})
            body = resp.json()
            self.assertEqual(body["method"], "GET")
            self.assertIn("q=1", body["path"])

            resp2 = c.post(f"{self.base}/echo", json={"x": 1})
            self.assertEqual(resp2.json()["method"], "POST")
            self.assertEqual(resp2.json()["body"], '{"x": 1}')
            self.assertIn("application/json", resp2.json()["headers"]["content-type"])

            resp3 = c.post(f"{self.base}/echo", data={"a": "1", "b": "2"})
            self.assertEqual(resp3.json()["body"], "a=1&b=2")

    def test_cookie_roundtrip_and_delete(self):
        with Client(backend="requests") as c:
            r = c.get(f"{self.base}/set-cookies")
            self.assertEqual(r.cookies.get_dict(), {"a": "1", "b": "2"})
            self.assertEqual(c.cookies.get_dict()["a"], "1")
            self.assertEqual(c.cookies.get_dict()["b"], "2")

            r2 = c.get(f"{self.base}/echo")
            cookie_header = r2.json()["headers"].get("cookie", "")
            self.assertIn("a=1", cookie_header)
            self.assertIn("b=2", cookie_header)

            c.get(f"{self.base}/delete-cookie")
            r3 = c.get(f"{self.base}/echo")
            cookie_header2 = r3.json()["headers"].get("cookie", "")
            self.assertNotIn("a=1", cookie_header2)
            self.assertIn("b=2", cookie_header2)

    def test_redirect_follow(self):
        with Client(backend="requests") as c:
            resp = c.get(f"{self.base}/redirect", params={"status": "302", "to": "/echo"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(resp.history), 1)
            self.assertEqual(resp.json()["method"], "GET")

            resp2 = c.post(
                f"{self.base}/redirect",
                params={"status": "307", "to": "/echo"},
                json={"k": "v"},
            )
            body = resp2.json()
            self.assertEqual(body["method"], "POST")
            self.assertEqual(body["body"], '{"k": "v"}')

    def test_status_and_timeout(self):
        with Client(backend="requests") as c:
            resp = c.get(f"{self.base}/status", params={"code": "404"})
            self.assertFalse(resp.ok)
            with self.assertRaises(HTTPStatusError):
                resp.raise_for_status()

            with self.assertRaises(Exception) as ctx:
                c.get(f"{self.base}/slow", params={"ms": "300"}, timeout=0.05)
            # 传输异常原样抛出，不包装成 UniReqError
            self.assertNotIsInstance(ctx.exception, UniReqError)

    def test_text_encoding_and_verify_false(self):
        with Client(backend="requests", verify=False, timeout=5) as c:
            resp = c.get(f"{self.base}/text-gbk")
            self.assertEqual(resp.text, "中文测试")


@unittest.skipUnless(HAS_CURL_CFFI, "curl_cffi not installed")
class CurlCffiBackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer()
        cls.server.__enter__()
        cls.base = cls.server.base_url

    @classmethod
    def tearDownClass(cls):
        cls.server.__exit__(None, None, None)

    def test_sync_basic_cookies_redirect_impersonate(self):
        with Client(backend="curl_cffi", verify=False) as c:
            resp = c.get(f"{self.base}/echo", impersonate="chrome")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["method"], "GET")

            c.get(f"{self.base}/set-cookies")
            r = c.get(f"{self.base}/echo")
            cookie_header = r.json()["headers"].get("cookie", "")
            self.assertIn("a=1", cookie_header)
            self.assertIn("b=2", cookie_header)
            c.get(f"{self.base}/delete-cookie")
            r2 = c.get(f"{self.base}/echo")
            self.assertNotIn("a=1", r2.json()["headers"].get("cookie", ""))

            r3 = c.post(
                f"{self.base}/redirect",
                params={"status": "302", "to": "/echo"},
                json={"x": 1},
            )
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(len(r3.history), 1)
            self.assertEqual(r3.json()["method"], "GET")

    def test_async_basic_cookies_concurrent(self):
        async def main():
            async with AsyncClient(backend="curl_cffi", verify=False) as c:
                r = await c.get(f"{self.base}/echo")
                self.assertEqual(r.status_code, 200)
                await c.get(f"{self.base}/set-cookies")
                r2 = await c.get(f"{self.base}/echo")
                self.assertIn("a=1", r2.json()["headers"].get("cookie", ""))

                results = await asyncio.gather(*[c.get(f"{self.base}/echo", params={"i": i}) for i in range(5)])
                self.assertTrue(all(r.status_code == 200 for r in results))

                r3 = await c.get(f"{self.base}/redirect", params={"status": "302", "to": "/echo"})
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(len(r3.history), 1)

        asyncio.run(main())


class OptionalBackendsTest(unittest.TestCase):
    @unittest.skipUnless(HAS_TLS_CLIENT, "tls_client not installed")
    def test_tls_client_smoke(self):
        with LocalServer() as server, Client(backend="tls_client", impersonate="chrome_120") as c:
            resp = c.get(f"{server.base_url}/echo")
            self.assertEqual(resp.status_code, 200)

    @unittest.skipUnless(HAS_CYCRONET, "cycronet not installed")
    def test_cycronet_smoke(self):
        with LocalServer() as server, Client(backend="cycronet") as c:
            resp = c.get(f"{server.base_url}/echo")
            self.assertEqual(resp.status_code, 200)


if __name__ == "__main__":
    unittest.main()

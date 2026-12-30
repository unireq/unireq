import threading
import time
import unittest

from unireq.cookies import CookieStore


class CookieStoreCompatTest(unittest.TestCase):
    def test_flat_dict_compat(self):
        store = CookieStore({"a": "1"})
        store.set("b", "2")
        store.update({"c": "3"})
        store["d"] = "4"
        self.assertEqual(store.get_dict(), {"a": "1", "b": "2", "c": "3", "d": "4"})
        self.assertEqual(store["a"], "1")
        self.assertEqual(len(store), 4)
        del store["a"]
        self.assertNotIn("a", store.get_dict())

    def test_global_cookie_matches_any_host(self):
        store = CookieStore({"token": "abc"})
        self.assertEqual(store.header_for("http://any.example.com/x"), "token=abc")
        self.assertEqual(store.header_for("https://other.org/"), "token=abc")

    def test_set_domain_and_path_api_compat(self):
        store = CookieStore()
        store.set("NEXT_LOCALE", "en", domain=".Example.com", path="/")
        self.assertIn("NEXT_LOCALE=en", store.header_for("https://example.com/a"))
        self.assertIn("NEXT_LOCALE=en", store.header_for("https://www.example.com/a"))
        self.assertIsNone(store.header_for("https://notexample.com/a"))

    def test_domain_path_secure_matching(self):
        store = CookieStore()
        store.set("sub", "1", domain="example.com")
        store.set("ho", "2", domain="example.com", host_only=True)
        store.set("sec", "3", domain="example.com", secure=True)
        store.set("p", "4", path="/app")

        # subdomain: domain cookie matches, host-only 不匹配
        hdr = store.header_for("http://sub.example.com/app/x")
        self.assertIn("sub=1", hdr)
        self.assertNotIn("ho=2", hdr)
        self.assertIn("p=4", hdr)
        self.assertNotIn("sec=3", hdr)  # http 下 secure 不发送
        self.assertIn("sec=3", store.header_for("https://sub.example.com/app/x"))

        # 精确 host：host-only 匹配
        hdr2 = store.header_for("http://example.com")
        self.assertIn("sub=1", hdr2)
        self.assertIn("ho=2", hdr2)
        self.assertNotIn("p=4", hdr2)  # /app 不匹配根路径

    def test_path_match_rfc6265(self):
        store = CookieStore()
        store.set("c", "1", path="/app")
        self.assertIn("c=1", store.header_for("http://x.com/app"))
        self.assertIn("c=1", store.header_for("http://x.com/app/page"))
        self.assertIsNone(store.header_for("http://x.com/application"))
        self.assertIsNone(store.header_for("http://x.com/"))

    def test_get_dict_filter_and_specificity(self):
        store = CookieStore()
        store.update({"x": "global"})
        store.set("x", "domain", domain="example.com")
        store.set("x", "path", domain="example.com", path="/deep")
        self.assertEqual(store.get_dict()["x"], "path")
        self.assertEqual(store.get_dict(path="/")["x"], "domain")
        self.assertEqual(store.get_dict(domain="example.com", path="/deep")["x"], "path")

    def test_header_extra_overrides(self):
        store = CookieStore({"a": "1"})
        hdr = store.header_for("http://x.com", extra={"b": "2", "a": "9"})
        self.assertEqual(hdr, "a=9; b=2")


class SetCookieTest(unittest.TestCase):
    def test_parse_and_apply(self):
        store = CookieStore()
        applied = store.apply_set_cookies(
            "http://example.com/app/page",
            [
                "a=1; Path=/",
                "b=2; Domain=.example.com; Path=/; Secure; HttpOnly",
                "c=3",
            ],
        )
        self.assertEqual(len(applied), 3)
        snap = {c.name: c for c in store.snapshot()}
        self.assertEqual(snap["a"].path, "/")
        self.assertEqual(snap["b"].domain, "example.com")
        self.assertFalse(snap["b"].host_only)
        self.assertTrue(snap["b"].secure)
        self.assertTrue(snap["b"].http_only)
        self.assertTrue(snap["c"].host_only)
        self.assertEqual(snap["c"].domain, "example.com")
        self.assertEqual(snap["c"].path, "/app")

        hdr_http = store.header_for("http://example.com/app/x")
        self.assertIn("a=1", hdr_http)
        self.assertIn("c=3", hdr_http)
        self.assertNotIn("b=2", hdr_http)
        hdr_https = store.header_for("https://example.com/app/x")
        self.assertIn("b=2", hdr_https)

    def test_max_age_zero_deletes(self):
        store = CookieStore()
        store.apply_set_cookies("http://example.com/", ["a=1; Path=/"])
        self.assertIn("a=1", store.header_for("http://example.com/"))
        store.apply_set_cookies("http://example.com/", ["a=; Path=/; Max-Age=0"])
        self.assertIsNone(store.header_for("http://example.com/"))

    def test_expires_past_deletes(self):
        store = CookieStore()
        store.apply_set_cookies("http://example.com/", ["a=1; Path=/"])
        store.apply_set_cookies(
            "http://example.com/",
            ["a=; Path=/; Expires=Wed, 09 Jun 2021 10:18:14 GMT"],
        )
        self.assertIsNone(store.header_for("http://example.com/"))

    def test_max_age_priority_over_expires(self):
        store = CookieStore()
        applied = store.apply_set_cookies(
            "http://example.com/",
            ["a=1; Path=/; Expires=Wed, 09 Jun 2021 10:18:14 GMT; Max-Age=60"],
        )
        self.assertEqual(len(applied), 1)
        self.assertIn("a=1", store.header_for("http://example.com/"))
        self.assertIsNotNone(applied[0].expires)
        self.assertGreater(applied[0].expires, time.time())

    def test_invalid_domain_rejected(self):
        store = CookieStore()
        applied = store.apply_set_cookies(
            "http://example.com/",
            [
                "evil=1; Domain=other.com; Path=/",
                "tld=1; Domain=com; Path=/",
            ],
        )
        self.assertEqual(applied, [])
        self.assertEqual(store.get_dict(), {})

    def test_expired_cookie_pruned(self):
        store = CookieStore()
        store.set("old", "1", expires=time.time() - 10)
        self.assertEqual(store.get_dict(), {})
        self.assertIsNone(store.header_for("http://x.com/"))

    def test_set_max_age_zero_deletes(self):
        store = CookieStore()
        store.set("a", "1")
        store.set("a", "1", max_age=0)
        self.assertEqual(store.get_dict(), {})

    def test_delete_api(self):
        store = CookieStore()
        store.set("a", "1", domain="example.com")
        store.set("a", "2", domain="other.com")
        self.assertEqual(store.delete("a", domain="example.com"), 1)
        self.assertEqual(store.get_dict(), {"a": "2"})
        self.assertEqual(store.delete("a"), 1)


class CookieConcurrencyTest(unittest.TestCase):
    def test_concurrent_updates_not_lost(self):
        store = CookieStore()

        def worker(idx: int) -> None:
            for j in range(100):
                store.set(f"k{idx}_{j}", str(j))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(store.get_dict()), 1000)

    def test_concurrent_set_and_delete(self):
        store = CookieStore()

        def setter() -> None:
            for i in range(200):
                store.set("x", str(i))

        def deleter() -> None:
            for _ in range(200):
                store.delete("x")

        ts = [threading.Thread(target=setter), threading.Thread(target=deleter)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        # 不抛异常即可；最终状态要么有 "x" 要么没有
        store.get_dict()


if __name__ == "__main__":
    unittest.main()

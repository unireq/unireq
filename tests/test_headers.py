import unittest

from unireq._headers import Headers


class HeadersTest(unittest.TestCase):
    def test_case_insensitive_access(self):
        h = Headers({"Content-Type": "application/json"})
        self.assertEqual(h.get("content-type"), "application/json")
        self.assertEqual(h["CONTENT-TYPE"], "application/json")
        self.assertIn("Content-Type", h)
        self.assertIn("content-type", h)
        h["content-type"] = "text/plain"
        self.assertEqual(h.get("Content-Type"), "text/plain")

    def test_multi_value_preserved(self):
        h = Headers()
        h.add("Set-Cookie", "a=1")
        h.add("Set-Cookie", "b=2")
        self.assertEqual(h.get_all("set-cookie"), ["a=1", "b=2"])
        self.assertEqual(h.get("set-cookie"), "b=2")
        self.assertEqual(len(h), 1)
        self.assertEqual(h.multi_items(), [("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
        self.assertEqual(h.to_dict(), {"Set-Cookie": "a=1, b=2"})

    def test_setitem_replaces_all_values(self):
        h = Headers()
        h.add("Set-Cookie", "a=1")
        h.add("Set-Cookie", "b=2")
        h["set-cookie"] = "c=3"
        self.assertEqual(h.get_all("Set-Cookie"), ["c=3"])

    def test_update_overrides_by_key(self):
        base = Headers({"User-Agent": "old", "X-A": "1"})
        base.add("X-Multi", "v1")
        base.add("X-Multi", "v2")
        override = Headers({"User-Agent": "new"})
        base.update(override)
        self.assertEqual(base.get("User-Agent"), "new")
        self.assertEqual(base.get_all("user-agent"), ["new"])
        self.assertEqual(base.get("X-A"), "1")
        # 覆盖式合并后原多值保留
        base.update(Headers({"user-agent": "newer"}))
        self.assertEqual(base.get_all("User-Agent"), ["newer"])
        self.assertEqual(base.get_all("X-Multi"), ["v1", "v2"])

    def test_copy_is_independent(self):
        h = Headers({"A": "1"})
        c = h.copy()
        c["A"] = "2"
        c["B"] = "3"
        self.assertEqual(h.get("A"), "1")
        self.assertNotIn("B", h)

    def test_init_from_items_and_delete(self):
        h = Headers([("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
        self.assertEqual(h.get_all("set-cookie"), ["a=1", "b=2"])
        self.assertEqual(h.pop("Set-Cookie"), "b=2")
        self.assertNotIn("set-cookie", h)
        self.assertIsNone(h.pop("missing", None))


if __name__ == "__main__":
    unittest.main()

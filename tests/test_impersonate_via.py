import unittest

from tests.support.fakes import (
    BrokenAdapter,
    FakeAdapter,
    FakeConstructorAdapter,
    FakeNoImpersonateAdapter,
)
from unireq import Client, register_adapter, unregister_adapter
from unireq.exceptions import ImpersonateNotSupportedError


class Fake2Adapter(FakeAdapter):
    name = "fake2"


FAKE_CLASSES = [FakeAdapter, Fake2Adapter, FakeConstructorAdapter, FakeNoImpersonateAdapter]


class ImpersonateViaTest(unittest.TestCase):
    def setUp(self):
        for cls in FAKE_CLASSES:
            cls.reset()
        register_adapter("fake", FakeAdapter)
        register_adapter("fake2", Fake2Adapter)
        register_adapter("fake_ctor", FakeConstructorAdapter)
        register_adapter("fake_none", FakeNoImpersonateAdapter)
        register_adapter("broken", BrokenAdapter)

    def tearDown(self):
        for name in ("fake", "fake2", "fake_ctor", "fake_none", "broken"):
            unregister_adapter(name)
        for cls in FAKE_CLASSES:
            cls.reset()

    def test_request_level_impersonate_is_permanent_for_backend(self):
        c = Client(backend="fake")
        try:
            c.get("http://e.com/1")
            self.assertIsNone(FakeAdapter.instances[0].requests[-1].impersonate)
            c.get("http://e.com/2", impersonate="chrome131")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "chrome131")
            c.get("http://e.com/3")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "chrome131")
        finally:
            c.close()

    def test_constructor_impersonate_rebuilds(self):
        c = Client(backend="fake_ctor", impersonate="p1")
        try:
            self.assertEqual(FakeConstructorAdapter.instances[0].config.impersonate, "p1")
            c.get("http://e.com/1")
            req = FakeConstructorAdapter.instances[0].requests[-1]
            self.assertIsNone(req.impersonate)  # 构造期指纹不出现在请求级
            old = FakeConstructorAdapter.instances[0]
            c.get("http://e.com/2", impersonate="p2")
            self.assertTrue(old.closed)
            self.assertEqual(len(FakeConstructorAdapter.instances), 2)
            new = FakeConstructorAdapter.instances[1]
            self.assertEqual(new.config.impersonate, "p2")
            c.get("http://e.com/3")
            self.assertEqual(len(FakeConstructorAdapter.instances), 2)  # 相同指纹不重建
        finally:
            c.close()

    def test_impersonate_none_backend_raises(self):
        with self.assertRaises(ImpersonateNotSupportedError):
            Client(backend="fake_none", impersonate="x")
        c = Client(backend="fake_none")
        try:
            with self.assertRaises(ImpersonateNotSupportedError):
                c.get("http://e.com/", impersonate="x")
            with self.assertRaises(ImpersonateNotSupportedError):
                c.switch_backend("fake_none", impersonate="x")
        finally:
            c.close()

    def test_profiles_isolated_per_backend(self):
        c = Client(backend="fake", impersonate="base")
        try:
            c.get("http://e.com/1")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "base")
            c.switch_backend("fake_ctor")
            # curl_cffi 类指纹不会继承给 fake_ctor
            self.assertIsNone(FakeConstructorAdapter.instances[0].config.impersonate)
            c.switch_backend("fake")
            c.get("http://e.com/2")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "base")
        finally:
            c.close()

    def test_switch_backend_impersonate_on_request_mode(self):
        c = Client(backend="fake")
        try:
            c.switch_backend("fake", impersonate="sp")
            c.get("http://e.com/")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "sp")
            c.switch_backend("fake2")
            c.switch_backend("fake", impersonate="sp2")
            c.get("http://e.com/")
            self.assertEqual(FakeAdapter.instances[-1].requests[-1].impersonate, "sp2")
        finally:
            c.close()

    def test_impersonate_does_not_leak_into_via_adapter(self):
        c = Client(backend="fake")
        try:
            c.get("http://e.com/1", impersonate="perm", via="fake2")
            req_temp = Fake2Adapter.instances[-1].requests[-1]
            self.assertIsNone(req_temp.impersonate)
            # 原 backend 的永久指纹已更新
            c.get("http://e.com/2")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "perm")
        finally:
            c.close()

    def test_via_impersonate_temporary_and_not_persisted(self):
        c = Client(backend="fake")
        try:
            c.get("http://e.com/1", via="fake2", via_impersonate="vimp")
            temp = Fake2Adapter.instances[-1]
            self.assertEqual(temp.requests[-1].impersonate, "vimp")
            self.assertTrue(temp.closed)
            # 再次 via 不带 via_impersonate，不应记住上次的临时指纹
            c.get("http://e.com/2", via="fake2")
            temp2 = Fake2Adapter.instances[-1]
            self.assertIsNone(temp2.requests[-1].impersonate)
            self.assertTrue(temp2.closed)
        finally:
            c.close()

    def test_via_impersonate_without_via_ignored(self):
        c = Client(backend="fake")
        try:
            c.get("http://e.com/", via_impersonate="ignored")
            self.assertIsNone(FakeAdapter.instances[0].requests[-1].impersonate)
        finally:
            c.close()

    def test_via_same_backend_temporary_impersonate(self):
        c = Client(backend="fake")
        try:
            c.get("http://e.com/1", via="fake", via_impersonate="tmp")
            self.assertEqual(FakeAdapter.instances[0].requests[-1].impersonate, "tmp")
            c.get("http://e.com/2")
            self.assertIsNone(FakeAdapter.instances[0].requests[-1].impersonate)
        finally:
            c.close()

    def test_via_none_backend_with_via_impersonate_raises(self):
        c = Client(backend="fake")
        try:
            with self.assertRaises(ImpersonateNotSupportedError):
                c.get("http://e.com/", via="fake_none", via_impersonate="x")
            c.get("http://e.com/ok")
        finally:
            c.close()

    def test_via_temp_adapter_closed_on_error(self):
        def boom(adapter, request, on_headers):
            raise RuntimeError("via failed")

        Fake2Adapter.behavior = staticmethod(boom)
        c = Client(backend="fake")
        try:
            with self.assertRaises(RuntimeError):
                c.get("http://e.com/", via="fake2")
            self.assertTrue(Fake2Adapter.instances[-1].closed)
            # 当前 backend 不受影响
            c.get("http://e.com/ok")
        finally:
            c.close()

    def test_via_build_error_propagates(self):
        c = Client(backend="fake")
        try:
            with self.assertRaises(ImportError):
                c.get("http://e.com/", via="broken")
            c.get("http://e.com/ok")
        finally:
            c.close()

    def test_via_constructor_target_uses_via_impersonate(self):
        c = Client(backend="fake")
        try:
            c.get("http://e.com/1", via="fake_ctor", via_impersonate="t1")
            temp = FakeConstructorAdapter.instances[-1]
            self.assertEqual(temp.config.impersonate, "t1")
            self.assertTrue(temp.closed)
            c.get("http://e.com/2", via="fake_ctor")
            temp2 = FakeConstructorAdapter.instances[-1]
            self.assertIsNone(temp2.config.impersonate)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()

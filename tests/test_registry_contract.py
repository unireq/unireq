import sys
import unittest

from tests.support.fakes import BadCapabilityAdapter, FakeAdapter, FakeConstructorAdapter
from unireq import (
    list_backends,
    register_adapter,
    resolve_adapter,
    unregister_adapter,
)
from unireq.core import registry
from unireq.exceptions import UnsupportedBackendError


class RegistryTest(unittest.TestCase):
    def setUp(self):
        FakeAdapter.reset()
        FakeConstructorAdapter.reset()
        self._registered: list[str] = []

    def tearDown(self):
        for name in self._registered:
            unregister_adapter(name)
        registry.reset_entry_point_cache()
        FakeAdapter.reset()
        FakeConstructorAdapter.reset()

    def _register(self, name, cls):
        register_adapter(name, cls)
        self._registered.append(name)

    def test_register_and_resolve(self):
        self._register("fake", FakeAdapter)
        entry = resolve_adapter("fake")
        self.assertIs(entry.cls, FakeAdapter)
        self.assertEqual(entry.source, "explicit")
        self.assertIn("fake", list_backends())

    def test_invalid_adapter_class_rejected(self):
        with self.assertRaises(TypeError):
            register_adapter("bad1", object)
        with self.assertRaises(ValueError):
            register_adapter("", FakeAdapter)

    def test_native_async_without_asend_rejected(self):
        with self.assertRaises(TypeError):
            register_adapter("bad_caps", BadCapabilityAdapter)

    def test_unknown_backend(self):
        with self.assertRaises(UnsupportedBackendError):
            resolve_adapter("definitely_not_exists")

    def test_builtin_requests_resolves(self):
        entry = resolve_adapter("requests")
        self.assertEqual(entry.source, "builtin")
        entry2 = resolve_adapter("curl_cffi")
        self.assertEqual(entry2.source, "builtin")

    def test_entry_point_discovery_and_priority(self):
        class EP:
            name = "ep_backend"

            def load(self):
                return FakeConstructorAdapter

        registry._EP_MAP = {"ep_backend": EP()}
        entry = resolve_adapter("ep_backend")
        self.assertEqual(entry.source, "entry_point")
        self.assertIs(entry.cls, FakeConstructorAdapter)

        # 显式注册覆盖 entry point
        self._register("ep_backend", FakeAdapter)
        entry2 = resolve_adapter("ep_backend")
        self.assertEqual(entry2.source, "explicit")
        self.assertIs(entry2.cls, FakeAdapter)

    def test_entry_point_import_error_propagates(self):
        class BadEP:
            name = "bad_ep"

            def load(self):
                raise ImportError("cannot import backend library")

        registry._EP_MAP = {"bad_ep": BadEP()}
        with self.assertRaises(ImportError):
            resolve_adapter("bad_ep")

    def test_import_does_not_load_optional_backends(self):
        self.assertNotIn("tls_client", sys.modules)
        self.assertNotIn("cycronet", sys.modules)


if __name__ == "__main__":
    unittest.main()

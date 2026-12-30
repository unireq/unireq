import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from unireq import (
    AsyncClient,
    Client,
    UniReqError,
    resolve_adapter,
)
from unireq.adapters import SafarierAdapter
from unireq.exceptions import (
    HTTPStatusError,
    ImpersonateNotSupportedError,
    UnsupportedOptionError,
)

FAKE_CLI = str(Path(__file__).parent / "support" / "fake_safarier_cli.py")


class SafarierBackendTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self._tmp.name, "log.jsonl")
        self.state_path = os.path.join(self._tmp.name, "state.json")
        self._env_backup = {}
        for key, value in {
            "FAKE_SAFARIER_LOG": self.log_path,
            "FAKE_SAFARIER_STATE": self.state_path,
        }.items():
            self._env_backup[key] = os.environ.get(key)
            os.environ[key] = value
        for key in ("FAKE_SAFARIER_FAIL", "FAKE_SAFARIER_BAD_JSON"):
            self._env_backup[key] = os.environ.get(key)
            os.environ.pop(key, None)
        self.binary = [sys.executable, FAKE_CLI]

    def tearDown(self):
        for key, value in self._env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _client(self, **extra):
        kwargs = {"profile": "Test Space", "safarier_binary": self.binary}
        kwargs.update(extra)
        return Client(backend="safarier", **kwargs)

    def _log(self):
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _seed_page(self, profile, origin):
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({profile: {"origin": origin, "page_url": origin + "/"}}, fh)

    # ── 注册与能力 ────────────────────────────────────────

    def test_builtin_registration_and_capabilities(self):
        entry = resolve_adapter("safarier")
        self.assertEqual(entry.source, "builtin")
        self.assertIs(entry.cls, SafarierAdapter)
        caps = SafarierAdapter.capabilities
        self.assertTrue(caps.manages_cookies)
        self.assertTrue(caps.manages_redirects)
        self.assertFalse(caps.supports_verify)
        self.assertFalse(caps.supports_proxies)
        self.assertFalse(caps.native_async)

    def test_required_profile_config(self):
        with self.assertRaises(UnsupportedOptionError):
            Client(backend="safarier")
        with self.assertRaises(UnsupportedOptionError):
            self._client(safarier_navigate="bad")
        with self.assertRaises(UnsupportedOptionError):
            self._client(safarier_binary=[])

    # ── 基础请求与同源导航 ────────────────────────────────

    def test_get_navigates_origin_once_and_caches(self):
        c = self._client(headers={"X-Test": "1"})
        try:
            resp = c.get("http://example.com/echo?x=1")
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.ok)
            body = resp.json()
            self.assertEqual(body["method"], "GET")
            self.assertEqual(body["url"], "http://example.com/echo?x=1")
            # 受浏览器禁止的请求头在 adapter 中被剔除
            echoed = {k.lower(): v for k, v in body["headers"].items()}
            self.assertEqual(echoed.get("x-test"), "1")
            self.assertNotIn("host", echoed)
            self.assertNotIn("content-length", echoed)
            self.assertNotIn("connection", echoed)
            # 响应头/状态/文本
            self.assertEqual(resp.headers.get("x-fake"), "1")
            # manages_cookies：响应 Set-Cookie 不进入 CookieStore/Response.cookies
            self.assertEqual(resp.cookies.get_dict(), {})
            self.assertEqual(c.cookies.get_dict(), {})

            # 第二次同源请求不再 open
            c.get("http://example.com/echo?y=2")
            opens_before = [e for e in self._log() if e["cmd"] == "open"]
            self.assertEqual(len(opens_before), 1)
            self.assertEqual(opens_before[0]["url"], "http://example.com/")
            self.assertEqual(opens_before[0]["profile"], "Test Space")

            # 换 origin 会重新导航
            c.get("http://other.test/echo")
            opens_after = [e for e in self._log() if e["cmd"] == "open"]
            self.assertEqual(len(opens_after), 2)
            self.assertEqual(opens_after[1]["url"], "http://other.test/")
        finally:
            c.close()

    def test_client_cookies_are_not_injected(self):
        c = self._client()
        c.cookies.set("should_not_send", "1", domain="example.com")
        try:
            resp = c.get("http://example.com/echo")
            echoed = {k.lower(): v for k, v in resp.json()["headers"].items()}
            self.assertNotIn("cookie", echoed)
        finally:
            c.close()

    def test_post_json_and_binary_body(self):
        c = self._client()
        try:
            resp = c.post("http://example.com/echo", json={"a": 1})
            body = resp.json()
            self.assertEqual(body["method"], "POST")
            self.assertEqual(body["body"], '{"a": 1}')
            echoed = {k.lower(): v for k, v in body["headers"].items()}
            self.assertEqual(echoed.get("content-type"), "application/json")

            raw = bytes([0, 1, 2, 255, 254])
            resp2 = c.post("http://example.com/echo", data=raw)
            self.assertEqual(resp2.json()["bodyBase64"], base64.b64encode(raw).decode("ascii"))

            # GET 携带 body 会被浏览器 fetch 拒绝，adapter 主动丢弃
            c.get("http://example.com/echo", data="ignored-body")
            last_slow = [e for e in self._log() if e["cmd"] == "eval_detail"][-1]
            self.assertEqual(last_slow["method"], "GET")
            self.assertEqual(last_slow["bodyBase64"], "")
        finally:
            c.close()

    def test_binary_and_status_responses(self):
        c = self._client()
        try:
            resp = c.get("http://example.com/binary")
            self.assertEqual(resp.content, bytes([0, 1, 2, 255, 254]))

            resp404 = c.get("http://example.com/status", params={"code": "404"})
            self.assertEqual(resp404.status_code, 404)
            self.assertFalse(resp404.ok)
            self.assertEqual(resp404.text, "status-body")
            with self.assertRaises(HTTPStatusError):
                resp404.raise_for_status()
        finally:
            c.close()

    def test_redirects_managed_by_browser(self):
        c = self._client()
        try:
            resp = c.get("http://example.com/skip-redirect")
            # manages_redirects：核心不跟随，响应原样返回
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.history, ())
            evals = [e for e in self._log() if e["cmd"] == "eval_detail"]
            self.assertEqual(len(evals), 1)

            with self.assertRaises(UnsupportedOptionError):
                c.get("http://example.com/echo", allow_redirects=False)
        finally:
            c.close()

    def test_cookies_and_impersonate_validation(self):
        c = self._client()
        try:
            with self.assertRaises(UnsupportedOptionError):
                c.get("http://example.com/echo", cookies={"a": "1"})
            with self.assertRaises(UnsupportedOptionError):
                c.get("http://example.com/echo", headers={"Cookie": "a=1"})
            with self.assertRaises(ImpersonateNotSupportedError):
                c.get("http://example.com/echo", impersonate="chrome131")
        finally:
            c.close()

        with self.assertRaises(UnsupportedOptionError):
            self._client(verify=False)
        with self.assertRaises(UnsupportedOptionError):
            self._client(proxies={"http": "http://127.0.0.1:8888"})

    # ── 错误处理 ─────────────────────────────────────────

    def test_cli_errors_propagate(self):
        c = Client(
            backend="safarier",
            profile="no-such-profile",
            safarier_binary=self.binary,
        )
        try:
            with self.assertRaises(UniReqError) as ctx:
                c.get("http://example.com/echo")
            self.assertIn("no-such-profile", str(ctx.exception))
        finally:
            c.close()

    def test_cli_failure_and_bad_json(self):
        c = self._client()
        try:
            os.environ["FAKE_SAFARIER_FAIL"] = "1"
            with self.assertRaises(UniReqError) as ctx:
                c.get("http://example.com/echo")
            self.assertIn("boom", str(ctx.exception))
            os.environ.pop("FAKE_SAFARIER_FAIL", None)

            os.environ["FAKE_SAFARIER_BAD_JSON"] = "1"
            with self.assertRaises(UniReqError) as ctx2:
                c.get("http://example.com/echo")
            self.assertIn("JSON", str(ctx2.exception))
            os.environ.pop("FAKE_SAFARIER_BAD_JSON", None)

            # 恢复后仍可正常请求
            resp = c.get("http://example.com/echo")
            self.assertEqual(resp.status_code, 200)
        finally:
            c.close()

    def test_navigate_none_requires_seeded_page_and_cors_error(self):
        # navigate="none" 且页面未打开 → fake CLI 模拟 CORS/页面不匹配失败
        c = self._client(safarier_navigate="none")
        try:
            with self.assertRaises(UniReqError) as ctx:
                c.get("http://example.com/echo")
            self.assertIn("CORS", str(ctx.exception))
            self.assertEqual([e for e in self._log() if e["cmd"] == "open"], [])
        finally:
            c.close()

        # 预先把页面导航到目标 origin 后即可正常工作
        self._seed_page("Test Space", "http://example.com")
        c2 = self._client(safarier_navigate="none")
        try:
            resp = c2.get("http://example.com/echo")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual([e for e in self._log() if e["cmd"] == "open"], [])
        finally:
            c2.close()

    # ── 并发与异步 ───────────────────────────────────────

    def test_same_profile_commands_serialized(self):
        c = self._client()
        errors: list[Exception] = []

        def worker() -> None:
            try:
                c.get("http://example.com/slow", params={"ms": "50"})
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        try:
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(errors, [])
            cmds = [e["cmd"] for e in self._log()]
            # 同一 profile 的 open+eval 序列被串行化：open, eval, eval_detail 成组出现
            self.assertEqual(cmds, ["open", "eval", "eval_detail", "open", "eval", "eval_detail"])
        finally:
            c.close()

    def test_async_client_offload(self):
        async def main():
            async with AsyncClient(
                backend="safarier",
                profile="Test Space",
                safarier_binary=self.binary,
            ) as c:
                resp = await c.get("http://example.com/echo")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["method"], "GET")

        asyncio.run(main())


if __name__ == "__main__":
    unittest.main()

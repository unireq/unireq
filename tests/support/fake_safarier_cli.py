#!/usr/bin/env python
"""Fake Safarier CLI for cross-platform adapter tests.

模拟 `Safarier agent open/eval`：
- open <profile> <url> --background：记录/更新该 profile 当前页面 origin（模拟浏览器导航）；
- eval <profile> <script>：从脚本中解析出 __sfrReq JSON，校验同源后返回 evalResultJSON；
- 通过环境变量控制日志/状态文件路径与故障注入。
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from urllib.parse import parse_qs, urlsplit

LOG_PATH = os.environ.get("FAKE_SAFARIER_LOG")
STATE_PATH = os.environ.get("FAKE_SAFARIER_STATE")


def _log(entry: dict) -> None:
    if not LOG_PATH:
        return
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _load_state() -> dict:
    if STATE_PATH and os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {}
    return {}


def _save_state(state: dict) -> None:
    if STATE_PATH:
        with open(STATE_PATH, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _fail(message: str, code: int = 1) -> None:
    sys.stderr.write(message + "\n")
    sys.exit(code)


def _extract_payload(script: str) -> dict:
    marker = "const __sfrReq = "
    idx = script.find(marker)
    if idx < 0:
        _fail("fake cli: missing __sfrReq marker")
    line = script[idx + len(marker) :].split("\n", 1)[0].strip()
    if line.endswith(";"):
        line = line[:-1]
    try:
        return json.loads(line)
    except Exception as exc:  # pragma: no cover
        _fail(f"fake cli: bad payload: {exc}")


def _handle_open(args: list[str]) -> None:
    if len(args) < 2:
        _fail("usage: agent open <profile> <url>")
    profile, url = args[0], args[1]
    _log({"cmd": "open", "profile": profile, "url": url})
    if profile == "no-such-profile":
        _fail("profile not found: no-such-profile")
    state = _load_state()
    state.setdefault(profile, {})["origin"] = _origin(url)
    state[profile]["page_url"] = url
    _save_state(state)
    sys.stdout.write(f"opened {url}\n")


def _handle_eval(args: list[str]) -> None:
    if len(args) < 2:
        _fail("usage: agent eval <profile> <script>")
    profile, script = args[0], args[1]
    _log({"cmd": "eval", "profile": profile, "script": script[:160]})
    if profile == "no-such-profile":
        _fail("profile not found: no-such-profile")

    if os.environ.get("FAKE_SAFARIER_BAD_JSON"):
        sys.stdout.write("not-json-output\n")
        return

    payload = _extract_payload(script)
    state = _load_state()
    page_origin = state.get(profile, {}).get("origin")
    url = str(payload.get("url", ""))
    if page_origin is None or page_origin != _origin(url):
        _fail("TypeError: Load failed (CORS / page origin mismatch)")

    method = str(payload.get("method", "GET")).upper()
    headers = payload.get("headers", {}) or {}
    body_b64 = payload.get("bodyBase64", "") or ""
    try:
        body = base64.b64decode(body_b64) if body_b64 else b""
    except Exception:
        body = b""
    _log(
        {
            "cmd": "eval_detail",
            "profile": profile,
            "method": method,
            "url": url,
            "headers": headers,
            "bodyBase64": body_b64,
        }
    )

    parsed = urlsplit(url)
    path = parsed.path or "/"
    query = {k: v[0] for k, v in parse_qs(parsed.query).items()}

    status = 200
    status_text = "OK"
    resp_url = url
    resp_headers = [
        ["content-type", "application/json"],
        ["x-fake", "1"],
        ["set-cookie", "hidden=1; Path=/"],
    ]
    content = b""
    if path.endswith("/echo"):
        data = {
            "method": method,
            "url": url,
            "headers": headers,
            "body": body.decode("utf-8", errors="replace"),
            "bodyBase64": base64.b64encode(body).decode("ascii"),
        }
        content = json.dumps(data, ensure_ascii=False).encode("utf-8")
    elif path.endswith("/status"):
        try:
            status = int(query.get("code", "200"))
        except ValueError:
            status = 500
        resp_headers = [["content-type", "text/plain"]]
        content = b"status-body"
    elif path.endswith("/skip-redirect"):
        status = 302
        status_text = "Found"
        resp_headers = [["location", "/echo"]]
        content = b"redirect"
    elif path.endswith("/binary"):
        resp_headers = [["content-type", "application/octet-stream"]]
        content = bytes([0, 1, 2, 255, 254])
    elif path.endswith("/slow"):
        try:
            time.sleep(int(query.get("ms", "10")) / 1000.0)
        except ValueError:
            pass
        resp_headers = [["content-type", "text/plain"]]
        content = b"slow-done"
    else:
        status = 404
        status_text = "Not Found"
        resp_headers = [["content-type", "text/plain"]]
        content = b"not found"

    result = {
        "status": status,
        "statusText": status_text,
        "url": resp_url,
        "headers": resp_headers,
        "bodyBase64": base64.b64encode(content).decode("ascii"),
    }
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))


def main() -> None:
    if os.environ.get("FAKE_SAFARIER_FAIL"):
        _fail("boom: simulated Safarier failure")
    argv = sys.argv[1:]
    if len(argv) < 2 or argv[0] != "agent":
        _fail("usage: fake safarier agent <action> ...")
    action = argv[1]
    rest = argv[2:]
    if action == "open":
        _handle_open(rest)
    elif action == "eval":
        _handle_eval(rest)
    else:
        _fail(f"fake cli: unknown action {action!r}")


if __name__ == "__main__":
    main()

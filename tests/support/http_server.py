"""本地回环 HTTP 测试服务器（stdlib ThreadingHTTPServer，不访问公网）。"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes, headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        has_length = False
        for k, v in headers or []:
            if k.lower() == "content-length":
                has_length = True
            self.send_header(k, v)
        if not has_length:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (ConnectionError, OSError):
                # 客户端超时断开后继续写响应会抛错，测试服务器静默忽略
                pass

    def _handle(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        body = self._read_body()  # 始终保持 HTTP/1.1 连接干净，避免残留 body 污染下一请求

        if path == "/echo":
            payload = {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body.decode("utf-8", errors="replace"),
            }
            data = json.dumps(payload).encode("utf-8")
            self._send(200, data, [("Content-Type", "application/json")])
            return

        if path == "/set-cookies":
            self._send(
                200,
                b"ok",
                [
                    ("Set-Cookie", "a=1; Path=/"),
                    ("Set-Cookie", "b=2; Path=/; HttpOnly"),
                ],
            )
            return

        if path == "/delete-cookie":
            self._send(200, b"deleted", [("Set-Cookie", "a=; Path=/; Max-Age=0")])
            return

        if path == "/redirect":
            status = int(query.get("status", "302"))
            location = query.get("to", "/echo")
            self._send(status, b"redirect", [("Location", location)])
            return

        if path == "/status":
            code = int(query.get("code", "200"))
            self._send(code, b"status-body")
            return

        if path == "/slow":
            ms = int(query.get("ms", "100"))
            time.sleep(ms / 1000.0)
            self._send(200, b"slow-done")
            return

        if path == "/text-gbk":
            data = "中文测试".encode("gbk")
            self._send(200, data, [("Content-Type", "text/plain; charset=gbk")])
            return

        self._send(404, b"not found")

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_HEAD = _handle
    do_OPTIONS = _handle


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # 忽略客户端超时断开引起的噪音
        return


class LocalServer:
    """本地回环 HTTP 服务器上下文管理器。"""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self._server = _QuietServer((host, 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self._server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def __enter__(self) -> LocalServer:
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

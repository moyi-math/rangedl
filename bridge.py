"""RANGEDL 浏览器接管桥：本地 127.0.0.1 HTTP 服务，接收 Chrome 扩展发来的下载请求。

仅监听本机回环地址，接口：
  GET  /ping  -> {"app": "rangedl", "ok": true, "version": 1}
  POST /add   <- {"url": "https://..."}   -> 将 URL 交给 RANGEDL 下载引擎
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

DEFAULT_PORT = 53996


class BridgeServer:
    """把 HTTP 收到的 URL 通过回调交给主程序（回调必须线程安全，例如 queue.put）。"""

    def __init__(self, on_add: Callable[[str], None], port: int = DEFAULT_PORT):
        self.on_add = on_add
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._httpd is not None

    def start(self) -> bool:
        """启动监听；端口被占用等情况返回 False（不抛异常）。"""
        on_add = self.on_add

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 静默
                return

            def _send(self, code: int, payload: dict | None = None) -> None:
                body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_OPTIONS(self) -> None:
                self._send(204)

            def do_GET(self) -> None:
                if self.path.split("?")[0] == "/ping":
                    self._send(200, {"app": "rangedl", "ok": True, "version": 1})
                else:
                    self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:
                if self.path.split("?")[0] != "/add":
                    self._send(404, {"ok": False, "error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length <= 0 or length > 16 * 1024:
                        raise ValueError("bad request length")
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                    url = str(data.get("url", "")).strip()
                    if not (url.startswith("http://") or url.startswith("https://")):
                        raise ValueError("only http/https url is supported")
                except Exception as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                try:
                    on_add(url)
                except Exception as exc:
                    self._send(500, {"ok": False, "error": str(exc)})
                    return
                self._send(200, {"ok": True, "url": url})

        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        except OSError:
            return False
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="rangedl-bridge", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass

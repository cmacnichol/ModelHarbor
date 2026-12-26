"""A stand-in source: an HTTP server on this machine that the real Hugging Face source is
pointed at, so that no test calls Hugging Face."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from huggingface_hub.utils import _http as hub_http

PROXIES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
           "NO_PROXY", "no_proxy")


class StandIn:
    """A server on this machine. `answer` gets the handler of each request; `silent` (the
    default) keeps the connection open and sends nothing until the test ends."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.over = threading.Event()
        self.answer = self.silent
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.paths.append(self.path)
                outer.answer(self)

            do_HEAD = do_GET

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def silent(self, handler: BaseHTTPRequestHandler) -> None:
        self.over.wait(4)
        handler.close_connection = True

    def half(self, handler: BaseHTTPRequestHandler) -> None:
        """The status and headers, then the start of a body that never ends."""
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b"[")
        handler.wfile.flush()
        self.silent(handler)

    @staticmethod
    def send_json(handler: BaseHTTPRequestHandler, body: object, status: int = 200,
                  **headers: str) -> None:
        """`headers`: `Retry_After` is sent as Retry-After."""
        data = json.dumps(body).encode()
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name.replace("_", "-"), value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def close(self) -> None:
        self.over.set()
        self.server.shutdown()
        self.server.server_close()


@contextmanager
def standing_in(monkeypatch) -> Iterator[StandIn]:
    """A StandIn, with no proxy in the environment (set one in the test, before its first
    request), and `huggingface_hub`'s repeats without their pauses."""
    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hub_http, "time",
                        SimpleNamespace(**{**vars(time), "sleep": lambda s: None}))
    hub_http.close_session()   # the client is shared: build it with this test's proxies
    server = StandIn()
    try:
        yield server
    finally:
        hub_http.close_session()
        server.close()

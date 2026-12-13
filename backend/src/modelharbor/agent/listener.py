"""The daemon's ready listener (docs/host-agent.md, "Making a model ready for llama-swap").

`modelharbor-agent run` starts it when `ready_listen` is set in agent.yml, on a loopback
address only. It takes no credential, so it does one thing: ask the service, with the
agent's token, to make an alias ready on the serving tier, and report how that is going.
The caller names an alias and nothing else: never a tier, an assignment or a source. It
reads, copies and removes no file.

    POST /ready  {"alias": "<alias>"}              -> make it ready
    GET  /ready?alias=<alias>[&move=<id>]          -> how it is going

Both answer `{"alias", "ready", "move", "phase", "reason", "progress"}`, or `{"error"}`.
"""

from __future__ import annotations

import json
import logging
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from modelharbor.agent.client import Refused, ServiceClient, Unreachable
from modelharbor.listen import is_loopback

log = logging.getLogger("modelharbor.agent.ready")

MAX_BODY = 1024          # {"alias": ...} and nothing more
# A refused request's unread body is read and dropped before the connection closes, up to
# this much and for at most DRAIN_S: a socket closed with unread data resets the connection,
# and the reset can reach the caller before the answer does.
DRAIN_MAX = 1 << 20
DRAIN_S = 2.0
MAX_ALIAS = 100          # the service's alias column (catalog/limits.py)
FIELDS = ("ready", "move", "phase", "reason", "progress")
# Service answers passed on with their reason; any other status is reported as 502.
PASSED = (403, 404, 409, 422)


class _Handler(BaseHTTPRequestHandler):
    server: ReadyServer
    protocol_version = "HTTP/1.1"
    server_version = "modelharbor-agent"
    sys_version = ""

    def log_message(self, format: str, *args) -> None:  # noqa: A002 (the base's name)
        log.debug("ready listener: " + format, *args)

    def _answer(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True
        self._drain()

    def _unread(self) -> int:
        """Bytes of the request body nobody has read: Content-Length minus what was read."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return 0
        return max(0, length - getattr(self, "_body_read", 0))

    def _drain(self) -> None:
        """Read and drop the rest of the request body after the answer is sent, so closing
        the connection does not reset it (Windows, and any system, sends a reset when a
        socket closes with unread data, and the caller may then lose the answer). The
        answer goes out first, with this side shut for sending, and the reading is
        bounded by DRAIN_MAX bytes and DRAIN_S seconds in all: each read waits at most
        what is left of that time and makes at most one call on the socket (read1), so a
        caller trickling bytes cannot hold the thread longer. A larger or slower body
        may still see a reset."""
        left = min(self._unread(), DRAIN_MAX)
        if left <= 0:
            return
        deadline = time.monotonic() + DRAIN_S
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            while left > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            pass   # the caller went away or was slow: nothing more to do

    def _local(self) -> bool:
        """A Host header naming this machine: a page in a browser here, reached through a
        name that resolves to loopback (DNS rebinding), is refused."""
        host = (self.headers.get("Host") or "").strip()
        host = host[1:host.find("]")] if host.startswith("[") else host.rsplit(":", 1)[0]
        if is_loopback(host):
            return True
        self._answer(403, {"error": "only callers on this machine, by a loopback address"})
        return False

    def _alias(self, value: object) -> str | None:
        if isinstance(value, str) and 0 < len(value) <= MAX_ALIAS and value.strip() == value:
            return value
        return None

    def _forward(self, alias: str, call) -> None:
        try:
            out = call()
        except Refused as e:
            if e.status in PASSED:
                self._answer(e.status, {"error": e.detail})
            else:  # the token refused, the service failing: no detail of the service's
                self._answer(502, {"error": f"the service answered {e.status}"})
            return
        except Unreachable as e:
            self._answer(502, {"error": f"the service is not reachable ({e})"})
            return
        self._answer(200, {"alias": alias} | {k: out.get(k) for k in FIELDS})

    def do_POST(self) -> None:  # noqa: N802 (http.server's name)
        self._body_read = 0
        if not self._local():
            return
        if urlsplit(self.path).path != "/ready":
            self._answer(404, {"error": "only /ready is served here"})
            return
        # JSON only: a browser cannot send it across origins without a preflight, which is
        # never answered here.
        if self.headers.get_content_type() != "application/json":
            self._answer(415, {"error": "the body must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            self._answer(400, {"error": f"the body must be JSON of at most {MAX_BODY} bytes"})
            return
        raw = self.rfile.read(length)
        self._body_read = len(raw)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"alias"}:
            self._answer(400, {"error": 'the body must be {"alias": "<alias>"} and nothing '
                                        "else"})
            return
        alias = self._alias(body["alias"])
        if alias is None:
            self._answer(400, {"error": "alias must be a non-empty string"})
            return
        self._forward(alias, lambda: self.server.client.ready(alias))

    def do_GET(self) -> None:  # noqa: N802
        if not self._local():
            return
        url = urlsplit(self.path)
        if url.path != "/ready":
            self._answer(404, {"error": "only /ready is served here"})
            return
        query = parse_qs(url.query)
        if set(query) - {"alias", "move"} or any(len(v) != 1 for v in query.values()):
            self._answer(400, {"error": "ask with alias and, optionally, move"})
            return
        alias = self._alias(query.get("alias", [""])[0])
        move_text = query.get("move", [None])[0]
        if alias is None or (move_text is not None and not move_text.isdigit()):
            self._answer(400, {"error": "alias must be a non-empty string, move a number"})
            return
        move = int(move_text) if move_text is not None else None
        self._forward(alias, lambda: self.server.client.ready_status(alias, move))

    def _refuse(self) -> None:
        self._answer(405, {"error": "only GET and POST /ready"})

    do_PUT = do_DELETE = do_PATCH = do_HEAD = _refuse  # noqa: N815


class ReadyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], client: ServiceClient):
        self.client = client
        if ":" in address[0]:
            import socket
            self.address_family = socket.AF_INET6
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind asks socket.getfqdn() for the address, a reverse DNS lookup
        # that can take many seconds (seen on macOS); the name is never used here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), \
            int(self.server_address[1])


class ReadyListener:
    """The listener on its own thread. `port` is the bound port (useful with port 0)."""

    def __init__(self, address: tuple[str, int], client: ServiceClient):
        self.server = ReadyServer(address, client)
        self.port: int = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever,
                                        name="modelharbor-agent-ready", daemon=True)

    def start(self) -> ReadyListener:
        self._thread.start()
        log.info("ready listener on %s:%s", self.server.server_address[0], self.port)
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)

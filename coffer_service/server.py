"""The HTTP layer and the program: the standard library's threaded server around `App`.

    python3 -m coffer_service SETTINGS.json

What it promises:
- Every answer, errors included, is JSON and carries `Cache-Control: no-store`; no answer carries a CORS header
  (design.md §5). Errors are `{"error": "<code>", "message": "<text>"}`, also for a request the standard library
  cannot parse.
- Each connection serves one request and is closed. A client that sends nothing for TIMEOUT seconds is dropped.
  At most `max_connections` requests are served at once; a connection beyond that gets 503 at once.
- One log line per request: method, route, status, the token's id and label, duration (§8). Never a token, a
  body or a connection string.
- SIGTERM (or SIGINT) stops it gracefully: it stops accepting, lets the requests it has accepted finish (for up to
  GRACE seconds), closes the database pool and exits 0.
"""
from __future__ import annotations

import json
import logging
import signal
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, List, Optional

from .app import App, Request, Response, Trace
from .settings import Settings, SettingsError, load

log = logging.getLogger("coffer")
TIMEOUT = 20.0
GRACE = 30.0


def log_line(method: Optional[str], trace: Trace, status: int, started: float) -> None:
    token = trace.token_id or "-"
    label = json.dumps(trace.label, ensure_ascii=False) if trace.label is not None else "-"
    refused = f" refused={json.dumps(trace.refused)}" if trace.refused else ""
    method = method if method and method.isalpha() and len(method) <= 16 else "-"
    log.info("%s %s %d token=%s label=%s%s %dms", method, trace.route, status, token, label, refused,
             int((time.monotonic() - started) * 1000))


def encode(response: Response) -> bytes:
    return json.dumps(response.body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "coffer"
    sys_version = ""
    timeout = TIMEOUT
    server: "Server"

    def __getattr__(self, name: str) -> Any:
        # Every method goes through the router, so an unexpected one gets 404 or 405 like any other, instead of
        # the standard library's 501.
        if name.startswith("do_"):
            return self._serve
        raise AttributeError(name)

    def log_message(self, format: str, *args: Any) -> None:
        pass  # the request's log line is written by _serve and send_error

    def _serve(self) -> None:
        started = time.monotonic()
        path, _, query = self.path.partition("?")
        response, trace = self.server.app.handle(Request(self.command, path, query, self.headers))
        self._send(response)
        log_line(self.command, trace, response.status, started)

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        """The standard library calls this for a request it cannot parse (a bad request line, headers too long, an
        unsupported HTTP version). The answer keeps the service's error shape."""
        started = time.monotonic()
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "Error"
        self.close_connection = True
        self._send(Response(code, {"error": phrase.lower().replace(" ", "_").replace("-", "_"),
                                   "message": "the request could not be read"}))
        log_line(None, Trace(), code, started)

    def _send(self, response: Response) -> None:
        payload = encode(response)
        if self.request_version == "HTTP/0.9":
            # The standard library writes no status line and no headers for an HTTP/0.9 request (and treats an
            # unreadable request line as one); every answer here carries its headers.
            self.request_version = "HTTP/1.0"
        try:
            self.send_response(response.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
        except OSError:
            pass  # the client went away


BUSY = Response(503, {"error": "busy", "message": "the service is serving as many requests as it can; try again"},
                {"Retry-After": "1"})


class Server(ThreadingHTTPServer):
    """A threaded HTTP server that serves at most `max_connections` requests at once."""

    daemon_threads = True      # stop() waits for requests itself, through the slots
    block_on_close = False
    request_queue_size = 64

    def __init__(self, settings: Settings, app: App):
        self.app = app
        self.max_connections = settings.max_connections
        self.slots = threading.BoundedSemaphore(settings.max_connections)
        super().__init__((settings.listen_address, settings.listen_port), Handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self._refuse(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def _refuse(self, request: Any) -> None:
        started = time.monotonic()
        payload = encode(BUSY)
        head = ("HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nCache-Control: no-store\r\nRetry-After: 1\r\n"
                "Connection: close\r\n\r\n").encode("ascii")
        try:
            request.sendall(head + payload)
        except OSError:
            pass
        self.shutdown_request(request)
        log_line(None, Trace(), 503, started)

    def finish(self, grace: float = GRACE) -> bool:
        """After serve_forever has returned: close the listening socket and wait until every accepted request has
        been answered, for up to `grace` seconds. True when they all were."""
        self.server_close()
        deadline = time.monotonic() + grace
        taken = 0
        while taken < self.max_connections:
            if not self.slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                break
            taken += 1
        for _ in range(taken):
            self.slots.release()
        return taken == self.max_connections


def open_pool(settings: Settings) -> Any:
    """The database pool, opening in the background: the service starts even when the database is down, and the
    health check says so."""
    import psycopg_pool
    pool = psycopg_pool.ConnectionPool(
        settings.database, min_size=1, max_size=settings.pool_size, timeout=5, open=False,
        check=psycopg_pool.ConnectionPool.check_connection,   # a connection a database restart broke is replaced
        kwargs={"autocommit": True, "connect_timeout": 5,
                "options": "-c timezone=UTC -c statement_timeout=10000 -c idle_in_transaction_session_timeout=15000"})
    pool.open(wait=False)
    return pool


def build(settings: Settings) -> Server:
    """The server for `settings`, its app holding a pool that is opening; it serves nothing until serve_forever."""
    pool = open_pool(settings)
    try:
        return Server(settings, App(settings, pool))
    except BaseException:
        pool.close()
        raise


def main(argv: List[str]) -> int:
    if len(argv) != 2 or argv[1].startswith("-"):
        print("usage: python3 -m coffer_service SETTINGS.json", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = load(argv[1])
    except SettingsError as e:
        print(f"settings refused: {e}", file=sys.stderr)
        return 2
    try:
        server = build(settings)
    except OSError as e:
        print(f"cannot listen on {settings.listen_address}:{settings.listen_port}: {e.strerror}", file=sys.stderr)
        return 1

    def stop(signum: int, frame: Any) -> None:
        log.info("stopping (signal %d)", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()   # shutdown() waits for serve_forever

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    host, port = server.server_address[:2]
    log.info("listening on %s:%d, %s", host, port, "serving admin" if settings.serves_admin else "not serving admin")
    try:
        server.serve_forever()
    finally:
        finished = server.finish()
        server.app.pool.close()
    if finished:
        log.info("stopped")
    else:
        log.warning("stopped with requests still running after %d seconds", GRACE)
    return 0

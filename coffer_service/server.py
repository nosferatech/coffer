"""The HTTP layer and the program: the standard library's HTTP server around `App`, one thread per request.

    python3 -m coffer_service SETTINGS.json

What it promises:
- Every answer, errors included, is JSON and carries `Cache-Control: no-store`; no answer carries a CORS header
  (design.md §5). Errors are `{"error": "<code>", "message": "<text>"}`, also for a request the standard library
  cannot parse.
- Each connection serves one request and is then closed.
- At most `max_connections` requests are served at once; a connection beyond that gets 503 `busy` at once.
- A request must arrive whole within `request_deadline` seconds of the connection, however slowly its bytes come;
  otherwise it gets 408 `request_timeout`. A client that sends nothing for `read_timeout` seconds gets the same.
- Before a connection is closed, the server stops sending and reads away what the client is still sending (a
  bounded amount, for a bounded time), so a client that sent more than was read still gets the whole answer. The
  exception is the 503 `busy` answer: the accepting thread does not wait, so it reads only what has already
  arrived, and a client still sending a body then may lose that answer to a reset.
- A client that resets the connection while sending its request costs one ordinary log line (status `reset`).
- One log line per request: method, route, status, the token's id and label, duration (§8). Never a token, a
  body or a connection string. The line is written before the answer is sent, so a client that has its answer
  knows the line is in the log (the duration does not include sending the answer).
- SIGTERM (or SIGINT) stops it gracefully: it stops accepting, lets the requests it has accepted finish (for up to
  GRACE seconds), closes the database pool and exits 0.
"""
from __future__ import annotations

import io
import json
import logging
import signal
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, List, Optional

from .app import App, Request, Response, Trace
from .errors import ApiError
from .store import RawJson
from .settings import Settings, SettingsError, load

log = logging.getLogger("coffer")
READ_TIMEOUT = 20.0       # seconds one read may wait for the client
REQUEST_DEADLINE = 30.0   # seconds the whole request may take to arrive
DRAIN_SECONDS = 2.0       # how long a closing connection reads away what the client still sends
GRACE = 30.0
START_WAIT = 30.0         # seconds the start waits for the database, to check the login's rights


def log_line(method: Optional[str], trace: Trace, status: "int | str", started: float) -> None:
    token = trace.token_id or "-"
    label = json.dumps(trace.label, ensure_ascii=False) if trace.label is not None else "-"
    refused = f" refused={json.dumps(trace.refused)}" if trace.refused else ""
    method = method if method and method.isalpha() and len(method) <= 16 else "-"
    log.info("%s %s %s token=%s label=%s%s %dms", method, trace.route, status, token, label, refused,
             int((time.monotonic() - started) * 1000))


def _dumps(value: Any) -> str:
    """JSON text of an answer's body. A RawJson (a document's body as Postgres returned it) goes in as it is."""
    if isinstance(value, RawJson):
        return value.text
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(k), ensure_ascii=False) + ":" + _dumps(v) for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_dumps(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def encode(response: Response) -> bytes:
    return _dumps(response.body).encode("utf-8")


def read_away(sock: socket.socket, max_bytes: int, seconds: float) -> None:
    """Read and drop what the peer sends, until it closes, `max_bytes` have come, or `seconds` have passed.
    With `seconds` 0 it takes only what has already arrived and never waits."""
    until = time.monotonic() + seconds
    while max_bytes > 0:
        sock.settimeout(max(0.0, until - time.monotonic()))
        try:
            chunk = sock.recv(min(65536, max_bytes))
        except OSError:          # nothing more within the time (a timeout, or nothing waiting), or a reset
            return
        if not chunk:
            return
        max_bytes -= len(chunk)


class DeadlineReader(io.RawIOBase):
    """The request's bytes from the socket, with no read waiting past a fixed moment or longer than `per_read`."""

    def __init__(self, sock: socket.socket, until: float, per_read: float):
        self.sock, self.until, self.per_read = sock, until, per_read
        self.timed_out = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        left = self.until - time.monotonic()
        if left <= 0:
            self.timed_out = True
            raise socket.timeout("the request did not arrive in time")
        self.sock.settimeout(min(left, self.per_read))
        try:
            return self.sock.recv_into(buffer)
        except socket.timeout:
            self.timed_out = True
            raise


class Handler(BaseHTTPRequestHandler):
    server_version = "coffer"
    sys_version = ""
    server: "Server"

    def __getattr__(self, name: str) -> Any:
        # Every method goes through the router, so an unexpected one gets 404 or 405 like any other, instead of
        # the standard library's 501.
        if name.startswith("do_"):
            return self._serve
        raise AttributeError(name)

    def setup(self) -> None:
        super().setup()
        self.rfile.close()       # the standard library's reader is replaced by one that keeps the deadline
        self.reader = DeadlineReader(self.connection, time.monotonic() + self.server.request_deadline,
                                     self.server.read_timeout)
        self.rfile = io.BufferedReader(self.reader)
        # What the standard library reads from the request line, for an answer sent before that line has come.
        self.command, self.requestline, self.request_version, self.answered = None, "", "HTTP/1.0", False

    def handle(self) -> None:
        started = time.monotonic()
        try:
            self.handle_one_request()
        except ConnectionError:      # the client reset or closed the connection while sending: one ordinary line
            log_line(self.command, Trace(), "reset", started)
            return
        if self.reader.timed_out and not self.answered:
            self.send_error(HTTPStatus.REQUEST_TIMEOUT)

    def log_message(self, format: str, *args: Any) -> None:
        pass  # the request's log line is written by _serve and send_error

    def _serve(self) -> None:
        started = time.monotonic()
        path, _, query = self.path.partition("?")
        response, trace = self.server.app.handle(Request(self.command, path, query, self.headers, self.read_body))
        log_line(self.command, trace, response.status, started)     # before the answer: see the module's promises
        self._send(response)

    def read_body(self, n: int) -> bytes:
        """Exactly `n` bytes of the request's body, within the request's deadline: 408 when they do not arrive in
        time, 400 when the client stops sending before `n`."""
        try:
            data = self.rfile.read(n)
        except socket.timeout:
            raise ApiError(408, "request_timeout", "the request did not arrive in time") from None
        except OSError:
            raise ApiError(400, "bad_request", "the body could not be read") from None
        if len(data) < n:
            raise ApiError(400, "bad_request", "the body ended before its Content-Length")
        return data

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        """The standard library calls this for a request it cannot parse (a bad request line, headers too long, an
        unsupported HTTP version), and `handle` for one that did not arrive in time. The answer keeps the
        service's error shape."""
        started = time.monotonic()
        try:
            name = HTTPStatus(code).phrase.lower().replace(" ", "_").replace("-", "_")
        except ValueError:
            name = "bad_request"
        text = ("the request did not arrive in time" if code == HTTPStatus.REQUEST_TIMEOUT
                else "the request could not be read")
        self.close_connection = True
        log_line(None, Trace(), code, started)
        self._send(Response(code, {"error": name, "message": text}))

    def _send(self, response: Response) -> None:
        body = encode(response)
        headers = {"Content-Type": "application/json", "Content-Length": str(len(body)),
                   "Cache-Control": "no-store", "Connection": "close", **response.headers}
        # The standard library would write neither a status line nor headers for an HTTP/0.9 request, and treats
        # an unreadable request line as one; every answer here has both.
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.answered = True
        try:
            self.connection.settimeout(self.server.read_timeout)    # the reader may have left a short timeout
            self.send_response(response.status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass  # nobody is left to read the answer; the log line still records it


BUSY = Response(503, {"error": "busy", "message": "the service is serving as many requests as it can; try again"},
                {"Retry-After": "1"})


class Server(HTTPServer):
    """The HTTP server: each accepted connection is served on a thread of its own while a slot is free (at most
    `max_connections`); a connection that finds none is answered 503 by the accepting thread and closed."""

    request_queue_size = 64

    def __init__(self, settings: Settings, app: App):
        self.app = app
        self.max_connections = settings.max_connections
        self.slots = threading.BoundedSemaphore(settings.max_connections)
        self.read_timeout = READ_TIMEOUT
        self.request_deadline = REQUEST_DEADLINE
        self.drain_bytes = settings.max_restore_bytes + 65536
        super().__init__((settings.listen_address, settings.listen_port), Handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.refuse(request)
            return
        worker = threading.Thread(target=self.serve_in_slot, args=(request, client_address), daemon=True)
        try:
            worker.start()
        except BaseException:
            self.slots.release()
            self.shutdown_request(request)
            raise

    def serve_in_slot(self, request: Any, client_address: Any) -> None:
        """Runs on the request's own thread, which holds one slot until the connection is closed."""
        try:
            self.finish_request(request, client_address)
        except Exception:
            log.error("the connection failed", exc_info=True)
        finally:
            self.close(request, wait=DRAIN_SECONDS)
            self.slots.release()

    def refuse(self, request: Any) -> None:
        """Answer 503 `busy` on the accepting thread, without waiting for anything the client sends."""
        log_line(None, Trace(), 503, time.monotonic())
        body = encode(BUSY)
        lines = ["HTTP/1.0 503 Service Unavailable", "Content-Type: application/json",
                 f"Content-Length: {len(body)}", "Cache-Control: no-store", "Retry-After: 1", "Connection: close"]
        try:
            request.settimeout(0.5)
            request.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body)
        except OSError:
            pass
        self.close(request, wait=0.0)

    def close(self, request: Any, wait: float) -> None:
        """Stop sending, read away what the client still sends (for up to `wait` seconds), and close. Closing with
        unread bytes would reset the connection, which can destroy an answer the client has not read yet."""
        try:
            request.shutdown(socket.SHUT_WR)
            read_away(request, self.drain_bytes, wait)
        except OSError:
            pass
        request.close()

    def shutdown_request(self, request: Any) -> None:
        self.close(request, wait=0.0)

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


def prepare_session(conn: Any) -> None:
    """Every pooled connection reads Coffer's tables from the schema public only (pg_temp last, so a temporary table
    cannot stand in for one, and no schema named like the login is searched), talks UTF-8, ends a statement that
    runs too long, and ends a transaction left open."""
    conn.execute("set search_path = public, pg_temp")
    conn.execute("set client_encoding = 'UTF8'")
    conn.execute("set statement_timeout = '10s'")
    conn.execute("set idle_in_transaction_session_timeout = '15s'")


NEEDS_UTF8 = ("the database's encoding is {}; Coffer needs UTF8 (design.md section 8). Create the database with "
              "encoding 'UTF8', for example: create database coffer owner coffer_owner encoding 'UTF8' locale 'C' "
              "template template0")


def encoding_problem(conn: Any) -> Optional[str]:
    """Why the database's encoding will not do, or None when it is UTF8 (§8). In another encoding a document holding
    a character outside it cannot be stored, and in SQL_ASCII text comes back as bytes."""
    encoding = conn.execute("select pg_encoding_to_char(encoding) from pg_database "
                            "where datname = current_database()").fetchone()[0]
    return None if encoding == "UTF8" else NEEDS_UTF8.format(encoding)


def login_problems(conn: Any) -> List[str]:
    """What is wrong with the rights of the connection's login (design.md §7), from the rule the migrations
    installed; empty when nothing is."""
    return [row[0] for row in conn.execute("select public.coffer_login_problems(current_user)").fetchall()]


def open_pool(settings: Settings, timeout: float = 5.0) -> Any:
    """The database pool, opening in the background; `timeout` is how long a request waits for a connection."""
    import psycopg_pool
    pool = psycopg_pool.ConnectionPool(
        settings.database, min_size=1, max_size=settings.pool_size, timeout=timeout, open=False,
        kwargs={"autocommit": True, "connect_timeout": 5}, configure=prepare_session,
        # Test each connection as it is handed out, so one the database dropped (a restart) is replaced first.
        check=psycopg_pool.ConnectionPool.check_connection)
    pool.open(wait=False)
    return pool


def build(settings: Settings, pool_timeout: float = 5.0) -> Server:
    """The server for `settings`, its app holding a pool that is opening; it serves nothing until serve_forever."""
    pool = open_pool(settings, pool_timeout)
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

    # The login's rights are checked before anything is served (design.md §8); the database must answer for that.
    import psycopg
    try:
        with server.app.pool.connection(timeout=START_WAIT) as conn:
            wrong_encoding = encoding_problem(conn)
            problems = login_problems(conn) if wrong_encoding is None else []
    except psycopg.Error as e:
        log.error("cannot check the service login's rights, so not starting: %s", type(e).__name__)
        server.server_close()
        server.app.pool.close()
        return 1
    if wrong_encoding is not None:
        log.error("not starting: %s", wrong_encoding)
        server.server_close()
        server.app.pool.close()
        return 2
    if problems:
        log.error("the service login has rights beyond design.md section 7, so not starting: %s", "; ".join(problems))
        server.server_close()
        server.app.pool.close()
        return 2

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

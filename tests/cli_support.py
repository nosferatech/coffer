"""What the tests of the `coffer` tool share: the tool loaded as a module, a way to run it as a subprocess that scans
everything it writes for secrets, and small stand-in servers for the answers the real service never gives (a
redirect, an answer that is not JSON, one that never comes, a server that echoes the token)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COFFER = os.path.join(ROOT, "bin", "coffer")
WAIT = 60   # seconds; bounds a hang of the tool, never measures speed


def load_tool() -> Any:
    """bin/coffer as a module (it has no .py extension, so it is loaded by its path)."""
    loader = importlib.machinery.SourceFileLoader("coffer_cli", COFFER)
    spec = importlib.util.spec_from_loader("coffer_cli", loader)
    module = importlib.util.module_from_spec(spec)
    # No cached bytecode beside the script: it would be a stray file in bin/, and a cache is judged by size and
    # whole-second time only, which two quick edits of the same size can fool.
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


def clean_environ(**extra: str) -> Dict[str, str]:
    """The test process's environment without anything that would steer the tool (its own variables, proxies)."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("COFFER_") and k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    env.update(extra)
    return env


class Ran:
    """One run of the tool: exit code and both outputs, as bytes and as text."""

    def __init__(self, code: int, stdout: bytes, stderr: bytes):
        self.code, self.stdout_bytes, self.stderr_bytes = code, stdout, stderr
        self.out, self.err = stdout.decode("utf-8"), stderr.decode("utf-8")

    def __repr__(self) -> str:
        return f"Ran(code={self.code}, out={self.out[:2000]!r}, err={self.err[:2000]!r})"


class ToolRunner:
    """Runs the real tool as a subprocess with HOME in a temporary folder (so it reads that folder's config file),
    and fails the test if any secret it knows appears in anything the tool wrote, on any path."""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.home = tempfile.mkdtemp(prefix="coffer-cli-home-")
        test.addCleanup(self._remove_home)
        self.secrets: List[str] = []
        self.allowed_on_stdout: List[str] = []   # a secret the run is meant to print (a newly minted token)

    def _remove_home(self) -> None:
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    @property
    def config_file(self) -> str:
        return os.path.join(self.home, ".config", "coffer", "config")

    def write_config(self, servers: Dict[str, Dict[str, Any]], default: Optional[str] = None,
                     mode: int = 0o600, raw: Optional[str] = None) -> str:
        os.makedirs(os.path.dirname(self.config_file), mode=0o700, exist_ok=True)
        text = raw if raw is not None else json.dumps(
            dict({"servers": servers}, **({"default": default} if default is not None else {})))
        # Made with its final mode before anything is written into it, as the README advises.
        fd = os.open(self.config_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        for server in servers.values():
            if isinstance(server.get("token"), str):
                self.hide(server["token"])
        return self.config_file

    def hide(self, secret: str) -> None:
        if secret not in self.secrets:
            self.secrets.append(secret)

    def run(self, *args: str, env: Optional[Dict[str, str]] = None, stdin: bytes = b"",
            minted: bool = False, echoed: bool = False) -> Ran:
        """Run `coffer ARGS`. With `minted`, standard output must be exactly one newly minted token and a line end,
        which is then hidden like the others. Unless `echoed` (a server that sends the token back), the output must
        not hold "[token]" either: the tool's filter replaced nothing, so the tool itself never tried to print it."""
        keylog = os.path.join(self.home, "tls-keys.log")
        # Every run is asked to log TLS session keys (ssl.create_default_context would): the tool must not.
        environ = clean_environ(HOME=self.home, SSLKEYLOGFILE=keylog)
        environ.update(env or {})
        for key in ("COFFER_TOKEN",):
            if environ.get(key):
                self.hide(environ[key])
        done = subprocess.run([sys.executable, COFFER] + list(args), input=stdin, capture_output=True,
                              env=environ, cwd=self.home, timeout=WAIT)
        ran = Ran(done.returncode, done.stdout, done.stderr)
        self.test.assertFalse(os.path.exists(keylog), f"the tool wrote a TLS key log in {args}")
        everything = done.stdout + done.stderr
        for secret in self.secrets:
            self.test.assertNotIn(secret.encode(), everything, f"a secret appeared in the output of {args}")
        if not echoed:
            self.test.assertNotIn(b"[token]", everything, f"the tool tried to print a token in {args}")
        if minted:
            secret = ran.out[:-1]
            self.test.assertRegex(ran.out, r"\Acoffer_[A-Za-z0-9_-]{43}\n\Z", f"stdout of a mint: {ran!r}")
            self.test.assertNotIn(secret.encode(), done.stderr)
            self.hide(secret)
        return ran


# -- stand-in servers ------------------------------------------------------------------------------------------------

class Recorder:
    """A listening socket that records whether anything connected and what it sent; it answers nothing useful."""

    def __init__(self, test: unittest.TestCase):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.received: List[bytes] = []
        self.connections = 0
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        test.addCleanup(self.close)

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.settimeout(5)
            try:
                self.received.append(conn.recv(65536))
                conn.sendall(b"HTTP/1.1 500 x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                conn.close()

    def close(self) -> None:
        self.sock.close()


Handler = Callable[[BaseHTTPRequestHandler], Tuple[int, Dict[str, str], bytes]]


class FakeServer:
    """A small HTTP server whose every answer comes from `answer(request)`: (status, headers, body). It records each
    request's method, path and headers."""

    def __init__(self, test: unittest.TestCase, answer: Handler, tls: Optional[Tuple[str, str]] = None):
        requests = self.requests = []

        class H(BaseHTTPRequestHandler):
            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                requests.append((self.command, self.path, dict(self.headers), body))
                status, headers, payload = answer(self)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_PUT = do_POST = do_DELETE = _any

            def log_message(self, *a: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        if tls is not None:
            import ssl
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(*tls)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        test.addCleanup(self.stop)

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def json_answer(status: int, value: Any, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
    return status, dict({"Content-Type": "application/json"}, **(headers or {})), json.dumps(value).encode()


class SilentServer:
    """Accepts connections and reads the request, then either never answers (`drip=False`) or sends an answer's
    first line and then one byte of a header every `interval` seconds, for ever. Both hold the tool until its
    timeout; the drip shows the timeout bounds the whole answer, not one read."""

    def __init__(self, test: unittest.TestCase, drip: bool = False, interval: float = 0.2):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.drip, self.interval = drip, interval
        self.conns: List[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()
        test.addCleanup(self.close)

    def _serve(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._hold, args=(conn,), daemon=True).start()

    def _hold(self, conn: socket.socket) -> None:
        try:
            conn.recv(65536)
            if self.drip:
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                while not self.stop.wait(self.interval):
                    conn.sendall(b"a")
            else:
                self.stop.wait(WAIT)
        except OSError:
            pass

    def close(self) -> None:
        self.stop.set()
        self.sock.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass


def self_signed_cert(folder: str, name: str = "localhost") -> Tuple[str, str]:
    """A certificate for `name` and its key, made with the openssl command (present on the CI runners and macOS)."""
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    done = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                           "-days", "2", "-subj", "/CN=" + name, "-addext", "subjectAltName=DNS:" + name],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError("openssl could not make a test certificate: " + done.stderr[-500:])
    return cert, key


def fake_token(fill: str = "x") -> str:
    """A string of a token's form that no store knows (the tests' stand-in servers accept any)."""
    return "coffer_" + (fill * 43)[:43]


def all_text(values: Sequence[Ran]) -> str:
    return "".join(r.out + r.err for r in values)

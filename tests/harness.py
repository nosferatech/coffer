"""The test harness: a throwaway Postgres cluster in a temporary folder, an empty database per test, and the real
service on a free port.

The cluster has two logins besides the superuser, as a deployment does (design.md §7): `coffer_owner` owns the
database and runs the migrations, and `coffer_service` holds exactly the rights of db/grants.sql. The service under
test connects as `coffer_service`. Each test gets its own database, copied from a template that was migrated and
granted once.

The server binaries (initdb, pg_ctl, postgres, psql) come from one install: $PG_BIN, else Homebrew's
postgresql@18, else the newest /usr/lib/postgresql/<version>/bin. Without them, or without psycopg, the tests fail
rather than skip, so that a check that ran nothing cannot pass.
"""
from __future__ import annotations

import atexit
import glob
import http.client
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import psycopg  # noqa: E402  (a missing dependency fails the run)

import migrate  # noqa: E402
from coffer_service import server as server_module, settings as settings_module, tokens  # noqa: E402

# The pool's warnings about a database that does not answer (one test points the service at a closed port).
logging.getLogger("psycopg.pool").setLevel(logging.ERROR)

OWNER, SERVICE = "coffer_owner", "coffer_service"
TEMPLATE = "coffer_template"


def find_pg_bin() -> str:
    candidates = [os.environ.get("PG_BIN", "")]
    for brew in ("/opt/homebrew/opt/postgresql@18/bin", "/usr/local/opt/postgresql@18/bin"):
        candidates.append(os.path.realpath(brew))
    debian = glob.glob("/usr/lib/postgresql/*/bin")
    debian.sort(key=lambda d: int(d.split("/")[-2]) if d.split("/")[-2].isdigit() else 0, reverse=True)
    candidates += debian
    for d in candidates:
        if d and all(os.path.exists(os.path.join(d, b)) for b in ("initdb", "pg_ctl", "postgres", "psql")):
            return d
    raise RuntimeError("the Postgres server binaries were not found: set PG_BIN to a folder holding initdb, "
                       "pg_ctl, postgres and psql, or install Homebrew's postgresql@18 or Debian's postgresql")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PREFIX = "coffer-test-pg-"


def remove_orphans(pg_bin: str) -> None:
    """Stop and remove the clusters of earlier runs whose process has died. A run killed outright (SIGKILL, a
    timeout's kill) cannot clean up after itself, so the next run does; each cluster's folder names its run's pid."""
    for folder in glob.glob(os.path.join(tempfile.gettempdir(), PREFIX + "*")):
        try:
            with open(os.path.join(folder, "owner.pid")) as f:
                pid = int(f.read())
        except (OSError, ValueError):
            continue                 # not one of ours, or still being made: leave it alone
        try:
            os.kill(pid, 0)
            continue                 # its run is still alive
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        subprocess.run([os.path.join(pg_bin, "pg_ctl"), "-D", os.path.join(folder, "data"), "-m", "immediate",
                        "-w", "stop"], capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)


class Cluster:
    """One Postgres cluster for the whole test run, removed when the run ends: at exit, or on SIGTERM (which
    would otherwise end the process without running exit handlers). A run killed outright leaves it behind for
    the next run's `remove_orphans`."""

    def __init__(self) -> None:
        self.bin = find_pg_bin()
        remove_orphans(self.bin)
        os.environ["PSQL"] = os.path.join(self.bin, "psql")     # for migrate.py and coffer_service.psql
        self.dir = tempfile.mkdtemp(prefix=PREFIX)
        with open(os.path.join(self.dir, "owner.pid"), "w") as f:
            f.write(str(os.getpid()))
        self.data = os.path.join(self.dir, "data")
        atexit.register(self.stop)
        if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
            signal.signal(signal.SIGTERM, self._stop_and_exit)
        self.port = free_port()
        self._run("initdb", "-D", self.data, "-U", "postgres", "--auth=trust", "-E", "UTF8", "--locale=C")
        # A cluster that listens on loopback TCP only, trades durability for speed (it is thrown away), keeps its
        # clock in a zone far from UTC, so that a time that loses its zone on the way shows up wrong, and allows
        # prepared transactions, which one test uses as an attacker would.
        settings = {"port": str(self.port), "listen_addresses": "'127.0.0.1'", "unix_socket_directories": "''",
                    "fsync": "off", "synchronous_commit": "off", "timezone": "'Pacific/Chatham'",
                    "max_prepared_transactions": "10"}
        with open(os.path.join(self.data, "postgresql.conf"), "a") as conf:
            conf.writelines(f"{name} = {value}\n" for name, value in settings.items())
        self._run("pg_ctl", "-D", self.data, "-l", os.path.join(self.dir, "log"), "-w", "start")
        self.sql("postgres", f"create role {OWNER} login")
        self.sql("postgres", f"create role {SERVICE} login")
        self.sql("postgres", f"create database {TEMPLATE} owner {OWNER}")
        migrate.migrate(self.dsn(TEMPLATE, OWNER))
        migrate.grant(self.dsn(TEMPLATE, OWNER), SERVICE)

    def _run(self, binary: str, *args: str) -> None:
        done = subprocess.run([os.path.join(self.bin, binary)] + list(args), capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"{binary} failed: {done.stderr.strip()}")

    def dsn(self, dbname: str, user: str = "postgres") -> str:
        return f"host=127.0.0.1 port={self.port} dbname={dbname} user={user}"

    def sql(self, dbname: str, sql: str, user: str = "postgres") -> List[Tuple[Any, ...]]:
        with psycopg.connect(self.dsn(dbname, user), autocommit=True) as conn:
            cur = conn.execute(sql)
            return cur.fetchall() if cur.description else []

    def _stop_and_exit(self, signum: int, frame: Any) -> None:
        self.stop()
        os._exit(128 + signum)

    def stop(self) -> None:
        subprocess.run([os.path.join(self.bin, "pg_ctl"), "-D", self.data, "-m", "immediate", "-w", "stop"],
                       capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)


_cluster: Optional[Cluster] = None


def cluster() -> Cluster:
    global _cluster
    if _cluster is None:
        _cluster = Cluster()
    return _cluster


class DbTestCase(unittest.TestCase):
    """Each test gets an empty, migrated and granted database of its own."""

    def setUp(self) -> None:
        self.cluster = cluster()
        self.dbname = "t_" + uuid.uuid4().hex[:16]
        self.cluster.sql("postgres", f"create database {self.dbname} template {TEMPLATE} owner {OWNER}")
        self.owner_dsn = self.cluster.dsn(self.dbname, OWNER)
        self.service_dsn = self.cluster.dsn(self.dbname, SERVICE)
        self.super_dsn = self.cluster.dsn(self.dbname, "postgres")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {self.dbname} with (force)")

    def as_owner(self, sql: str, params: Any = None) -> List[Tuple[Any, ...]]:
        return self._sql(self.owner_dsn, sql, params)

    def as_service(self, sql: str, params: Any = None) -> List[Tuple[Any, ...]]:
        return self._sql(self.service_dsn, sql, params)

    @staticmethod
    def _sql(dsn: str, sql: str, params: Any) -> List[Tuple[Any, ...]]:
        with psycopg.connect(dsn, autocommit=True) as conn:
            cur = conn.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def make_token(self, scopes: List[str], label: str = "test token", *, expires_in: Optional[timedelta] = None,
                   minted_by: Optional[str] = None) -> Tuple[str, str]:
        """A token made through the same code as the admin token command, as the service's login; (id, secret).
        `expires_in` is counted from now: tests pass whole days into the past or future, so no test depends on
        how fast it runs."""
        expires = datetime.now(timezone.utc) + expires_in if expires_in is not None else None
        with psycopg.connect(self.service_dsn, autocommit=True) as conn:
            return tokens.create(conn, label, scopes, expires_at=expires, minted_by=minted_by)

    def revoke(self, token_id: str) -> None:
        self.as_service("update tokens set revoked_at = now() where id = %s", (token_id,))


DAY = timedelta(days=1)


class ServiceTestCase(DbTestCase):
    """A running service (in this process, on a free port) against this test's database, as the service login."""

    serves_admin = True
    max_connections = 8
    pool_size = 2
    extra_settings: Dict[str, Any] = {}     # more settings for a test class (the limits, set small)

    def setUp(self) -> None:
        super().setUp()
        self.before_start()
        self.settings = settings_module.parse(dict({
            "database": self.service_dsn, "listen_address": "127.0.0.1", "listen_port": 0,
            "serves_admin": self.serves_admin, "pool_size": self.pool_size,
            "max_connections": self.max_connections}, **self.extra_settings))
        self.server = self.start(self.settings)
        self.port = self.server.server_address[1]

    def before_start(self) -> None:
        """Runs once the test's database exists and before the service connects to it."""

    def start(self, settings: settings_module.Settings, health_timeout: float = 10.0,
              pool_timeout: float = 10.0) -> server_module.Server:
        srv = server_module.build(settings, pool_timeout=pool_timeout)
        srv.app.health_timeout = health_timeout
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def stop() -> None:
            srv.shutdown()
            thread.join()
            srv.finish(grace=10)
            srv.app.pool.close()
        self.addCleanup(stop)
        return srv

    def call(self, method: str, path: str, *, token: Optional[str] = None, headers: Optional[Dict[str, str]] = None,
             port: Optional[int] = None, body: Any = None) -> Tuple[int, Dict[str, str], Any]:
        """(status, headers with lower-case names, parsed JSON body). `body` is bytes, a str, or a value sent as
        JSON; http.client sends its Content-Length."""
        h = dict(headers or {})
        if token is not None:
            h["Authorization"] = "Bearer " + token
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=30)
        try:
            conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
            raw = r.read()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, json.loads(raw) if raw else None
        finally:
            conn.close()


class DocsTestCase(ServiceTestCase):
    """A running service with an admin token, and helpers for the document and collection calls of §5."""

    def setUp(self) -> None:
        super().setUp()
        self.admin_id, self.admin = self.make_token(["admin"], "Operator")

    def create(self, path: str) -> Dict[str, Any]:
        status, _, body = self.call("POST", "/v1/collections", token=self.admin, body={"path": path})
        assert status == 201, (status, body)
        return body

    def drop(self, path: str) -> None:
        status, _, body = self.call("DELETE", "/v1/collections/" + path, token=self.admin)
        assert status == 200, (status, body)

    def put(self, path: str, body: Any, *, token: Optional[str] = None, etag: Optional[str] = None,
            create: bool = False, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], Any]:
        """PUT /v1/docs/<path> with If-Match: "<etag>", or If-None-Match: * when `create`."""
        h = dict(headers or {})
        if etag is not None:
            h["If-Match"] = f'"{etag}"'
        if create:
            h["If-None-Match"] = "*"
        return self.call("PUT", "/v1/docs/" + path, token=token or self.admin, body=body, headers=h)

    def delete(self, path: str, etag: Optional[str], *, token: Optional[str] = None) -> Tuple[int, Dict[str, str], Any]:
        h = {"If-Match": f'"{etag}"'} if etag is not None else {}
        return self.call("DELETE", "/v1/docs/" + path, token=token or self.admin, headers=h)

    def get(self, path: str, *, token: Optional[str] = None) -> Tuple[int, Dict[str, str], Any]:
        return self.call("GET", "/v1/docs/" + path, token=token or self.admin)

    def created(self, path: str, body: Any) -> str:
        """Create the document and return its etag."""
        status, _, answer = self.put(path, body, create=True)
        assert status == 201, (status, answer)
        return answer["etag"]

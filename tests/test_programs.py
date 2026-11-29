"""The two programs run as an operator runs them: the service (`python3 -m coffer_service SETTINGS.json`) and the
admin token command (`python3 -m coffer_service.admin_token`), each in its own process."""
import hashlib
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import uuid
from typing import List

from harness import OWNER, ROOT, SERVICE, ServiceTestCase  # noqa: F401

import psycopg  # noqa: E402

import migrate  # noqa: E402

WAIT = 60  # seconds; bounds a hang, never measures speed


class Process:
    """A program in its own process, its standard error read line by line in the background."""

    def __init__(self, args: List[str]):
        self.proc = subprocess.Popen([sys.executable] + args, cwd=ROOT, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True)
        self.lines: "queue.Queue[str]" = queue.Queue()
        self.seen: List[str] = []
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for line in self.proc.stderr:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def wait_for(self, pattern: str) -> "re.Match":
        while True:
            try:
                line = self.lines.get(timeout=WAIT)
            except queue.Empty:
                raise AssertionError(f"no log line matching {pattern!r} within {WAIT}s; saw {self.seen}") from None
            if line is None:
                raise AssertionError(f"the process ended before a line matching {pattern!r}; saw {self.seen}")
            self.seen.append(line)
            m = re.search(pattern, line)
            if m:
                return m

    def finish(self) -> int:
        code = self.proc.wait(timeout=WAIT)
        while True:
            line = self.lines.get(timeout=WAIT)
            if line is None:
                return code
            self.seen.append(line)

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.reader.join(WAIT)
        self.proc.stderr.close()


def read_all(sock: socket.socket) -> bytes:
    data = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return data
        data += chunk


class ProgramTestCase(ServiceTestCase):
    def settings_file(self, **over) -> str:
        doc = {"database": self.service_dsn, "listen_address": "127.0.0.1", "listen_port": 0, "serves_admin": True}
        doc.update(over)
        fd, path = tempfile.mkstemp(suffix=".json", prefix="coffer-settings-")
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
        self.addCleanup(os.remove, path)
        return path

    def service(self, settings: str) -> Process:
        p = Process(["-m", "coffer_service", settings])
        self.addCleanup(p.kill)
        return p


class ServiceProgramTest(ProgramTestCase):
    def test_it_serves_logs_one_line_per_request_and_stops_gracefully_on_sigterm(self):
        # §8 (the log line) and the promise of a graceful stop: an accepted request is still answered.
        token_id, secret = self.make_token(["read:games"], "Script")
        p = self.service(self.settings_file())
        port = int(p.wait_for(r"listening on 127\.0\.0\.1:(\d+), serving admin").group(1))
        self.assertEqual(self.call("GET", "/v1/whoami", token=secret, port=port)[0], 200)
        p.wait_for(r"GET /v1/whoami 200 token=%s label=\"Script\" \d+ms$" % token_id)

        held = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
        self.addCleanup(held.close)
        held.sendall(b"GET /v1/health HTTP/1.1\r\n")                  # an accepted request, not finished yet
        # Connections are accepted in the order they arrive, so once this one is answered the held one has been
        # accepted too.
        self.assertEqual(self.call("GET", "/v1/health", port=port)[0], 200)
        p.proc.send_signal(signal.SIGTERM)
        p.wait_for(r"stopping \(signal %d\)" % signal.SIGTERM)
        held.sendall(b"Host: localhost\r\n\r\n")
        self.assertTrue(read_all(held).startswith(b"HTTP/1.0 200 "))
        self.assertEqual(p.finish(), 0, p.seen)
        self.assertRegex(p.seen[-1], r"INFO stopped$")
        everything = "\n".join(p.seen)
        self.assertNotIn(secret[len("coffer_"):len("coffer_") + 10], everything)
        self.assertNotIn("dbname", everything)

    def test_settings_with_an_unknown_key_or_a_password_stop_the_start(self):
        # §8: "an unknown key is refused"; "the connection string (without a password ...)".
        for over, message in (({"serve_admin": True}, "unknown setting"),
                              ({"database": f"{self.service_dsn} password=not-a-secret"}, "holds a password")):
            with self.subTest(message=message):
                p = self.service(self.settings_file(**over))
                self.assertEqual(p.finish(), 2)
                self.assertIn(message, "\n".join(p.seen))
                self.assertNotIn("not-a-secret", "\n".join(p.seen))
        # The same file without the fault starts (the refusal is not a refusal of everything).
        p = self.service(self.settings_file())
        p.wait_for(r"listening on")
        p.proc.send_signal(signal.SIGTERM)
        self.assertEqual(p.finish(), 0)


class StartCheckTest(ProgramTestCase):
    """design.md §8: the service checks its own login's rights when it starts, and refuses to start when they are
    wider than §7 allows (the list comes from public.coffer_login_problems, the rule grants.sql uses)."""

    def refused(self, settings: str) -> str:
        p = self.service(settings)
        self.assertEqual(p.finish(), 2, p.seen)
        return "\n".join(p.seen)

    def starts(self, settings: str) -> None:
        p = self.service(settings)
        p.wait_for(r"listening on")
        p.proc.send_signal(signal.SIGTERM)
        self.assertEqual(p.finish(), 0, p.seen)

    def test_a_right_granted_to_public_after_the_grants_stops_the_start(self):
        settings = self.settings_file()
        self.as_owner("grant delete on versions to public")
        try:
            self.assertIn("it holds DELETE on versions", self.refused(settings))
        finally:
            self.as_owner("revoke delete on versions from public")
        self.starts(settings)

    def test_default_privileges_that_reach_the_tables_stop_the_start(self):
        # A database set-up that gives the login every right on tables made later, followed by the migrations
        # that make Coffer's tables, without db/grants.sql afterwards.
        dbname = "p_" + uuid.uuid4().hex[:12]
        self.cluster.sql("postgres", f"create database {dbname} owner {OWNER}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {dbname} with (force)")
        owner = self.cluster.dsn(dbname, OWNER)
        with psycopg.connect(owner, autocommit=True) as conn:
            conn.execute(f"alter default privileges in schema public grant all on tables to {SERVICE}")
        migrate.migrate(owner)
        settings = self.settings_file(database=self.cluster.dsn(dbname, SERVICE))
        self.assertIn("it holds DELETE on tokens", self.refused(settings))
        migrate.grant(owner, SERVICE)
        self.starts(settings)


class AdminTokenCommandTest(ProgramTestCase):
    def run_command(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "coffer_service.admin_token"] + list(args), cwd=ROOT,
                              capture_output=True, text=True, timeout=WAIT)

    def test_it_makes_an_admin_token_and_prints_its_secret_once(self):
        # §3: "The first admin token is created by a command run on the server itself, not through the API."
        done = self.run_command(self.settings_file(), "--label", "Operator")
        self.assertEqual(done.returncode, 0, done.stderr)
        secret = done.stdout.strip()
        self.assertEqual(done.stdout, secret + "\n")                    # the secret, alone on standard output
        self.assertRegex(secret, r"^coffer_[A-Za-z0-9_-]{43}$")
        self.assertNotIn(secret, done.stderr)
        (row,) = self.as_owner("select id, label, scopes, minted_by, expires_at, token_hash from tokens")
        self.assertEqual(row[1:5], ("Operator", ["admin"], None, None))
        self.assertIn(row[0], done.stderr)
        self.assertEqual(bytes(row[5]), hashlib.sha256(secret.encode()).digest())
        status, _, body = self.call("GET", "/v1/whoami", token=secret)
        self.assertEqual((status, body["id"], body["scopes"]), (200, row[0], ["admin"]))

    def test_it_connects_as_the_service_login_from_the_settings_file(self):
        # It needs no wider rights than the service's own: the settings name the service login (harness), and
        # a settings file with a password is refused as the service refuses it.
        self.assertIn(f"user={SERVICE}", self.service_dsn)
        done = self.run_command(self.settings_file(database=self.service_dsn + " password=not-a-secret"),
                                "--label", "Operator")
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("not-a-secret", done.stderr + done.stdout)
        self.assertEqual(self.as_owner("select count(*) from tokens"), [(0,)])

    def test_it_refuses_when_the_login_has_wider_rights(self):
        # The same check as the service's start (design.md §8), so the command cannot run on a login the service
        # would refuse.
        self.as_owner("grant delete on versions to public")
        try:
            done = self.run_command(self.settings_file(), "--label", "Operator")
        finally:
            self.as_owner("revoke delete on versions from public")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("it holds DELETE on versions", done.stderr)
        self.assertEqual((done.stdout, self.as_owner("select count(*) from tokens")), ("", [(0,)]))

    def test_a_bad_label_is_refused(self):
        for label in ("", " Operator", "x" * 201):
            with self.subTest(label=label):
                done = self.run_command(self.settings_file(), "--label", label)
                self.assertEqual(done.returncode, 2)
                self.assertEqual(done.stdout, "")
        self.assertEqual(self.as_owner("select count(*) from tokens"), [(0,)])


class EncodingTest(ProgramTestCase):
    """design.md §8: the database's encoding must be UTF8. In LATIN1 an ordinary document holding a character
    outside it cannot be stored, and in SQL_ASCII the service gets bytes back instead of text; so the service, the
    admin token command and the migrations refuse such a database, saying how to make one that works."""

    def database(self, encoding: str) -> str:
        dbname = "x_" + uuid.uuid4().hex[:12]
        self.cluster.sql("postgres", f"create database {dbname} owner {OWNER} encoding '{encoding}' locale 'C' "
                                     "template template0")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {dbname} with (force)")
        return dbname

    def test_the_service_and_the_admin_token_command_refuse_a_database_that_is_not_utf8(self):
        for encoding in ("LATIN1", "SQL_ASCII"):
            with self.subTest(encoding=encoding):
                settings = self.settings_file(database=self.cluster.dsn(self.database(encoding), SERVICE))
                p = self.service(settings)
                self.assertEqual(p.finish(), 2, p.seen)
                everything = "\n".join(p.seen)
                self.assertIn(f"the database's encoding is {encoding}; Coffer needs UTF8", everything)
                self.assertIn("encoding 'UTF8'", everything)
                done = subprocess.run([sys.executable, "-m", "coffer_service.admin_token", settings, "--label", "Op"],
                                      cwd=ROOT, capture_output=True, text=True, timeout=WAIT)
                self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
                self.assertIn("Coffer needs UTF8", done.stderr)

    def test_the_migrations_refuse_a_database_that_is_not_utf8(self):
        for encoding in ("LATIN1", "SQL_ASCII"):
            with self.subTest(encoding=encoding):
                owner = self.cluster.dsn(self.database(encoding), OWNER)
                with self.assertRaisesRegex(migrate.MigrationError, f"encoding is {encoding}; Coffer needs UTF8"):
                    migrate.migrate(owner)
                with psycopg.connect(owner, autocommit=True) as conn:
                    self.assertEqual(conn.execute("select to_regclass('public.schema_migrations')").fetchone(),
                                     (None,))

    def test_a_utf8_database_passes(self):
        owner = self.cluster.dsn(self.database("UTF8"), OWNER)
        self.assertEqual(migrate.migrate(owner), ["0001_tables.sql", "0002_login_check.sql"])


"""The HTTP service of step 1 (design.md §12): health, whoami, the token check, and the rules every answer follows.
Each test runs the real server on a free port against its own database, connected as the service's login."""
import logging
import socket
import struct
import threading
import time
import unittest
from datetime import datetime

from harness import DAY, SERVICE, ServiceTestCase  # noqa: F401

from coffer_service import settings as settings_module  # noqa: E402


def read_all(sock: socket.socket) -> bytes:
    chunks = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def raw_request(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(data)
        return read_all(s)


class RulesOfEveryAnswerTest(ServiceTestCase):
    """§5: "Errors are {"error": "<code>", "message": "<text>"} ... Every answer carries Cache-Control: no-store.
    The service sends no CORS headers"."""

    def answers(self):
        _, admin = self.make_token(["admin"])
        _, expired = self.make_token(["admin"], expires_in=-DAY)
        origin = {"Origin": "https://pages.example.org"}
        return [
            ("health", self.call("GET", "/v1/health", headers=origin)),
            ("whoami", self.call("GET", "/v1/whoami", token=admin, headers=origin)),
            ("no token", self.call("GET", "/v1/whoami", headers=origin)),
            ("expired token", self.call("GET", "/v1/whoami", token=expired, headers=origin)),
            ("unknown route", self.call("GET", "/v1/nothing", headers=origin)),
            ("wrong method", self.call("POST", "/v1/whoami", headers=origin)),
            ("preflight", self.call("OPTIONS", "/v1/whoami", headers=dict(origin, **{
                "Access-Control-Request-Method": "PUT"}))),
        ]

    def test_every_answer_carries_no_store_and_no_cors_header(self):
        for name, (status, headers, body) in self.answers():
            with self.subTest(name=name, status=status):
                self.assertEqual(headers.get("cache-control"), "no-store")
                self.assertEqual([h for h in headers if h.startswith("access-control-")], [])
                self.assertEqual(headers.get("content-type"), "application/json")

    def test_every_error_has_the_error_shape(self):
        for name, (status, headers, body) in self.answers():
            if status >= 400:
                with self.subTest(name=name, status=status):
                    self.assertEqual(sorted(body), ["error", "message"])
                    self.assertIsInstance(body["error"], str)
                    self.assertIsInstance(body["message"], str)

    def test_an_unknown_route_is_404(self):
        # §5, the order of checks, 1: "the route and method (404, 405)"
        for path in ("/", "/v1", "/v1/", "/v1/whoami/", "/v1/WHOAMI", "/v2/whoami", "/v1/health/x"):
            with self.subTest(path=path):
                status, _, body = self.call("GET", path)
                self.assertEqual((status, body["error"]), (404, "not_found"))
        self.assertEqual(self.call("GET", "/v1/health?x=1")[0], 200)

    def test_a_wrong_method_is_405_with_allow(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "BREW"):
            with self.subTest(method=method):
                status, headers, body = self.call(method, "/v1/whoami")
                self.assertEqual((status, body["error"]), (405, "method_not_allowed"))
                self.assertEqual(headers.get("allow"), "GET")

    def test_the_route_is_checked_before_the_token(self):
        # §5: the route (1) before the token (3): an unknown route without a token is 404, not 401.
        self.assertEqual(self.call("GET", "/v1/nothing")[0], 404)
        self.assertEqual(self.call("DELETE", "/v1/whoami")[0], 405)

    def test_a_request_the_standard_library_cannot_parse_keeps_the_rules(self):
        # The last is an HTTP/0.9 request line, which the standard library would answer without any headers.
        for data in (b"GARBAGE\r\n\r\n", b"GET /v1/health HTTP/9.9\r\n\r\n", b"GET /v1/nothing\r\n\r\n"):
            with self.subTest(data=data):
                answer = raw_request(self.port, data)
                head, _, body = answer.partition(b"\r\n\r\n")
                self.assertTrue(head.startswith(b"HTTP/1.0 "), head[:40])
                self.assertIn(b"\r\nCache-Control: no-store\r\n", head)
                self.assertNotIn(b"Access-Control", head)
                self.assertIn(b'"error"', body)
                self.assertIn(b'"message"', body)


class HealthTest(ServiceTestCase):
    def test_health_answers_200_without_a_token(self):
        # §5: "GET /v1/health | nothing | Answers 200 when the service and database are up"
        self.assertEqual(self.call("GET", "/v1/health")[:3:2], (200, {"status": "ok"}))
        self.assertEqual(self.call("GET", "/v1/health", token="not-a-token")[0], 200)

    def test_health_answers_503_when_the_database_is_down(self):
        # The same service pointed at a port where nothing listens: its database cannot be up.
        from harness import free_port
        down = settings_module.parse({
            "database": f"host=127.0.0.1 port={free_port()} dbname=coffer user={SERVICE}",
            "listen_address": "127.0.0.1", "listen_port": 0, "serves_admin": True})
        server = self.start(down, health_timeout=1.0)
        status, headers, body = self.call("GET", "/v1/health", port=server.server_address[1])
        self.assertEqual((status, body["error"]), (503, "unavailable"))
        self.assertEqual(headers.get("cache-control"), "no-store")


    def test_whoami_answers_503_unavailable_when_the_database_is_down(self):
        # The same code as health, so a client sees one answer for one cause.
        from harness import free_port
        from coffer_service.tokens import new_secret
        down = settings_module.parse({
            "database": f"host=127.0.0.1 port={free_port()} dbname=coffer user={SERVICE}",
            "listen_address": "127.0.0.1", "listen_port": 0, "serves_admin": True})
        server = self.start(down, pool_timeout=1.0)
        status, headers, body = self.call("GET", "/v1/whoami", token=new_secret(), port=server.server_address[1])
        self.assertEqual((status, body["error"]), (503, "unavailable"))


class WhoamiTest(ServiceTestCase):
    def test_whoami_gives_the_label_scopes_and_expiry(self):
        # §5: "GET /v1/whoami | any token | The token's label, scopes and expiry"
        token_id, secret = self.make_token(["write:games/sheets", "mint:games/sheets"], "Organiser's page")
        status, _, body = self.call("GET", "/v1/whoami", token=secret)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"id": token_id, "label": "Organiser's page",
                                "scopes": ["write:games/sheets", "mint:games/sheets"], "expires": None})

    def test_whoami_gives_the_expiry_in_utc(self):
        # §5's examples write times in UTC with a Z.
        _, secret = self.make_token(["read:games"], expires_in=DAY)
        ((stored,),) = self.as_owner("select expires_at from tokens")
        expires = self.call("GET", "/v1/whoami", token=secret)[2]["expires"]
        self.assertTrue(expires.endswith("Z"), expires)
        self.assertEqual(datetime.fromisoformat(expires[:-1] + "+00:00"), stored)

    def test_whoami_reports_the_effective_expiry_capped_by_the_minter(self):
        # §3: "A minted token's expiry cannot be later than its minter's ... whoami ... report[s] this effective
        # expiry."
        admin_id, _ = self.make_token(["admin"])
        minter_id, minter = self.make_token(["write:games", "mint:games"], minted_by=admin_id, expires_in=DAY)
        _, minted = self.make_token(["read:games"], minted_by=minter_id, expires_in=3 * DAY)
        _, unbounded = self.make_token(["read:games"], minted_by=minter_id)
        mine = self.call("GET", "/v1/whoami", token=minter)[2]["expires"]
        self.assertIsNotNone(mine)
        self.assertEqual(self.call("GET", "/v1/whoami", token=minted)[2]["expires"], mine)
        self.assertEqual(self.call("GET", "/v1/whoami", token=unbounded)[2]["expires"], mine)


class TokenCheckTest(ServiceTestCase):
    """§3: "It is sent as Authorization: Bearer <token>. A missing, unknown, expired or revoked token gets 401." """

    def assert401(self, status_headers_body, why):
        status, headers, body = status_headers_body
        self.assertEqual((status, body["error"]), (401, "unauthorized"), why)
        self.assertEqual(headers.get("www-authenticate"), "Bearer", why)

    def test_a_good_token_passes(self):
        _, secret = self.make_token(["read:games"], expires_in=DAY)
        self.assertEqual(self.call("GET", "/v1/whoami", token=secret)[0], 200)
        self.assertEqual(self.call("GET", "/v1/whoami", headers={"Authorization": "bearer " + secret})[0], 200)

    def test_a_missing_token_is_401(self):
        self.assert401(self.call("GET", "/v1/whoami"), "no Authorization header")

    def test_a_malformed_token_is_401(self):
        _, secret = self.make_token(["read:games"])
        for value in ("", "Bearer", secret, "Basic " + secret, "Bearer " + secret[:-1], "Bearer " + secret + "x",
                      "Bearer " + secret.upper(), "Bearer coffer_" + "!" * 43):
            with self.subTest(value=value):
                self.assert401(self.call("GET", "/v1/whoami", headers={"Authorization": value}), value)

    def test_two_authorization_headers_are_401(self):
        _, secret = self.make_token(["read:games"])
        data = (f"GET /v1/whoami HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {secret}\r\n"
                f"Authorization: Bearer {secret}\r\n\r\n").encode()
        self.assertTrue(raw_request(self.port, data).startswith(b"HTTP/1.0 401 "))

    def test_an_unknown_token_is_401(self):
        from coffer_service.tokens import new_secret
        self.assert401(self.call("GET", "/v1/whoami", token=new_secret()), "never stored")

    def test_an_expired_token_is_401(self):
        _, expired = self.make_token(["read:games"], expires_in=-DAY)
        self.assert401(self.call("GET", "/v1/whoami", token=expired), "expired a day ago")

    def test_a_revoked_token_is_401(self):
        token_id, secret = self.make_token(["read:games"])
        self.assertEqual(self.call("GET", "/v1/whoami", token=secret)[0], 200)
        self.revoke(token_id)
        self.assert401(self.call("GET", "/v1/whoami", token=secret), "revoked")

    def test_a_token_whose_mint_minter_is_revoked_is_401(self):
        # §3: "When the minter is revoked or expires, every token it minted stops working at once."
        admin_id, _ = self.make_token(["admin"])
        minter_id, _ = self.make_token(["write:games", "mint:games"], minted_by=admin_id)
        _, minted = self.make_token(["read:games/sheets"], minted_by=minter_id)
        self.assertEqual(self.call("GET", "/v1/whoami", token=minted)[0], 200)
        self.revoke(minter_id)
        self.assert401(self.call("GET", "/v1/whoami", token=minted), "minter revoked")

    def test_a_token_whose_mint_minter_expired_is_401(self):
        admin_id, _ = self.make_token(["admin"])
        minter_id, _ = self.make_token(["mint:games", "read:games"], minted_by=admin_id, expires_in=-DAY)
        _, minted = self.make_token(["read:games"], minted_by=minter_id, expires_in=DAY)
        self.assert401(self.call("GET", "/v1/whoami", token=minted), "minter expired")

    def test_a_token_minted_by_an_admin_survives_the_admin_token(self):
        # §3: "A token minted by an admin does not depend on that admin token."
        admin_id, _ = self.make_token(["admin"], expires_in=DAY)
        _, minted = self.make_token(["read:games"], minted_by=admin_id)
        self.revoke(admin_id)
        status, _, body = self.call("GET", "/v1/whoami", token=minted)
        self.assertEqual((status, body["expires"]), (200, None))


class PublicInstanceTest(ServiceTestCase):
    """§8: "The public instance does not [serve admin]: it refuses any token with the admin scope (403
    admin_not_served)."""

    serves_admin = False

    def test_an_admin_token_is_403_admin_not_served(self):
        _, admin = self.make_token(["admin"])
        _, both = self.make_token(["read:games", "admin"])
        for secret in (admin, both):
            status, headers, body = self.call("GET", "/v1/whoami", token=secret)
            self.assertEqual((status, body["error"]), (403, "admin_not_served"))
            self.assertEqual(headers.get("cache-control"), "no-store")

    def test_other_tokens_work_there(self):
        # "Nothing else differs."
        _, reader = self.make_token(["read:games"])
        _, organiser = self.make_token(["write:games/sheets", "mint:games/sheets"])
        self.assertEqual(self.call("GET", "/v1/whoami", token=reader)[0], 200)
        self.assertEqual(self.call("GET", "/v1/whoami", token=organiser)[0], 200)
        self.assertEqual(self.call("GET", "/v1/health")[0], 200)

    def test_the_token_is_checked_before_admin_is_refused(self):
        # §5: the token (401) comes before the scope (403): a revoked admin token is 401 here too.
        admin_id, admin = self.make_token(["admin"])
        self.revoke(admin_id)
        self.assertEqual(self.call("GET", "/v1/whoami", token=admin)[0], 401)


class AdminInstanceTest(ServiceTestCase):
    serves_admin = True

    def test_an_admin_token_works_on_an_instance_that_serves_admin(self):
        _, admin = self.make_token(["admin"])
        status, _, body = self.call("GET", "/v1/whoami", token=admin)
        self.assertEqual((status, body["scopes"]), (200, ["admin"]))


class ServiceLoginTest(ServiceTestCase):
    def test_the_service_under_test_connects_as_the_granted_login(self):
        # §7: "the tests run the service as a login that holds exactly these grants"
        with self.server.app.pool.connection() as conn:
            self.assertEqual(conn.execute("select current_user").fetchone()[0], SERVICE)

    def test_every_pooled_session_has_its_limits_and_search_path(self):
        with self.server.app.pool.connection() as conn:
            self.assertEqual(conn.execute("show statement_timeout").fetchone()[0], "10s")
            self.assertEqual(conn.execute("show idle_in_transaction_session_timeout").fetchone()[0], "15s")
            self.assertEqual(conn.execute("show search_path").fetchone()[0], "public, pg_temp")
            self.assertEqual(conn.execute("show client_encoding").fetchone()[0], "UTF8")

    def test_a_table_in_a_schema_named_like_the_login_is_not_read(self):
        # The default search_path is "$user", public: a schema named like the login would be read first.
        from coffer_service import tokens as token_module
        real_id, real = self.make_token(["read:games"])
        self.cluster.sql(self.dbname, f"create schema {SERVICE} authorization {SERVICE}")
        self.cluster.sql(self.dbname, f"create table {SERVICE}.tokens (like public.tokens including all)")
        forged = token_module.new_secret()
        self.cluster.sql(self.dbname, f"insert into {SERVICE}.tokens (id, token_hash, label, scopes) values "
                                      f"('00000000000000ff', '\\x{token_module.hash_secret(forged).hex()}', "
                                      "'forged', '{admin}')")
        self.assertEqual(self.call("GET", "/v1/whoami", token=forged)[0], 401)
        self.assertEqual(self.call("GET", "/v1/whoami", token=real)[0], 200)


class LogTest(ServiceTestCase):
    """§8: "The service logs one line per request (method, route, status, the token's id and label, duration) and
    never a token, a document's body or a connection string." """

    def test_one_line_per_request_with_the_token_id_and_label_and_never_the_secret(self):
        token_id, secret = self.make_token(["read:games"], 'Alice\'s "sheet"')
        revoked_id, revoked = self.make_token(["read:games"], "old")
        self.revoke(revoked_id)
        with self.assertLogs("coffer", level="INFO") as logs:
            self.call("GET", "/v1/whoami", token=secret)
            self.call("GET", "/v1/whoami", token=revoked)
            self.call("GET", "/v1/whoami", headers={"Authorization": "Bearer " + secret + "x"})
            self.call("GET", "/v1/health")
            self.call("GET", "/v1/nothing?token=" + secret)
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(len(lines), 5, lines)
        self.assertRegex(lines[0], r'^GET /v1/whoami 200 token=%s label="Alice\'s \\"sheet\\"" \d+ms$' % token_id)
        self.assertRegex(lines[1], r'^GET /v1/whoami 401 token=%s label="old" refused="revoked" \d+ms$' % revoked_id)
        self.assertRegex(lines[2], r'^GET /v1/whoami 401 token=- label=- refused="malformed" \d+ms$')
        self.assertRegex(lines[3], r"^GET /v1/health 200 token=- label=- \d+ms$")
        self.assertRegex(lines[4], r"^GET - 404 token=- label=- \d+ms$")
        everything = "\n".join(lines)
        self.assertNotIn(secret[len("coffer_"):len("coffer_") + 10], everything)
        self.assertNotIn(revoked[len("coffer_"):len("coffer_") + 10], everything)
        self.assertNotIn("dbname", everything)
        self.assertNotIn(self.service_dsn, everything)


class ConnectionBoundTest(ServiceTestCase):
    """At most max_connections requests are served at once; one more gets 503 at once and keeps the rules."""

    max_connections = 1

    def test_a_connection_beyond_the_bound_gets_503_and_the_held_one_is_still_served(self):
        held = socket.create_connection(("127.0.0.1", self.port), timeout=30)
        try:
            held.sendall(b"GET /v1/health HTTP/1.1\r\n")            # holds the one slot: the request is unfinished
            # The kernel queues connections in order and the server accepts them in that order, so the held
            # connection has its slot before this one is looked at.
            status, headers, body = self.call("GET", "/v1/health")
            self.assertEqual((status, body["error"]), (503, "busy"))
            self.assertEqual(headers.get("cache-control"), "no-store")
            held.sendall(b"Host: localhost\r\n\r\n")
            answer = b""
            while True:
                chunk = held.recv(65536)
                if not chunk:
                    break
                answer += chunk
            self.assertTrue(answer.startswith(b"HTTP/1.0 200 "), answer[:40])
        finally:
            held.close()
        # The slot is given back once the server has read the client's close, which can come after the client sends
        # its next request; so wait for it (bounded), rather than expect it at once.
        deadline = time.monotonic() + 30
        while self.call("GET", "/v1/health")[0] != 200:
            self.assertLess(time.monotonic(), deadline, "the slot was not given back within 30 s")


class RequestDeadlineTest(ServiceTestCase):
    """A request's head must arrive within the server's request deadline, however slowly it comes, so that a client
    trickling bytes cannot hold a slot (design.md §8 also asks the proxy in front for this)."""

    max_connections = 1

    def test_a_head_that_never_ends_is_answered_408_and_its_slot_is_freed(self):
        self.server.request_deadline = 0.3
        self.server.read_timeout = 600     # per read: far longer than this test waits, so only the deadline ends it
        with socket.create_connection(("127.0.0.1", self.port), timeout=60) as held:
            held.sendall(b"GET /v1/health HTTP/1.1\r\nX-Slow: ")          # and nothing more, ever
            answer = read_all(held)
        head, _, body = answer.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.0 408 "), answer[:60])
        self.assertIn(b"\r\nCache-Control: no-store\r\n", head)
        self.assertIn(b'"error":"request_timeout"', body)
        self.assertEqual(self.call("GET", "/v1/health")[0], 200)          # the one slot is free again


    def test_a_head_that_keeps_trickling_is_answered_408_at_the_deadline(self):
        # A byte every 0.1 s keeps each read short, so only the whole-request deadline can end this request.
        self.server.request_deadline = 0.5
        self.server.read_timeout = 600
        stop = threading.Event()
        with socket.create_connection(("127.0.0.1", self.port), timeout=60) as held:
            held.sendall(b"GET /v1/health HTTP/1.1\r\nX-Slow: ")

            def trickle():
                while not stop.wait(0.1):
                    try:
                        held.sendall(b"a")
                    except OSError:
                        return
            sender = threading.Thread(target=trickle, daemon=True)
            sender.start()
            try:
                answer = read_all(held)
            finally:
                stop.set()
                sender.join()
        self.assertTrue(answer.startswith(b"HTTP/1.0 408 "), answer[:60])
        self.assertIn(b'"error":"request_timeout"', answer)


    def test_a_request_first_read_after_its_deadline_is_answered_408(self):
        # The deadline counts from the connection. Here it is over before the first byte is read, so even a whole
        # request is refused; this is the one case the per-read bound (never longer than the time left) cannot
        # cover, since no read may be given a time below zero.
        self.server.request_deadline = 0.0
        answer = raw_request(self.port, b"GET /v1/health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        self.assertTrue(answer.startswith(b"HTTP/1.0 408 "), answer[:60])


class ResetTest(ServiceTestCase):
    max_connections = 1

    def test_a_client_reset_is_one_ordinary_log_line_and_no_error(self):
        # A remote client can reset a connection at will; that must not write tracebacks into the error log.
        with self.assertLogs("coffer", level="INFO") as logs:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=30)
            s.sendall(b"GET /v1/health HTTP/1.1\r\nX-Half: ")
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))   # close sends a reset
            s.close()
            # With one slot, the next request is served only once the reset connection's thread is done.
            while self.call("GET", "/v1/health")[0] != 200:
                pass
        self.assertEqual([r.levelname for r in logs.records if r.levelno >= logging.WARNING], [])
        self.assertEqual(len([r for r in logs.records if " reset " in r.getMessage()]), 1,
                         [r.getMessage() for r in logs.records])


class UnreadBodyTest(ServiceTestCase):
    def test_a_client_that_sent_a_body_still_reads_the_whole_answer(self):
        # Closing a socket that holds unread bytes resets the connection, and a reset can throw away the answer
        # the client has not read yet. Health reads no body, so a body here is never read by the handler.
        body = b"x" * 2000000
        data = b"GET /v1/health HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2000000\r\n\r\n" + body
        answer = raw_request(self.port, data)
        self.assertTrue(answer.startswith(b"HTTP/1.0 200 "), answer[:60])
        self.assertTrue(answer.endswith(b'{"status":"ok"}'), answer[-60:])


if __name__ == "__main__":
    unittest.main()

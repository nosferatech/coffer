"""The limits of design.md §5, set small by the tests: the document size (411, 413), the writes a minute per token
(429) and the database's size (507). "They exist so that a leaked token cannot fill the server's disk." """
import socket
import time
import unittest

from harness import DocsTestCase


def raw_answer(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(data)
        chunks = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class DocumentSizeTest(DocsTestCase):
    """§5: "A document is at most 256 KiB"; "411 when a body comes without Content-Length, 413"."""

    extra_settings = {"max_document_bytes": 1024}

    def setUp(self):
        super().setUp()
        self.create("games")

    def body_of(self, size: int) -> bytes:
        body = b'{"x": "' + b"a" * (size - 9) + b'"}'
        assert len(body) == size
        return body

    def test_a_body_at_the_limit_passes_and_one_byte_more_is_413(self):
        self.assertEqual(self.put("games/a", self.body_of(1024), create=True)[0], 201)
        status, _, body = self.put("games/b", self.body_of(1025), create=True)
        self.assertEqual((status, body["error"]), (413, "too_large"))
        self.assertEqual(self.as_owner("select path from versions"), [("games/a",)])

    def test_an_oversized_body_is_refused_before_any_of_it_is_read(self):
        # The head announces 100 MB and none of the body is ever sent: the answer comes from the head alone.
        head = (f"PUT /v1/docs/games/a HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                "If-None-Match: *\r\nContent-Length: 100000000\r\n\r\n").encode()
        self.server.request_deadline = 600                    # a read of the body would wait, not time out
        answer = raw_answer(self.port, head)
        self.assertTrue(answer.startswith(b"HTTP/1.0 413 "), answer[:60])
        self.assertIn(b'"error":"too_large"', answer)

    def test_a_body_without_content_length_is_411(self):
        for extra in ("", "Transfer-Encoding: chunked\r\n", "Transfer-Encoding: chunked\r\nContent-Length: 2\r\n"):
            with self.subTest(extra=extra):
                data = (f"PUT /v1/docs/games/a HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                        f"If-None-Match: *\r\n{extra}\r\n2\r\n{{}}\r\n0\r\n\r\n").encode()
                answer = raw_answer(self.port, data)
                self.assertTrue(answer.startswith(b"HTTP/1.0 411 "), answer[:60])
                self.assertIn(b'"error":"length_required"', answer)
        self.assertEqual(self.as_owner("select count(*) from versions"), [(0,)])

    def test_a_malformed_content_length_is_400(self):
        for value in ("-1", "abc", "1e3", "2, 2"):
            with self.subTest(value=value):
                data = (f"PUT /v1/docs/games/a HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                        f"If-None-Match: *\r\nContent-Length: {value}\r\n\r\n{{}}").encode()
                self.assertTrue(raw_answer(self.port, data).startswith(b"HTTP/1.0 400 "))

    def test_a_body_shorter_than_its_content_length_is_400(self):
        data = (f"PUT /v1/docs/games/a HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                "If-None-Match: *\r\nContent-Length: 10\r\n\r\n{}").encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as s:
            s.sendall(data)
            s.shutdown(socket.SHUT_WR)
            answer = s.recv(65536)
        self.assertTrue(answer.startswith(b"HTTP/1.0 400 "), answer[:60])

    def test_a_body_that_does_not_arrive_in_time_is_408(self):
        self.server.request_deadline = 0.5
        data = (f"PUT /v1/docs/games/a HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                "If-None-Match: *\r\nContent-Length: 10\r\n\r\n{}").encode()
        answer = raw_answer(self.port, data)                   # the client never sends the other 8 bytes
        self.assertTrue(answer.startswith(b"HTTP/1.0 408 "), answer[:60])
        self.assertIn(b'"error":"request_timeout"', answer)

    def test_numbers_count_at_their_written_out_length(self):
        # §2: a document fits the limit as sent and as stored, with "each number written out in full".
        status, _, body = self.put("games/a", '{"n": 1e2000}', create=True)            # 13 bytes, 2001 digits
        self.assertEqual((status, body["error"]), (413, "too_large"))
        self.assertEqual(self.put("games/a", '{"n": 1.7976931348623157e308}', create=True)[0], 201)  # 309 digits

    def test_the_collection_body_has_the_same_cap(self):
        status, _, body = self.call("POST", "/v1/collections", token=self.admin,
                                    body=b'{"path": "' + b"a" * 1100 + b'"}')
        self.assertEqual((status, body["error"]), (413, "too_large"))


class DefaultSizeTest(DocsTestCase):
    def test_the_8_byte_number_that_writes_out_to_131072_digits(self):
        # At the default 256 KiB: one 1e131071 fits (131,072 digits), two do not, though the body is 40 bytes.
        self.create("games")
        status, _, body = self.put("games/a", '{"a": 1e131071, "b": 1e131071}', create=True)
        self.assertEqual((status, body["error"]), (413, "too_large"))
        self.assertEqual(self.put("games/a", '{"a": 1e131071}', create=True)[0], 201)
        self.assertEqual(self.as_owner("select octet_length(body::text) from versions"), [(len('{"a": }') + 131072,)])
        status, _, body = self.put("games/b", '{"a": 1e131072}', create=True)           # Postgres cannot hold it
        self.assertEqual((status, body["error"]), (400, "bad_request"))

    def test_numbers_at_postgres_bounds_are_stored_or_refused_never_500(self):
        # The validator's bounds are Postgres numeric's, measured: each literal either is stored or gets 400.
        self.create("games")
        for i, (literal, stored) in enumerate((("1e131071", True), ("1e131072", False), ("1e-16383", True),
                                               ("1e-16384", False), ("1.5e-16382", True), ("1.5e-16383", False),
                                               ("0.0e-16382", True), ("-0.0e-16383", False), ("0e-16384", False),
                                               ("0e1000000", True))):
            with self.subTest(literal=literal):
                status, _, body = self.put(f"games/n{i}", '{"n": %s}' % literal, create=True)
                self.assertEqual(status, 201 if stored else 400, body)


class RateLimitTest(DocsTestCase):
    """§5: "A token may make 30 writes a minute (puts, deletes and mints together ...), counted in memory; more get
    429 with Retry-After ... Admin tokens are exempt." Every write request that passes the limits takes a slot,
    whatever its outcome (ruling recorded in §5)."""

    extra_settings = {"writes_per_minute": 3}

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.server.app.limiter.clock = self.clock
        self.create("games")
        self.writer_id, self.writer = self.make_token(["write:games"], "Writer")

    def test_past_its_writes_a_token_gets_429_with_retry_after_until_the_window_moves(self):
        etag = self.put("games/a", {"n": 0}, token=self.writer, create=True)[2]["etag"]
        self.clock.now += 20
        etag = self.put("games/a", {"n": 1}, token=self.writer, etag=etag)[2]["etag"]
        self.delete("games/a", etag, token=self.writer)                                  # deletes count too
        status, headers, body = self.put("games/b", {}, token=self.writer, create=True)
        self.assertEqual((status, body["error"], headers["retry-after"]), (429, "too_many_writes", "40"))
        self.clock.now += 40
        self.assertEqual(self.put("games/b", {}, token=self.writer, create=True)[0], 201)
        self.assertEqual(self.put("games/c", {}, token=self.writer, create=True)[0], 429)

    def test_refused_writes_take_a_slot_and_429_takes_none(self):
        for _ in range(3):
            self.assertEqual(self.put("games/a", {}, token=self.writer)[0], 428)
        for _ in range(3):
            self.assertEqual(self.put("games/a", {}, token=self.writer, create=True)[0], 429)
        self.clock.now += 60                     # the three 428s leave the window; the 429s were never counted
        for name in ("a", "b", "c"):
            self.assertEqual(self.put(f"games/{name}", {}, token=self.writer, create=True)[0], 201)

    def test_reads_do_not_count_and_tokens_are_counted_apart(self):
        _, other = self.make_token(["write:games"], "Writer")        # the same label: tokens are told apart by id
        for name in ("a", "b", "c"):
            self.put(f"games/{name}", {}, token=self.writer, create=True)
        for _ in range(5):
            self.assertEqual(self.get("games/a", token=self.writer)[0], 200)
            self.assertEqual(self.call("GET", "/v1/history/games/a", token=self.writer)[0], 200)
        self.assertEqual(self.put("games/d", {}, token=self.writer, create=True)[0], 429)
        self.assertEqual(self.put("games/d", {}, token=other, create=True)[0], 201)

    def test_an_admin_token_is_exempt(self):
        for i in range(6):
            self.assertEqual(self.put(f"games/x{i}", {}, create=True)[0], 201)

    def test_mints_count_with_puts_and_deletes(self):
        # "30 writes a minute (puts, deletes and mints together ...)"
        org_id, org = self.make_token(["write:games", "mint:games"], "Organiser", minted_by=self.admin_id)
        mint = {"label": "Member", "scopes": ["read:games/a"]}
        etag = self.put("games/a", {}, token=org, create=True)[2]["etag"]
        self.assertEqual(self.delete("games/a", etag, token=org)[0], 200)
        self.assertEqual(self.call("POST", "/v1/tokens", token=org, body=mint)[0], 201)
        status, headers, body = self.call("POST", "/v1/tokens", token=org, body=mint)
        self.assertEqual((status, body["error"]), (429, "too_many_writes"))
        self.assertEqual(self.put("games/b", {}, token=org, create=True)[0], 429)
        # Listing and revoking are not writes of the limit.
        member = self.call("GET", "/v1/tokens", token=org)[2]["tokens"][0]["id"]
        for _ in range(4):
            self.assertEqual(self.call("GET", "/v1/tokens", token=org)[0], 200)
            self.assertEqual(self.call("DELETE", "/v1/tokens/" + member, token=org)[0], 200)
        self.clock.now += 60
        self.assertEqual(self.call("POST", "/v1/tokens", token=org, body=mint)[0], 201)

    def test_an_admin_mints_without_the_limit(self):
        for _ in range(6):
            self.assertEqual(self.call("POST", "/v1/tokens", token=self.admin,
                                       body={"label": "x", "scopes": ["read:games"]})[0], 201)

    def test_a_429_is_logged_with_the_reason(self):
        for name in ("a", "b", "c"):
            self.put(f"games/{name}", {}, token=self.writer, create=True)
        with self.assertLogs("coffer", level="INFO") as logs:
            self.put("games/d", {"secret-body": 1}, token=self.writer, create=True)
        (line,) = [r.getMessage() for r in logs.records]
        self.assertRegex(line, r'^PUT /v1/docs/\{path\} 429 token=%s label="Writer" refused="write limit" \d+ms$'
                         % self.writer_id)
        self.assertNotIn("secret-body", line)


class DatabaseFullTest(DocsTestCase):
    """§5: "When the database is larger than a set size ... every call that adds a row (a put, a delete, a restore, a
    mint, creating a collection) gets 507 ... Reads keep working, and so do the calls that add no row: revoking a
    token, dropping and undropping a collection." """

    extra_settings = {"writes_per_minute": 3}

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.server.app.size.clock = self.clock
        self.create("games")
        self.create("notes")
        self.etag = self.created("games/a", {"n": 1})
        self.server.app.size.limit = 1024 * 1024           # a fresh database is several MiB: over this
        self.clock.now += 60

    def test_calls_that_add_a_row_get_507_admin_included(self):
        _, writer = self.make_token(["write:games"])
        for answer in (self.put("games/a", {"n": 2}, etag=self.etag), self.put("games/b", {}, create=True),
                       self.delete("games/a", self.etag),
                       self.put("games/b", {}, create=True, token=writer),
                       self.call("POST", "/v1/collections", token=self.admin, body={"path": "more"})):
            status, _, body = answer
            self.assertEqual((status, body["error"]), (507, "database_full"))
        self.assertEqual(self.as_owner("select count(*) from versions"), [(1,)])

    def test_reads_drop_and_undrop_keep_working(self):
        self.assertEqual(self.get("games/a")[0], 200)
        self.assertEqual(self.call("GET", "/v1/docs/games", token=self.admin)[0], 200)
        self.assertEqual(self.call("GET", "/v1/history/games/a", token=self.admin)[0], 200)
        self.assertEqual(self.call("GET", "/v1/collections", token=self.admin)[0], 200)
        self.assertEqual(self.call("DELETE", "/v1/collections/notes", token=self.admin)[0], 200)
        self.assertEqual(self.call("POST", "/v1/collections/notes/undrop", token=self.admin)[0], 200)

    def test_a_mint_gets_507_admin_included_and_listing_and_revoking_keep_working(self):
        # "every call that adds a row (... a mint ...) gets 507 ... and so do the calls that add no row: revoking a
        # token"
        org_id, org = self.make_token(["write:games", "mint:games"], minted_by=self.admin_id)
        member_id, member = self.make_token(["read:games"], minted_by=org_id)
        before = self.as_owner("select count(*) from tokens")
        for secret in (self.admin, org):
            status, _, body = self.call("POST", "/v1/tokens", token=secret,
                                        body={"label": "x", "scopes": ["read:games/a"]})
            self.assertEqual((status, body["error"]), (507, "database_full"))
        self.assertEqual(self.as_owner("select count(*) from tokens"), before)
        self.assertEqual(self.call("GET", "/v1/tokens", token=org)[0], 200)
        self.assertEqual(self.call("DELETE", "/v1/tokens/" + member_id, token=org)[0], 200)
        self.assertEqual(self.call("DELETE", "/v1/tokens/" + org_id, token=self.admin)[0], 200)
        self.assertEqual(self.call("GET", "/v1/whoami", token=member)[0], 401)

    def test_a_mint_refused_with_507_takes_no_write_slot(self):
        org_id, org = self.make_token(["write:games", "mint:games"], minted_by=self.admin_id)
        mint = {"label": "x", "scopes": ["read:games/a"]}
        for _ in range(5):
            self.assertEqual(self.call("POST", "/v1/tokens", token=org, body=mint)[0], 507)
        self.server.app.size.limit = 2 ** 40
        self.clock.now += 60
        for _ in range(3):
            self.assertEqual(self.call("POST", "/v1/tokens", token=org, body=mint)[0], 201)

    def test_507_takes_no_write_slot(self):
        _, writer = self.make_token(["write:games"])
        for _ in range(5):
            self.assertEqual(self.put("games/b", {}, create=True, token=writer)[0], 507)
        self.server.app.size.limit = 2 ** 40
        self.clock.now += 60
        for name in ("b", "c", "d"):
            self.assertEqual(self.put(f"games/{name}", {}, create=True, token=writer)[0], 201)

    def test_429_comes_before_507(self):
        # §5: "411 ..., 413, 429, 507", in that order: a token past its writes on a full database gets 429.
        self.server.app.size.limit = 2 ** 40
        self.clock.now += 60
        _, writer = self.make_token(["write:games"])
        for name in ("b", "c", "d"):
            self.assertEqual(self.put(f"games/{name}", {}, create=True, token=writer)[0], 201)
        self.server.app.size.limit = 1024 * 1024
        self.clock.now += 60
        self.assertEqual(self.put("games/e", {}, create=True, token=writer)[0], 429)
        self.assertEqual(self.put("games/e", {}, create=True)[0], 507)

    def test_the_size_is_measured_at_most_once_a_minute(self):
        measured = []
        size = [2 ** 30]

        def measure():
            measured.append(size[0])
            return size[0]
        self.server.app.size.measure = measure
        self.assertEqual(self.put("games/b", {}, create=True)[0], 507)
        size[0] = 1000                                     # room made: seen only at the next measurement
        self.clock.now += 59
        self.assertEqual(self.put("games/b", {}, create=True)[0], 507)
        self.clock.now += 1
        self.assertEqual(self.put("games/b", {}, create=True)[0], 201)
        self.assertEqual(measured, [2 ** 30, 1000])


class LimitDefaultsTest(unittest.TestCase):
    def test_the_service_reads_its_limits_from_the_settings(self):
        from coffer_service import settings as settings_module
        from coffer_service.app import App
        s = settings_module.parse({"database": "host=localhost", "listen_address": "127.0.0.1", "listen_port": 0,
                                   "serves_admin": True, "writes_per_minute": 7, "max_database_bytes": 5 * 2 ** 20})
        app = App(s, pool=None)
        self.assertEqual((app.limiter.per_window, app.size.limit), (7, 5 * 2 ** 20))
        self.assertEqual((app.limiter.window, app.size.every), (60.0, 60.0))
        self.assertIs(app.limiter.clock, time.monotonic)


if __name__ == "__main__":
    unittest.main()

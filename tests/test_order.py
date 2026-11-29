"""The fixed order of checks (design.md §5), pinned pair by pair where the order decides what a caller can learn:
"A token without the scope for a path gets 403 whether or not anything is there, so it cannot find out which
documents exist." """
import json
import socket
import unittest

from harness import DocsTestCase


def raw_answer(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(data)
        chunks = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)


def without_date(answer: bytes) -> bytes:
    """The answer with its Date header taken out, the one part that may differ between two identical answers."""
    head, sep, body = answer.partition(b"\r\n\r\n")
    lines = [line for line in head.split(b"\r\n") if not line.lower().startswith(b"date:")]
    return b"\r\n".join(lines) + sep + body


class OrderTest(DocsTestCase):
    extra_settings = {"max_document_bytes": 1024, "writes_per_minute": 2}

    def setUp(self):
        super().setUp()
        self.create("games/sheets")
        self.create("games/gone")
        self.etag = self.created("games/sheets/alice", {"n": 1})
        tomb_etag = self.created("games/sheets/bob", {"n": 1})
        self.delete("games/sheets/bob", tomb_etag)
        self.created("games/gone/carol", {"n": 1})
        self.drop("games/gone")
        _, self.outsider = self.make_token(["write:other", "read:games/sheets-old"], "Outsider")

    def request(self, method: str, path: str, token: str, headers: str = "", body: bytes = b"") -> bytes:
        data = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n{headers}"
                f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        return without_date(raw_answer(self.port, data))

    def test_without_the_scope_every_answer_is_the_same_byte_for_byte(self):
        # §5, step 4 before step 8: an existing document, a missing one, a tombstoned one, a document of a dropped
        # collection, a collection that never existed, a dropped collection, and the listing of a live one.
        paths = ["games/sheets/alice", "games/sheets/nobody", "games/sheets/bob", "games/gone/carol",
                 "games/never/x", "games/gone", "games/never", "games/sheets"]
        for method, prefix, headers, body in (
                ("GET", "/v1/docs/", "", b""), ("GET", "/v1/history/", "", b""),
                ("PUT", "/v1/docs/", f'If-Match: "{self.etag}"\r\n', b'{"n": 2}'),
                ("PUT", "/v1/docs/", "If-None-Match: *\r\n", b'{"n": 2}'),
                ("DELETE", "/v1/docs/", f'If-Match: "{self.etag}"\r\n', b"")):
            with self.subTest(method=method, prefix=prefix, headers=headers):
                targets = paths if prefix == "/v1/docs/" and method == "GET" else [p for p in paths if p.count("/") == 2]
                answers = {p: self.request(method, prefix + p, self.outsider, headers, body) for p in targets}
                first = answers[targets[0]]
                self.assertTrue(first.startswith(b"HTTP/1.0 403 "), first[:80])
                self.assertIn(b'"error":"forbidden"', first)
                for path, answer in answers.items():
                    self.assertEqual(answer, first, path)
        self.assertEqual(self.as_owner("select count(*) from versions"), [(4,)])

    def test_with_the_scope_the_same_paths_answer_differently(self):
        # The guard lets the legitimate caller through: the answers above differ for a token that may read.
        _, reader = self.make_token(["read:games"])
        codes = [self.call("GET", "/v1/docs/" + p, token=reader)[2].get("error")
                 for p in ("games/sheets/alice", "games/sheets/nobody", "games/sheets/bob", "games/gone/carol")]
        self.assertEqual(codes, [None, "not_found", "deleted", "collection_dropped"])

    def test_the_route_comes_before_the_path_syntax(self):
        # §5: 1 before 2.
        self.assertEqual(self.call("GET", "/v1/nothing/BAD%")[0], 404)
        status, headers, _ = self.call("POST", "/v1/docs/BAD%")
        self.assertEqual((status, headers["allow"]), (405, "DELETE, GET, PUT"))
        status, headers, _ = self.call("PUT", "/v1/history/games/sheets/alice")
        self.assertEqual((status, headers["allow"]), (405, "GET"))

    def test_the_path_syntax_comes_before_the_token(self):
        # §2: "A request whose path breaks these rules, or contains a percent sign, gets 400"; §5: 2 before 3.
        for path in ("/v1/docs/Games/x", "/v1/docs/games%2Fsheets/alice", "/v1/docs/games//x", "/v1/docs/",
                     "/v1/docs/games/sheets/", "/v1/docs/" + "a" * 65 + "/b", "/v1/docs/games/../x",
                     "/v1/history/games", "/v1/collections/BAD", "/v1/collections//undrop"):
            with self.subTest(path=path):
                method = "DELETE" if path.startswith("/v1/collections/BAD") else "GET"
                method = "POST" if path.endswith("/undrop") else method
                status, _, body = self.call(method, path)
                self.assertEqual((status, body["error"]), (400, "bad_request"))
        status, _, body = self.call("PUT", "/v1/docs/games", body={})       # one segment is never a document
        self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.call("GET", "/v1/docs/games/sheets?nope=1")[0], 400)

    def test_the_token_comes_before_the_scope(self):
        token_id, secret = self.make_token(["read:games"])
        self.revoke(token_id)
        for method, path in (("GET", "/v1/docs/games/sheets/alice"), ("GET", "/v1/collections"),
                             ("DELETE", "/v1/collections/games/sheets")):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, token=secret)[0], 401)

    def test_the_scope_comes_before_the_limits(self):
        # §5: 4 before 5. A token that may not write there learns nothing from 411, 413, 429 or 507.
        put = "/v1/docs/games/sheets/alice"
        self.assertIn(b" 403 ", self.request("PUT", put, self.outsider, "If-None-Match: *\r\n", b"x" * 2000)[:20])
        data = (f"PUT {put} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.outsider}\r\n"
                "Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n").encode()
        self.assertIn(b" 403 ", raw_answer(self.port, data)[:20])
        _, writer = self.make_token(["write:games/sheets/alice"])
        for _ in range(2):
            self.put("games/sheets/alice", {}, token=writer)                       # its two writes a minute
        self.assertEqual(self.put("games/sheets/alice", {}, token=writer)[0], 429)
        self.assertEqual(self.put("games/sheets/bob", {}, token=writer, create=True)[0], 403)
        self.server.app.size.limit = 1                                             # the database is now full
        self.server.app.size.every = 0
        self.assertEqual(self.put("games/sheets/alice", {}, token=self.outsider, create=True)[0], 403)
        self.assertEqual(self.call("POST", "/v1/collections", token=writer, body={"path": "x"})[0], 403)

    def test_the_limits_come_before_the_body(self):
        # §5: 5 before 6: an oversized, unannounced or rate-limited body that is not JSON is 413, 411 or 429.
        put = "/v1/docs/games/sheets/alice"
        self.assertIn(b" 413 ", self.request("PUT", put, self.admin, "If-None-Match: *\r\n", b"{" * 1025)[:20])
        data = (f"PUT {put} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n\r\n").encode()
        self.assertIn(b" 411 ", raw_answer(self.port, data)[:20])
        _, writer = self.make_token(["write:games/sheets"])
        for _ in range(2):
            self.assertEqual(self.put("games/sheets/alice", "not json", token=writer)[0], 400)
        self.assertEqual(self.put("games/sheets/alice", "not json", token=writer)[0], 429)
        self.server.app.size.limit = 1
        self.server.app.size.every = 0
        self.assertEqual(self.put("games/sheets/alice", "not json")[0], 507)

    def test_the_body_comes_before_existence(self):
        # §5: 6 before 8: a bad body or header to a collection that does not exist, or is dropped, is 400.
        for path in ("games/never/x", "games/gone/carol"):
            with self.subTest(path=path):
                self.assertEqual(self.put(path, "not json", create=True)[0], 400)
                self.assertEqual(self.put(path, {}, headers={"If-Match": "*"})[0], 400)
                self.assertEqual(self.call("DELETE", "/v1/docs/" + path, token=self.admin,
                                           headers={"If-Match": "bad"})[0], 400)

    def test_existence_comes_before_the_version_check(self):
        # §5: 8 before 9: no header at all to a missing or dropped place is 404, not 428.
        for path, code in (("games/never/x", "not_found"), ("games/gone/carol", "collection_dropped")):
            with self.subTest(path=path):
                status, _, body = self.put(path, {})
                self.assertEqual((status, body["error"]), (404, code))
        status, _, body = self.delete("games/sheets/nobody", None)
        self.assertEqual((status, body["error"]), (404, "not_found"))
        self.assertEqual(self.put("games/sheets/alice", {})[0], 428)
        self.assertEqual(self.delete("games/sheets/alice", None)[0], 428)


class TokenOrderTest(DocsTestCase):
    """The order of checks for the token calls (§5): the scope from the address at step 4 (admin, or a mint scope),
    the limits at 5, the body at 6, and for a mint the scope that follows from the body at 7."""

    extra_settings = {"max_document_bytes": 1024, "writes_per_minute": 2}

    def setUp(self):
        super().setUp()
        self.create("games/sheets")
        self.create("games/gone")
        self.created("games/sheets/alice", {"n": 1})
        self.created("games/gone/carol", {"n": 1})
        self.drop("games/gone")
        self.create("games/notes")
        self.created("games/notes/bob", {"n": 1})
        self.org_id, self.org = self.make_token(["write:games/sheets", "mint:games/sheets"], "Organiser",
                                                minted_by=self.admin_id)
        _, self.reader = self.make_token(["read:games", "write:games/sheets/alice"], "Reader")

    def request(self, method: str, path: str, token: str, headers: str = "", body: bytes = b"") -> bytes:
        data = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n{headers}"
                f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        return without_date(raw_answer(self.port, data))

    def mint_body(self, scopes, **extra) -> bytes:
        return json.dumps(dict({"label": "x", "scopes": scopes}, **extra)).encode()

    def full(self) -> None:
        self.server.app.size.limit = 1
        self.server.app.size.every = 0

    def test_the_route_and_the_id_syntax_come_before_the_token(self):
        # §5: 1 before 2 before 3.
        self.assertEqual(self.call("POST", "/v1/tokens/BAD")[0], 405)
        self.assertEqual(self.call("GET", "/v1/tokens/BAD")[0], 405)
        self.assertEqual(self.call("DELETE", "/v1/tokens/BAD")[0], 400)
        self.assertEqual(self.call("GET", "/v1/tokens?limit=0")[0], 400)
        self.assertEqual(self.call("POST", "/v1/tokens?x=1", body={})[0], 400)
        self.assertEqual(self.call("GET", "/v1/tokens")[0], 401)

    def test_the_token_comes_before_the_scope(self):
        self.revoke(self.org_id)
        for method, path in (("POST", "/v1/tokens"), ("GET", "/v1/tokens"), ("DELETE", "/v1/tokens/" + "0" * 16)):
            with self.subTest(method=method):
                self.assertEqual(self.call(method, path, token=self.org, body={} if method == "POST" else None)[0],
                                 401)

    def test_the_scope_from_the_address_comes_before_the_limits(self):
        # §5: 4 before 5. A token that may not mint learns nothing from 411, 413, 429 or 507.
        self.assertIn(b" 403 ", self.request("POST", "/v1/tokens", self.reader, "", b"x" * 2000)[:20])
        data = (f"POST /v1/tokens HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.reader}\r\n"
                "Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n").encode()
        self.assertIn(b" 403 ", raw_answer(self.port, data)[:20])
        for _ in range(2):
            self.put("games/sheets/alice", {}, token=self.reader)                 # its two writes a minute
        self.assertEqual(self.put("games/sheets/alice", {}, token=self.reader)[0], 429)
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.reader, body={})[0], 403)
        self.full()
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.reader, body={})[0], 403)

    def test_the_limits_come_before_the_body(self):
        # §5: 5 before 6, for a token that may mint.
        self.assertIn(b" 413 ", self.request("POST", "/v1/tokens", self.org, "", b"{" * 1025)[:20])
        data = (f"POST /v1/tokens HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.org}\r\n\r\n").encode()
        self.assertIn(b" 411 ", raw_answer(self.port, data)[:20])
        for _ in range(2):
            self.assertEqual(self.call("POST", "/v1/tokens", token=self.org, body="not json")[0], 400)
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.org, body="not json")[0], 429)
        self.full()
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.admin, body="not json")[0], 507)

    def test_the_body_comes_before_the_scope_from_the_body(self):
        # §5: 6 before 7: a malformed body that also asks for what the token may not mint is 400.
        for body in (self.mint_body(["admin"], extra=1), self.mint_body(["read:other"], expires="soon"),
                     self.mint_body(["admin", "admin"]), self.mint_body(["mint:games/sheets", "read:Bad"]),
                     json.dumps({"label": " x", "scopes": ["admin"]}).encode()):
            with self.subTest(body=body):
                self.assertIn(b" 400 ", self.request("POST", "/v1/tokens", self.admin_free(), "", body)[:20])

    def admin_free(self) -> str:
        """A fresh mint token, so that the write limit of one does not get in the way."""
        return self.make_token(["write:games/sheets", "mint:games/sheets"], minted_by=self.admin_id)[1]

    def test_the_scope_from_the_body_is_the_same_answer_whatever_is_stored(self):
        # §5: step 7's 403 "is the same, byte for byte, whatever is or is not at the path", and the same as step 4's.
        answers = {}
        # A live collection and its document, a dropped one, one never made, a sibling prefix, a parent.
        for scope in ("read:games/notes", "read:games/notes/bob", "read:games/gone", "read:games/gone/carol",
                      "read:games/never", "read:games/sheets-old", "write:games"):
            answers[scope] = self.request("POST", "/v1/tokens", self.admin_free(), "",
                                          self.mint_body(["read:games/sheets/alice", scope]))
        answers["step 4"] = self.request("POST", "/v1/tokens", self.reader, "", self.mint_body(["read:games/x"]))
        first = next(iter(answers.values()))
        self.assertTrue(first.startswith(b"HTTP/1.0 403 "), first[:80])
        for scope, answer in answers.items():
            self.assertEqual(answer, first, scope)
        self.assertIn(b" 201 ", self.request("POST", "/v1/tokens", self.admin_free(), "",
                                             self.mint_body(["read:games/sheets/alice"]))[:20])

    def test_a_mint_refused_at_step_6_or_7_takes_a_write_slot(self):
        # §5: "Every write request that passes the limit checks takes a slot, whatever happens to it afterwards".
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.org, body=self.mint_body(["admin"]))[0], 403)
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.org, body=b"[]")[0], 400)
        status, headers, _ = self.call("POST", "/v1/tokens", token=self.org,
                                       body=self.mint_body(["read:games/sheets/a"]))
        self.assertEqual(status, 429)
        self.assertIn("retry-after", headers)


class PublicInstanceOrderTest(DocsTestCase):
    """§8: on the public instance "Every call that needs admin ... answers 403 there to any token", and everything a
    write or read token may do works."""

    serves_admin = False

    def test_admin_calls_answer_403_to_every_token_and_documents_work(self):
        self.as_owner("insert into collections (path) values ('games')")
        _, writer = self.make_token(["write:games"])
        self.assertEqual(self.call("POST", "/v1/collections", token=self.admin, body={"path": "x"})[2]["error"],
                         "admin_not_served")
        self.assertEqual(self.call("POST", "/v1/collections", token=writer, body={"path": "x"})[2]["error"],
                         "forbidden")
        self.assertEqual(self.put("games/a", {}, token=writer, create=True)[0], 201)
        self.assertEqual(self.get("games/a", token=writer)[0], 200)


if __name__ == "__main__":
    unittest.main()

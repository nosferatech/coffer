"""Documents and collections over HTTP (design.md §2, §4, §5): get, put, delete, listing, history, the version check
and the collection calls. Each test runs the real service against its own database, as the service's login."""
import http.client
import json
import random
import re
import unittest

import psycopg

from harness import DbTestCase, DocsTestCase
from coffer_service import values

ETAG = re.compile(r"^[1-9][0-9]*-[0-9a-f]{8}$")
WHEN = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")


class PutAndGetTest(DocsTestCase):
    def setUp(self):
        super().setUp()
        self.create("games/sheets")

    def test_a_created_document_reads_back_in_the_envelope(self):
        # §5: "{ "path", "version", "etag", "written_at", "writer", "body" }"; "the answer is the same shape without
        # body"; "The etag is also sent as the HTTP ETag header".
        status, headers, answer = self.put("games/sheets/alice", {"hp": 7}, create=True)
        self.assertEqual(status, 201)
        self.assertEqual(sorted(answer), ["etag", "path", "version", "writer", "writer_id", "written_at"])
        self.assertEqual((answer["path"], answer["version"], answer["writer"], answer["writer_id"]),
                         ("games/sheets/alice", 1, "Operator", self.admin_id))
        self.assertRegex(answer["etag"], ETAG)
        self.assertTrue(answer["etag"].startswith("1-"))
        self.assertRegex(answer["written_at"], WHEN)
        self.assertEqual(headers["etag"], '"%s"' % answer["etag"])
        status, headers, read = self.get("games/sheets/alice")
        self.assertEqual(status, 200)
        self.assertEqual(read, dict(answer, body={"hp": 7}))
        self.assertEqual(headers["etag"], '"%s"' % answer["etag"])

    def test_the_value_is_kept_not_the_bytes(self):
        # §2: "Key order and white space are not preserved, and two documents are equal when their values are equal."
        self.put("games/sheets/alice", '{  "b" : [1,  2],\n "a": {"z": 1, "y": "\\u00e9"} }', create=True)
        self.assertEqual(self.get("games/sheets/alice")[2]["body"], {"a": {"y": "é", "z": 1}, "b": [1, 2]})

    def test_numbers_keep_their_exact_decimal_value(self):
        # The value, not a rounded float: these do not survive a trip through a binary double.
        self.put("games/sheets/alice", '{"a": 1.00000000000000000001, "b": 123456789012345678901234567890, '
                                       '"c": 1.7976931348623157e308}', create=True)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", "/v1/docs/games/sheets/alice", headers={"Authorization": "Bearer " + self.admin})
        raw = conn.getresponse().read().decode()
        conn.close()
        self.assertIn('"a": 1.00000000000000000001', raw)
        self.assertIn('"b": 123456789012345678901234567890', raw)
        self.assertIn('"c": 17976931348623157' + "0" * 292, raw)
        json.loads(raw)

    def test_each_put_adds_the_next_version_and_old_ones_stay(self):
        # §4: "A put adds the next version ... Old versions are never changed or removed"; "?version=N returns an
        # old one".
        etag = self.created("games/sheets/alice", {"n": 1})
        for n in (2, 3):
            status, _, answer = self.put("games/sheets/alice", {"n": n}, etag=etag)
            self.assertEqual((status, answer["version"]), (200, n))
            etag = answer["etag"]
        for n in (1, 2, 3):
            status, headers, read = self.get(f"games/sheets/alice?version={n}")
            self.assertEqual((status, read["version"], read["body"]), (200, n, {"n": n}))
        self.assertEqual(self.get("games/sheets/alice")[2]["body"], {"n": 3})
        self.assertEqual(self.as_owner("select version, kind from versions order by version"),
                         [(1, "put"), (2, "put"), (3, "put")])

    def test_a_missing_document_or_version_is_404_not_found(self):
        self.created("games/sheets/alice", {})
        for path in ("games/sheets/bob", "games/sheets/alice?version=2", "games/sheets/bob?version=1"):
            with self.subTest(path=path):
                status, _, body = self.get(path)
                self.assertEqual((status, body["error"]), (404, "not_found"))

    def test_a_path_that_is_neither_a_collection_nor_a_document_is_404(self):
        # §5: "a collection's path lists it, a collection's path plus one segment is a document, and anything else
        # is 404".
        for path in ("games", "games/sheets/alice/x", "other/alice", "games/sheets-old/alice"):
            with self.subTest(path=path):
                status, _, body = self.get(path)
                self.assertEqual((status, body["error"]), (404, "not_found"))
        for path in ("games/sheets/alice/x", "other/alice", "games/sheets-old/alice"):
            with self.subTest(path=path):
                status, _, body = self.put(path, {}, create=True)
                self.assertEqual((status, body["error"]), (404, "not_found"))

    def test_a_put_to_a_collections_own_path_is_404(self):
        status, _, body = self.put("games/sheets", {}, create=True)
        self.assertEqual((status, body["error"]), (404, "not_found"))

    def test_the_writer_is_the_tokens_label(self):
        # §4: "Each version records which token wrote it and when".
        token_id, writer = self.make_token(["write:games/sheets/alice"], "Alice's sheet")
        self.put("games/sheets/alice", {}, create=True, token=writer)
        self.assertEqual(self.get("games/sheets/alice")[2]["writer"], "Alice's sheet")
        self.assertEqual(self.as_owner("select token_id, writer from versions"), [(token_id, "Alice's sheet")])


class StoredFormTest(DocsTestCase):
    """§2: a document must fit the limit as sent and as stored, so that the body of any read, sent back byte for byte,
    is accepted, and no document reads back larger than max_document_bytes."""

    extra_settings = {"max_document_bytes": 2048}

    def raw_body(self, path: str) -> bytes:
        """The `body` of a read exactly as it came over the wire (it is the answer's last member)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", "/v1/docs/" + path, headers={"Authorization": "Bearer " + self.admin})
        raw = conn.getresponse().read()
        conn.close()
        head, sep, body = raw.partition(b',"body":')
        self.assertTrue(sep and body.endswith(b"}"), raw[:80])
        return body[:-1]

    def test_the_body_of_a_read_sent_back_byte_for_byte_is_accepted(self):
        self.create("games")
        # Compact text that stores at exactly the limit: each "," and ":" gains a space in the stored form.
        # Stored as {"a": [0, 0, ...], "b": "xx..."}: 3n + m + 16 bytes for n zeros and m letters.
        n = 600
        text = '{"a":[' + ",".join(["0"] * n) + '],"b":"' + "x" * (2048 - 16 - 3 * n) + '"}'
        self.assertLess(len(text), 1500)
        self.assertEqual(self.put("games/a", text, create=True)[0], 201)
        body = self.raw_body("games/a")
        self.assertEqual(len(body), 2048)
        etag = self.get("games/a")[2]["etag"]
        self.assertEqual(self.put("games/a", body, etag=etag)[0], 200)
        self.assertEqual(self.raw_body("games/a"), body)
        status, _, answer = self.put("games/b", text.replace('"b":"', '"b":"x'), create=True)    # one byte more
        self.assertEqual((status, answer["error"]), (413, "too_large"))

    def test_no_document_reads_back_larger_than_the_limit(self):
        self.create("games")
        rnd = random.Random(3)
        for i in range(40):
            items = ",".join(rnd.choice(['0', '"\\u00e9"', '"\\n"', '{}', '[]', '1e2', '"a\\"b"', 'true'])
                             for _ in range(rnd.randint(1, 400)))
            status, _, _ = self.put(f"games/d{i}", '{"k":[%s]}' % items, create=True)
            self.assertIn(status, (201, 413))
            if status == 201:
                self.assertLessEqual(len(self.raw_body(f"games/d{i}")), 2048)


class StoredLengthAgainstPostgresTest(DbTestCase):
    """The stored length values.parse computes, compared with the length of the text Postgres returns for the same
    value (`jsonb::text`), on a fuzzed sample: never below it, and in fact equal."""

    def test_the_computed_length_equals_postgres(self):
        rnd = random.Random(11)
        strings = ["", "a", "é", "\\u00e9", "\\/", "/", "\\n", "\\t", "\\r", "\\b", "\\f", "\\u0001", "\\u001f",
                   "\\u007f", '\\"', "\\\\", "\\ud83d\\ude00", "😀", "\\u2028", "\u2029", "ſ", "\\u00E9x"]
        numbers = ["0", "-0", "-0.0", "0e5", "1", "-1", "12.50", "1e3", "1E+2", "1.5e-3", "-1e-5", "123456789012345678901",
                   "1.7976931348623157e308", "5e-324", "1e1000", "0.000", "1e131071", "1e-16383", "-12345.678e-2"]

        def value(depth):
            kind = rnd.random()
            if depth > 3 or kind < 0.35:
                return rnd.choice(numbers + ["true", "false", "null"])
            if kind < 0.6:
                return '"' + "".join(rnd.choice(strings) for _ in range(rnd.randint(0, 5))) + '"'
            if kind < 0.8:
                return "[" + rnd.choice(["", " ", "\n"]).join(
                    value(depth + 1) + rnd.choice(["", " "]) + "," for _ in range(rnd.randint(0, 4))).rstrip(",") + "]"
            return obj(depth + 1)

        def obj(depth):
            keys = list({("k" + rnd.choice(strings) + str(i)) for i in range(rnd.randint(0, 4))})
            return "{" + ", ".join('"%s" : %s' % (k, value(depth)) for k in keys) + " }"
        compared = 0
        with psycopg.connect(self.owner_dsn, autocommit=True) as conn:
            for _ in range(600):
                text = obj(0)
                try:
                    parsed = values.parse(text.encode("utf-8"))
                except values.Refused:
                    continue
                (pg,) = conn.execute("select octet_length((%s::text)::jsonb::text)", (text,)).fetchone()
                self.assertEqual(parsed.stored, pg, text[:200])
                compared += 1
        self.assertGreater(compared, 500)


class VersionCheckTest(DocsTestCase):
    """§4: "A put or delete must say which version it is based on." """

    def setUp(self):
        super().setUp()
        self.create("games/sheets")

    def assertConflict(self, answer, current):
        status, _, body = answer
        self.assertEqual((status, body["error"]), (412, "version_conflict"))
        self.assertEqual(body["current"], current)

    def test_a_put_with_neither_header_is_428(self):
        status, _, body = self.put("games/sheets/alice", {})
        self.assertEqual((status, body["error"]), (428, "precondition_required"))
        self.created("games/sheets/alice", {"n": 1})
        status, _, body = self.put("games/sheets/alice", {"n": 2})
        self.assertEqual((status, body["error"]), (428, "precondition_required"))
        self.assertEqual(self.as_owner("select count(*) from versions"), [(1,)])

    def test_if_match_star_is_400(self):
        # "If-Match: * is refused (400): a writer always names the version it means."
        self.created("games/sheets/alice", {})
        status, _, body = self.put("games/sheets/alice", {}, headers={"If-Match": "*"})
        self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertIn("* is not taken", body["message"])

    def test_if_match_takes_the_etag_with_or_without_quotes_and_with_w(self):
        # §5: "If-Match accepts the etag with or without quotes and with a W/ prefix."
        etag = self.created("games/sheets/alice", {"n": 0})
        for n, form in enumerate(('"{}"', "{}", 'W/"{}"', "W/{}"), start=1):
            with self.subTest(form=form):
                status, _, answer = self.put("games/sheets/alice", {"n": n},
                                             headers={"If-Match": form.format(etag)})
                self.assertEqual(status, 200, answer)
                etag = answer["etag"]

    def test_a_stale_etag_is_412_with_the_current_version_and_writes_nothing(self):
        first = self.created("games/sheets/alice", {"n": 1})
        status, _, second = self.put("games/sheets/alice", {"n": 2}, etag=first)
        self.assertEqual(status, 200)
        self.assertConflict(self.put("games/sheets/alice", {"n": 3}, etag=first),
                            {k: second[k] for k in ("path", "version", "etag", "written_at", "writer", "writer_id")})
        self.assertEqual(self.get("games/sheets/alice")[2]["body"], {"n": 2})
        self.assertEqual(self.as_owner("select count(*) from versions"), [(2,)])

    def test_the_same_number_with_another_random_part_is_412(self):
        # §4: "A number alone can come back with different content ... the random id makes the two tell apart."
        etag = self.created("games/sheets/alice", {})
        other = "1-" + ("0" * 8 if etag[2:] != "0" * 8 else "1" * 8)
        status, _, body = self.put("games/sheets/alice", {"n": 2}, etag=other)
        self.assertEqual((status, body["error"]), (412, "version_conflict"))
        self.assertEqual(self.put("games/sheets/alice", {"n": 2}, etag=etag)[0], 200)

    def test_if_match_on_a_missing_or_deleted_document_is_412(self):
        # "If-Match on a missing or deleted document gets 412 (with what is there now)", even with the tombstone's
        # own etag: the put's state is judged only by this check.
        self.assertConflict(self.put("games/sheets/alice", {}, etag="1-00000000"), None)
        etag = self.created("games/sheets/alice", {})
        status, _, tomb = self.delete("games/sheets/alice", etag)
        self.assertEqual(status, 200)
        self.assertConflict(self.put("games/sheets/alice", {}, etag=tomb["etag"]), tomb)
        self.assertEqual(tomb["deleted"], True)

    def test_if_none_match_creates_only_where_there_is_no_live_version(self):
        # "To create a document that does not exist (or whose newest version is a tombstone), the put sends
        # If-None-Match: *" ... "and so does If-None-Match: * on a live one" (412).
        etag = self.created("games/sheets/alice", {"n": 1})
        status, _, body = self.put("games/sheets/alice", {"n": 2}, create=True)
        self.assertEqual((status, body["error"], body["current"]["etag"]), (412, "version_conflict", etag))
        self.assertEqual(self.delete("games/sheets/alice", etag)[0], 200)
        status, _, answer = self.put("games/sheets/alice", {"n": 3}, create=True)
        self.assertEqual((status, answer["version"]), (201, 3))
        self.assertEqual(self.get("games/sheets/alice")[2]["body"], {"n": 3})

    def test_two_if_match_headers_are_400(self):
        import socket
        etag = self.created("games/sheets/alice", {})
        data = (f"PUT /v1/docs/games/sheets/alice HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}"
                f'\r\nIf-Match: "{etag}"\r\nIf-Match: "{etag}"\r\nContent-Length: 2\r\n\r\n{{}}').encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as s:
            s.sendall(data)
            answer = s.recv(65536)
        self.assertTrue(answer.startswith(b"HTTP/1.0 400 "), answer[:60])
        self.assertEqual(self.put("games/sheets/alice", {}, etag=etag)[0], 200)

    def test_malformed_conditional_headers_are_400(self):
        etag = self.created("games/sheets/alice", {})
        for headers in ({"If-Match": f'"{etag}", "{etag}"'}, {"If-Match": "nonsense"}, {"If-Match": f'"{etag}'},
                        {"If-Match": "0-00000000"}, {"If-Match": etag.upper() + "A"},
                        {"If-Match": f'"{etag}"', "If-None-Match": "*"}, {"If-None-Match": f'"{etag}"'},
                        {"If-Match": ""}):
            with self.subTest(headers=headers):
                status, _, body = self.put("games/sheets/alice", {"n": 1}, headers=headers)
                self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.as_owner("select count(*) from versions"), [(1,)])


class DeleteTest(DocsTestCase):
    def setUp(self):
        super().setUp()
        self.create("games/sheets")

    def test_a_delete_adds_a_tombstone_and_a_read_is_404_deleted(self):
        # §4: "A delete adds a tombstone version (no content)"; §5: "deleted (the newest version is a tombstone; the
        # answer carries its version and etag)".
        etag = self.created("games/sheets/alice", {"n": 1})
        status, headers, tomb = self.delete("games/sheets/alice", etag)
        self.assertEqual(status, 200)
        self.assertEqual(sorted(tomb), ["deleted", "etag", "path", "version", "writer", "writer_id", "written_at"])
        self.assertEqual((tomb["version"], tomb["deleted"]), (2, True))
        self.assertEqual(headers["etag"], '"%s"' % tomb["etag"])
        status, _, body = self.get("games/sheets/alice")
        self.assertEqual((status, body["error"], body["version"], body["etag"]), (404, "deleted", 2, tomb["etag"]))
        self.assertEqual(self.as_owner("select version, kind, body is null from versions order by version"),
                         [(1, "put", False), (2, "delete", True)])

    def test_an_old_tombstone_version_reads_as_200_deleted(self):
        # §5: "?version=N for an old one (a tombstone version answers 200 with deleted)".
        etag = self.created("games/sheets/alice", {})
        tomb = self.delete("games/sheets/alice", etag)[2]
        self.put("games/sheets/alice", {"back": True}, create=True)
        status, _, body = self.get("games/sheets/alice?version=2")
        self.assertEqual((status, body), (200, tomb))
        self.assertEqual(self.get("games/sheets/alice?version=1")[2]["body"], {})

    def test_a_delete_of_a_missing_or_deleted_document_is_404_before_the_version_check(self):
        # §4: "A delete of a document that is missing or already deleted gets 404"; §5: existence (8) comes before
        # the version check (9), so even without If-Match.
        for etag in (None, "1-00000000"):
            status, _, body = self.delete("games/sheets/alice", etag)
            self.assertEqual((status, body["error"]), (404, "not_found"))
        etag = self.created("games/sheets/alice", {})
        tomb = self.delete("games/sheets/alice", etag)[2]
        for etag in (None, tomb["etag"]):
            status, _, body = self.delete("games/sheets/alice", etag)
            self.assertEqual((status, body["error"], body["etag"]), (404, "deleted", tomb["etag"]))

    def test_a_delete_names_its_version_with_if_match(self):
        first = self.created("games/sheets/alice", {"n": 1})
        status, _, body = self.delete("games/sheets/alice", None)
        self.assertEqual((status, body["error"]), (428, "precondition_required"))
        second = self.put("games/sheets/alice", {"n": 2}, etag=first)[2]["etag"]
        status, _, body = self.delete("games/sheets/alice", first)
        self.assertEqual((status, body["error"], body["current"]["etag"]), (412, "version_conflict", second))
        status, _, body = self.call("DELETE", "/v1/docs/games/sheets/alice", token=self.admin,
                                    headers={"If-None-Match": "*"})
        self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.delete("games/sheets/alice", second)[0], 200)

    def test_history_rows_are_never_changed(self):
        # §1: "Every change is a new version, and nothing is overwritten or deleted"; the login cannot UPDATE or
        # DELETE versions (§7), and a whole put, delete, put cycle needs neither.
        etag = self.created("games/sheets/alice", {"n": 1})
        before = self.as_owner("select path, version, write_id, body::text, kind, written_at, token_id, writer "
                               "from versions")
        etag = self.delete("games/sheets/alice", etag)[2]["etag"]
        self.put("games/sheets/alice", {"n": 2}, create=True)
        after = self.as_owner("select path, version, write_id, body::text, kind, written_at, token_id, writer "
                              "from versions order by version")
        self.assertEqual(after[:1], before)
        self.assertEqual([r[1] for r in after], [1, 2, 3])


class ListingTest(DocsTestCase):
    def setUp(self):
        super().setUp()
        self.create("games/sheets")
        self.create("games/sheets-old")
        self.etags = {name: self.created(f"games/sheets/{name}", {"name": name}) for name in ("carol", "alice", "bob")}
        self.created("games/sheets-old/zed", {})
        for neighbour in ("a", "games/zz"):          # collections before and after games/sheets/ in byte order
            self.create(neighbour)
            self.created(neighbour + "/doc", {})
        # A row no collection owns (written in SQL): one segment too deep for a document of games/sheets.
        self.as_owner("insert into versions (path, version, write_id, body, kind, writer) values "
                      "('games/sheets/alice/deeper', 1, '00000000', '{}', 'put', 'sql')")
        self.tomb = self.delete("games/sheets/bob", self.etags["bob"])[2]

    def listing(self, query=""):
        status, _, body = self.call("GET", "/v1/docs/games/sheets" + query, token=self.admin)
        self.assertEqual(status, 200, body)
        return body

    def test_a_listing_gives_each_live_document_without_its_body_in_path_order(self):
        # §5: "{"collection": "...", "documents": [...]} without bodies"; not the sibling games/sheets-old.
        body = self.listing()
        self.assertEqual(body["collection"], "games/sheets")
        self.assertEqual([(d["path"], d["etag"]) for d in body["documents"]],
                         [("games/sheets/alice", self.etags["alice"]), ("games/sheets/carol", self.etags["carol"])])
        self.assertTrue(all(sorted(d) == ["etag", "path", "version", "writer", "writer_id", "written_at"]
                            for d in body["documents"]))

    def test_expand_includes_each_body(self):
        body = self.listing("?expand=1")
        self.assertEqual([d["body"] for d in body["documents"]], [{"name": "alice"}, {"name": "carol"}])
        self.assertEqual(self.listing("?expand=0"), self.listing())

    def test_deleted_also_lists_tombstoned_documents(self):
        # "?deleted=1 also lists documents whose newest version is a tombstone"
        body = self.listing("?deleted=1&expand=1")
        self.assertEqual([d["path"] for d in body["documents"]],
                         ["games/sheets/alice", "games/sheets/bob", "games/sheets/carol"])
        self.assertEqual(body["documents"][1], self.tomb)

    def test_the_query_is_checked(self):
        for query in ("?expand=2", "?expand", "?deleted=yes", "?expand=1&expand=1", "?limit=5", "?version=1",
                      "?version=0"):
            with self.subTest(query=query):
                status, _, body = self.call("GET", "/v1/docs/games/sheets" + query, token=self.admin)
                self.assertEqual((status, body["error"]), (400, "bad_request"))
        for query in ("?expand=1", "?deleted=1", "?version=x", "?version=2147483648", "?before=1"):
            with self.subTest(query=query):
                status, _, body = self.call("GET", "/v1/docs/games/sheets/alice" + query, token=self.admin)
                self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.call("GET", "/v1/docs/games/sheets/alice?version=2147483647",
                                   token=self.admin)[0], 404)


class WriterIdTest(DocsTestCase):
    """Ruling (design.md §3, §4): a label is chosen by whoever minted the token and is not verified, so every place a
    version is shown carries `writer_id`, the writing token's id, next to `writer`; `null` for a version written by
    no token."""

    def test_writer_id_names_the_token_wherever_a_version_is_shown(self):
        self.create("games/sheets")
        org = self.call("POST", "/v1/tokens", token=self.admin,
                        body={"label": "Organiser", "scopes": ["write:games/sheets", "mint:games/sheets"]})[2]
        fake = self.call("POST", "/v1/tokens", token=org["token"],
                         body={"label": "Operator", "scopes": ["write:games/sheets/alice"]})[2]
        etag = self.created("games/sheets/alice", {"n": 1})                       # by the real admin, "Operator"
        status, _, mine = self.put("games/sheets/alice", {"n": 2}, token=fake["token"], etag=etag)
        self.assertEqual((status, mine["writer"], mine["writer_id"]), (200, "Operator", fake["id"]))
        self.assertEqual(self.get("games/sheets/alice")[2]["writer_id"], fake["id"])
        listed = self.call("GET", "/v1/docs/games/sheets", token=self.admin)[2]["documents"]
        self.assertEqual([d["writer_id"] for d in listed], [fake["id"]])
        expanded = self.call("GET", "/v1/docs/games/sheets?expand=1", token=self.admin)[2]["documents"]
        self.assertEqual([d["writer_id"] for d in expanded], [fake["id"]])
        history = self.call("GET", "/v1/history/games/sheets/alice", token=self.admin)[2]["versions"]
        self.assertEqual([(v["writer"], v["writer_id"]) for v in history],
                         [("Operator", fake["id"]), ("Operator", self.admin_id)])
        status, _, conflict = self.put("games/sheets/alice", {"n": 3}, etag=etag)
        self.assertEqual((status, conflict["current"]["writer_id"]), (412, fake["id"]))
        old = self.call("GET", "/v1/docs/games/sheets/alice?version=1", token=self.admin)[2]
        self.assertEqual(old["writer_id"], self.admin_id)
        status, _, tomb = self.delete("games/sheets/alice", mine["etag"], token=fake["token"])
        self.assertEqual((status, tomb["writer_id"]), (200, fake["id"]))

    def test_a_version_written_by_no_token_has_a_null_writer_id(self):
        # As a restore will write them (§7: token_id "empty for a version loaded from a backup").
        self.create("games/sheets")
        self.as_owner("insert into versions (path, version, write_id, body, kind, token_id, writer) values "
                      "('games/sheets/old', 1, '0123abcd', '{}', 'put', null, 'Restored')")
        for answer in (self.get("games/sheets/old")[2],
                       self.call("GET", "/v1/docs/games/sheets", token=self.admin)[2]["documents"][0],
                       self.call("GET", "/v1/history/games/sheets/old", token=self.admin)[2]["versions"][0]):
            self.assertEqual((answer["writer"], answer["writer_id"]), ("Restored", None))
        status, _, conflict = self.put("games/sheets/old", {}, create=True)
        self.assertEqual((status, conflict["current"]["writer_id"]), (412, None))


class ExpandCapTest(DocsTestCase):
    """§5: a listing answer larger than max_restore_bytes, with or without expand=1, is refused with 413 too_large,
    the rule of a backup that is too large (§6)."""

    extra_settings = {"max_restore_bytes": 1024}

    def test_bodies_over_the_cap_are_refused_and_under_it_pass(self):
        self.create("games/sheets")
        self.created("games/sheets/a", {"x": "a" * 600})
        self.assertEqual(self.call("GET", "/v1/docs/games/sheets?expand=1", token=self.admin)[0], 200)
        self.created("games/sheets/b", {"x": "b" * 600})
        status, _, body = self.call("GET", "/v1/docs/games/sheets?expand=1", token=self.admin)
        self.assertEqual((status, body["error"]), (413, "too_large"))
        self.assertEqual(self.call("GET", "/v1/docs/games/sheets", token=self.admin)[0], 200)
        self.assertEqual(self.call("GET", "/v1/health")[0], 200)          # the pool's connection still works
        self.assertEqual(self.get("games/sheets/b")[0], 200)

    def test_a_listing_without_bodies_is_capped_too_and_counted_exactly(self):
        self.create("games/sheets")
        n = 0
        while True:
            status, _, body = self.call("GET", "/v1/docs/games/sheets", token=self.admin)
            if status != 200:
                break
            size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
            self.assertLessEqual(size, 1024)
            last = body["documents"][-1] if body["documents"] else None
            self.created(f"games/sheets/doc-{n:03}", {})
            n += 1
        self.assertEqual((status, body["error"]), (413, "too_large"))
        self.assertGreater(n, 3)
        # The answer that was refused would have been the last one that passed plus one more entry of the same
        # length (each entry carries writer and writer_id; the paths differ only in their number) and a comma: over
        # the cap, counted to the byte.
        entry = len(json.dumps(last, ensure_ascii=False, separators=(",", ":")).encode())
        self.assertIn('"writer_id":"%s"' % self.admin_id, json.dumps(last, separators=(",", ":")))
        self.assertGreater(size + entry + 1, 1024)

    def test_the_cap_counts_the_answer_to_the_byte(self):
        # With a writer whose label is not ASCII (characters and bytes differ): the cap set to the answer's exact
        # size passes it, one byte less refuses it.
        import dataclasses
        self.create("games/sheets")
        _, writer = self.make_token(["write:games/sheets"], "Écrivain ünd Schreiber")
        for name in ("a", "b", "c"):
            self.put(f"games/sheets/{name}", {"é": name}, create=True, token=writer)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", "/v1/docs/games/sheets?expand=1", headers={"Authorization": "Bearer " + self.admin})
        size = len(conn.getresponse().read())
        conn.close()
        settings = self.server.app.settings
        for cap, status in ((size, 200), (size - 1, 413)):
            with self.subTest(cap=cap):
                self.server.app.settings = dataclasses.replace(settings, max_restore_bytes=cap)
                self.assertEqual(self.call("GET", "/v1/docs/games/sheets?expand=1", token=self.admin)[0], status)


class HistoryTest(DocsTestCase):
    def setUp(self):
        super().setUp()
        self.create("games/sheets")
        etag = self.created("games/sheets/alice", {"n": 1})
        etag = self.put("games/sheets/alice", {"n": 2}, etag=etag)[2]["etag"]
        self.tomb = self.delete("games/sheets/alice", etag)[2]

    def history(self, path="games/sheets/alice", query=""):
        return self.call("GET", f"/v1/history/{path}{query}", token=self.admin)

    def test_history_lists_every_version_newest_first_without_bodies(self):
        # §5: "{"path": "...", "versions": [...]}: every version without its body", including a tombstone, and it
        # works for a deleted document (that is how one finds what to restore).
        status, _, body = self.history()
        self.assertEqual(status, 200)
        self.assertEqual(body["path"], "games/sheets/alice")
        self.assertEqual([v["version"] for v in body["versions"]], [3, 2, 1])
        self.assertEqual(body["versions"][0], self.tomb)
        self.assertTrue(all("body" not in v for v in body["versions"]))
        self.assertIsNone(body["next"])

    def test_history_comes_a_page_at_a_time(self):
        body = self.history(query="?limit=2")[2]
        self.assertEqual(([v["version"] for v in body["versions"]], body["next"]), ([3, 2], 2))
        body = self.history(query="?limit=2&before=2")[2]
        self.assertEqual(([v["version"] for v in body["versions"]], body["next"]), ([1], None))
        body = self.history(query="?before=1")[2]
        self.assertEqual((body["versions"], body["next"]), ([], None))
        for query in ("?limit=0", "?limit=1001", "?before=0", "?expand=1"):
            with self.subTest(query=query):
                self.assertEqual(self.history(query=query)[0], 400)
        self.assertEqual(self.history(query="?limit=1000")[0], 200)

    def test_history_of_what_is_not_a_document_is_404(self):
        for path in ("games/sheets/bob", "games/sheets", "games/other/x"):
            with self.subTest(path=path):
                status, _, body = self.history(path)
                self.assertEqual((status, body["error"]), (404, "not_found"))
        status, _, body = self.history("games/sheets/bob", "?before=5")
        self.assertEqual((status, body["error"]), (404, "not_found"))


class CollectionsTest(DocsTestCase):
    def test_create_list_drop_and_undrop(self):
        made = self.create("games/sheets")
        self.assertEqual(sorted(made), ["created_at", "dropped_at", "path"])
        self.assertEqual((made["path"], made["dropped_at"]), ("games/sheets", None))
        self.assertRegex(made["created_at"], WHEN)
        self.create("notes")
        status, _, dropped = self.call("DELETE", "/v1/collections/notes", token=self.admin)
        self.assertEqual(status, 200)
        self.assertRegex(dropped["dropped_at"], WHEN)
        status, _, body = self.call("GET", "/v1/collections", token=self.admin)
        self.assertEqual((status, [c["path"] for c in body["collections"]]), (200, ["games/sheets", "notes"]))
        self.assertEqual(body["collections"][1], dropped)
        status, _, back = self.call("POST", "/v1/collections/notes/undrop", token=self.admin)
        self.assertEqual((status, back), (200, dict(dropped, dropped_at=None)))

    def test_a_path_that_clashes_with_another_collection_is_409(self):
        # §2: "No collection path is a prefix of another, compared a whole segment at a time ... A dropped
        # collection still counts"; §5: "(409)".
        self.create("games/sheets")
        self.create("old/notes")
        self.drop("old/notes")
        for path, existing in (("games/sheets", "games/sheets"), ("games", "games/sheets"),
                               ("games/sheets/alice", "games/sheets"), ("old", "old/notes"),
                               ("old/notes/x", "old/notes"), ("old/notes", "old/notes")):
            with self.subTest(path=path):
                status, _, body = self.call("POST", "/v1/collections", token=self.admin, body={"path": path})
                self.assertEqual((status, body["error"], body["collection"]), (409, "collection_clash", existing))
        for path in ("games/sheets-old", "games/sheet", "games/notes", "old/notes-2"):
            with self.subTest(path=path):
                self.create(path)

    def test_a_dropped_collection_answers_collection_dropped_to_every_call(self):
        # §4: "While a collection is dropped, every read and write of it and of its documents answers 404
        # collection_dropped. Its history stays untouched."
        self.create("games/sheets")
        etag = self.created("games/sheets/alice", {"n": 1})
        rows = self.as_owner("select * from versions")
        self.drop("games/sheets")
        for method, path, headers in (("GET", "/v1/docs/games/sheets/alice", {}),
                                      ("GET", "/v1/docs/games/sheets/alice?version=1", {}),
                                      ("GET", "/v1/docs/games/sheets", {}),
                                      ("GET", "/v1/docs/games/sheets/nobody", {}),
                                      ("GET", "/v1/history/games/sheets/alice", {}),
                                      ("DELETE", "/v1/docs/games/sheets/alice", {"If-Match": etag}),
                                      ("PUT", "/v1/docs/games/sheets/alice", {"If-Match": etag}),
                                      ("PUT", "/v1/docs/games/sheets/bob", {"If-None-Match": "*"}),
                                      ("DELETE", "/v1/collections/games/sheets", {})):
            with self.subTest(method=method, path=path):
                status, _, body = self.call(method, path, token=self.admin, headers=headers,
                                            body={} if method == "PUT" else None)
                self.assertEqual((status, body["error"]), (404, "collection_dropped"))
        self.assertEqual(self.as_owner("select * from versions"), rows)

    def test_undrop_brings_every_document_back_as_it_was(self):
        # §4: "Every document is exactly as it was, with the same versions and etags. A document that was deleted
        # before the drop stays deleted."
        self.create("games/sheets")
        etag = self.created("games/sheets/alice", {"n": 1})
        bob = self.created("games/sheets/bob", {"n": 2})
        self.delete("games/sheets/bob", bob)
        before = self.get("games/sheets/alice")[2]
        self.drop("games/sheets")
        self.assertEqual(self.call("POST", "/v1/collections/games/sheets/undrop", token=self.admin)[0], 200)
        self.assertEqual(self.get("games/sheets/alice")[2], before)
        self.assertEqual(self.get("games/sheets/bob")[2]["error"], "deleted")
        self.assertEqual(self.put("games/sheets/alice", {"n": 3}, etag=etag)[0], 200)

    def test_drop_and_undrop_in_the_wrong_state(self):
        # Rulings in §5: a missing collection is 404 not_found; dropping a dropped one 404 collection_dropped;
        # undropping a live one 409 not_dropped.
        for method, path in (("DELETE", "/v1/collections/nothing"), ("POST", "/v1/collections/nothing/undrop")):
            status, _, body = self.call(method, path, token=self.admin)
            self.assertEqual((status, body["error"]), (404, "not_found"))
        self.create("games")
        status, _, body = self.call("POST", "/v1/collections/games/undrop", token=self.admin)
        self.assertEqual((status, body["error"]), (409, "not_dropped"))
        self.drop("games")
        status, _, body = self.call("DELETE", "/v1/collections/games", token=self.admin)
        self.assertEqual((status, body["error"]), (404, "collection_dropped"))

    def test_a_collection_named_undrop_is_reachable(self):
        # The undrop address ends in /undrop; a collection whose last segment is "undrop" is still dropped and
        # brought back by its own address.
        self.create("x/undrop")
        self.drop("x/undrop")
        self.assertEqual(self.call("POST", "/v1/collections/x/undrop/undrop", token=self.admin)[0], 200)
        status, headers, _ = self.call("GET", "/v1/collections/x/undrop", token=self.admin)
        self.assertEqual((status, headers["allow"]), (405, "DELETE, POST"))

    def test_the_create_body_is_checked(self):
        for body in ('{"path": "games", "x": 1}', "{}", '{"path": 7}', '{"path": "Games"}', '{"path": "a/"}',
                     "[]", "not json", '{"path": "a", "path": "b"}'):
            with self.subTest(body=body):
                status, _, answer = self.call("POST", "/v1/collections", token=self.admin, body=body)
                self.assertEqual((status, answer["error"]), (400, "bad_request"))
        self.assertEqual(self.as_owner("select count(*) from collections"), [(0,)])

    def test_collection_calls_need_admin(self):
        # §5: GET, POST /v1/collections, DELETE /v1/collections/<path> and the undrop need admin.
        self.create("games")
        _, writer = self.make_token(["write:games", "mint:games"])
        for method, path, body in (("GET", "/v1/collections", None), ("POST", "/v1/collections", {"path": "x"}),
                                   ("DELETE", "/v1/collections/games", None),
                                   ("POST", "/v1/collections/games/undrop", None)):
            with self.subTest(method=method, path=path):
                status, _, answer = self.call(method, path, token=writer, body=body)
                self.assertEqual((status, answer["error"]), (403, "forbidden"))
        self.assertEqual(self.as_owner("select path, dropped_at from collections"), [("games", None)])


class BodyNeverLoggedTest(DocsTestCase):
    """§8: "The service logs one line per request ... and never a token, a document's body or a connection string." """

    def test_no_body_reaches_the_log_whatever_the_answer(self):
        self.create("games")
        marker = "body-marker-do-not-log"
        with self.assertLogs("coffer", level="INFO") as logs:
            etag = self.put("games/a", {marker: marker}, create=True)[2]["etag"]
            self.put("games/a", {marker: 1}, etag="1-00000000")                            # 412
            self.put("games/a", '{"%s": NaN}' % marker, etag=etag)                         # 400
            self.put("games/a", '{"%s": 1, "%s": 2}' % (marker, marker), etag=etag)         # 400
            self.put("games/never/a", {marker: 1}, create=True)                            # 404
            self.get("games/a")
            self.call("GET", "/v1/docs/games?expand=1", token=self.admin)
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(len(lines), 7, lines)
        self.assertNotIn(marker, "\n".join(lines))

    def test_a_value_postgres_refuses_is_400_and_not_logged(self):
        # The backstop behind the validator: were a value to reach Postgres and be refused there, the answer is 400
        # and Postgres's message, which quotes the body, is not logged.
        from coffer_service import values
        self.create("games")
        real = values.document
        values.document = lambda raw, limit: raw.decode()                                  # the validator skipped
        self.addCleanup(setattr, values, "document", real)
        with self.assertLogs("coffer", level="INFO") as logs:
            status, _, body = self.put("games/a", '{"secret-text": "\\u0000 \u0000"}', create=True)
        self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertNotIn("secret-text", "\n".join(r.getMessage() for r in logs.records))
        self.assertEqual(self.as_owner("select count(*) from versions"), [(0,)])


if __name__ == "__main__":
    unittest.main()

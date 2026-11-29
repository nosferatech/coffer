"""Backup (design.md §6): `GET /v1/backup?path=<p>&path=<q>`, with and without history.

"Backup needs read on every path it names (and admin when it includes history). A path may be one collection or a
subtree such as games, which backs up every collection below it. Tombstoned documents and dropped collections are
left out unless history is included." """
import dataclasses
import unittest
from datetime import datetime, timezone
from unittest import mock

from harness import DocsTestCase
from test_order import raw_answer, without_date
from coffer_service import store

ENVELOPE = ["path", "version", "etag", "written_at", "writer", "writer_id", "body"]


class BackupTestCase(DocsTestCase):
    def backup(self, *paths: str, token=None, history: bool = False, extra: str = ""):
        query = "&".join("path=" + p for p in paths) + ("&history=1" if history else "") + extra
        return self.call("GET", "/v1/backup?" + query, token=token or self.admin)

    def setUp(self):
        super().setUp()
        self.create("games/sheets")
        self.create("games/notes")
        self.create("games/gone")
        self.create("other")
        self.alice1 = self.created("games/sheets/alice", {"hp": 7})
        status, _, answer = self.put("games/sheets/alice", {"hp": 6}, etag=self.alice1)
        self.alice2 = answer["etag"]
        bob = self.created("games/sheets/bob", {"hp": 1})
        self.bob_tomb = self.delete("games/sheets/bob", bob)[2]["etag"]
        self.created("games/notes/n1", {"text": "\u00e9 \u2028 \\ \" /"})
        self.created("games/gone/carol", {"n": 1})
        self.drop("games/gone")
        self.created("other/x", {"n": 1})


class BackupFormatTest(BackupTestCase):
    def test_a_backup_holds_the_newest_live_documents_in_the_envelope_shape(self):
        status, _, body = self.backup("games")
        self.assertEqual(status, 200)
        self.assertEqual(list(body), ["format", "made_at", "collections"])
        self.assertEqual(body["format"], "coffer-backup/1")
        self.assertRegex(body["made_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")
        # The dropped collection and the tombstoned document are left out; collections and documents in path order.
        self.assertEqual([c["path"] for c in body["collections"]], ["games/notes", "games/sheets"])
        self.assertEqual([list(c) for c in body["collections"]], [["path", "documents"]] * 2)
        sheets = body["collections"][1]["documents"]
        self.assertEqual([d["path"] for d in sheets], ["games/sheets/alice"])
        self.assertEqual(list(sheets[0]), ENVELOPE)
        self.assertEqual((sheets[0]["etag"], sheets[0]["body"], sheets[0]["writer"], sheets[0]["writer_id"]),
                         (self.alice2, {"hp": 6}, "Operator", self.admin_id))
        self.assertEqual(body["collections"][0]["documents"][0]["body"], {"text": "\u00e9 \u2028 \\ \" /"})

    def test_with_history_every_version_oldest_first_tombstones_and_dropped_collections(self):
        status, _, body = self.backup("games", history=True)
        self.assertEqual(status, 200)
        paths = [c["path"] for c in body["collections"]]
        self.assertEqual(paths, ["games/gone", "games/notes", "games/sheets"])
        gone = body["collections"][0]
        self.assertEqual(list(gone), ["path", "dropped_at", "documents"])
        self.assertRegex(gone["dropped_at"], r"Z$")
        self.assertNotIn("dropped_at", body["collections"][1])
        sheets = body["collections"][2]["documents"]
        self.assertEqual([list(d) for d in sheets], [["path", "versions"]] * 2)
        alice, bob = sheets
        self.assertEqual([v["etag"] for v in alice["versions"]], [self.alice1, self.alice2])
        self.assertEqual([v["body"] for v in alice["versions"]], [{"hp": 7}, {"hp": 6}])
        self.assertEqual(list(alice["versions"][0]), ENVELOPE)
        self.assertEqual(bob["versions"][1]["etag"], self.bob_tomb)
        self.assertEqual(bob["versions"][1]["deleted"], True)
        self.assertNotIn("body", bob["versions"][1])
        self.assertEqual(gone["documents"][0]["versions"][0]["body"], {"n": 1})

    def test_several_overlapping_and_repeated_paths_back_up_each_collection_once(self):
        status, _, body = self.backup("other", "games/sheets", "games", "games/sheets")
        self.assertEqual(status, 200)
        self.assertEqual([c["path"] for c in body["collections"]], ["games/notes", "games/sheets", "other"])

    def test_a_collection_with_no_live_document_is_still_listed(self):
        self.create("empty")
        status, _, body = self.backup("empty")
        self.assertEqual((status, body["collections"]), (200, [{"path": "empty", "documents": []}]))

    def test_a_path_that_holds_no_collection_or_is_a_document(self):
        # §6, with the rulings: a document's path is 400 after the scope; nothing at or below the path is 404
        # not_found; a dropped collection's own path, without history, 404 collection_dropped. Each names the path.
        for path, status, code in (("games/sheets/alice", 400, "bad_request"), ("games/sheets/nobody", 400,
                                   "bad_request"), ("nothing", 404, "not_found"), ("games/never", 404, "not_found"),
                                   ("games/sheets/alice/deeper", 404, "not_found"),
                                   ("games/gone", 404, "collection_dropped")):
            with self.subTest(path=path):
                answer = self.backup("games/notes", path)
                self.assertEqual((answer[0], answer[2]["error"], answer[2]["path"]), (status, code, path))
        # With history, the dropped collection is backed up; a subtree whose only collection is dropped is empty.
        self.assertEqual(self.backup("games/gone", history=True)[0], 200)
        self.create("attic/box")
        self.drop("attic/box")
        self.assertEqual(self.backup("attic")[2]["collections"], [])

    def test_the_query_is_checked_before_the_token(self):
        # §5: a bad query is 400 at step 2, before the token.
        for query in ("", "path=", "path=Games", "path=a%25b", "path=a//b", "path=games&history=2",
                      "path=games&history=1&history=1", "path=games&nope=1", "history=1"):
            with self.subTest(query=query):
                status, _, body = self.call("GET", "/v1/backup?" + query)
                self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.call("GET", "/v1/backup?path=games")[0], 401)
        self.assertEqual(self.call("GET", "/v1/backup?path=games%2Fsheets", token=self.admin)[0], 200)
        status, headers, _ = self.call("POST", "/v1/backup?path=games", token=self.admin, body={})
        self.assertEqual((status, headers["allow"]), (405, "GET"))


class BackupScopeTest(BackupTestCase):
    """"Backup needs read on every path it names (and admin when it includes history)", and the 403 "is the same,
    byte for byte, whatever is or is not at the path" (§5)."""

    def raw(self, query: str, token: str) -> bytes:
        return without_date(raw_answer(self.port, (f"GET /v1/backup?{query} HTTP/1.1\r\nHost: localhost\r\n"
                                                   f"Authorization: Bearer {token}\r\n\r\n").encode()))

    def test_without_read_on_every_path_the_answer_is_the_same_whatever_is_stored(self):
        _, partial = self.make_token(["read:games/sheets", "write:games/notes/n1", "read:other"])
        queries = ["path=games", "path=games/gone", "path=games/never", "path=games/notes",
                   "path=nothing", "path=games/sheets&path=games/notes", "path=games/sheets&path=games/gone",
                   "path=games/sheets-old", "path=other&path=games/notes/n1x"]
        answers = {q: self.raw(q, partial) for q in queries}
        first = answers[queries[0]]
        self.assertTrue(first.startswith(b"HTTP/1.0 403 "), first[:60])
        self.assertIn(b'"error":"forbidden"', first)
        for query, answer in answers.items():
            self.assertEqual(answer, first, query)
        # The guard lets a covered backup through, and the subtree with the token's own collection inside it is
        # refused because the token does not cover the subtree.
        self.assertEqual(self.backup("games/sheets", "other", token=partial)[0], 200)
        _, reader = self.make_token(["read:games"])
        self.assertEqual(self.backup("games", token=reader)[0], 200)
        self.assertEqual(self.backup("games/never", token=reader)[0], 404)

    def test_history_needs_admin(self):
        _, reader = self.make_token(["read:games", "write:other"])
        self.assertEqual(self.raw("path=games&history=1", reader), self.raw("path=nothing", reader))
        self.assertIn(b" 403 ", self.raw("path=games&history=1", reader)[:20])
        self.assertEqual(self.backup("games", token=reader, extra="&history=0")[0], 200)
        self.assertEqual(self.backup("games", history=True)[0], 200)


class PublicInstanceBackupTest(DocsTestCase):
    """§8: on the public instance a backup with history answers 403 to every token; one without works."""
    serves_admin = False

    def test_history_is_refused_and_a_plain_backup_works(self):
        self.as_owner("insert into collections (path) values ('games')")
        _, reader = self.make_token(["read:games"])
        self.assertEqual(self.call("GET", "/v1/backup?path=games&history=1", token=reader)[2]["error"], "forbidden")
        self.assertEqual(self.call("GET", "/v1/backup?path=games&history=1", token=self.admin)[2]["error"],
                         "admin_not_served")
        self.assertEqual(self.call("GET", "/v1/backup?path=games", token=reader)[0], 200)


class BackupSizeTest(DocsTestCase):
    """§6: "A backup larger than 16 MiB, counting each body in its stored form, is refused with 413 too_large and a
    message that says to back up fewer paths at a time", counted as it is built (the listing's rule, §5)."""

    extra_settings = {"max_restore_bytes": 4096, "max_document_bytes": 1024}

    def setUp(self):
        super().setUp()
        self.create("games")
        for i in range(16):
            self.created(f"games/d{i}", {"text": "x" * 300})

    def answer(self, history: bool = False):
        return raw_answer(self.port, (f"GET /v1/backup?path=games{'&history=1' if history else ''} HTTP/1.1\r\n"
                                      f"Host: localhost\r\nAuthorization: Bearer {self.admin}\r\n\r\n").encode())

    def cap(self, n: int) -> None:
        self.server.app.settings = dataclasses.replace(self.server.app.settings, max_restore_bytes=n)

    def test_a_backup_over_the_cap_is_413_and_one_at_the_cap_passes(self):
        for history in (False, True):
            with self.subTest(history=history):
                status, _, body = self.call("GET", "/v1/backup?path=games" + ("&history=1" if history else ""),
                                            token=self.admin)
                self.assertEqual((status, body["error"]), (413, "too_large"))
                self.assertIn("fewer paths", body["message"])
        # made_at is fixed, so every answer has the same length: the cap at that length passes, one byte less not.
        real = store.begin_snapshot
        moment = datetime(2026, 11, 28, 10, 0, 0, 123456, tzinfo=timezone.utc)
        with mock.patch.object(store, "begin_snapshot", lambda conn: (real(conn), moment)[1]):
            for history in (False, True):
                with self.subTest(history=history):
                    self.cap(1 << 20)
                    whole = self.answer(history).partition(b"\r\n\r\n")[2]
                    self.assertIn(b'"made_at":"2026-11-28T10:00:00.123456Z"', whole)
                    for cap, status in ((len(whole), 200), (len(whole) - 1, 413)):
                        self.cap(cap)
                        got = self.answer(history)
                        self.assertTrue(got.startswith(b"HTTP/1.0 %d " % status), (cap, got[:40]))

    def test_the_refusal_comes_before_every_document_is_read(self):
        read = []
        real = store.backup_documents

        def counting(conn, collection, history):
            for v in real(conn, collection, history):
                read.append(v.path)
                yield v
        with mock.patch.object(store, "backup_documents", counting):
            self.assertEqual(self.call("GET", "/v1/backup?path=games", token=self.admin)[0], 413)
        self.assertLess(len(read), 16)
        self.assertGreater(len(read), 0)


class BackupDocumentCountTest(DocsTestCase):
    """The rulings on §6: a backup holding more collections and documents together than `max_restore_documents`
    (here 5) is refused with the same 413 as one too large in bytes, so every backup the service makes can be
    restored by it, since a restore counts both. With history, documents count, not versions."""

    extra_settings = {"max_restore_documents": 5}

    def test_at_the_limit_a_backup_passes_and_one_more_document_is_413(self):
        self.create("games")
        self.create("notes")
        for path in ("games/a", "games/b", "notes/c"):
            etag = self.created(path, {"v": 1})
            for v in range(2, 5):
                etag = self.put(path, {"v": v}, etag=etag)[2]["etag"]
        for history in (False, True):
            with self.subTest(history=history):
                query = "/v1/backup?path=games&path=notes" + ("&history=1" if history else "")
                status, _, body = self.call("GET", query, token=self.admin)
                self.assertEqual(status, 200)
                self.assertEqual(sum(len(c["documents"]) for c in body["collections"]), 3)
        self.created("notes/d", {})
        for history in (False, True):
            with self.subTest(history=history):
                query = "/v1/backup?path=games&path=notes" + ("&history=1" if history else "")
                status, _, body = self.call("GET", query, token=self.admin)
                self.assertEqual((status, body["error"]), (413, "too_large"))
                self.assertIn("fewer paths", body["message"])
        self.assertEqual(self.call("GET", "/v1/backup?path=games", token=self.admin)[0], 200)
        # Five entries pass, and so does restoring them; a sixth collection, even empty, is one too many.
        self.as_owner("delete from versions where path = 'notes/d'")
        status, _, body = self.call("GET", "/v1/backup?path=games&path=notes", token=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual(self.call("POST", "/v1/restore", token=self.admin, body=body)[0], 200)
        self.create("other")
        status, _, body = self.call("GET", "/v1/backup?path=games&path=notes&path=other", token=self.admin)
        self.assertEqual((status, body["error"]), (413, "too_large"))


class BackupSnapshotTest(DocsTestCase):
    """A backup is one read-only transaction at repeatable read: a write that commits while it is being made does
    not show in it, so it is a state the store was in."""

    def test_a_write_committed_during_a_backup_is_not_in_it(self):
        self.create("a")
        self.create("b")
        self.created("a/x", {"n": 1})
        etag = self.created("b/y", {"n": 1})
        real = store.backup_documents
        done = []

        def write_between(conn, collection, history):
            if collection == "b" and not done:
                # Another request commits a new version of b/y after the backup has read collection a.
                done.append(self.put("b/y", {"n": 2}, etag=etag)[0])
            return real(conn, collection, history)
        with mock.patch.object(store, "backup_documents", write_between):
            status, _, body = self.call("GET", "/v1/backup?path=a&path=b", token=self.admin)
        self.assertEqual((status, done), (200, [200]))
        self.assertEqual(body["collections"][1]["documents"][0]["body"], {"n": 1})
        self.assertEqual(self.get("b/y")[2]["body"], {"n": 2})


if __name__ == "__main__":
    unittest.main()

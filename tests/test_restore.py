"""Restore without history (design.md §6): `POST /v1/restore`, the table row by row, its options, the file it
takes, the scopes, the order of checks and the limits.

"Restore is all or nothing: one database transaction. It never deletes anything, and it leaves alone every document
the file does not name." """
import json
import socket
import unittest
from typing import Any, Dict, List, Optional, Tuple

import psycopg

from harness import DocsTestCase, OWNER, SERVICE, TEMPLATE
from test_limits import FakeClock
from test_order import raw_answer, without_date
from coffer_service import backupfile, settings as settings_module, tokens, values

FORMAT = "coffer-backup/1"


def file_of(*collections: Dict[str, Any]) -> Dict[str, Any]:
    return {"format": FORMAT, "made_at": "2026-11-28T10:00:00Z", "collections": list(collections)}


def coll(path: str, *documents: Dict[str, Any]) -> Dict[str, Any]:
    return {"path": path, "documents": list(documents)}


def doc(path: str, body: Any, etag: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    out = {"path": path, "body": body}
    if etag is not None:
        out["etag"] = etag
    out.update(extra)
    return out


class RestoreTestCase(DocsTestCase):
    def restore(self, body: Any, token: Optional[str] = None, **options: Any) -> Tuple[int, Dict[str, Any]]:
        query = "&".join(f"{k}={v if not isinstance(v, bool) else int(v)}" for k, v in options.items())
        status, _, answer = self.call("POST", "/v1/restore" + ("?" + query if query else ""),
                                      token=token or self.admin, body=body)
        return status, answer

    @staticmethod
    def report(answer: Dict[str, Any]) -> Dict[str, Any]:
        return answer["report"] if "report" in answer else answer

    def state(self) -> List[Any]:
        """Everything a restore could change: every version and every collection."""
        return (self.as_owner("select path, version, write_id, body::text, kind, token_id, writer, written_at "
                              "from versions order by path, version")
                + self.as_owner("select path, created_at, dropped_at from collections order by path"))

    def raw(self, method: str, target: str, token: str, body: bytes = b"", headers: str = "") -> bytes:
        data = (f"{method} {target} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n{headers}"
                f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        return without_date(raw_answer(self.port, data))


class RestoreTableTest(RestoreTestCase):
    """The table of §6, row by row."""

    def setUp(self):
        super().setUp()
        self.create("games")
        self.v1 = self.created("games/a", {"n": 1})
        self.v2 = self.put("games/a", {"n": 2}, etag=self.v1)[2]["etag"]
        self.writer_id, self.writer = self.make_token(["write:games"], "Restorer")

    def test_a_document_that_never_existed_is_created_as_a_write_of_the_restoring_token(self):
        # The ruling on §6: the version records the restoring token's id and label; the file's writer and writer_id
        # are ignored, whatever they say.
        status, answer = self.restore(file_of(coll("games", doc("games/new", {"x": 1}),
                                                   doc("games/other", {"y": 1}, etag="7-0badc0de", writer="Forged",
                                                       writer_id=self.admin_id, version=7,
                                                       written_at="2001-01-01T00:00:00Z"))), token=self.writer)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["documents"]["created"], ["games/new", "games/other"])
        rows = self.as_owner("select path, version, token_id, writer from versions where path <> 'games/a' "
                             "order by path")
        self.assertEqual(rows, [("games/new", 1, self.writer_id, "Restorer"),
                                ("games/other", 1, self.writer_id, "Restorer")])
        self.assertEqual(self.get("games/other")[2]["body"], {"y": 1})
        self.assertNotEqual(self.get("games/other")[2]["etag"], "7-0badc0de")

    def test_the_same_content_as_the_newest_is_unchanged_compared_as_a_value(self):
        # Key order, white space, number spelling (1.50 and 1.5, 1e2 and 100, 1.0 and 1) and -0 do not count.
        self.as_owner("insert into versions (path, version, write_id, body, kind, writer) values "
                      "('games/v', 1, '00000001', %s, 'put', 'w')", ('{"a": 1, "b": [1.50, -0, 1e2], "c": "é"}',))
        text = ('{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": [{"path": "games/v", '
                '"body": {"c": "\\u00e9", "b": [1.5, 0, 100], "a": 1.0}}, {"path": "games/a", "etag": "9-00000000",'
                ' "body": {"n": 2.0}}]}]}')
        before = self.state()
        status, answer = self.restore(text, token=self.writer)
        self.assertEqual((status, answer["documents"]["unchanged"]), (200, ["games/a", "games/v"]))
        self.assertEqual(self.state(), before)

    def test_values_that_differ_are_not_the_same_content(self):
        # true is not 1, "1" is not 1, [1, 2] is not [2, 1], and a missing key is not null: each is other content.
        self.as_owner("insert into versions (path, version, write_id, body, kind, writer) values "
                      "('games/t', 1, '00000001', '{\"a\": 1, \"b\": [1, 2]}', 'put', 'w')")
        for body in ({"a": True, "b": [1, 2]}, {"a": "1", "b": [1, 2]}, {"a": 1, "b": [2, 1]},
                     {"a": 1, "b": [1, 2], "c": None}):
            with self.subTest(body=body):
                status, answer = self.restore(file_of(coll("games", doc("games/t", body))), dry_run=1)
                self.assertEqual(status, 409)
                self.assertEqual([c["path"] for c in answer["report"]["documents"]["conflicts"]], ["games/t"])

    def test_the_store_is_newer_when_the_file_holds_the_version_its_etag_names(self):
        # Nobody edited the file and the store moved on, or deleted the document: left alone and reported.
        self.created("games/gone", {"g": 1})
        gone = self.get("games/gone")[2]["etag"]
        self.delete("games/gone", gone)
        before = self.state()
        status, answer = self.restore(file_of(coll("games", doc("games/a", {"n": 1}, etag=self.v1),
                                                   doc("games/gone", {"g": 1}, etag=gone))), token=self.writer)
        self.assertEqual((status, answer["documents"]["newer"]), (200, ["games/a", "games/gone"]))
        self.assertEqual(self.state(), before)

    def test_edited_from_the_newest_version_is_a_new_version_on_top(self):
        status, answer = self.restore(file_of(coll("games", doc("games/a", {"n": 3}, etag=self.v2))),
                                      token=self.writer)
        self.assertEqual((status, answer["documents"]["updated"]), (200, ["games/a"]))
        current = self.get("games/a")[2]
        self.assertEqual((current["version"], current["body"], current["writer_id"]), (3, {"n": 3}, self.writer_id))
        self.assertEqual(self.as_owner("select count(*) from versions where path = 'games/a'"), [(3,)])

    def test_every_kind_of_conflict_stops_the_whole_restore_and_names_each_document(self):
        # Edited from an older version; an etag whose number exists with another random part; an etag whose number
        # does not exist; no etag; a deleted document. Other documents in the file were fine, and a collection would
        # have been created: nothing is written.
        for name in ("b", "c", "d", "e", "f"):
            self.created("games/" + name, {"n": 1})
        f_etag = self.get("games/f")[2]["etag"]
        self.put("games/f", {"n": 2}, etag=f_etag)
        # The content of version 1, with version 1's number and another random part: it names no version.
        f_other = "1-" + ("0" * 8 if f_etag[2:] != "0" * 8 else "1" * 8)
        e_etag = self.get("games/e")[2]["etag"]
        tomb = self.delete("games/e", e_etag)[2]
        b_now = self.put("games/b", {"n": 2}, etag=self.get("games/b")[2]["etag"])[2]["etag"]
        b_other = "2-" + ("0" * 8 if b_now[2:] != "0" * 8 else "1" * 8)         # number 2, another random part
        before = self.state()
        status, answer = self.restore(file_of(
            coll("games", doc("games/a", {"n": 9}, etag=self.v1),
                 doc("games/b", {"n": 9}, etag=b_other),
                 doc("games/c", {"n": 9}, etag="5-0badc0de"),
                 doc("games/d", {"n": 9}),
                 doc("games/e", {"n": 9}, etag=e_etag),
                 doc("games/f", {"n": 1}, etag=f_other),
                 doc("games/fine", {"n": 1})),
            coll("fresh", doc("fresh/x", {}))))
        self.assertEqual(status, 409, answer)
        self.assertEqual(answer["error"], "restore_stopped")
        report = answer["report"]
        self.assertTrue(report["stopped"])
        self.assertEqual([c["path"] for c in report["documents"]["conflicts"]],
                         ["games/a", "games/b", "games/c", "games/d", "games/e", "games/f"])
        currents = {c["path"]: c["current"] for c in report["documents"]["conflicts"]}
        self.assertEqual(currents["games/a"]["etag"], self.v2)
        self.assertNotIn("body", currents["games/a"])
        self.assertEqual((currents["games/e"]["etag"], currents["games/e"]["deleted"]), (tomb["etag"], True))
        # The report still says what the others would have been; nothing at all was written.
        self.assertEqual(report["documents"]["created"], ["fresh/x", "games/fine"])
        self.assertEqual(report["collections"]["created"], ["fresh"])
        self.assertEqual(self.state(), before)
        self.assertNotIn('"n": 9', json.dumps(answer))                       # no body is echoed

    def test_an_etag_whose_number_is_past_the_columns_range_names_no_version(self):
        # An etag is up to 10 digits; one past 2,147,483,647 (the version column's range) is well formed and names no
        # version of this store: a conflict, not a 400 or a 500.
        for etag in ("2147483648-0123abcd", "9999999999-0123abcd"):
            with self.subTest(etag=etag):
                status, answer = self.restore(file_of(coll("games", doc("games/a", {"n": 9}, etag=etag))))
                self.assertEqual(status, 409, answer)
                self.assertEqual([c["path"] for c in answer["report"]["documents"]["conflicts"]], ["games/a"])
        status, answer = self.restore(file_of(coll("games", doc("games/a", {"n": 9}, etag="2147483647-0123abcd"))))
        self.assertEqual((status, answer["report"]["documents"]["conflicts"][0]["path"]), (409, "games/a"))

    def test_an_etag_naming_a_tombstone_that_is_newest_is_a_conflict(self):
        tomb = self.delete("games/a", self.v2)[2]["etag"]
        status, answer = self.restore(file_of(coll("games", doc("games/a", {"n": 5}, etag=tomb))))
        self.assertEqual(status, 409)
        self.assertEqual(answer["report"]["documents"]["conflicts"][0]["current"]["etag"], tomb)

    def test_a_missing_collection_is_created_by_an_admin_and_stops_any_other_token(self):
        f = file_of(coll("fresh/new", doc("fresh/new/x", {"n": 1})), coll("notes"))
        _, writer = self.make_token(["write:fresh", "write:notes"])
        before = self.state()
        status, answer = self.restore(f, token=writer)
        self.assertEqual(status, 409)
        self.assertEqual(answer["report"]["collections"]["missing"], ["fresh/new", "notes"])
        self.assertEqual(self.state(), before)
        # It is not a 403: the token may write there, and the stop says creating needs admin.
        status, answer = self.restore(f)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["collections"]["created"], ["fresh/new", "notes"])
        self.assertEqual(answer["documents"]["created"], ["fresh/new/x"])
        self.assertEqual(self.as_owner("select path from collections order by path"),
                         [("fresh/new",), ("games",), ("notes",)])

    def test_no_create_stops_instead_of_creating(self):
        before = self.state()
        status, answer = self.restore(file_of(coll("notes", doc("notes/x", {}))), no_create=1)
        self.assertEqual((status, answer["report"]["collections"]["missing"]), (409, ["notes"]))
        self.assertEqual(self.state(), before)
        self.assertEqual(self.restore(file_of(coll("games", doc("games/z", {}))), no_create=1)[0], 200)

    def test_a_dropped_collection_is_never_restored_into(self):
        self.create("old")
        self.drop("old")
        before = self.state()
        status, answer = self.restore(file_of(coll("old", doc("old/x", {})), coll("games", doc("games/y", {}))))
        self.assertEqual(status, 409)
        self.assertEqual(answer["report"]["collections"]["dropped"], ["old"])
        self.assertEqual(self.state(), before)

    def test_a_created_collection_follows_the_prefix_rule_dropped_collections_included(self):
        # §2: no collection path is a prefix of another, a whole segment at a time; a dropped one still counts.
        self.create("attic")
        self.drop("attic")
        self.create("deep/inside")
        for path, existing in (("games/sub", "games"), ("attic/box", "attic"), ("deep", "deep/inside")):
            with self.subTest(path=path):
                before = self.state()
                status, answer = self.restore(file_of(coll(path, doc(path + "/x", {}))))
                self.assertEqual(status, 409)
                self.assertEqual(answer["report"]["collections"]["clash"], [{"path": path, "collection": existing}])
                self.assertEqual(self.state(), before)
        status, answer = self.restore(file_of(coll("games-old", doc("games-old/x", {}))))
        self.assertEqual((status, answer["collections"]["created"]), (200, ["games-old"]))

    def test_documents_the_file_does_not_name_are_left_alone(self):
        self.created("games/untouched", {"u": 1})
        status, _ = self.restore(file_of(coll("games", doc("games/a", {"n": 3}, etag=self.v2))))
        self.assertEqual(status, 200)
        self.assertEqual(self.get("games/untouched")[2]["body"], {"u": 1})
        self.assertEqual(self.as_owner("select count(*) from versions where path = 'games/untouched'"), [(1,)])


class RestoreOptionsTest(RestoreTestCase):
    """`skip_existing`, `force`, `no_create` and `dry_run`, and their combinations (§6 and the rulings)."""

    def setUp(self):
        super().setUp()
        self.create("games")
        self.v1 = self.created("games/a", {"n": 1})
        self.v2 = self.put("games/a", {"n": 2}, etag=self.v1)[2]["etag"]
        self.b1 = self.created("games/b", {"n": 1})
        self.created("games/gone", {"n": 1})
        self.delete("games/gone", self.get("games/gone")[2]["etag"])

    def mixed(self) -> Dict[str, Any]:
        """One document of each row: unchanged, newer, updated, conflict (older etag), conflict (deleted), new."""
        self.created("games/same", {"s": 1})
        self.created("games/edit", {"e": 1})
        return file_of(coll("games", doc("games/same", {"s": 1}), doc("games/a", {"n": 1}, etag=self.v1),
                            doc("games/edit", {"e": 2}, etag=self.get("games/edit")[2]["etag"]),
                            doc("games/b", {"n": 5}, etag="1-00000000" if not self.b1.endswith("00000000")
                                else "1-11111111"),
                            doc("games/gone", {"n": 7}), doc("games/new", {"w": 1})))

    def test_skip_existing_leaves_every_existing_document_alone_and_counts_no_conflict(self):
        f = self.mixed()
        status, answer = self.restore(f, skip_existing=1)
        self.assertEqual(status, 200, answer)
        d = answer["documents"]
        self.assertEqual(d["skipped"], ["games/a", "games/b", "games/edit", "games/gone"])
        self.assertEqual((d["unchanged"], d["created"], d["conflicts"], d["updated"], d["newer"]),
                         (["games/same"], ["games/new"], [], [], []))
        self.assertEqual(self.get("games/a")[2]["body"], {"n": 2})
        self.assertEqual(self.get("games/gone")[2]["error"], "deleted")

    def test_force_writes_over_conflicts_only_and_the_covered_version_stays(self):
        f = self.mixed()
        status, answer = self.restore(f, force=1)
        self.assertEqual(status, 200, answer)
        d = answer["documents"]
        self.assertEqual(d["updated"], ["games/b", "games/edit", "games/gone"])
        self.assertEqual((d["newer"], d["unchanged"], d["created"]), (["games/a"], ["games/same"], ["games/new"]))
        self.assertEqual(self.get("games/b")[2]["body"], {"n": 5})
        self.assertEqual(self.get("games/gone")[2]["body"], {"n": 7})              # written over its tombstone
        self.assertEqual(self.as_owner("select version, body::text from versions where path = 'games/b' "
                                       "order by version"), [(1, '{"n": 1}'), (2, '{"n": 5}')])
        self.assertEqual(self.get("games/a")[2]["body"], {"n": 2})                 # the store is newer: left alone

    def test_force_does_not_roll_back_to_an_older_snapshot_but_a_file_without_etags_does(self):
        # The ruling on §6: an unedited older backup is "the store is newer" for every document, even with force.
        # Taking the etags out of the file makes each document a conflict, which force writes over.
        snapshot = self.call("GET", "/v1/backup?path=games", token=self.admin)[2]
        self.put("games/a", {"n": 3}, etag=self.v2)
        self.put("games/b", {"n": 4}, etag=self.b1)
        status, answer = self.restore(snapshot, force=1)
        self.assertEqual((status, answer["documents"]["newer"]), (200, ["games/a", "games/b"]))
        self.assertEqual(self.get("games/a")[2]["body"], {"n": 3})
        for c in snapshot["collections"]:
            for d in c["documents"]:
                del d["etag"]
        self.assertEqual(self.restore(snapshot)[0], 409)                          # without force, conflicts
        status, answer = self.restore(snapshot, force=1)
        self.assertEqual((status, answer["documents"]["updated"]), (200, ["games/a", "games/b"]))
        self.assertEqual((self.get("games/a")[2]["body"], self.get("games/b")[2]["body"]), ({"n": 2}, {"n": 1}))
        self.assertEqual(self.as_owner("select count(*) from versions where path = 'games/a'"), [(4,)])

    def test_a_dry_run_gives_the_same_report_and_status_and_writes_nothing(self):
        f = self.mixed()
        f["collections"].append(coll("fresh", doc("fresh/x", {})))
        # The stopped ones first; the last writes, so it ends the comparison.
        for options in ({}, {"no_create": 1}, {"force": 1, "no_create": 1}, {"skip_existing": 1, "no_create": 1},
                        {"force": 1}):
            with self.subTest(options=options):
                before = self.state()
                dry_status, dry = self.restore(f, dry_run=1, **options)
                self.assertEqual(self.state(), before)                             # no version, no collection
                status, real = self.restore(f, **options)
                self.assertEqual(dry_status, status)
                dry_report, real_report = self.report(dry), self.report(real)
                self.assertEqual((dry_report.pop("dry_run"), real_report.pop("dry_run")), (True, False))
                self.assertEqual(dry_report, real_report)
        self.assertEqual(status, 200)

    def test_skip_existing_with_force_is_400_before_the_token(self):
        for query in ("skip_existing=1&force=1", "skip_existing=1&force=1&dry_run=1", "dry_run=2", "force=yes",
                      "dry_run=1&dry_run=1", "history=1", "path=games"):
            with self.subTest(query=query):
                status, _, body = self.call("POST", "/v1/restore?" + query, body=file_of())
                self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.restore(file_of(), skip_existing=1, force=0)[0], 200)
        self.assertEqual(self.restore(file_of(), skip_existing=0, force=1, no_create=1, dry_run=1)[0], 200)


class RestoreFileTest(RestoreTestCase):
    """The file a restore takes (§6 and the ruling on its format), and the rules of §2 for each document in it."""

    extra_settings = {"max_document_bytes": 1024, "max_restore_bytes": 64 * 1024}

    def setUp(self):
        super().setUp()
        self.create("games")

    def refused(self, body: Any, status: int = 400) -> Dict[str, Any]:
        before = self.state()
        got, answer = self.restore(body)
        self.assertEqual(got, status, answer)
        self.assertEqual(self.state(), before)
        return answer

    def test_the_least_a_file_needs_is_path_and_body_per_document(self):
        status, answer = self.restore('{"format": "coffer-backup/1", "collections": [{"path": "games", '
                                      '"documents": [{"path": "games/a", "body": {}}]}]}')
        self.assertEqual((status, answer["documents"]["created"]), (200, ["games/a"]))
        self.assertEqual(self.restore(file_of(coll("games")))[0], 200)
        self.assertEqual(self.restore(file_of())[0], 200)

    def test_files_that_are_not_restore_files_are_400(self):
        base = file_of(coll("games", doc("games/a", {})))
        cases = {
            "not JSON": b"{", "an array": b"[]", "empty": b"", "trailing data": json.dumps(base).encode() + b" x",
            "byte order mark": b"\xef\xbb\xbf" + json.dumps(base).encode(),
            "another format": dict(base, format="coffer-backup/2"), "no format": {"collections": []},
            "no collections": {"format": FORMAT}, "an unknown key": dict(base, extra=1),
            "made_at not a string": dict(base, made_at=1),
            "a key twice": b'{"format": "coffer-backup/1", "format": "coffer-backup/1", "collections": []}',
            "collection without path": file_of({"documents": []}),
            "collection without documents": file_of({"path": "games"}),
            "collection with another key": file_of(dict(coll("games"), created_at="x")),
            "bad collection path": file_of(coll("Games")),
            "a collection twice": file_of(coll("games"), coll("games")),
            "nested collections": file_of(coll("games"), coll("games/sub")),
            "document without body": file_of(coll("games", {"path": "games/a"})),
            "document without path": file_of(coll("games", {"body": {}})),
            "document of another collection": file_of(coll("games", doc("other/a", {}))),
            "document below a document": file_of(coll("games", doc("games/a/b", {}))),
            "a document twice": file_of(coll("games", doc("games/a", {}), doc("games/a", {"x": 1}))),
            "unknown document key": file_of(coll("games", doc("games/a", {}, created_at="x"))),
            "malformed etag": file_of(coll("games", doc("games/a", {}, etag="7-XYZ"))),
            "etag not a string": file_of(coll("games", doc("games/a", {}, etag=7))),
            "version not whole": file_of(coll("games", doc("games/a", {}, version=1.5))),
            "writer not a string": file_of(coll("games", doc("games/a", {}, writer=None))),
            "writer_id a number": file_of(coll("games", doc("games/a", {}, writer_id=7))),
            "an object where a value belongs": file_of(coll("games", doc("games/a", {}, writer={"x": 1}))),
            "a deleted document": file_of(coll("games", {"path": "games/a", "deleted": True})),
            "a document marked deleted with a body": file_of(coll("games", doc("games/a", {}, deleted=True))),
            "an unterminated string": b'{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": '
                                      b'[{"path": "games/a", "body": {"x": "' + b'\\"' * 400,
            "the file ends in a body": b'{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": '
                                       b'[{"path": "games/a", "body": {"x": [1',
        }
        for name, body in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.refused(body)["error"], "bad_request")

    def test_each_refusal_says_what_is_wrong(self):
        start = '{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": ['
        over = '{"x": "' + "a" * 1100 + '"}'
        cases = {
            '{"format": "coffer-backup/1", "collections": {}}': "collections must be a list",
            '{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": null}]}':
                "documents must be a list",
            '{"format": "coffer-backup/1", "collections": [7]}': "each collection must be an object",
            start + '"x"]}]}': "each document must be an object",
            '[]': "a backup file must be an object",
            start + '{"path": "games/a", "body": nope}]}]}': "a document's body is not a JSON value",
            start + '{"path": "games/a", "writer": {"x": 1}, "body": {}}]}]}': "an object or array where a single",
            start + '{"path": "games/a", "writer": "' + "w" * 5000 + '", "body": {}}]}]}': "longer than 4096 bytes",
            start + '{"path": "games/a", "version": ' + "9" * 5000 + ', "body": {}}]}]}': "longer than 4096 bytes",
            '{"format": "coffer-backup/1", "made_at": "' + "\\u00e9" * 1000 + '", "collections": []}':
                "longer than 4096 bytes",
            start + '{"path": "games/a", "body": {"x": [1': "ends inside a document's body",
        }
        for text, message in cases.items():
            with self.subTest(message=message, text=text[:90]):
                self.assertIn(message, self.refused(text)["message"])
        # A body over the limit that comes before its path is placed by its position.
        answer = self.refused(start + '{"path": "games/a", "body": {}}, {"body": %s, "path": "games/b"}]}]}' % over, 413)
        self.assertEqual(answer["problems"], [{"at": "collections[0].documents[1]", "problem": "larger than 1024 bytes"}])
        answer = self.refused(start + '{"path": "games/b", "body": %s}]}]}' % over, 413)
        self.assertEqual(answer["problems"], [{"path": "games/b", "problem": "larger than 1024 bytes"}])

    def test_bodies_of_every_kind_stop_at_the_document_limit(self):
        # A string, a number, an array and an object, each one byte over 1 KiB, are too large without being parsed;
        # at 1 KiB they are parsed (and the first three refused, not being objects).
        start = '{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": [{"path": "games/a", "body": '
        for at, over in (('"' + "s" * 1022 + '"', '"' + "s" * 1023 + '"'), ("9" * 1024, "9" * 1025),
                         ("[" + "0," * 510 + "10]", "[" + "0," * 511 + "10]")):
            with self.subTest(kind=at[0]):
                self.assertEqual(len(at), 1024)
                answer = self.refused(start + over + "}]}]}", 413)
                self.assertIn("larger than", answer["problems"][0]["problem"])
                answer = self.refused(start + at + "}]}]}", 400)
                self.assertIn("a JSON object", answer["problems"][0]["problem"])
        body = '{"x": "' + "a" * (1024 - 9) + '"}'
        self.assertEqual(self.restore(start + body + "}]}]}")[0], 200)

    def test_a_file_with_history_is_refused_and_says_why(self):
        self.created("games/a", {})
        history = self.call("GET", "/v1/backup?path=games&history=1", token=self.admin)[2]
        self.create("old")
        self.drop("old")
        dropped = file_of({"path": "old", "dropped_at": "2026-11-28T10:00:00Z", "documents": []})
        for body in (history, dropped):
            with self.subTest(body=list(body["collections"][0])):
                answer = self.refused(body)
                self.assertIn("with history", answer["message"])
                self.assertIn("not built", answer["message"])

    def test_each_rule_of_section_2_inside_a_file_names_the_document_and_the_rule(self):
        # §2's rules, inside a restore file: a key twice, too deep, a number Postgres cannot hold, \u0000, a lone
        # surrogate, not an object, invalid UTF-8, NaN. Each is 400 with the document's path and the rule.
        bodies = {"games/dup": '{"k": 1, "k": 2}', "games/deep": "[" * 101 + "]" * 101,
                  "games/num": '{"n": 1e131072}', "games/nul": '{"s": "\\u0000"}',
                  "games/sur": '{"s": "\\ud800"}', "games/arr": '[1]', "games/nan": '{"n": NaN}'}
        docs = ", ".join('{"path": "%s", "body": %s}' % (p, b) for p, b in bodies.items())
        text = ('{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": [%s, '
                '{"path": "games/ok", "body": {}}, {"path": "games/utf", "body": {"s": "\xff"}}]}]}' % docs)
        answer = self.refused(text.encode("utf-8").replace("\xff".encode("utf-8"), b"\xff"))
        problems = {p["path"]: p["problem"] for p in answer["problems"]}
        self.assertEqual(answer["problems_total"], 8)
        expected = {"games/dup": "key twice", "games/deep": "nested more than 100", "games/num": "too large or too",
                    "games/nul": "u0000", "games/sur": "lone surrogate", "games/arr": "a JSON object",
                    "games/nan": "not JSON", "games/utf": "UTF-8"}
        for path, rule in expected.items():
            self.assertIn(rule, problems[path], path)
        self.assertNotIn("games/ok", problems)

    def test_a_document_over_the_size_limit_is_413_and_one_at_it_passes(self):
        # §5: "A document is at most 256 KiB, also each document inside a restore file ... (413)". Here 1 KiB, as
        # sent and as stored; a size problem alongside another rule is 400.
        at = '{"x": "' + "a" * (1024 - 9) + '"}'
        self.assertEqual(len(at), 1024)
        status, answer = self.restore('{"format": "coffer-backup/1", "collections": [{"path": "games", '
                                      '"documents": [{"path": "games/at", "body": %s}]}]}' % at)
        self.assertEqual(status, 200, answer)
        over = '{"x": "' + "a" * (1024 - 8) + '"}'
        stored_over = '{"x":[' + ",".join(["0"] * 400) + "]}"                 # 807 bytes sent, 1207 stored
        for body in (over, stored_over):
            with self.subTest(size=len(body)):
                answer = self.refused('{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": '
                                      '[{"path": "games/big", "body": %s}]}]}' % body, 413)
                self.assertEqual((answer["error"], answer["problems"][0]["path"]), ("too_large", "games/big"))
        answer = self.refused('{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": '
                              '[{"path": "games/dup", "body": {"a": 1, "a": 1}}, {"path": "games/big", "body": %s}]}]}'
                              % over, 400)
        self.assertEqual(answer["problems_total"], 2)

    def test_a_body_far_over_the_limit_stops_the_parse_at_once(self):
        # A body larger than any document is not scanned to its end: the file is refused with 413 there.
        huge = '{"x": [' + "[0]," * 12000 + "0]}"
        answer = self.refused('{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": '
                              '[{"path": "games/huge", "body": %s}]}]}' % huge, 413)
        self.assertEqual(answer["problems"], [{"path": "games/huge", "problem": "larger than 1024 bytes"}])

    def test_at_most_100_problems_are_listed_with_the_total(self):
        docs = ", ".join('{"path": "games/d%d", "body": []}' % i for i in range(150))
        answer = self.refused('{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": [%s]}]}'
                              % docs)
        self.assertEqual((len(answer["problems"]), answer["problems_total"]), (100, 150))

    def test_the_file_limit_is_judged_from_content_length_before_the_body_is_read(self):
        head = (f"POST /v1/restore HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                f"Content-Length: {64 * 1024 + 1}\r\n\r\n").encode()
        self.server.request_deadline = 600                       # a read of the body would wait, not time out
        answer = raw_answer(self.port, head)
        self.assertTrue(answer.startswith(b"HTTP/1.0 413 "), answer[:60])
        self.assertIn(b"restore file", answer)
        # A file of exactly the limit, padded with white space, is read and restored.
        body = json.dumps(file_of(coll("games", doc("games/a", {}))))
        body = body + " " * (64 * 1024 - len(body))
        self.assertEqual(self.restore(body)[0], 200)
        # A document body above the document limit but within the file limit is fine on Content-Length alone.
        self.assertEqual(self.restore(json.dumps(file_of(coll("games", *[doc(f"games/n{i}", {"t": "x" * 900})
                                                                          for i in range(3)]))))[0], 200)

    def test_411_without_content_length(self):
        data = (f"POST /v1/restore HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.admin}\r\n"
                "Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n").encode()
        self.assertTrue(raw_answer(self.port, data).startswith(b"HTTP/1.0 411 "))


class RestoreDocumentCountTest(RestoreTestCase):
    """The rulings on §5 and §6: a restore file holds at most `max_restore_documents` collection entries and
    documents together (here 5), counted while parsing, so the parse stops at the first one over: 413 `too_large`."""

    extra_settings = {"max_restore_documents": 5}

    def setUp(self):
        super().setUp()
        self.create("games")
        self.create("notes")

    def test_at_the_limit_a_file_passes_and_one_more_entry_is_413(self):
        # Two collection entries and three documents: five.
        status, answer = self.restore(file_of(coll("games", doc("games/a", {}), doc("games/b", {})),
                                              coll("notes", doc("notes/c", {}))))
        self.assertEqual((status, len(answer["documents"]["created"])), (200, 3))
        before = self.state()
        # A sixth: a document whose body breaks a rule of section 2 (the parse stops before it, at the count), or an
        # empty collection entry, which counts as much as a document.
        for extra in (coll("notes", doc("notes/c", {}), doc("notes/d", [])), coll("notes", doc("notes/c", {})),):
            with self.subTest(extra=extra):
                f = file_of(coll("games", doc("games/a", {}), doc("games/b", {})), extra)
                if len(extra["documents"]) == 1:
                    f["collections"].append(coll("empty"))
                status, answer = self.restore(f)
                self.assertEqual((status, answer["error"]), (413, "too_large"))
                self.assertIn("at most 5 collections and documents together", answer["message"])
                self.assertNotIn("problems", answer)
                self.assertEqual(self.state(), before)
        # Empty entries alone count too: five pass, six do not.
        names = ["games", "notes", "x1", "x2", "x3"]
        status, answer = self.restore(file_of(*[coll(n) for n in names]))
        self.assertEqual((status, answer["collections"]["created"]), (200, ["x1", "x2", "x3"]))
        status, answer = self.restore(file_of(*[coll(n) for n in names + ["x4"]]))
        self.assertEqual((status, answer["error"]), (413, "too_large"))


class RestoreScanTimeTest(RestoreTestCase):
    """The scan that finds a body's end in a restore file is linear, at the default document limit (256 KiB): a
    string that never ends stops it at once. Scanning on past it would retry the string pattern at every later
    quote, which costs about 35 s for 128 KiB; the bound here, 3 s, is ten times from both costs."""

    def test_an_unterminated_string_in_a_body_is_refused_in_time(self):
        import time
        self.create("games")
        for body in (b'{"x": "' + b'\\"' * (64 * 1024), b'{"x": ["' + b'\\"' * (64 * 1024)):
            with self.subTest(start=body[:8]):
                text = (b'{"format": "coffer-backup/1", "collections": [{"path": "games", "documents": '
                        b'[{"path": "games/a", "body": ' + body)
                started = time.monotonic()
                status, answer = self.restore(text)
                self.assertEqual((status, answer["error"]), (400, "bad_request"))
                self.assertLess(time.monotonic() - started, 3)


class ScanMemoryTest(unittest.TestCase):
    """The ruling on the review: no scan of request bytes may cost memory or time out of proportion to the bytes
    scanned. Peak memory (tracemalloc) of the parsers on the worst inputs found, at full size. A string pattern with
    a repeated group kept about 80 bytes per escape in Python's engine: 16 MiB of escaped quotes peaked at 1.4 GiB,
    a 16 MiB number at 205 MiB, a 256 KiB put body at 20 MiB. The bounds are far from both those and the fixed
    costs (a few KiB for the restore file, twice its size for the put body)."""

    M16 = 16 * 1024 * 1024

    @staticmethod
    def peak(fn, raw: bytes) -> int:
        import tracemalloc
        tracemalloc.start()
        try:
            fn(raw)
        except Exception as e:                       # the refusals are what is expected; the cost is measured
            if not isinstance(e, (backupfile.FileError, backupfile.Problems, backupfile.TooManyDocuments,
                                  values.Refused, values.TooLarge)):
                raise
        finally:
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        return peak

    def test_the_restore_file_parser_on_hostile_files_of_16_mib(self):
        m = self.M16
        head = b'{"format":"coffer-backup/1","made_at":"'
        env = b'{"format":"coffer-backup/1","collections":[{"path":"a/b","documents":[{"path":"a/b/c","body":'
        tail = b"}]}]}"
        cases = {
            "an envelope string of escaped quotes": head + b'\\"' * ((m - 100) // 2) + b'","collections":[]}',
            "an envelope string of non-ASCII": head + "\u00e9".encode() * ((m - 100) // 2) + b'","collections":[]}',
            "a string body of escaped quotes": env + b'"' + b'\\"' * ((m - 200) // 2) + b'"' + tail,
            "an object body of escaped quotes": env + b'{"x":"' + b'\\"' * ((m - 200) // 2) + b'"}' + tail,
            "a string body of non-ASCII": env + b'"' + "\u00e9".encode() * ((m - 200) // 2) + b'"' + tail,
            "a number body": env + b"9" * (m - 200) + tail,
        }
        import time
        for name, raw in cases.items():
            with self.subTest(name):
                self.assertGreater(len(raw), m - 300)
                started = time.monotonic()
                peak = self.peak(lambda r: backupfile.parse(r, 256 * 1024, 10000), raw)
                self.assertLess(peak, m, name)                        # broken: 205 MiB to 1.4 GiB; fixed: KiB
                # Each is refused within its bound: about 0.1 s. Scanning a 16 MiB string body to its end takes
                # 1.5 s even without keeping state.
                self.assertLess(time.monotonic() - started, 0.5, name)

    def test_a_valid_16_mib_file_of_escape_heavy_bodies(self):
        # 63 documents, each a 256 KiB body of escaped quotes: each is checked, one at a time.
        body = b'{"x":"' + b'\\"' * ((256 * 1024 - 10) // 2) + b'"}'
        docs = b",".join(b'{"path":"a/b/d%d","body":%s}' % (i, body) for i in range(63))
        raw = b'{"format":"coffer-backup/1","collections":[{"path":"a/b","documents":[' + docs + b"]}]}"
        self.assertGreater(len(raw), self.M16 - 256 * 1024)
        peak = self.peak(lambda r: backupfile.parse(r, 256 * 1024, 10000), raw)
        self.assertLess(peak, 8 * 1024 * 1024)                       # one body at a time: about 1 MiB

    def test_a_valid_16_mib_file_of_escaped_backslashes_is_parsed_in_linear_time(self):
        # 63 bodies of 256 KiB, each a string of escaped backslashes: about 2 s. A string scan that looked for the
        # closing quote again after every escape took 40 s here: quadratic in each string.
        import time
        body = b'{"x":"' + b"\\\\" * ((256 * 1024 - 10) // 2) + b'"}'
        docs = b",".join(b'{"path":"a/b/d%d","body":%s}' % (i, body) for i in range(63))
        raw = b'{"format":"coffer-backup/1","collections":[{"path":"a/b","documents":[' + docs + b"]}]}"
        started = time.monotonic()
        self.assertEqual(len(backupfile.parse(raw, 256 * 1024, 10000).collections[0].documents), 63)
        self.assertLess(time.monotonic() - started, 15)

    def test_a_put_body_of_256_kib(self):
        # values.document, as a put calls it: escaped quotes, terminated and not; non-ASCII escapes.
        for raw in (b'{"a": "' + b'\\"' * (128 * 1024 - 8) + b'"}', b'{"a": "' + b'\\"' * (128 * 1024 - 8),
                    b'{"a": "' + "\u00e9".encode() * (256 * 1024 // 6 - 2) + b'"}'):
            with self.subTest(start=raw[:12], end=raw[-4:]):
                peak = self.peak(lambda r: values.document(r, 256 * 1024), raw)
                self.assertLess(peak, 10 * len(raw))                 # broken: 80 times; fixed: about twice


class RestoreScopeTest(RestoreTestCase):
    """§6: "A restore needs write on every document it touches", judged at step 7 from the body alone, with the
    rulings: every document the file names, and the path of a collection entry that lists none."""

    def setUp(self):
        super().setUp()
        self.create("games")
        self.create("gone")
        self.created("games/b", {"n": 1})
        self.created("games/tomb", {"n": 1})
        self.delete("games/tomb", self.get("games/tomb")[2]["etag"])
        self.created("gone/x", {"n": 1})
        self.drop("gone")
        _, self.member = self.make_token(["write:games/a", "read:games"], "Member")

    def test_a_document_outside_the_scopes_is_403_the_same_whatever_is_stored(self):
        others = ["games/b", "games/tomb", "games/never", "gone/x", "missing/y", "games-old/z"]
        answers = {}
        for other in others:
            collection = other.rpartition("/")[0]
            if collection == "games":
                f = file_of(coll("games", doc("games/a", {}), doc(other, {"n": 1})))
            else:
                f = file_of(coll("games", doc("games/a", {})), coll(collection, doc(other, {"n": 1})))
            body = json.dumps(f).encode()
            for query in ("", "?dry_run=1", "?skip_existing=1", "?force=1&no_create=1"):
                answers[(other, query)] = self.raw("POST", "/v1/restore" + query, self.member, body)
        # Step 4's 403, for a token with no write scope at all, is the same answer too.
        _, reader = self.make_token(["read:games"])
        answers["step 4"] = self.raw("POST", "/v1/restore", reader, b"{}")
        first = answers[("games/b", "")]
        self.assertTrue(first.startswith(b"HTTP/1.0 403 "), first[:60])
        for key, answer in answers.items():
            self.assertEqual(answer, first, key)
        self.assertEqual(self.as_owner("select count(*) from versions"), [(4,)])
        # The guard lets the member's own document through, a dry run too.
        self.assertEqual(self.restore(file_of(coll("games", doc("games/a", {}))), token=self.member, dry_run=1)[0],
                         200)
        self.assertEqual(self.restore(file_of(coll("games", doc("games/a", {}))), token=self.member)[0], 200)

    def test_an_entry_without_documents_needs_write_on_the_collection(self):
        for path in ("games", "gone", "missing"):
            with self.subTest(path=path):
                self.assertIn(b" 403 ", self.raw("POST", "/v1/restore", self.member,
                                                 json.dumps(file_of(coll(path))).encode())[:20])
        _, writer = self.make_token(["write:games", "write:gone", "write:missing"])
        self.assertEqual(self.restore(file_of(coll("games")), token=writer)[0], 200)
        status, answer = self.restore(file_of(coll("gone"), coll("missing")), token=writer)
        self.assertEqual((status, answer["report"]["collections"]["dropped"],
                          answer["report"]["collections"]["missing"]), (409, ["gone"], ["missing"]))


class RestoreOrderTest(RestoreTestCase):
    """The order of checks (§5) for a restore, pair by pair."""

    extra_settings = {"max_restore_bytes": 4096, "writes_per_minute": 2}

    def setUp(self):
        super().setUp()
        self.create("games")
        self.writer_id, self.writer = self.make_token(["write:games"], "Writer")
        _, self.reader = self.make_token(["read:games"], "Reader")

    def test_route_then_query_then_token(self):
        status, headers, _ = self.call("GET", "/v1/restore")
        self.assertEqual((status, headers["allow"]), (405, "POST"))
        self.assertEqual(self.call("POST", "/v1/restore?x=1", body={})[0], 400)
        self.assertEqual(self.call("POST", "/v1/restore", body={})[0], 401)
        self.revoke(self.writer_id)
        self.assertEqual(self.call("POST", "/v1/restore", token=self.writer, body={})[0], 401)

    def test_the_scope_from_the_address_comes_before_the_limits(self):
        # §5: 4 before 5. A token that may write nowhere learns nothing from 411, 413, 429 or 507.
        self.assertIn(b" 403 ", self.raw("POST", "/v1/restore", self.reader, b"x" * 5000)[:20])
        data = (f"POST /v1/restore HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {self.reader}\r\n"
                "Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n").encode()
        self.assertIn(b" 403 ", raw_answer(self.port, data)[:20])
        self.server.app.size.limit, self.server.app.size.every = 1, 0
        self.assertIn(b" 403 ", self.raw("POST", "/v1/restore", self.reader, b"{}")[:20])

    def test_the_limits_come_before_the_body(self):
        self.assertIn(b" 413 ", self.raw("POST", "/v1/restore", self.writer, b"{" * 4097)[:20])
        for _ in range(2):
            self.assertIn(b" 400 ", self.raw("POST", "/v1/restore", self.writer, b"not json")[:20])
        self.assertIn(b" 429 ", self.raw("POST", "/v1/restore", self.writer, b"not json")[:20])
        self.server.app.size.limit, self.server.app.size.every = 1, 0
        self.assertIn(b" 507 ", self.raw("POST", "/v1/restore", self.admin, b"not json")[:20])

    def test_the_body_comes_before_the_scope_from_the_body(self):
        # 6 before 7: a malformed file, or one with history, that also names what the token may not write, is 400.
        for body in (file_of(coll("other", doc("other/a", {}, etag="bad"))),
                     file_of(coll("other", doc("other/a", {"k": 1}))) | {"extra": 1},
                     file_of({"path": "other", "dropped_at": "x", "documents": []}),
                     file_of(coll("other", {"path": "other/a", "versions": []}))):
            with self.subTest(body=body):
                _, fresh = self.make_token(["write:games"])
                self.assertIn(b" 400 ", self.raw("POST", "/v1/restore", fresh, json.dumps(body).encode())[:20])

    def test_the_scope_from_the_body_comes_before_existence_and_the_version_check(self):
        # 7 before 8 and 9: a file naming a dropped or missing collection, or a conflicting document, outside the
        # scopes is 403, not a stop that would tell what is there.
        self.create("gone")
        self.drop("gone")
        self.created("games/a", {})
        for body in (file_of(coll("gone", doc("gone/x", {}))), file_of(coll("missing", doc("missing/x", {}))),
                     file_of(coll("games", doc("games/a", {"edited": 1}))), file_of(coll("gone"))):
            with self.subTest(body=body):
                _, member = self.make_token(["write:games/b"])
                self.assertIn(b" 403 ", self.raw("POST", "/v1/restore", member, json.dumps(body).encode())[:20])

    def test_existence_and_the_version_check_stop_with_409(self):
        self.created("games/a", {})
        self.assertEqual(self.restore(file_of(coll("games", doc("games/a", {"edited": 1}))), token=self.admin)[0],
                         409)
        self.assertEqual(self.restore(file_of(coll("nope", doc("nope/a", {}))), token=self.writer)[0], 403)


class RestoreLimitTest(RestoreTestCase):
    """§5: "each document a restore would write" counts toward the 30 writes a minute, "and a restore that would
    pass the limit is refused whole"; admin tokens are exempt; 507 when the database is full. With the rulings: one
    slot at step 5 (a dry run too), n - 1 more once the report is known."""

    extra_settings = {"writes_per_minute": 5}

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.server.app.limiter.clock = self.clock
        self.create("games")
        self.writer_id, self.writer = self.make_token(["write:games"], "Writer")

    def file(self, n: int, prefix: str = "d") -> Dict[str, Any]:
        return file_of(coll("games", *[doc(f"games/{prefix}{i}", {"i": i}) for i in range(n)]))

    def puts(self, n: int) -> None:
        for i in range(n):
            self.assertEqual(self.put(f"games/p{i}", {}, token=self.writer, create=True)[0], 201)

    def test_a_restore_passes_with_n_minus_1_slots_free_after_its_own(self):
        # 5 a minute: 1 put, then a restore of 4 documents takes 1 at step 5 and 3 more: 5 in all.
        self.puts(1)
        status, answer = self.restore(self.file(4), token=self.writer)
        self.assertEqual((status, len(answer["documents"]["created"])), (200, 4))
        self.assertEqual(self.put("games/late", {}, token=self.writer, create=True)[0], 429)

    def test_a_restore_with_n_minus_2_slots_free_is_refused_whole_and_its_step_5_slot_stays_taken(self):
        self.puts(2)
        before = self.state()
        status, headers, answer = self.call("POST", "/v1/restore", token=self.writer, body=self.file(4))
        self.assertEqual((status, answer["error"]), (429, "too_many_writes"))
        self.assertEqual(headers["retry-after"], "60")
        self.assertEqual(self.state(), before)                                    # nothing written
        # 2 puts and the restore's own slot: 3 taken, so 2 more writes fit and the third does not.
        self.assertEqual(self.put("games/q1", {}, token=self.writer, create=True)[0], 201)
        self.assertEqual(self.put("games/q2", {}, token=self.writer, create=True)[0], 201)
        self.assertEqual(self.put("games/q3", {}, token=self.writer, create=True)[0], 429)

    def test_a_restore_larger_than_the_limit_says_it_can_never_pass(self):
        status, _, answer = self.call("POST", "/v1/restore", token=self.writer, body=self.file(6))
        self.assertEqual(status, 429)
        self.assertIn("at most 5 a minute", answer["message"])
        self.assertEqual(self.as_owner("select count(*) from versions"), [(0,)])

    def test_unchanged_skipped_and_newer_documents_do_not_count(self):
        status, _ = self.restore(self.file(8))                                    # an admin writes them
        self.assertEqual(status, 200)
        status, answer = self.restore(self.file(8), token=self.writer)
        self.assertEqual((status, len(answer["documents"]["unchanged"])), (200, 8))
        status, answer = self.restore(self.file(8), token=self.writer, skip_existing=1)
        self.assertEqual(status, 200)

    def test_an_admin_is_exempt(self):
        self.assertEqual(self.restore(self.file(12))[0], 200)

    def test_a_dry_run_takes_one_slot_and_can_answer_200_where_the_real_restore_gets_429(self):
        # The ruling on §5: a dry run takes its one slot and checks no further.
        status, answer = self.restore(self.file(5), token=self.writer, dry_run=1)
        self.assertEqual((status, len(answer["documents"]["created"])), (200, 5))
        self.assertEqual(self.restore(self.file(5), token=self.writer)[0], 429)   # 1 + 1 + 4 > 5
        self.clock.now += 60
        self.assertEqual(self.restore(self.file(5), token=self.writer)[0], 200)   # 1 + 4 = 5
        for _ in range(5):
            self.clock.now += 60
            self.assertEqual(self.restore(self.file(1, "x"), token=self.writer, dry_run=1)[0], 200)
        self.clock.now += 60
        for _ in range(5):
            self.restore(self.file(1, "y"), token=self.writer, dry_run=1)
        self.assertEqual(self.restore(self.file(1, "y"), token=self.writer, dry_run=1)[0], 429)

    def test_507_for_a_real_restore_even_one_that_writes_nothing_and_not_for_a_dry_run(self):
        self.server.app.size.limit, self.server.app.size.every = 1, 0
        for token in (self.admin, self.writer):
            with self.subTest(admin=token == self.admin):
                status, answer = self.restore(file_of(), token=token)
                self.assertEqual((status, answer["error"]), (507, "database_full"))
        self.assertEqual(self.restore(self.file(2), token=self.writer, dry_run=1)[0], 200)
        # 507 takes no slot: the dry run above took one, so four more writes fit once there is room.
        self.server.app.size.limit = 2 ** 50
        self.assertEqual(self.restore(self.file(4), token=self.writer)[0], 200)


class BulkCallsTest(RestoreTestCase):
    """The rulings on §5: at most `max_bulk_requests` backups and restores (dry runs included) in flight in an
    instance, and at most one per token, admin included; one more is answered 503 `busy` at once. The place is taken
    once the body has arrived, before it is parsed, so a body that arrives slowly or never holds none; and it is given
    back on every way out. A restore's write slot is taken at step 5, before its body is read; a 503 gives it back."""

    extra_settings = {"max_bulk_requests": 2, "writes_per_minute": 3}
    max_connections = 16
    pool_size = 6

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.server.app.limiter.clock = self.clock
        self.server.request_deadline = 600
        self.create("games")
        self.create("notes")
        self.body = json.dumps(file_of(coll("games", doc("games/a", {"n": 1})))).encode()

    def token(self) -> str:
        return self.make_token(["write:games", "read:games", "write:notes"])[1]

    def in_flight(self) -> int:
        return len(self.server.app.bulk._in_flight)

    def wait_for(self, condition, what: str) -> None:
        import time
        deadline = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.01)

    def in_thread(self, fn):
        import queue
        import threading
        out = queue.Queue()
        threading.Thread(target=lambda: out.put(fn()), daemon=True).start()
        return out

    def gate(self) -> "psycopg.Connection":
        """A row lock on games held open: a restore into it waits there, with its body read and its place taken."""
        conn = psycopg.connect(self.owner_dsn)
        self.addCleanup(conn.close)
        conn.execute("set lock_timeout = '10s'")      # a gate a failed check left held fails the next, not hangs it
        conn.execute("select 1 from collections where path = 'games' for update")
        return conn

    def held_restore(self, token: str, name: str = "held"):
        """A restore of its own document into games, run on a thread of its own."""
        body = json.dumps(file_of(coll("games", doc("games/" + name, {"n": 1}))))
        return self.in_thread(lambda: self.restore(body, token=token))

    def stall(self, token: str, query: str = "") -> socket.socket:
        """A restore whose headers and first bytes have come and whose body never finishes."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=30)
        s.sendall((f"POST /v1/restore{query} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                   f"Content-Length: {len(self.body)}\r\n\r\n").encode() + self.body[:10])
        self.addCleanup(s.close)
        return s

    def slots_taken(self, token_secret: str) -> int:
        token_id = self.as_owner("select id from tokens where token_hash = %s",
                                 (tokens.hash_secret(token_secret),))[0][0]
        return len(self.server.app.limiter._seen.get(token_id, ()))

    def test_a_third_is_refused_at_once_while_two_are_held_and_document_calls_are_not(self):
        a, b, c = self.token(), self.token(), self.token()
        gate = self.gate()
        self.addCleanup(gate.rollback)
        qa, qb = self.held_restore(a, "held-a"), self.held_restore(b, "held-b")
        self.wait_for(lambda: self.in_flight() == 2, "two restores never held their places")
        for method, target, body in (("POST", "/v1/restore", self.body), ("POST", "/v1/restore?dry_run=1", self.body),
                                     ("POST", "/v1/restore", b"not json"), ("GET", "/v1/backup?path=games", None)):
            with self.subTest(target=target, body=body):
                status, headers, answer = self.call(method, target, token=c, body=body)
                self.assertEqual((status, answer["error"], headers["retry-after"]), (503, "busy", "1"))
        # The place comes after 411 and 413, which need nothing read.
        self.assertIn(b" 413 ", self.raw("POST", "/v1/restore", c, b"x" * (16 * 1024 * 1024 + 1))[:20])
        data = (f"POST /v1/restore HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {c}\r\n\r\n").encode()
        self.assertIn(b" 411 ", raw_answer(self.port, data)[:20])
        # The three 503s gave back the slots step 5 took: the token's three writes a minute are all there.
        self.assertEqual(self.slots_taken(c), 0)
        for name in ("p1", "p2", "p3"):
            self.assertEqual(self.put("notes/" + name, {}, token=c, create=True)[0], 201)
        self.assertEqual(self.get("notes/p1", token=c)[0], 200)
        self.assertEqual(self.call("GET", "/v1/docs/notes", token=c)[0], 200)
        gate.rollback()
        self.assertEqual((qa.get(timeout=30)[0], qb.get(timeout=30)[0]), (200, 200))
        self.assertEqual(self.in_flight(), 0)
        self.assertEqual(self.call("GET", "/v1/backup?path=games", token=c)[0], 200)

    def test_a_token_may_have_one_bulk_call_in_flight_admin_included(self):
        for who in ("writer", "admin"):
            with self.subTest(who=who):
                a = self.token() if who == "writer" else self.admin
                gate = self.gate()
                try:
                    q = self.held_restore(a, "held-" + who)
                    self.wait_for(lambda: self.in_flight() == 1, "the restore never held its place")
                    for method, target, body in (("POST", "/v1/restore", self.body),
                                                 ("GET", "/v1/backup?path=games", None)):
                        status, _, answer = self.call(method, target, token=a, body=body)
                        self.assertEqual((status, answer["error"]), (503, "busy"))
                    self.assertEqual(self.call("GET", "/v1/backup?path=games", token=self.token())[0], 200)
                finally:
                    gate.rollback()
                self.assertIn(q.get(timeout=30)[0], (200,))
                self.assertEqual(self.call("GET", "/v1/backup?path=games", token=a)[0], 200)
                self.clock.now += 60

    def test_bodies_that_arrive_slowly_hold_no_place(self):
        # The reviewer's scenario: two tokens send restore headers and a few bytes and stall. They hold no place, so
        # a third token's restore and an admin's backup are served meanwhile. Each paid its write slot at step 5.
        dripping = [self.token(), self.token()]
        sockets = [self.stall(t) for t in dripping]
        self.wait_for(lambda: all(self.slots_taken(t) == 1 for t in dripping), "the stalled restores never passed "
                      "step 5")
        self.assertEqual(self.in_flight(), 0)
        self.server.app.bulk.limit = 1          # one place: either stalled request holding one would refuse the next
        self.assertEqual(self.restore(self.body, token=self.token())[0], 200)
        self.assertEqual(self.call("GET", "/v1/backup?path=games", token=self.admin)[0], 200)
        for s in sockets:
            s.close()
        self.assertEqual(self.in_flight(), 0)

    def test_the_place_is_given_back_on_every_way_out(self):
        # With one place, any place not given back would refuse every bulk call after it.
        self.server.app.bulk.limit = 1
        writer = self.token()
        self.created("games/edited", {"n": 1})
        file = lambda *docs: json.dumps(file_of(coll("games", *docs)))
        ways = {
            "200": (200, lambda t: self.restore(self.body, token=t)),
            "dry run": (200, lambda t: self.restore(self.body, token=t, dry_run=1)),
            "409 stopped": (409, lambda t: self.restore(file(doc("games/edited", {"n": 9})), token=t)),
            "400 file": (400, lambda t: self.restore("not json", token=t)),
            "400 problems": (400, lambda t: self.restore(file(doc("games/x", [])), token=t)),
            "403 step 7": (403, lambda t: self.restore(json.dumps(file_of(coll("other", doc("other/x", {})))),
                                                       token=t)),
            "backup 200": (200, lambda t: self.call("GET", "/v1/backup?path=games", token=t)[::2]),
            "backup 404": (404, lambda t: self.call("GET", "/v1/backup?path=games/never/x", token=t)[::2]),
        }
        for name, (status, way) in ways.items():
            with self.subTest(way=name):
                self.clock.now += 60                 # the token's writes a minute stay out of the way
                self.assertEqual(way(writer)[0], status)
                self.assertEqual(self.in_flight(), 0)
        # 429 for the documents, once the report is known (step 5's 429 comes before the place).
        self.clock.now += 60
        _, three = self.make_token(["write:games"])
        status, answer = self.restore(file(*[doc(f"games/n{i}", {}) for i in range(4)]), token=three)
        self.assertEqual((status, answer["error"]), (429, "too_many_writes"))
        self.assertEqual(self.in_flight(), 0)
        # A client that goes away before its body has all come, and the request deadline: no place was taken.
        self.clock.now += 60
        s = self.stall(writer)
        self.wait_for(lambda: self.slots_taken(writer) == 1, "the stalled restore never passed step 5")
        self.assertEqual(self.in_flight(), 0)
        s.close()
        self.server.request_deadline = 0.5
        self.clock.now += 60
        s = self.stall(writer)
        answer = s.recv(65536)
        self.assertTrue(answer.startswith(b"HTTP/1.0 408 "), answer[:40])
        self.assertEqual(self.in_flight(), 0)
        self.server.request_deadline = 600
        self.clock.now += 60
        self.assertEqual(self.restore(self.body, token=writer)[0], 200)


class PublicInstanceRestoreTest(RestoreTestCase):
    """§8 with the ruling: on the public instance a restore that would create a collection stops, naming it as
    missing (creating needs admin); one into existing collections works."""
    serves_admin = False

    def test_a_restore_needing_a_collection_stops_and_one_into_existing_ones_works(self):
        self.as_owner("insert into collections (path) values ('games')")
        _, writer = self.make_token(["write:games", "write:notes"])
        status, answer = self.restore(file_of(coll("notes", doc("notes/a", {}))), token=writer)
        self.assertEqual((status, answer["report"]["collections"]["missing"]), (409, ["notes"]))
        self.assertEqual(self.restore(file_of(coll("games", doc("games/a", {}))), token=writer)[0], 200)
        self.assertEqual(self.restore(file_of(), token=self.admin)[1]["error"], "admin_not_served")


class RoundTripTest(RestoreTestCase):
    """A backup's own output restored into an empty store reproduces the documents; restored into the same store it
    reports every document unchanged. With documents at the size limit and awkward values."""

    AWKWARD = [
        {"unicode": "é中\U0001f600", "seps": "  ", "escapes": "\" \\ / \b \f \n \r \t \u0001 \u001f",
         "nul-like": "\\u0000", "empty": {}, "list": [], "nested": [[[{"a": [None, True, False]}]]]},
        {"numbers": [0, -0.0, 1.50, -12.5, 1e2, 1.7976931348623157e308, 123456789012345678901234567890, 0.1]},
        {"keys": {"": 1, " ": 2, "é": 3, "a b": 4}},
    ]

    def setUp(self):
        super().setUp()
        self.create("games/sheets")
        self.create("games/notes")
        for i, body in enumerate(self.AWKWARD):
            self.created(f"games/sheets/w{i}", body)
        # Exactly the default 256 KiB limit in stored form, and 1e131071, which is stored as 131,072 digits.
        limit = self.settings.max_document_bytes
        at = '{"x": "' + "a" * (limit - 9) + '"}'
        self.as_owner("insert into versions (path, version, write_id, body, kind, writer) values "
                      "('games/notes/at-limit', 1, '0000000a', %s, 'put', 'w'), "
                      "('games/notes/huge-number', 1, '0000000b', '{\"n\": 1e131071}', 'put', 'w'), "
                      "('games/notes/deep', 1, '0000000c', %s, 'put', 'w')",
                      (at, '{"d": ' + "[" * 99 + "]" * 99 + "}"))
        self.assertEqual(self.as_owner("select octet_length(body::text) from versions where path like '%at-limit'"),
                         [(limit,)])

    def raw_backup(self, port: int, token: str) -> bytes:
        answer = raw_answer(port, (f"GET /v1/backup?path=games HTTP/1.1\r\nHost: localhost\r\n"
                                   f"Authorization: Bearer {token}\r\n\r\n").encode())
        head, _, body = answer.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.0 200 "), head[:40])
        return body

    def test_into_the_same_store_everything_is_unchanged(self):
        before = self.state()
        backup = self.raw_backup(self.port, self.admin)
        status, answer = self.restore(backup)
        self.assertEqual(status, 200, answer)
        self.assertEqual(len(answer["documents"]["unchanged"]), 6)
        self.assertEqual([k for k, v in answer["documents"].items() if v and k != "unchanged"], [])
        self.assertEqual(self.state(), before)

    def test_into_an_empty_store_the_documents_come_back_the_same(self):
        backup = self.raw_backup(self.port, self.admin)
        # A second, empty database with its own service and admin token.
        other = "t_" + self.dbname[2:][::-1]
        self.cluster.sql("postgres", f"create database {other} template {TEMPLATE} owner {OWNER}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {other} with (force)")
        with psycopg.connect(self.cluster.dsn(other, SERVICE), autocommit=True) as conn:
            _, admin = tokens.create(conn, "Other operator", ["admin"])
        server = self.start(settings_module.parse({"database": self.cluster.dsn(other, SERVICE),
                                                   "listen_address": "127.0.0.1", "listen_port": 0,
                                                   "serves_admin": True, "pool_size": 2}))
        port = server.server_address[1]
        status, _, answer = self.call("POST", "/v1/restore", token=admin, body=backup, port=port)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["collections"]["created"], ["games/notes", "games/sheets"])
        self.assertEqual(len(answer["documents"]["created"]), 6)
        # The stored forms are equal byte for byte: the same values.
        mine = self.as_owner("select path, body::text from versions order by path")
        with psycopg.connect(self.cluster.dsn(other, OWNER), autocommit=True) as conn:
            theirs = conn.execute("select path, body::text from versions order by path").fetchall()
        self.assertEqual(theirs, mine)
        # And the other store's own backup, restored there again, is all unchanged.
        again = self.raw_backup(port, admin)
        status, _, answer = self.call("POST", "/v1/restore", token=admin, body=again, port=port)
        self.assertEqual((status, len(answer["documents"]["unchanged"])), (200, 6))


if __name__ == "__main__":
    unittest.main()

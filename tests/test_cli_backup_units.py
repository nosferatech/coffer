"""The `coffer` tool's backup and restore logic without the service (design.md §6, §9): how document paths map to
files, the index, what a folder restore reads, the atomic write, the restore file the tool sends, the busy retry and
the report. bin/coffer is loaded as a module; stand-in servers play the service where one is needed."""
import errno
import io
import json
import os
import shutil
import stat
import tempfile
import time
import unittest
from unittest import mock

from cli_support import FakeServer, SilentServer, fake_token, json_answer, load_tool

cli = load_tool()


def runs(fn, *args):
    """The failure `fn(*args)` raises, as (exit code, message, lines)."""
    try:
        fn(*args)
    except cli.Fail as e:
        return e.code, e.message, e.lines
    raise AssertionError(f"{fn.__name__} did not fail")


class TempDir(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="coffer-units-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def p(self, *parts):
        return os.path.join(self.dir, *parts)

    def write(self, rel, content=b"{}"):
        full = self.p(*rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        return full


class LayoutTest(unittest.TestCase):
    """§6: every document gets a file of its own, and no two names collide on any file system."""

    def test_ordinary_paths_have_no_problem(self):
        self.assertEqual(cli.layout_problems(["games/sheets", "games/sheets-old", "notes"],
                                             ["games/sheets/alice", "games/sheets/alice.json", "notes/a.b_c-d"],
                                             windows=False), [])

    def test_a_collection_named_like_the_index(self):
        problems = cli.layout_problems(["coffer-backup.json"], ["coffer-backup.json/x"], windows=False)
        self.assertEqual(len(problems), 1)
        self.assertIn("the folder coffer-backup.json and the index file coffer-backup.json", problems[0])

    def test_a_file_and_a_folder_of_the_same_name(self):
        # Never from a store that keeps the prefix rule, so judged here rather than trusted.
        problems = cli.layout_problems(["g/s", "g/s/a.json"], ["g/s/a"], windows=False)
        self.assertIn("the file g/s/a.json and the folder g/s/a.json would have the same name", problems[0])

    def test_names_equal_once_trailing_dots_are_dropped(self):
        self.assertEqual(len(cli.layout_problems(["g/s", "g./s"], ["g/s/a", "g./s/a"], windows=False)), 3)

    def test_windows_device_names_only_on_windows(self):
        paths = (["g/con", "g/s", "g/t."], ["g/con/x", "g/s/nul", "g/s/a.", "g/t./b"])
        self.assertEqual(cli.layout_problems(*paths, windows=False), [])
        problems = cli.layout_problems(*paths, windows=True)
        self.assertTrue(any("g/con: Windows cannot" in p for p in problems), problems)
        self.assertTrue(any("g/s/nul.json: Windows cannot" in p for p in problems), problems)
        self.assertTrue(any("g/t.: Windows cannot" in p for p in problems), problems)
        self.assertFalse(any("g/s/a..json" in p for p in problems), problems)       # a file's name ends in .json
        self.assertEqual(cli.layout_problems(["g/console"], ["g/console/x"], windows=True), [])


INDEX = {"format": "coffer-backup-dir/1", "collections": ["g/s"],
         "documents": {"g/s/a": {"version": 3, "etag": "3-0123abcd", "sha256": "0" * 64}}}


class IndexTest(TempDir):
    """§6: the index records each document's version and etag (and the hash of its file); a bad one stops."""

    def put_index(self, value):
        self.write("coffer-backup.json", value if isinstance(value, str) else json.dumps(value))

    def test_a_good_index_and_none(self):
        self.assertIsNone(cli.read_index(self.dir))
        self.put_index(INDEX)
        index = cli.read_index(self.dir)
        self.assertEqual(index.collections, {"g/s"})
        self.assertEqual(index.documents["g/s/a"], {"version": 3, "etag": "3-0123abcd", "sha256": "0" * 64})

    def test_bad_indexes_are_refused(self):
        def changed(**kw):
            return json.loads(json.dumps(dict(INDEX, **kw)))
        entry = INDEX["documents"]["g/s/a"]
        for bad in ("not json", "[]", changed(format="coffer-backup/1"), dict(INDEX, made_at="x"),
                    changed(collections=["G/S"]), changed(collections="g/s"),
                    changed(documents={"g": entry}), changed(documents={"g/s/a": dict(entry, etag="3-zz")}),
                    changed(documents={"g/s/a": dict(entry, version=0)}),
                    changed(documents={"g/s/a": dict(entry, sha256="x")}),
                    changed(documents={"g/s/a": dict(entry, extra=1)}),
                    '{"format": "coffer-backup-dir/1", "format": "x", "collections": [], "documents": {}}'):
            with self.subTest(bad=str(bad)[:60]):
                self.put_index(bad)
                code, message, _ = runs(cli.read_index, self.dir)
                self.assertEqual(code, cli.EXIT["usage"])
                self.assertIn("is not one coffer wrote", message)

    def test_an_index_that_is_a_link_is_refused(self):
        target = self.write("elsewhere.json", json.dumps(INDEX))
        os.symlink(target, self.p("coffer-backup.json"))
        code, message, _ = runs(cli.read_index, self.dir)
        self.assertIn("symbolic link", message)


class FolderDocumentsTest(TempDir):
    """§6, §9: which files of a folder are documents, and which stop a restore."""

    def test_what_is_read_and_what_is_not(self):
        for rel in ("g/s/a.json", "g/s/b.c-d_e.json", "g/s/sub/x.json", ".git/g/s/z.json", "g/s/.hidden.json",
                    "coffer-backup.json", "top.json", "README.md", "g/s/a.json~", "g/s/Upper.json", "g/s/-x.json"):
            self.write(rel)
        found, bad, ignored = cli.folder_documents(self.dir)
        self.assertEqual([(path, rel) for path, _, rel in found],
                         [("g/s/a", "g/s/a.json"), ("g/s/b.c-d_e", "g/s/b.c-d_e.json"), ("g/s/sub/x", "g/s/sub/x.json")])
        self.assertEqual(sorted(rel for rel, _ in bad), ["g/s/-x.json", "g/s/Upper.json"])
        self.assertEqual(sorted(ignored), ["README.md", "g/s/a.json~", "top.json"])

    def test_links_and_other_kinds_stop_the_restore(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        self.write("g/s/a.json")
        os.symlink(os.path.join(outside, "x.json"), self.p("g", "s", "l.json"))
        os.symlink(outside, self.p("g", "t"))
        os.mkfifo(self.p("g", "s", "pipe.json"))
        found, bad, _ = cli.folder_documents(self.dir)
        self.assertEqual([p for p, _, _ in found], ["g/s/a"])
        self.assertEqual(dict(bad), {"g/s/l.json": "a symbolic link, which coffer does not follow",
                                     "g/t": "a symbolic link, which coffer does not follow",
                                     "g/s/pipe.json": "not a regular file"})

    def test_a_link_where_nothing_would_be_read_is_ignored(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        self.write("g/s/a.json")
        target = os.path.join(outside, "x.json")
        with open(target, "w") as f:
            f.write("{}")
        os.symlink(target, self.p("top.json"))                  # a top-level .json is not read anyway
        os.symlink(target, self.p("g", "s", "notes.txt"))       # nor is a name without .json
        os.symlink(outside, self.p("folder"))                   # a folder would be entered
        found, bad, ignored = cli.folder_documents(self.dir)
        self.assertEqual([p for p, _, _ in found], ["g/s/a"])
        self.assertEqual([rel for rel, _ in bad], ["folder"])
        self.assertEqual(sorted(ignored), ["g/s/notes.txt (a symbolic link)", "top.json (a symbolic link)"])

    def test_reading_stops_past_the_size_limit(self):
        for i in range(5):
            self.write(f"g/s/d{i}.json", '{"s": "%s"}' % ("x" * 100))
        self.write("coffer-backup.json", json.dumps({"format": "coffer-backup-dir/1", "collections": ["g/s"],
                                                     "documents": {}}))
        out = cli.Output(io.BytesIO(), io.BytesIO())
        with mock.patch.object(cli, "RESTORE_BYTES", 250), \
                mock.patch.object(cli, "read_regular", wraps=cli.read_regular) as read:
            code, message, lines = runs(cli.restore_from_folder, self.dir, [], fake_token("i"), out, True)
        self.assertEqual(code, cli.EXIT["too_large"])
        self.assertIn("reading stopped after 3 of 5 files", message)
        self.assertEqual(lines[1], "  g/s: 5 files")
        self.assertEqual(read.call_count, 1 + 3)               # the index, then three documents
        with mock.patch.object(cli, "RESTORE_BYTES", 250):
            collections, _ = cli.restore_from_folder(self.dir, [], fake_token("i"), out, False)
        self.assertEqual(len(collections[0][1]), 5)

    def test_a_name_too_long_for_a_path_is_bad_and_deeper_folders_are_not_entered(self):
        long_name = "a" * 65
        self.write(f"g/{long_name}.json")
        deep = "/".join(["d"] * 120)
        self.write(deep + "/x.json")
        found, bad, _ = cli.folder_documents(self.dir)
        self.assertEqual(found, [])
        self.assertEqual([rel for rel, _ in bad], [f"g/{long_name}.json"])


class EntryKindTest(TempDir):
    """§9: what is at a name is judged without following a link anywhere below the folder."""

    def test_kinds(self):
        self.write("g/s/a.json")
        os.symlink(self.p("g", "s"), self.p("g", "t"))
        names = {}
        self.assertEqual(cli.entry_kind(self.dir, "g/s/a.json", names), "file")
        self.assertEqual(cli.entry_kind(self.dir, "g/s", names), "folder")
        self.assertEqual(cli.entry_kind(self.dir, "g/s/b.json", names), "missing")
        self.assertEqual(cli.entry_kind(self.dir, "x/y.json", names), "missing")
        self.assertEqual(cli.entry_kind(self.dir, "g/t/a.json", names), "link")
        self.assertEqual(cli.entry_kind(self.dir, "g/s/a.json/z", names), "other")

    def test_a_name_found_only_when_case_is_ignored(self):
        self.write("G/s/a.json")
        real_lstat = os.lstat

        def insensitive(path, *a, **kw):        # a file system that ignores case, as macOS's does by default
            parent, name = os.path.split(path)
            matches = [n for n in os.listdir(parent) if n.lower() == name.lower()] if os.path.isdir(parent) else []
            return real_lstat(os.path.join(parent, matches[0]) if matches else path, *a, **kw)
        with mock.patch.object(cli.os, "lstat", insensitive):
            self.assertEqual(cli.entry_kind(self.dir, "g/s/a.json", {}), "case")
            self.assertEqual(cli.entry_kind(self.dir, "G/s/a.json", {}), "file")


class WriteAtomicTest(TempDir):
    """§9: a file is written whole under a temporary name and renamed into place, private, never over an existing
    name unless asked, and the temporary file never stays behind."""

    def read(self, name):
        with open(self.p(name), "rb") as f:
            return f.read()

    def test_written_private_and_durable(self):
        with mock.patch.object(cli, "sync_folder", wraps=cli.sync_folder) as synced, \
                mock.patch.object(cli.os, "fsync", wraps=os.fsync) as flushed:
            cli.write_atomic(self.dir, "a.json", b"data\n", replace=False)
        self.assertEqual(flushed.call_count, 2)            # the file, then the folder's entry
        self.assertEqual(self.read("a.json"), b"data\n")
        self.assertEqual(stat.S_IMODE(os.stat(self.p("a.json")).st_mode), 0o600)
        synced.assert_called_once_with(self.dir)
        self.assertEqual(os.listdir(self.dir), ["a.json"])

    def test_an_existing_name_is_kept_unless_replace(self):
        self.write("a.json", b"old")
        with self.assertRaises(FileExistsError):
            cli.write_atomic(self.dir, "a.json", b"new", replace=False)
        self.assertEqual(self.read("a.json"), b"old")
        self.assertEqual(os.listdir(self.dir), ["a.json"])
        cli.write_atomic(self.dir, "a.json", b"new", replace=True)
        self.assertEqual(self.read("a.json"), b"new")

    def test_without_hard_links_an_existing_name_is_still_kept(self):
        with mock.patch.object(cli.os, "link", side_effect=PermissionError(errno.EPERM, "no links here")):
            cli.write_atomic(self.dir, "a.json", b"one", replace=False)
            self.assertEqual(self.read("a.json"), b"one")
            with self.assertRaises(FileExistsError):
                cli.write_atomic(self.dir, "a.json", b"two", replace=False)
        self.assertEqual(self.read("a.json"), b"one")
        self.assertEqual(os.listdir(self.dir), ["a.json"])

    def test_a_failed_write_leaves_the_old_file_and_no_temporary_file(self):
        self.write("a.json", b"old")
        with mock.patch.object(cli.os, "write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(OSError):
                cli.write_atomic(self.dir, "a.json", b"new", replace=True)
        self.assertEqual(self.read("a.json"), b"old")
        self.assertEqual(os.listdir(self.dir), ["a.json"])

    def test_a_symbolic_link_in_place_of_the_temporary_name_is_not_followed(self):
        target = self.write("victim", b"keep")
        with mock.patch.object(cli.os, "urandom", return_value=b"\x00" * 8):
            os.symlink(target, self.p(cli.TEMP_PREFIX + "00" * 8))
            with self.assertRaises(FileExistsError):
                cli.write_atomic(self.dir, "a.json", b"new", replace=True)
        self.assertEqual(self.read("victim"), b"keep")


class RestoreFileTest(unittest.TestCase):
    """§6, §9: the restore file the tool reads and the one it sends."""

    def parse(self, value):
        return cli.restore_from_file(json.dumps(value).encode("utf-8"), "f.json")

    def test_bodies_are_sent_compact_with_numbers_exact(self):
        text = ('{"format": "coffer-backup/1", "made_at": "x", "collections": [{"path": "g/s", "documents": [\n'
                '  {"path": "g/s/a", "etag": "2-0123abcd", "version": 2, "writer": "w", "writer_id": null,\n'
                '   "written_at": "t", "body": {"n": 12345678901234567890, "d": 1.50, "e": [], "a": "é"}},\n'
                '  {"path": "g/s/b", "body": {}}]}]}')
        collections = cli.restore_from_file(text.encode("utf-8"), "f.json")
        self.assertEqual(cli.restore_body(collections),
                         '{"format":"coffer-backup/1","collections":[{"path":"g/s","documents":['
                         '{"path":"g/s/a","etag":"2-0123abcd","body":{"n":12345678901234567890,"d":1.50,"e":[],'
                         '"a":"é"}},{"path":"g/s/b","body":{}}]}]}'.encode("utf-8"))

    def test_a_key_twice_inside_a_body_is_kept_for_the_service_to_refuse(self):
        text = b'{"format": "coffer-backup/1", "collections": [{"path": "g/s", "documents": [' \
               b'{"path": "g/s/a", "body": {"k": 1, "k": 2}}]}]}'
        self.assertIn(b'"body":{"k":1,"k":2}', cli.restore_body(cli.restore_from_file(text, "f")))

    def test_history_is_refused_with_the_step(self):
        for value in ({"format": "coffer-backup/1", "collections": [{"path": "g/s", "dropped_at": "t",
                                                                     "documents": []}]},
                      {"format": "coffer-backup/1", "collections": [{"path": "g/s", "documents": [
                          {"path": "g/s/a", "versions": []}]}]}):
            code, message, _ = runs(self.parse, value)
            self.assertEqual(code, cli.EXIT["usage"])
            self.assertIn("is a backup with history; loading one is not built yet (design.md section 12, step 5)",
                          message)

    def test_an_unknown_key_is_refused_rather_than_dropped(self):
        # Dropping a misspelt "etag" would make the document etag-less, which --force writes over.
        value = {"format": "coffer-backup/1", "collections": [{"path": "g/s", "documents": [
            {"path": "g/s/a", "etga": "1-0123abcd", "body": {}}]}]}
        code, message, _ = runs(self.parse, value)
        self.assertIn("holds etga, which a backup file does not have", message)
        value["collections"][0]["documents"][0] = {"path": "g/s/a", "etag": None, "body": {}}
        self.assertIn("the etag of", runs(self.parse, value)[1])

    def test_narrow_keeps_what_is_at_or_below(self):
        collections = [("g/s", [("g/s/a", None, b"{}"), ("g/s/b", None, b"{}")]), ("g/t", []), ("h/u", [])]
        self.assertEqual(cli.narrow(collections, ["g"]), collections[:2])
        self.assertEqual(cli.narrow(collections, ["g/s/b"]), [("g/s", [("g/s/b", None, b"{}")])])
        self.assertEqual(cli.narrow(collections, ["g/s/"]), [])
        self.assertEqual(cli.narrow(collections, ["g/sx"]), [])


def backup_answer(*documents, history=False):
    return {"format": "coffer-backup/1", "made_at": "2026-11-28T10:00:00Z",
            "collections": [{"path": "g/s", "documents": list(documents)}]}


DOC = {"path": "g/s/a", "version": 1, "etag": "1-0123abcd", "written_at": "2026-11-28T10:00:00Z", "writer": "W",
       "writer_id": None, "body": {"a": 1}}


class HostileBackupTest(TempDir):
    """§9: a backup answer is checked before any of it is written; a path that would leave the folder never does."""

    def run_backup(self, answer, *args):
        server = FakeServer(self, lambda req: json_answer(200, answer))
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": fake_token("i")}
        out, err = io.BytesIO(), io.BytesIO()
        code = cli.main(["backup", "g/s"] + list(args), env, out, err)
        return code, err.getvalue().decode("utf-8")

    def test_paths_that_break_the_rules(self):
        for bad in ("g/s/../../escape", "g/s/.hidden", "g/s/a/b", "g/t/a", "G/s/a", "g/s/" + "a" * 65, "g/s"):
            with self.subTest(path=bad):
                code, err = self.run_backup(backup_answer(dict(DOC, path=bad)), "--dir", self.p("snap"))
                self.assertEqual(code, cli.EXIT["bad_answer"], err)
                self.assertFalse(os.path.exists(self.p("snap")))
        code, err = self.run_backup(backup_answer(DOC, DOC), "--dir", self.p("snap"))
        self.assertEqual(code, cli.EXIT["bad_answer"], err)
        code, err = self.run_backup(backup_answer(dict(DOC, body=[1])), "-o", self.p("b.json"))
        self.assertEqual(code, cli.EXIT["bad_answer"], err)
        code, err = self.run_backup(dict(backup_answer(DOC), format="other"), "-o", self.p("b.json"))
        self.assertEqual(code, cli.EXIT["bad_answer"], err)
        self.assertEqual(os.listdir(self.dir), [])
        code, err = self.run_backup(backup_answer(DOC), "--dir", self.p("snap"))
        self.assertEqual(code, 0, err)

    def test_collections_that_nest_lie_outside_or_share_a_documents_path(self):
        for collections, expected in (
                ([{"path": "g/s", "documents": [DOC]}, {"path": "g/s/x", "documents": []}], "below another collection"),
                ([{"path": "h/t", "documents": []}], "not at or below a path asked for"),
                ([{"path": "g/s", "documents": [DOC]}, {"path": "g/s/a", "documents": []}],
                 "a document with the path of the collection g/s/a"),
                ([{"path": "g/s", "documents": []}, {"path": "g/s", "documents": []}], "a collection twice")):
            with self.subTest(expected=expected):
                answer = dict(backup_answer(), collections=collections)
                code, err = self.run_backup(answer, "--dir", self.p("snap"))
                self.assertEqual(code, cli.EXIT["bad_answer"], err)
                self.assertIn(expected, err)
                self.assertFalse(os.path.exists(self.p("snap")))


class CanonicalTest(unittest.TestCase):
    """§6: "the same value" is what the store means: numbers by their decimal value, key order and spacing aside."""

    def same(self, a, b):
        return cli.canonical_of(a.encode()) == cli.canonical_of(b.encode())

    def test_equal_values(self):
        for a, b in (('{"n": 1000}', '{"n": 1e3}'), ('{"n": 1000}', '{"n": 1000.000}'), ('{"n": -0}', '{"n": 0}'),
                     ('{"n": 1.50}', '{"n": 15e-1}'), ('{"a": 1, "b": [2, {"c": 3}]}', '{"b":[2,{"c":3.0}],"a":1}'),
                     ('{"n": 0.0e5}', '{"n": -0.000}'), ('{"n": 1e131071}', '{"n": 10e131070}')):
            with self.subTest(a=a, b=b):
                self.assertTrue(self.same(a, b))

    def test_different_values(self):
        for a, b in (('{"n": 1}', '{"n": "1"}'), ('{"n": 1}', '{"n": true}'), ('{"n": 1}', '{"n": -1}'),
                     ('{"n": 123456789012345678901234567890}', '{"n": 123456789012345678901234567891}'),
                     ('{"n": 0.1}', '{"n": 0.10000000000000000000000000001}'), ('{"a": [1, 2]}', '{"a": [2, 1]}'),
                     ('{"a": 1}', '{"a": 1, "b": null}')):
            with self.subTest(a=a, b=b):
                self.assertFalse(self.same(a, b))

    def test_not_an_object_or_not_json(self):
        for raw in (b"[1]", b"{bad", b'{"a": 1, "a": 2}', b"\xff"):
            self.assertIsNone(cli.canonical_of(raw))


class ConflictReasonsTest(unittest.TestCase):
    """§9: each conflict says why it is one, from the etag the file gave."""

    def test_reasons(self):
        conflicts = [{"path": p, "current": {"version": cli.Number("3")}} for p in ("g/s/a", "g/s/b", "g/s/c", "g/s/d")]
        report = {"documents": {"conflicts": conflicts}}
        etags = {"g/s/a": None, "g/s/b": "9-0123abcd", "g/s/c": "2-0123abcd", "g/s/d": "1-0123abcd"}
        client = mock.Mock(timeout=30.0)

        def request(method, path, query=None, **kw):
            if path == "docs/g/s/c":
                return cli.Answer(200, {}, {"path": "g/s/c", "version": cli.Number("2"), "etag": "2-0123abcd"})
            return cli.Answer(200, {}, {"path": "g/s/d", "version": cli.Number("1"), "etag": "1-ffffffff"})
        client.request.side_effect = request
        reasons = cli.conflict_reasons(report, etags, client)
        self.assertIn("gives no version (no etag)", reasons["g/s/a"])
        self.assertEqual(reasons["g/s/b"], "the file's version mark 9-0123abcd is not from this store")
        self.assertEqual(reasons["g/s/c"], "edited in the file from version 2, and changed in the store since")
        self.assertEqual(reasons["g/s/d"], "the file's version mark 1-0123abcd is not from this store")
        self.assertEqual(client.request.call_count, 2)        # only the marks that could be this store's are looked up


class ConflictLookupLimitsTest(unittest.TestCase):
    """§9: the lookups behind the conflict reasons are at most CONFLICT_LOOKUPS, share one short budget after the
    server's answer, and stop at the first that fails; a conflict not looked up says only what is sure."""

    def conflicts(self, n):
        report = {"documents": {"conflicts": [{"path": f"g/s/d{i}", "current": {"version": cli.Number("5")}}
                                              for i in range(n)]}}
        return report, {f"g/s/d{i}": "2-0123abcd" for i in range(n)}

    def test_at_most_twenty_lookups(self):
        report, etags = self.conflicts(25)
        client = mock.Mock(timeout=30.0)
        client.request.side_effect = lambda method, path, query=None, **kw: cli.Answer(
            200, {}, {"path": path[5:], "version": cli.Number("2"), "etag": "2-0123abcd"})
        reasons = cli.conflict_reasons(report, etags, client)
        self.assertEqual(client.request.call_count, 20)
        self.assertEqual(sum("edited in the file from version 2" in r for r in reasons.values()), 20)
        self.assertEqual(sum("or the mark is not from it" in r for r in reasons.values()), 5)
        self.assertEqual(client.timeout, 30.0)

    def test_a_lookup_that_fails_at_once_stops_the_others(self):
        report, etags = self.conflicts(5)
        client = mock.Mock(timeout=30.0)
        client.request.side_effect = cli.Fail("bad_answer", "the server answered 500")
        reasons = cli.conflict_reasons(report, etags, client)
        self.assertEqual(client.request.call_count, 1)
        self.assertTrue(all("or the mark is not from it" in r for r in reasons.values()))

    def test_one_budget_and_the_first_failure_stops_them(self):
        server = SilentServer(self)
        profile = cli.Profile("test", f"http://127.0.0.1:{server.port}", fake_token("i"))
        client = cli.Client(profile, cli.Output(io.BytesIO(), io.BytesIO()))
        report, etags = self.conflicts(25)
        started = time.monotonic()
        with mock.patch.object(cli, "LOOKUP_BUDGET", 1.0):
            reasons = cli.conflict_reasons(report, etags, client)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5)                                  # one budget, not 20 timeouts of 30 s
        self.assertEqual(len(server.conns), 1)                       # the first failure stops the lookups
        self.assertTrue(all("or the mark is not from it" in r for r in reasons.values()))
        self.assertEqual(client.timeout, 30.0)


class BusyTest(unittest.TestCase):
    """§5, §9: 503 busy is tried again after the wait Retry-After asks for (1 to 5 s), BUSY_RETRIES times."""

    def run_restore(self, answers, retry_after="1"):
        queue = list(answers)

        def answer(req):
            status = queue.pop(0) if queue else 200
            if status == 200:
                return json_answer(200, {"dry_run": False, "stopped": False,
                                         "collections": {k: [] for k in cli.REPORT_KEYS["collections"]},
                                         "documents": {k: [] for k in cli.REPORT_KEYS["documents"]}})
            return json_answer(status, {"error": "busy" if status == 503 else "x", "message": "m"},
                               {"Retry-After": retry_after})
        server = FakeServer(self, answer)
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": fake_token("i")}
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        name = os.path.join(folder, "r.json")
        with open(name, "w") as f:
            f.write('{"format": "coffer-backup/1", "collections": [{"path": "g/s", "documents": []}]}')
        out, err = io.BytesIO(), io.BytesIO()
        with mock.patch.object(cli.time, "sleep") as slept:
            code = cli.main(["restore", name], env, out, err)
        return code, server, [c.args[0] for c in slept.call_args_list]

    def test_retried_then_given_up(self):
        code, server, waits = self.run_restore([503, 503, 503])
        self.assertEqual((code, len(server.requests), waits), (0, 4, [1, 1, 1]))
        code, server, waits = self.run_restore([503] * 4)
        self.assertEqual((code, len(server.requests)), (cli.EXIT["unavailable"], 4))

    def test_the_wait_is_bounded(self):
        self.assertEqual(self.run_restore([503], "3600")[2], [5])
        self.assertEqual(self.run_restore([503], "0")[2], [1])
        self.assertEqual(self.run_restore([503], "soon")[2], [1])


REPORT = {"dry_run": False, "stopped": False,
          "collections": {"created": [], "missing": [], "dropped": [], "clash": []},
          "documents": {"created": [], "updated": [], "unchanged": [], "skipped": [], "newer": [], "conflicts": []}}


class ReportTest(unittest.TestCase):
    """§6, §9: the report's lines, and what is said when."""

    def lines(self, force=False, **parts):
        report = json.loads(json.dumps(REPORT))
        for key, value in parts.items():
            if key in ("dry_run", "stopped"):
                report[key] = value
            else:
                part, name = key.split("__")
                report[part][name] = value
        args = mock.Mock(force=force)
        return "\n".join(cli.report_lines(cli.check_report(report), args))

    def test_force_and_newer(self):
        self.assertIn("does not roll the store back", self.lines(force=True, documents__newer=["g/s/a"]))
        self.assertNotIn("does not roll the store back", self.lines(force=False, documents__newer=["g/s/a"]))
        self.assertNotIn("does not roll the store back", self.lines(force=True))

    def test_dry_run_and_stopped(self):
        dry = self.lines(dry_run=True)
        self.assertIn("nothing was written", dry)
        self.assertIn("(429)", dry)
        self.assertIn("(507)", dry)
        self.assertNotIn("dry run", self.lines())
        stopped = self.lines(stopped=True, documents__conflicts=[{"path": "g/s/a", "current": {"version": 2}}])
        self.assertIn("stopped and wrote nothing", stopped)
        self.assertIn("  g/s/a: edited in the file or without an etag, and the store has changed; now version 2",
                      stopped)

    def test_a_malformed_report(self):
        for bad in ([], {"collections": {}}, dict(REPORT, documents=dict(REPORT["documents"], created="x")),
                    dict(REPORT, collections=dict(REPORT["collections"], clash=["g"]))):
            code, _, _ = runs(cli.check_report, bad)
            self.assertEqual(code, cli.EXIT["bad_answer"])

    def test_problems_of_a_refused_file(self):
        lines = cli.describe_error(400, {"problems": [{"path": "g/s/a", "problem": "p\u001b"}, {"at": "c[0]",
                                                                                                "problem": "q"}],
                                         "problems_total": cli.Number("5")}, {})
        self.assertEqual(lines, ["the documents that break the rules:", "  g/s/a: p\\u001b", "  c[0]: q",
                                 "  and 3 more"])


if __name__ == "__main__":
    unittest.main()

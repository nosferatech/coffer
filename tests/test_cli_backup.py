"""The `coffer` tool's backup and restore commands end to end (design.md §6, §9): the real tool run as a subprocess
against the real service (tests/harness.py), and against stand-in servers for the answers the service gives only under
load (503 busy) or never. Every run is scanned for every secret the test knows (ToolRunner)."""
import hashlib
import json
import os
import pty
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid

from cli_support import COFFER, FakeServer, SilentServer, ToolRunner, clean_environ, fake_token, json_answer
from harness import OWNER, SERVICE, TEMPLATE, free_port  # noqa: I100 (puts the repository on the path first)
from test_cli import EXIT, CliTestCase

import psycopg  # noqa: E402
from coffer_service import settings as settings_module, tokens  # noqa: E402

EXIT = dict(EXIT, unavailable=19, restore_stopped=20)
BIG = "12345678901234567890"
LONG = "3.14159265358979323846264338327950288419716939937510"
AWKWARD = '{"big": %s, "long": %s, "tiny": 1e-30, "text": "café 日本 ‮​\\u0007", ' \
          '"empty": {}, "list": [%s, -0.000100]}' % (BIG, LONG, BIG)


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def tree(root):
    """Every file under root (dot-folders included), as {relative path: bytes}."""
    found = {}
    for folder, _, files in os.walk(root):
        for name in files:
            full = os.path.join(folder, name)
            with open(full, "rb") as f:
                found[os.path.relpath(full, root)] = f.read()
    return found


class BackupTestCase(CliTestCase):
    """A store with two collections, games/sheets (alice, bob) and games/notes (one note)."""

    def setUp(self) -> None:
        super().setUp()
        self.create("games/sheets")
        self.create("games/notes")
        self.etags = {"games/sheets/alice": self.created("games/sheets/alice", {"hp": 7, "name": "Alice"}),
                      "games/sheets/bob": self.created("games/sheets/bob", {"hp": 3}),
                      "games/notes/one": self.created("games/notes/one", {"text": "first"})}
        self.snap = os.path.join(self.tool.home, "snap")

    def path(self, *parts):
        return os.path.join(self.tool.home, *parts)

    def read(self, *parts):
        with open(self.path(*parts), "rb") as f:
            return f.read()

    def write(self, rel, content):
        full = self.path(*rel.split("/"))
        with open(full, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        return full

    def index(self):
        return json.loads(self.read("snap", "coffer-backup.json"))

    def body(self, path):
        return self.get(path)[2]["body"]


# -- care point 1: the files the tool writes -------------------------------------------------------------------------

class BackupFileTest(BackupTestCase):
    """§9: backup -o FILE writes the whole backup through a private temporary file renamed into place."""

    def test_writes_a_private_file_that_restores(self):
        ran = self.coffer("backup", "games/sheets", "games/notes", "-o", "b.json")
        self.assertIn("wrote the backup of 2 collections and 3 documents to b.json", ran.err)
        self.assertEqual(ran.out, "")
        self.assertEqual(mode(self.path("b.json")), 0o600)
        data = json.loads(self.read("b.json"))
        self.assertEqual(data["format"], "coffer-backup/1")
        self.assertEqual([c["path"] for c in data["collections"]], ["games/notes", "games/sheets"])
        self.assertTrue(self.read("b.json").endswith(b"}\n"))
        self.assertEqual([n for n in os.listdir(self.tool.home) if n.startswith(".coffer-tmp")], [])

    def test_an_existing_file_is_refused_without_replace_and_replaced_whole_with_it(self):
        self.write("b.json", "an older backup\n")
        ran = self.coffer("backup", "games/sheets", "-o", "b.json", expect=EXIT["usage"])
        self.assertIn("b.json exists: give --replace", ran.err)
        self.assertEqual(self.read("b.json"), b"an older backup\n")
        os.chmod(self.path("b.json"), 0o644)
        ran = self.coffer("backup", "games/sheets", "-o", "b.json", "--replace")
        self.assertIn("replacing the file that was there", ran.err)
        self.assertEqual(json.loads(self.read("b.json"))["format"], "coffer-backup/1")
        self.assertEqual(mode(self.path("b.json")), 0o600)

    def test_a_symbolic_link_is_never_written_through(self):
        outside = self.write("outside.txt", "keep me\n")
        os.symlink(outside, self.path("b.json"))
        for extra in ([], ["--replace"]):
            ran = self.coffer("backup", "games/sheets", "-o", "b.json", *extra, expect=EXIT["usage"])
            self.assertIn("is a symbolic link", ran.err)
        self.assertEqual(self.read("outside.txt"), b"keep me\n")
        self.assertTrue(os.path.islink(self.path("b.json")))

    def test_a_folder_that_cannot_be_written_is_refused_before_asking_the_server(self):
        os.mkdir(self.path("locked"))
        self.write("locked/b.json", "old\n")
        os.chmod(self.path("locked"), 0o500)
        self.addCleanup(os.chmod, self.path("locked"), 0o700)
        server = FakeServer(self, lambda req: json_answer(200, {}))
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}
        ran = self.coffer("backup", "games/sheets", "-o", "locked/b.json", "--replace", env=env, expect=EXIT["usage"])
        self.assertIn("the folder of locked/b.json cannot be written by you; nothing was asked of the server", ran.err)
        self.assertEqual(server.requests, [])
        self.assertEqual(os.listdir(self.path("locked")), ["b.json"])
        self.assertEqual(self.read("locked", "b.json"), b"old\n")

    def test_a_reader_that_stops_early_is_a_failed_backup(self):
        self.created("games/sheets/big", {"s": "x" * 200000})
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            done = subprocess.run([sys.executable, COFFER, "backup", "games/sheets", "-o", "-"], stdout=write_end,
                                  stderr=subprocess.PIPE, env=clean_environ(HOME=self.tool.home), timeout=60)
        finally:
            os.close(write_end)
        self.assertEqual(done.returncode, EXIT["output_failed"], done.stderr)
        self.assertIn(b"standard output was closed before all of the backup was written", done.stderr)
        self.assertNotIn(self.admin.encode(), done.stderr)

    def test_standard_output_and_never_a_terminal(self):
        ran = self.coffer("backup", "games/sheets", "-o", "-")
        self.assertEqual(json.loads(ran.out)["collections"][0]["path"], "games/sheets")
        leader, follower = pty.openpty()
        try:
            done = subprocess.run([sys.executable, COFFER, "backup", "games/sheets", "-o", "-"], stdout=follower,
                                  stderr=subprocess.PIPE, env=clean_environ(HOME=self.tool.home), timeout=60)
        finally:
            os.close(follower)
            os.close(leader)
        self.assertEqual(done.returncode, EXIT["usage"], done.stderr)
        self.assertIn(b"standard output, which is a terminal", done.stderr)

    def test_history_needs_admin_and_is_refused_for_a_folder(self):
        ran = self.coffer("backup", "games/sheets", "-o", "h.json", "--history")
        self.assertIn("with every version", ran.err)
        self.assertIn("versions", json.loads(self.read("h.json"))["collections"][0]["documents"][0])
        _, reader = self.make_token(["read:games"], "Reader")
        self.as_token(reader, "backup", "games/sheets", "-o", "r.json", "--history", expect=EXIT["forbidden"])
        self.assertFalse(os.path.exists(self.path("r.json")))
        ran = self.coffer("backup", "games/sheets", "--dir", "snap", "--history", expect=EXIT["usage"])
        self.assertIn("carries no history", ran.err)
        self.assertFalse(os.path.exists(self.snap))


class BackupFolderTest(BackupTestCase):
    """§6, §9: backup --dir writes one file of each body and the index, and a second backup updates it."""

    def test_layout_index_and_modes(self):
        ran = self.coffer("backup", "games", "--dir", "snap")
        self.assertIn("backed up 2 collections and 3 documents into snap: 3 files written", ran.err)
        files = tree(self.snap)
        self.assertEqual(sorted(files), ["coffer-backup.json", "games/notes/one.json", "games/sheets/alice.json",
                                         "games/sheets/bob.json"])
        self.assertEqual(files["games/sheets/alice.json"], b'{\n  "hp": 7,\n  "name": "Alice"\n}\n')
        index = self.index()
        self.assertEqual(index["format"], "coffer-backup-dir/1")
        self.assertEqual(index["collections"], ["games/notes", "games/sheets"])
        alice = index["documents"]["games/sheets/alice"]
        self.assertEqual((alice["version"], alice["etag"]), (1, self.etags["games/sheets/alice"]))
        # The hash is of the value in canonical form (keys sorted, numbers as decimal values), not of the bytes.
        self.assertEqual(alice["sha256"], hashlib.sha256(b'{"hp":7e0,"name":"Alice"}').hexdigest())
        self.assertNotIn("made_at", index)
        self.assertNotIn(str(self.port), json.dumps(index))      # no server address in a folder meant for git
        self.assertEqual(mode(self.snap), 0o700)
        self.assertEqual(mode(self.path("snap", "games", "sheets")), 0o700)
        self.assertEqual(mode(self.path("snap", "games", "sheets", "alice.json")), 0o600)
        self.assertEqual(mode(self.path("snap", "coffer-backup.json")), 0o600)

    def test_a_second_backup_with_no_change_shows_nothing_in_git(self):
        self.coffer("backup", "games", "--dir", "snap")
        git = ["git", "-C", self.snap, "-c", "user.name=t", "-c", "user.email=t@example.org"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "first"]):
            subprocess.run(git + args, check=True, capture_output=True)
        ran = self.coffer("backup", "games", "--dir", "snap")
        self.assertIn("0 files written, 3 unchanged", ran.err)
        self.assertEqual(subprocess.run(git + ["status", "--porcelain"], capture_output=True, check=True).stdout, b"")
        self.assertIn(".git", os.listdir(self.snap))

    def test_a_deleted_document_loses_its_file_and_other_files_are_left_alone(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.write("snap/games/sheets/mine.json", '{"not": "coffer\'s"}')
        self.write("snap/games/sheets/notes.txt", "mine too")
        self.delete("games/sheets/bob", self.etags["games/sheets/bob"])
        ran = self.coffer("backup", "games/sheets", "--dir", "snap")
        self.assertIn("1 removed", ran.err)
        self.assertIn("left alone, not written by coffer:\n  games/sheets/mine.json", ran.err)
        files = tree(self.snap)
        self.assertNotIn("games/sheets/bob.json", files)
        self.assertIn("games/sheets/mine.json", files)
        self.assertIn("games/sheets/notes.txt", files)
        self.assertIn("games/notes/one.json", files)                 # another path: its entry and file are kept
        self.assertEqual(sorted(self.index()["documents"]), ["games/notes/one", "games/sheets/alice"])

    def test_a_dropped_collection_or_a_gone_document_is_removed_only_when_the_index_names_it(self):
        self.coffer("backup", "games/sheets", "--dir", "snap")
        index = self.index()
        del index["documents"]["games/sheets/bob"]
        self.write("snap/coffer-backup.json", json.dumps(index))
        self.delete("games/sheets/bob", self.etags["games/sheets/bob"])
        ran = self.coffer("backup", "games/sheets", "--dir", "snap")
        self.assertIn("0 removed", ran.err)
        self.assertIn("games/sheets/bob.json", tree(self.snap))

    def test_edited_and_unknown_files_stop_the_backup_all_named_and_replace_says_what_it_replaced(self):
        self.coffer("backup", "games", "--dir", "snap")
        before = tree(self.snap)
        self.write("snap/games/sheets/alice.json", '{"hp": 99, "name": "Alice"}\n')     # an edit not restored
        self.write("snap/games/notes/one.json", '{"text": "my draft"}\n')               # another
        self.put("games/sheets/alice", {"hp": 8, "name": "Alice"}, etag=self.etags["games/sheets/alice"])
        self.created("games/sheets/carol", {"hp": 1})
        self.write("snap/games/sheets/carol.json", '{"mine": true}\n')                  # not written by coffer
        self.delete("games/notes/one", self.etags["games/notes/one"])
        ran = self.coffer("backup", "games", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("nothing was written to snap: 3 files are in the way", ran.err)
        self.assertIn("games/sheets/alice.json: edited since coffer wrote it", ran.err)
        self.assertIn("games/sheets/carol.json: not written by coffer", ran.err)
        self.assertIn("games/notes/one.json: its document is gone from the store, and the file was edited", ran.err)
        after = tree(self.snap)
        self.assertEqual(after["coffer-backup.json"], before["coffer-backup.json"])
        self.assertEqual(after["games/sheets/alice.json"], b'{"hp": 99, "name": "Alice"}\n')
        ran = self.coffer("backup", "games", "--dir", "snap", "--replace")
        self.assertIn("replaced with --replace:", ran.err)
        for name in ("games/sheets/alice.json", "games/sheets/carol.json", "games/notes/one.json (removed"):
            self.assertIn("  " + name, ran.err)
        files = tree(self.snap)
        self.assertEqual(json.loads(files["games/sheets/alice.json"]), {"hp": 8, "name": "Alice"})
        self.assertNotIn("games/notes/one.json", files)

    def test_a_file_equal_in_value_to_the_store_is_not_an_edit(self):
        self.coffer("backup", "games", "--dir", "snap")
        # The same change made in the file and in the store: the file differs from what coffer wrote, but nothing
        # would be lost by writing the store's document over it.
        self.put("games/sheets/alice", {"hp": 8, "name": "Alice"}, etag=self.etags["games/sheets/alice"])
        self.write("snap/games/sheets/alice.json", '{"name":"Alice","hp":8.0}')
        ran = self.coffer("backup", "games", "--dir", "snap")
        self.assertIn("1 files written", ran.err)
        self.assertEqual(self.read("snap", "games", "sheets", "alice.json"), b'{\n  "hp": 8,\n  "name": "Alice"\n}\n')

    def test_an_interrupted_backup_is_completed_by_running_it_again(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.put("games/notes/one", {"text": "second"}, etag=self.etags["games/notes/one"])
        self.put("games/sheets/bob", {"hp": 4}, etag=self.etags["games/sheets/bob"])
        sheets = self.path("snap", "games", "sheets")
        os.chmod(sheets, 0o500)                 # games/notes is written first, then games/sheets fails
        self.addCleanup(os.chmod, sheets, 0o700)
        ran = self.coffer("backup", "games", "--dir", "snap", expect=EXIT["output_failed"])
        self.assertIn("1 of 2 files were written and the index was not updated: run the backup again", ran.err)
        self.assertEqual(json.loads(self.read("snap", "games", "notes", "one.json")), {"text": "second"})
        self.assertEqual(self.index()["documents"]["games/notes/one"]["version"], 1)
        os.chmod(sheets, 0o700)
        ran = self.coffer("backup", "games", "--dir", "snap")          # no --replace needed
        self.assertIn("1 files written, 2 unchanged", ran.err)
        self.assertEqual(self.index()["documents"]["games/notes/one"]["version"], 2)
        self.assertEqual(self.index()["documents"]["games/sheets/bob"]["version"], 2)
        self.assertEqual([n for _, _, names in os.walk(self.snap) for n in names if n.startswith(".coffer-tmp")], [])

    def test_a_symbolic_link_in_the_folder_is_never_followed(self):
        self.coffer("backup", "games", "--dir", "snap")
        outside = self.path("outside")
        shutil.move(self.path("snap", "games", "sheets"), outside)
        os.symlink(outside, self.path("snap", "games", "sheets"))
        self.put("games/sheets/bob", {"hp": 4}, etag=self.etags["games/sheets/bob"])
        before = tree(outside)
        ran = self.coffer("backup", "games", "--dir", "snap", "--replace", expect=EXIT["usage"])
        self.assertIn("games/sheets/bob.json: a symbolic link is in the way", ran.err)
        self.assertEqual(tree(outside), before)

    def test_a_collection_named_like_the_index_is_refused_before_anything_is_written(self):
        self.create("coffer-backup.json")
        self.created("coffer-backup.json/x", {"a": 1})
        ran = self.coffer("backup", "coffer-backup.json", "games", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("the folder coffer-backup.json and the index file coffer-backup.json would have the same name",
                      ran.err)
        self.assertFalse(os.path.exists(self.snap))
        self.coffer("backup", "coffer-backup.json", "-o", "b.json")     # one file has no such problem
        self.created("games/sheets/nul", {"a": 1})        # a device name on Windows only
        self.assertIn("4 files written", self.coffer("backup", "games", "--dir", "snap").err)

    def test_a_target_that_is_not_a_folder_and_a_broken_index(self):
        self.write("afile", "x")
        self.assertIn("is not a folder", self.coffer("backup", "games", "--dir", "afile", expect=EXIT["usage"]).err)
        self.coffer("backup", "games", "--dir", "nowhere/snap", expect=EXIT["usage"])
        self.coffer("backup", "games", "--dir", "snap")
        self.write("snap/coffer-backup.json", '{"format": "coffer-backup-dir/1"}')
        ran = self.coffer("backup", "games", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("is not one coffer wrote, or was edited badly", ran.err)


# -- care point 5: the token and the output rules --------------------------------------------------------------------

class BackupTokenTest(BackupTestCase):
    """§9: a backup that holds the token in use is written nowhere (exit 6), and the documents are named."""

    def test_nothing_is_written_and_the_document_is_named(self):
        self.created("games/sheets/leak", {"pasted": self.admin})
        for args in (["-o", "b.json"], ["-o", "-"], ["--dir", "snap"]):
            with self.subTest(args=args):
                ran = self.coffer("backup", "games/sheets", *args, expect=EXIT["token_in_output"])
                self.assertEqual(ran.out, "")
                self.assertIn("the token this tool is using is in the backup, so nothing was written", ran.err)
                self.assertIn("  games/sheets/leak", ran.err)
        self.assertFalse(os.path.exists(self.path("b.json")))
        self.assertFalse(os.path.exists(self.snap))
        self.coffer("backup", "games/notes", "-o", "b.json")

    def test_a_restore_file_holding_the_token_is_not_sent(self):
        for text in ('"%s"' % self.admin, '"\\u0063%s"' % self.admin[1:]):
            data = {"format": "coffer-backup/1", "collections": [{"path": "games/sheets", "documents": [
                {"path": "games/sheets/t", "body": {"k": "PLACE"}}]}]}
            self.write("t.json", json.dumps(data).replace('"PLACE"', text))
            ran = self.coffer("restore", "t.json", expect=EXIT["usage"])
            self.assertIn("the file holds the token this tool is using, so it was not sent", ran.err)
            self.assertIn("  games/sheets/t", ran.err)
        self.assertEqual(self.versions("games/sheets/t"), [])

    def test_a_timeout_says_how_to_give_a_large_transfer_more_time(self):
        server = SilentServer(self)
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}
        ran = self.coffer("backup", "games", "-o", "b.json", "--timeout", "1", env=env, expect=EXIT["unreachable"])
        self.assertIn("give --timeout SECONDS (up to 3600)", ran.err)
        self.assertNotIn("--dry-run", ran.err)
        self.coffer("backup", "games", "-o", "b.json")
        ran = self.coffer("restore", "b.json", "--timeout", "1", env=env, expect=EXIT["unreachable"])
        self.assertIn("run it again with --dry-run", ran.err)


# -- care point 2: what a restore from a folder reads ----------------------------------------------------------------

class RestoreFolderReadsTest(BackupTestCase):
    """§6, §9: only .json files inside collection folders are documents; anything that could be a mistake stops the
    whole restore before anything is sent, every such file named."""

    def setUp(self) -> None:
        super().setUp()
        self.coffer("backup", "games", "--dir", "snap")

    def test_dot_folders_dotfiles_the_index_and_other_files_are_not_documents(self):
        os.makedirs(self.path("snap", ".git", "games"))
        self.write("snap/.git/games/x.json", '{"from": "git"}')
        self.write("snap/games/sheets/.draft.json", '{"hidden": 1}')
        self.write("snap/README.md", "notes")
        self.write("snap/other.json", '{"top": 1}')
        self.write("snap/games/sheets/alice.json~", "an editor's backup")
        ran = self.coffer("restore", "--dir", "snap", "--dry-run")
        self.assertIn("documents unchanged: 3", ran.out)
        self.assertIn("ignored 3 files that are not documents", ran.err)
        for name in ("README.md", "other.json", "games/sheets/alice.json~"):
            self.assertIn("  " + name, ran.err)
        self.assertNotIn(".git", ran.out + ran.err)

    def test_a_symbolic_link_stops_the_restore(self):
        outside = self.write("outside.json", '{"secret": "from elsewhere"}')
        os.symlink(outside, self.path("snap", "games", "sheets", "linked.json"))
        os.symlink(self.path("snap", "games", "sheets"), self.path("snap", "games", "alias"))
        self.write("snap/games/sheets/alice.json", '{"hp": 1}')
        ran = self.coffer("restore", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("games/sheets/linked.json: a symbolic link", ran.err)
        self.assertIn("games/alias: a symbolic link", ran.err)
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)
        self.assertEqual(self.versions("games/sheets/linked"), [])

    def test_every_bad_file_is_named_and_nothing_is_sent(self):
        bad = {"games/sheets/Carol.json": "{}", "games/sheets/arr.json": "[1]", "games/sheets/bad.json": "{oops",
               "games/sheets/nan.json": '{"a": NaN}', "games/sheets/bom.json": b"\xef\xbb\xbf{}",
               "games/sheets/latin.json": b'{"a": "\xe9"}', "games/sheets/tok.json": '{"t": "%s"}' % self.admin}
        for rel, content in bad.items():
            self.write("snap/" + rel, content)
        self.write("snap/games/sheets/alice.json", '{"hp": 1}')
        os.makedirs(self.path("snap", "games", "x y"))
        self.write("snap/games/x y/d.json", "{}")
        ran = self.coffer("restore", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("nothing was sent: 8 entries of snap cannot be restored", ran.err)
        for rel in list(bad) + ["games/x y/d.json"]:
            self.assertIn(rel, ran.err)
        self.assertIn("holds the token this tool is using", ran.err)
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)
        self.assertEqual(self.versions("games/sheets/arr"), [])

    def test_a_file_the_index_does_not_name_creates_but_never_overwrites_without_force(self):
        self.write("snap/games/sheets/dave.json", '{"new": true}')
        self.write("snap/games/sheets/bob.json", '{"hp": 30}')
        index = self.index()
        del index["documents"]["games/sheets/bob"]
        self.write("snap/coffer-backup.json", json.dumps(index))
        ran = self.coffer("restore", "--dir", "snap", "--no-refresh", expect=EXIT["restore_stopped"])
        self.assertIn("documents created (1):\n  games/sheets/dave", ran.out)
        self.assertIn("documents in conflict (1)", ran.out)
        self.assertIn("  games/sheets/bob: the file gives no version (no etag), so it never overwrites a document "
                      "without --force; now version 1", ran.out)
        self.assertEqual(self.versions("games/sheets/dave"), [])
        ran = self.coffer("restore", "--dir", "snap", "--force", "--no-refresh")
        self.assertIn("documents updated (1):\n  games/sheets/bob", ran.out)
        self.assertEqual(len(self.versions("games/sheets/bob")), 2)
        self.assertEqual(self.body("games/sheets/dave"), {"new": True})

    def test_a_file_the_index_names_that_is_gone_is_not_restored_and_said(self):
        os.remove(self.path("snap", "games", "sheets", "bob.json"))
        ran = self.coffer("restore", "--dir", "snap", "--dry-run")
        self.assertIn("the index names files that are not in the folder", ran.err)
        self.assertIn("  games/sheets/bob.json", ran.err)
        self.assertIn("documents unchanged: 2", ran.out)

    def test_without_an_index_only_what_is_named_and_without_etags(self):
        os.remove(self.path("snap", "coffer-backup.json"))
        self.write("snap/games/sheets/alice.json", '{"hp": 0}')
        before = tree(self.snap)
        ran = self.coffer("restore", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("has no coffer-backup.json, so coffer does not know which of its files are meant to be "
                      "documents: name the collections or documents", ran.err)
        ran = self.coffer("restore", "--dir", "snap", "games/sheets", expect=EXIT["restore_stopped"])
        self.assertIn("has no coffer-backup.json: every file counts as having no etag", ran.err)
        self.assertIn("  games/sheets/alice: the file gives no version (no etag)", ran.out)
        self.assertEqual(tree(self.snap), before)
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)

    def test_bodies_go_compact_with_their_numbers_exact(self):
        self.write("snap/games/sheets/n.json", AWKWARD)
        self.coffer("restore", "--dir", "snap", "--no-refresh")
        stored = self.as_service("select body->>'long', body->>'big', body::text from versions "
                                 "where path = 'games/sheets/n'")
        self.assertEqual(stored[0][:2], (LONG, BIG))
        self.assertIn("-0.000100", stored[0][2])

    def test_paths_narrow_the_restore(self):
        self.write("snap/games/sheets/alice.json", '{"hp": 1, "name": "Alice"}\n')
        self.write("snap/games/notes/one.json", '{"text": "edited"}\n')
        ran = self.coffer("restore", "--dir", "snap", "games/notes")
        self.assertIn("documents updated (1):\n  games/notes/one", ran.out)
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)
        ran = self.coffer("restore", "--dir", "snap", "games/none", expect=EXIT["usage"])
        self.assertIn("nothing in snap is at or below games/none", ran.err)

    def test_a_folder_of_collections_one_below_another_is_refused(self):
        os.makedirs(self.path("snap", "games", "sheets", "old"))
        self.write("snap/games/sheets/old/x.json", "{}")
        ran = self.coffer("restore", "--dir", "snap", "games/sheets", "games/sheets/old", expect=EXIT["usage"])
        self.assertIn("collections one below another", ran.err)
        self.assertIn("games/sheets/old", ran.err)


# -- care point 3: the limits ----------------------------------------------------------------------------------------

def restore_file(n_documents=1, body='{}'):
    return ('{"format": "coffer-backup/1", "collections": [{"path": "g/s", "documents": [%s]}]}'
            % ",".join('{"path": "g/s/d%d", "body": %s}' % (i, body) for i in range(n_documents)))


REPORT = {"dry_run": False, "stopped": False,
          "collections": {"created": [], "missing": [], "dropped": [], "clash": []},
          "documents": {"created": [], "updated": [], "unchanged": [], "skipped": [], "newer": [], "conflicts": []}}


class LimitsTest(CliTestCase):
    """§5, §9: a restore larger than the service's default limits is refused before it is sent; 503 busy is retried
    after a short wait and nothing else is; a 413 from a server with smaller limits is explained."""

    def fake(self, statuses):
        """A stand-in server answering the given (status, error) in turn, then a 200 report."""
        answers = list(statuses)

        def answer(req):
            if answers:
                status, error = answers.pop(0)
                return json_answer(status, {"error": error, "message": "m"}, {"Retry-After": "1"})
            return json_answer(200, REPORT)
        server = FakeServer(self, answer)
        return server, {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}

    def test_too_many_entries_or_bytes_is_refused_locally_with_the_sizes(self):
        server, env = self.fake([(413, "too_large")])
        self.write_file("many.json", restore_file(10000))       # 10,001 entries with the collection
        ran = self.coffer("restore", "many.json", env=env, expect=EXIT["too_large"])
        self.assertIn("with 10001 collections and documents together", ran.err)
        self.assertIn("  g/s: 10000 documents", ran.err)
        self.assertIn("coffer restore --dir DIR games/sheets", ran.err)
        self.assertIn("--no-local-limits", ran.err)
        self.write_file("big.json", restore_file(1, '{"s": "%s"}' % ("x" * (16 * 1024 * 1024))))
        self.assertIn("more than one restore takes", self.coffer("restore", "big.json", env=env,
                                                                 expect=EXIT["too_large"]).err)
        self.assertEqual(server.requests, [])
        self.write_file("fits.json", restore_file(9999))
        self.coffer("restore", "fits.json", env=env, expect=EXIT["too_large"])      # sent: the fake says 413
        self.assertEqual(len(server.requests), 1)
        ran = self.coffer("restore", "many.json", "--no-local-limits", env=env)
        self.assertEqual(len(server.requests), 2)
        self.assertIn("the restore was applied", ran.out)

    def test_a_413_from_a_server_with_smaller_limits_is_explained(self):
        server, env = self.fake([(413, "too_large")])
        self.write_file("one.json", restore_file(1))
        ran = self.coffer("restore", "one.json", env=env, expect=EXIT["too_large"])
        self.assertIn("413 too_large", ran.err)
        self.assertIn("this server's are smaller", ran.err)

    def test_busy_is_retried_a_few_times_and_nothing_else(self):
        self.write_file("one.json", restore_file(1))
        server, env = self.fake([(503, "busy"), (503, "busy")])
        ran = self.coffer("restore", "one.json", env=env)
        self.assertEqual(len(server.requests), 3)
        self.assertIn("busy with other backups and restores; trying again in 1 s (attempt 2 of 4)", ran.err)
        server, env = self.fake([(503, "busy")] * 5)
        self.coffer("backup", "g", "-o", "b.json", env=env, expect=EXIT["unavailable"])
        self.assertEqual(len(server.requests), 4)
        for status, error in ((503, "unavailable"), (429, "too_many_writes"), (500, "internal")):
            server, env = self.fake([(status, error)])
            self.coffer("restore", "one.json", env=env, expect=EXIT.get({503: "unavailable", 429: "rate_limited"}
                                                                          .get(status), 5))
            self.assertEqual(len(server.requests), 1, (status, error))


class RestoreWriteLimitTest(CliTestCase):
    """§5: a restore by a token that is not an admin's counts each document it writes; a dry run does not."""

    extra_settings = {"writes_per_minute": 2}

    def test_a_dry_run_passes_and_the_real_restore_is_refused_with_the_wait(self):
        self.create("games/sheets")
        _, writer = self.make_token(["write:games/sheets"], "Writer")
        data = {"format": "coffer-backup/1", "collections": [{"path": "games/sheets", "documents": [
            {"path": f"games/sheets/d{i}", "body": {"i": i}} for i in range(3)]}]}
        self.write_file("three.json", json.dumps(data))
        ran = self.as_token(writer, "restore", "three.json", "--dry-run")
        self.assertIn("by the write limit for a token that is not an admin's (429)", ran.out)
        ran = self.as_token(writer, "restore", "three.json", expect=EXIT["rate_limited"])
        self.assertIn("429 too_many_writes", ran.err)
        self.assertRegex(ran.err, r"the server asks to wait \d+ s")
        self.assertEqual(self.versions("games/sheets/d0"), [])


# -- care point 4: the report ----------------------------------------------------------------------------------------

class ReportTest(BackupTestCase):
    """§6, §9: the report in a form a person can act on, the exact answer with --json, and exit codes that tell
    applied (0), stopped (20) and a refused file (10, 16) apart. Bodies are never printed."""

    def setUp(self) -> None:
        super().setUp()
        self.coffer("backup", "games", "-o", "b.json")
        self.data = json.loads(self.read("b.json"))

    def save(self, data, name="r.json"):
        self.write(name, json.dumps(data))
        return name

    def doc(self, path):
        return next(d for c in self.data["collections"] for d in c["documents"] if d["path"] == path)

    def test_every_kind_of_document_and_the_exit_codes(self):
        self.doc("games/sheets/alice")["body"] = {"hp": 70, "name": "Alice", "marker": "BODYMARK"}    # updated
        self.put("games/notes/one", {"text": "moved on"}, etag=self.etags["games/notes/one"])     # newer
        self.data["collections"][1]["documents"].append({"path": "games/sheets/new", "body": {"n": 1}})
        ran = self.coffer("restore", self.save(self.data))
        self.assertIn("the restore was applied", ran.out)
        self.assertIn("documents created (1):\n  games/sheets/new", ran.out)
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertIn("documents unchanged: 1", ran.out)
        self.assertIn("documents where the store is newer (1), left alone", ran.out)
        self.assertNotIn("BODYMARK", ran.out + ran.err)
        self.assertNotIn("--force writes over conflicts only", ran.out)
        # Now the same file is a conflict for alice (edited from version 1; the store has 2 with other content).
        self.doc("games/sheets/alice")["body"] = {"hp": 71}
        ran = self.coffer("restore", self.save(self.data), expect=EXIT["restore_stopped"])
        self.assertIn("the restore stopped and wrote nothing", ran.out)
        self.assertRegex(ran.out, r"  games/sheets/alice: edited in the file from version 1, and changed in the "
                                  r"store since; now version 2, etag 2-[0-9a-f]{8}, written_at \S+Z, "
                                  r"writer_id [0-9a-f]{16}, writer Operator\n")
        self.assertIn("--force writes the file over the conflicts", ran.out)
        answer = json.loads(self.coffer("restore", "r.json", "--json", expect=EXIT["restore_stopped"]).out)
        self.assertEqual(answer["error"], "restore_stopped")
        self.assertEqual(answer["report"]["documents"]["conflicts"][0]["path"], "games/sheets/alice")
        ran = self.coffer("restore", "r.json", "--force")
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertIn("note: --force writes over conflicts only and does not roll the store back", ran.out)
        self.assertIn("coffer restore-version PATH VERSION", ran.out)
        self.assertEqual(self.body("games/notes/one"), {"text": "moved on"})

    def test_a_dry_run_writes_nothing_and_says_so(self):
        self.doc("games/sheets/alice")["body"] = {"hp": 70}
        ran = self.coffer("restore", self.save(self.data), "--dry-run")
        self.assertIn("dry run: the restore would be applied as below; nothing was written", ran.out)
        self.assertIn("note: a dry run writes nothing", ran.out)
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)

    def test_skip_existing_and_missing_and_dropped_collections(self):
        self.doc("games/sheets/alice")["body"] = {"hp": 70}
        ran = self.coffer("restore", self.save(self.data), "--skip-existing")
        self.assertIn("documents skipped (1), left alone by --skip-existing:\n  games/sheets/alice", ran.out)
        self.coffer("restore", "r.json", "--skip-existing", "--force", expect=EXIT["usage"])
        data = {"format": "coffer-backup/1", "collections": [{"path": "games/other", "documents": []}]}
        ran = self.coffer("restore", self.save(data), "--no-create", expect=EXIT["restore_stopped"])
        self.assertIn("collections missing (1), which only an admin token creates", ran.out)
        _, writer = self.make_token(["write:games"], "Writer")
        self.as_token(writer, "restore", "r.json", expect=EXIT["restore_stopped"])
        self.drop("games/notes")
        ran = self.coffer("restore", "b.json", expect=EXIT["restore_stopped"])
        self.assertIn("collections dropped (1)", ran.out)
        self.assertIn("coffer collections undrop", ran.out)

    def test_a_refused_file_lists_its_problems(self):
        self.doc("games/sheets/alice")["body"] = {"s": "x" * (300 * 1024)}
        ran = self.coffer("restore", self.save(self.data), expect=EXIT["too_large"])
        self.assertIn("the documents that break the rules:", ran.err)
        self.assertIn("  games/sheets/alice: larger than", ran.err)
        self.doc("games/sheets/alice")["body"] = {"s": "a\u0000b"}
        ran = self.coffer("restore", self.save(self.data), expect=EXIT["bad_request"])
        self.assertIn("  games/sheets/alice:", ran.err)

    def test_a_file_with_history_is_refused_before_sending(self):
        self.coffer("backup", "games", "-o", "h.json", "--history")
        server = FakeServer(self, lambda req: json_answer(200, REPORT))
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}
        ran = self.coffer("restore", "h.json", env=env, expect=EXIT["usage"])
        self.assertIn("is a backup with history; loading one is not built yet", ran.err)
        self.assertEqual(server.requests, [])

    def test_the_file_form_checks_its_envelope_before_sending(self):
        for text, expected in (('{"format": "coffer-backup/1", "collections": [], "extra": 1}', "holds extra"),
                               ('{"format": "other", "collections": []}', "is not a coffer backup file"),
                               ('{"format": "coffer-backup/1", "format": "coffer-backup/1", "collections": []}',
                                "gives the key format twice"),
                               (restore_file(1).replace('"body"', '"etag": "1-zz", "body"'), "the etag of"),
                               (restore_file(1).replace('"body"', '"deleted": true, "body"'), "a deleted document"),
                               ("﻿{}", "byte order mark"), ('{"a": NaN}', "not valid JSON")):
            with self.subTest(text=text[:40]):
                self.assertIn(expected, self.coffer("restore", self.write_file("x.json", text),
                                                    expect=EXIT["usage"]).err)

    def test_server_text_in_the_report_is_escaped(self):
        report = json.loads(json.dumps(REPORT))
        report["documents"]["created"] = ["g/s/a\u001b[2J\nfake: line"]
        report["documents"]["conflicts"] = [{"path": "g/s/b", "current": {"version": 2, "writer": "W‮\u0007"}}]
        report["stopped"] = True
        server = FakeServer(self, lambda req: json_answer(409, {"error": "restore_stopped", "message": "m",
                                                                "report": report}))
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}
        ran = self.coffer("restore", self.write_file("one.json", restore_file(1)), env=env,
                          expect=EXIT["restore_stopped"])
        for ch in "\u001b‮\u0007":
            self.assertNotIn(ch, ran.out)
        self.assertNotIn("\nfake: line", ran.out)
        bad = FakeServer(self, lambda req: json_answer(200, {"dry_run": False}))
        self.coffer("restore", "one.json", env={"COFFER_URL": f"http://127.0.0.1:{bad.port}",
                                                "COFFER_TOKEN": self.admin}, expect=EXIT["bad_answer"])


# -- care point 6: round trips ---------------------------------------------------------------------------------------

class RoundTripTest(BackupTestCase):
    """§6: backup then restore reproduces the documents; into the same store everything is unchanged; an edited file
    becomes one new version; a change in the store since makes the edit a conflict."""

    def setUp(self) -> None:
        super().setUp()
        limit = 256 * 1024
        status, _, _ = self.call("PUT", "/v1/docs/games/sheets/numbers", token=self.admin,
                                 headers={"If-None-Match": "*"}, body=AWKWARD.encode("utf-8"))
        assert status == 201
        self.created("games/sheets/full", {"s": "x" * (limit - len('{"s": ""}'))})     # at the limit, as stored
        self.created("games/sheets/empty", {})

    def other_store(self):
        """A second, empty store (its own database and service) and an admin token for it: (url, token)."""
        name = "t_" + uuid.uuid4().hex[:16]
        self.cluster.sql("postgres", f"create database {name} template {TEMPLATE} owner {OWNER}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {name} with (force)")
        dsn = self.cluster.dsn(name, SERVICE)
        srv = self.start(settings_module.parse({"database": dsn, "listen_address": "127.0.0.1", "listen_port": 0,
                                                "serves_admin": True, "pool_size": 2, "max_connections": 8}))
        with psycopg.connect(dsn, autocommit=True) as conn:
            _, secret = tokens.create(conn, "Other operator", ["admin"])
        self.tool.hide(secret)
        return f"http://127.0.0.1:{srv.server_address[1]}", secret, dsn

    def stored(self, dsn=None):
        with psycopg.connect(dsn or self.service_dsn, autocommit=True) as conn:
            return dict(conn.execute("select distinct on (path) path, body::text from versions "
                                     "order by path, version desc").fetchall())

    def test_a_file_into_an_empty_store_and_back_into_the_same_one(self):
        self.coffer("backup", "games", "-o", "b.json")
        url, token, dsn = self.other_store()
        env = {"COFFER_URL": url, "COFFER_TOKEN": token}
        ran = self.coffer("restore", "b.json", env=env)
        self.assertIn("collections created (2)", ran.out)
        self.assertIn("documents created (6)", ran.out)
        self.assertEqual(self.stored(dsn), self.stored())
        ran = self.coffer("restore", "b.json")
        self.assertIn("documents unchanged: 6", ran.out)
        self.assertNotIn("created", ran.out + ran.err)

    def test_a_folder_into_an_empty_store_and_back_into_the_same_one(self):
        self.coffer("backup", "games", "--dir", "snap")
        numbers = self.read("snap", "games", "sheets", "numbers.json").decode("utf-8")
        self.assertIn(BIG, numbers)
        self.assertIn(LONG, numbers)
        self.assertIn("café", numbers)
        self.assertIn("\\u0007", numbers)
        self.assertEqual(self.read("snap", "games", "sheets", "empty.json"), b"{}\n")
        url, token, dsn = self.other_store()
        env = {"COFFER_URL": url, "COFFER_TOKEN": token}
        ran = self.coffer("restore", "--dir", "snap", "--no-refresh", env=env, expect=EXIT["restore_stopped"])
        self.assertIn("collections missing (2)", ran.out)            # a folder restore creates only what is named
        self.assertIn("to create them, run: coffer restore --dir snap games/notes games/sheets\n", ran.out)
        ran = self.coffer("restore", "--dir", "snap", "games/notes", "games/sheets", "--no-refresh", env=env)
        self.assertIn("collections created (2)", ran.out)
        self.assertIn("documents created (6)", ran.out)
        self.assertEqual(self.stored(dsn), self.stored())
        ran = self.coffer("restore", "--dir", "snap")
        self.assertIn("documents unchanged: 6", ran.out)
        # The index still holds the first store's etags, which name no version of the other store: an edit there is
        # a conflict, never an overwrite.
        self.write("snap/games/sheets/bob.json", '{"hp": 30}\n')
        ran = self.coffer("restore", "--dir", "snap", "--no-refresh", env=env, expect=EXIT["restore_stopped"])
        self.assertIn("documents in conflict (1)", ran.out)
        self.assertIn("  games/sheets/bob: the file's version mark 1-", ran.out)
        self.assertIn(" is not from this store; now version 1", ran.out)

    def test_edit_restore_edit_restore_writes_two_versions_without_a_conflict(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.coffer("restore", "--dir", "snap")                          # the same store: nothing to write
        self.write("snap/games/sheets/bob.json", '{"hp": 30}\n')
        ran = self.coffer("restore", "--dir", "snap")
        self.assertIn("documents updated (1):\n  games/sheets/bob", ran.out)
        self.assertIn("documents unchanged: 5", ran.out)
        self.assertIn("refreshed 6 files of snap from the store", ran.err)
        self.assertEqual(self.index()["documents"]["games/sheets/bob"]["version"], 2)
        self.write("snap/games/sheets/bob.json", '{"hp": 31}\n')
        ran = self.coffer("restore", "--dir", "snap")
        self.assertIn("documents updated (1):\n  games/sheets/bob", ran.out)
        self.assertEqual([v["version"] for v in self.versions("games/sheets/bob")], [3, 2, 1])
        self.assertEqual(self.body("games/sheets/bob"), {"hp": 31})
        self.assertEqual(self.read("snap", "games", "sheets", "bob.json"), b'{\n  "hp": 31\n}\n')

    def test_an_edit_after_a_change_in_the_store_is_a_conflict_and_writes_nothing(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.put("games/sheets/bob", {"hp": 4}, etag=self.etags["games/sheets/bob"])
        self.write("snap/games/sheets/bob.json", '{"hp": 30}\n')
        self.write("snap/games/sheets/alice.json", '{"hp": 8, "name": "Alice"}\n')
        before = tree(self.snap)
        ran = self.coffer("restore", "--dir", "snap", expect=EXIT["restore_stopped"])
        self.assertIn("documents in conflict (1)", ran.out)
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)
        self.assertEqual(tree(self.snap), before)                         # no refresh after a stopped restore

    def test_no_refresh_after_a_dry_run_and_with_no_refresh(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.put("games/sheets/bob", {"hp": 4}, etag=self.etags["games/sheets/bob"])    # a refresh would write it
        self.write("snap/games/sheets/alice.json", '{"hp": 8, "name": "Alice"}\n')
        before = tree(self.snap)
        ran = self.coffer("restore", "--dir", "snap", "--dry-run")
        self.assertNotIn("refresh", ran.err)
        self.assertEqual(tree(self.snap), before)
        ran = self.coffer("restore", "--dir", "snap", "--no-refresh")
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertNotIn("refresh", ran.err)
        self.assertEqual(tree(self.snap), before)
        self.coffer("backup", "games", "-o", "b.json")
        ran = self.coffer("restore", "b.json", "--no-refresh", expect=EXIT["usage"])
        self.assertIn("--no-refresh goes with --dir", ran.err)

    def test_skip_existing_leaves_an_edited_file_and_its_entry_as_they_were(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.put("games/sheets/bob", {"hp": 4}, etag=self.etags["games/sheets/bob"])
        self.write("snap/games/sheets/bob.json", '{"hp": 30}\n')                   # left alone by --skip-existing
        self.write("snap/games/sheets/zed.json", '{"new": 1}\n')                   # created
        bob_entry = self.index()["documents"]["games/sheets/bob"]
        ran = self.coffer("restore", "--dir", "snap", "--skip-existing")
        self.assertIn("documents created (1):\n  games/sheets/zed", ran.out)
        self.assertIn("refreshed 6 files of snap from the store", ran.err)
        self.assertIn("left as they were, still holding their own content", ran.err)
        self.assertIn("    games/sheets/bob.json: --skip-existing left the document alone", ran.err)
        self.assertEqual(ran.err.count("games/sheets/bob.json"), 1)
        self.assertNotIn("--replace", ran.err)
        self.assertNotIn("warning", ran.err)
        self.assertEqual(self.read("snap", "games", "sheets", "bob.json"), b'{"hp": 30}\n')    # the edit is kept
        self.assertEqual(self.index()["documents"]["games/sheets/bob"], bob_entry)
        self.assertEqual(self.index()["documents"]["games/sheets/zed"]["version"], 1)
        self.assertEqual(self.read("snap", "games", "sheets", "zed.json"), b'{\n  "new": 1\n}\n')

    def test_restoring_one_draft_by_path_twice_leaves_the_other_draft_alone(self):
        # The reviewer's sequence: two edited files; one is restored by path, edited again and restored again.
        self.coffer("backup", "games", "--dir", "snap")
        self.write("snap/games/sheets/alice.json", '{"hp": 70, "name": "Alice"}\n')
        self.write("snap/games/sheets/bob.json", '{"hp": 33, "draft": true}\n')
        bob_entry = self.index()["documents"]["games/sheets/bob"]
        ran = self.coffer("restore", "--dir", "snap", "games/sheets/alice")
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertIn("refreshed 1 files of snap from the store", ran.err)
        self.write("snap/games/sheets/alice.json", '{"hp": 71, "name": "Alice"}\n')
        ran = self.coffer("restore", "--dir", "snap", "games/sheets/alice")
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertEqual([v["version"] for v in self.versions("games/sheets/alice")], [3, 2, 1])
        self.assertEqual(self.body("games/sheets/alice"), {"hp": 71, "name": "Alice"})
        self.assertEqual(self.read("snap", "games", "sheets", "bob.json"), b'{"hp": 33, "draft": true}\n')
        self.assertEqual(self.index()["documents"]["games/sheets/bob"], bob_entry)
        self.assertEqual(len(self.versions("games/sheets/bob")), 1)
        ran = self.coffer("backup", "games", "--dir", "snap", expect=EXIT["usage"])     # the draft is still guarded
        self.assertIn("games/sheets/bob.json: edited since coffer wrote it", ran.err)

    def test_a_file_written_differently_but_equal_in_value_is_not_an_edit(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.put("games/sheets/alice", {"hp": 8, "name": "Alice"}, etag=self.etags["games/sheets/alice"])
        # Line endings, spacing, key order and the spelling of a number changed: the value did not.
        self.write("snap/games/sheets/alice.json", '{\r\n"name" : "Alice",\r\n"hp" : 0.7e1\r\n}\r\n')
        ran = self.coffer("backup", "games", "--dir", "snap")
        self.assertIn("1 files written", ran.err)
        self.assertEqual(json.loads(self.read("snap", "games", "sheets", "alice.json")), {"hp": 8, "name": "Alice"})


class FolderRestoreSendsOnlyWhatIsKnownTest(BackupTestCase):
    """§6: a folder restore sends only what the folder's index knows, plus what the user names; it creates a
    collection only when the user names it."""

    def collections(self):
        return [c["path"] for c in self.call("GET", "/v1/collections", token=self.admin)[2]["collections"]]

    def test_stray_files_stop_the_restore_and_stay_as_they_were(self):
        self.coffer("backup", "games", "--dir", "snap")
        os.makedirs(self.path("snap", "docs"))
        os.makedirs(self.path("snap", "config"))
        self.write("snap/docs/schema.json", '{"type":"object"}')
        self.write("snap/config/settings.json", '{"debug": true}')
        self.write("snap/games/sheets/alice.json", '{"hp": 1, "name": "Alice"}\n')
        before = tree(self.snap)
        ran = self.coffer("restore", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("nothing was sent: 2 entries of snap cannot be restored", ran.err)
        self.assertIn("docs/schema.json: neither it nor its collection docs is in the folder's index", ran.err)
        self.assertIn("config/settings.json: neither it nor its collection config is in the folder's index", ran.err)
        self.assertIn("or name only what you want restored to leave it out", ran.err)
        self.assertEqual(tree(self.snap), before)
        self.assertEqual(sorted(self.collections()), ["games/notes", "games/sheets"])
        self.assertEqual(len(self.versions("games/sheets/alice")), 1)
        ran = self.coffer("restore", "--dir", "snap", "games")           # a subtree does not name them
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertEqual(tree(self.snap)["docs/schema.json"], before["docs/schema.json"])
        self.assertEqual(tree(self.snap)["config/settings.json"], before["config/settings.json"])
        self.assertNotIn("docs", self.index()["collections"])
        self.assertEqual(sorted(self.collections()), ["games/notes", "games/sheets"])

    def test_a_named_collection_is_created_and_an_unnamed_one_never(self):
        self.coffer("backup", "games", "--dir", "snap")
        os.makedirs(self.path("snap", "games", "extra"))
        self.write("snap/games/extra/x.json", '{"a": 1}')
        index = self.index()
        index["collections"].append("games/more")                         # listed, but not in the store
        self.write("snap/coffer-backup.json", json.dumps(index))
        ran = self.coffer("restore", "--dir", "snap", "games/extra/x", "games/sheets", expect=EXIT["restore_stopped"])
        self.assertIn("collections missing (1)", ran.out)                 # named by a document only: not created
        self.assertNotIn("games/extra", self.collections())
        for args in ([], ["games"]):                                      # a subtree names no unlisted collection
            ran = self.coffer("restore", "--dir", "snap", *args, expect=EXIT["usage"])
            self.assertIn("games/extra/x.json: neither it nor its collection games/extra is in the folder's index",
                          ran.err)
        ran = self.coffer("restore", "--dir", "snap", "games/more")         # listed and named: created
        self.assertIn("collections created (1):\n  games/more", ran.out)
        ran = self.coffer("restore", "--dir", "snap", "games/extra")
        self.assertIn("collections created (1):\n  games/extra", ran.out)
        self.assertIn("games/extra", self.index()["collections"])
        self.assertEqual(self.index()["documents"]["games/extra/x"]["version"], 1)


class NamedDocumentStaysADocumentTest(BackupTestCase):
    """§6: a document named by its own path is recorded under the index's documents only; the index lists a
    collection only once it was listed already or is named by its own path (a restore or a backup of it)."""

    def collections(self):
        return [c["path"] for c in self.call("GET", "/v1/collections", token=self.admin)[2]["collections"]]

    def drafts(self, folder):
        os.makedirs(os.path.join(folder, "docs"), exist_ok=True)
        for name, text in (("schema2", '{"named": true}'), ("other2", '{"draft": "nobody named me"}')):
            with open(os.path.join(folder, "docs", name + ".json"), "w") as f:
                f.write(text)

    def four_steps(self, folder):
        self.create("docs")
        name = os.path.basename(folder)
        ran = self.coffer("restore", "--dir", name, "docs/schema2")                 # 1: one document, named
        self.assertIn("documents created (1):\n  docs/schema2", ran.out)
        index = json.loads(tree(folder)["coffer-backup.json"])
        self.assertIn("docs/schema2", index["documents"])
        self.assertNotIn("docs", index["collections"])
        other = tree(folder)["docs/other2.json"]
        ran = self.coffer("restore", "--dir", name, expect=EXIT["usage"])          # 2: its sibling is still a stray
        self.assertIn("docs/other2.json: neither it nor its collection docs is in the folder's index", ran.err)
        self.assertNotIn("docs/schema2.json", ran.err)
        self.assertEqual(self.versions("docs/other2"), [])                         # 3: nothing created, file kept
        self.assertEqual(tree(folder)["docs/other2.json"], other)
        ran = self.coffer("backup", "docs", "--dir", name)                         # 4: naming the collection lists it
        self.assertIn("docs", json.loads(tree(folder)["coffer-backup.json"])["collections"])
        self.assertIn("left alone, not written by coffer:\n  docs/other2.json", ran.err)

    def test_with_an_index(self):
        self.coffer("backup", "games", "--dir", "snap")
        self.drafts(self.snap)
        self.four_steps(self.snap)

    def test_without_an_index(self):
        folder = self.path("fresh")
        self.drafts(folder)
        self.coffer("restore", "--dir", "fresh", expect=EXIT["usage"])                 # no index, nothing named
        self.four_steps(folder)
        self.assertEqual(sorted(self.collections()), ["docs", "games/notes", "games/sheets"])


class OneDocumentTokenTest(BackupTestCase):
    """§3, §6: the refresh works for a token scoped to one document, which may not read its whole collection."""

    def test_edit_restore_edit_restore(self):
        self.coffer("backup", "games", "--dir", "snap")
        _, alice = self.make_token(["write:games/sheets/alice"], "Alice's sheet")
        self.write("snap/games/sheets/alice.json", '{"hp": 70, "name": "Alice"}\n')
        ran = self.as_token(alice, "restore", "--dir", "snap", "games/sheets/alice")
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertIn("refreshed 1 files of snap from the store", ran.err)
        self.assertNotIn("warning", ran.err)
        self.write("snap/games/sheets/alice.json", '{"hp": 71, "name": "Alice"}\n')
        ran = self.as_token(alice, "restore", "--dir", "snap", "games/sheets/alice")
        self.assertIn("documents updated (1):\n  games/sheets/alice", ran.out)
        self.assertNotIn("warning", ran.err)
        self.assertEqual([v["version"] for v in self.versions("games/sheets/alice")], [3, 2, 1])


class NameThemTest(BackupTestCase):
    """§9: when collections were not created, one ready command names every collection that must be named."""

    def test_two_and_three_collections(self):
        self.create("games/extra")
        self.created("games/extra/x", {"x": 1})
        for paths, expected in ((["games/notes", "games/sheets"], "games/notes games/sheets"),
                                (["games"], "games/extra games/notes games/sheets")):
            with self.subTest(paths=paths):
                folder = "snap" + str(len(paths))
                self.coffer("backup", *paths, "--dir", folder)
                url, token = RoundTripTest.other_store(self)[:2]
                env = {"COFFER_URL": url, "COFFER_TOKEN": token}
                ran = self.coffer("restore", "--dir", folder, "--no-refresh", env=env, expect=EXIT["restore_stopped"])
                command = f"coffer restore --dir {folder} {expected}"
                self.assertIn("to create them, run: " + command + "\n", ran.out)
                ran = self.coffer(*command.split()[1:], "--no-refresh", env=env)
                self.assertIn("the restore was applied", ran.out)


class DroppedConnectionTest(CliTestCase):
    """§9: a restore whose connection breaks after it was sent may have been applied, and running it again is safe."""

    def test_the_message(self):
        import socket
        import threading
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        self.addCleanup(listener.close)

        def serve():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                conn.settimeout(5)
                try:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += conn.recv(65536)
                    conn.recv(65536)
                finally:
                    conn.close()
        threading.Thread(target=serve, daemon=True).start()
        env = {"COFFER_URL": f"http://127.0.0.1:{listener.getsockname()[1]}", "COFFER_TOKEN": self.admin}
        ran = self.coffer("restore", self.write_file("one.json", restore_file(1)), env=env, expect=EXIT["unreachable"])
        self.assertIn("the connection broke after the restore was sent, so it may have been applied; running it "
                      "again is safe", ran.err)
        # A port where nothing listens (closing the listener above would not wake its accept on every system).
        ran = self.coffer("restore", "one.json", env={"COFFER_URL": f"http://127.0.0.1:{free_port()}",
                                                      "COFFER_TOKEN": self.admin}, expect=EXIT["unreachable"])
        self.assertNotIn("may have been applied", ran.err)          # refused before anything was sent


REFRESH_DOC = {"path": "g/s/a", "version": 2, "etag": "2-0000aaaa", "written_at": "2026-11-28T10:00:00Z",
               "writer": "Other", "writer_id": None}


class RefreshAgainstAStandInTest(CliTestCase):
    """§6: the refresh after a restore, against a stand-in server that plays what the real one does only in a race:
    another writer between the restore and the refresh, and a store that holds the token in use."""

    def folder(self):
        snap = os.path.join(self.tool.home, "snap")
        os.makedirs(os.path.join(snap, "g", "s"))
        with open(os.path.join(snap, "g", "s", "a.json"), "w") as f:
            f.write('{"mine": 1}\n')
        index = {"format": "coffer-backup-dir/1", "collections": ["g/s"],
                 "documents": {"g/s/a": {"version": 1, "etag": "1-0000aaaa", "sha256": "0" * 64}}}
        with open(os.path.join(snap, "coffer-backup.json"), "w") as f:
            json.dump(index, f)
        return snap, index

    def stand_in(self, body, backup_status=200, also=None):
        report = json.loads(json.dumps(REPORT))
        report["documents"]["updated"] = ["g/s/a"] + (["g/s/b"] if also is not None else [])
        others = [dict(REFRESH_DOC, path="g/s/b", body=also)] if also is not None else []

        def answer(req):
            if req.path.startswith("/v1/restore"):
                return json_answer(200, report)
            if backup_status != 200:
                return json_answer(backup_status, {"error": "unavailable", "message": "m"})
            return json_answer(200, {"format": "coffer-backup/1", "made_at": "2026-11-28T10:00:00Z", "collections": [
                {"path": "g/s", "documents": [dict(REFRESH_DOC, body=body)] + others}]})
        server = FakeServer(self, answer)
        return {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}

    def test_another_writer_between_the_restore_and_the_refresh(self):
        snap, index = self.folder()
        ran = self.coffer("restore", "--dir", "snap", env=self.stand_in({"theirs": 2}))
        self.assertIn("the restore was applied", ran.out)
        self.assertIn("refreshed 0 files", ran.err)
        self.assertIn("    g/s/a.json: the file or the store changed since the restore", ran.err)
        self.assertEqual(tree(snap)["g/s/a.json"], b'{"mine": 1}\n')
        self.assertEqual(json.loads(tree(snap)["coffer-backup.json"]), index)

    def test_a_refresh_finding_the_token_prints_the_report_then_exits_6(self):
        snap, index = self.folder()
        ran = self.coffer("restore", "--dir", "snap", env=self.stand_in({"mine": self.admin}),
                          expect=EXIT["token_in_output"])
        self.assertIn("the restore was applied\ndocuments updated (1):\n  g/s/a", ran.out)
        self.assertIn("the restore was applied, but the restored documents hold the token", ran.err)
        self.assertEqual(tree(snap)["g/s/a.json"], b'{"mine": 1}\n')

    def test_a_refresh_that_fails_is_a_warning_and_the_restore_stands(self):
        snap, index = self.folder()
        ran = self.coffer("restore", "--dir", "snap", env=self.stand_in({"mine": 1}, backup_status=503))
        self.assertIn("the restore was applied", ran.out)
        self.assertIn("warning: the restore was applied, but the folder could not be refreshed", ran.err)
        self.assertNotIn("--replace", ran.err)
        self.assertEqual(tree(snap)["g/s/a.json"], b'{"mine": 1}\n')
        os.chmod(os.path.join(snap, "g", "s"), 0o500)
        self.addCleanup(os.chmod, os.path.join(snap, "g", "s"), 0o700)
        ran = self.coffer("restore", "--dir", "snap", env=self.stand_in({"mine": 1}))
        self.assertIn("warning: the restore was applied, but refreshing the folder stopped", ran.err)
        self.assertEqual(tree(snap)["g/s/a.json"], b'{"mine": 1}\n')
        self.assertEqual(json.loads(tree(snap)["coffer-backup.json"]), index)

    def test_a_file_the_restore_did_not_send_is_never_touched(self):
        snap, index = self.folder()
        with open(os.path.join(snap, "g", "s", "b.json"), "w") as f:
            f.write('{"draft":1}')
        # A report that names more than was sent (only g/s/a, by its path) changes nothing about the other file.
        self.coffer("restore", "--dir", "snap", "g/s/a", env=self.stand_in({"mine": 1}, also={"draft": 1}))
        self.assertEqual(tree(snap)["g/s/b.json"], b'{"draft":1}')
        self.assertNotIn("g/s/b", json.loads(tree(snap)["coffer-backup.json"])["documents"])

    def test_the_same_value_is_refreshed_into_the_tools_form(self):
        snap, _ = self.folder()
        self.coffer("restore", "--dir", "snap", env=self.stand_in({"mine": 1}))
        self.assertEqual(tree(snap)["g/s/a.json"], b'{\n  "mine": 1\n}\n')
        self.assertEqual(json.loads(tree(snap)["coffer-backup.json"])["documents"]["g/s/a"]["etag"], "2-0000aaaa")


class UnreadableFolderTest(BackupTestCase):
    """§9: a folder that cannot be read is a clear message, never an internal error."""

    def test_both_commands(self):
        self.coffer("backup", "games", "--dir", "snap")
        sheets = self.path("snap", "games", "sheets")
        os.chmod(sheets, 0)
        self.addCleanup(os.chmod, sheets, 0o700)
        ran = self.coffer("restore", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("games/sheets: a folder that cannot be read", ran.err)
        ran = self.coffer("backup", "games", "--dir", "snap", expect=EXIT["usage"])
        self.assertIn("a folder on the way cannot be read", ran.err)
        self.assertIn("--replace does not apply", ran.err)


class BackupLimitsTest(CliTestCase):
    """§9: a backup answer is capped like a restore, and a 413 says what can be done."""

    def path_of(self, name):
        return os.path.join(self.tool.home, name)

    def test_too_many_entries_and_a_413(self):
        documents = [{"path": f"c/s/d{i}", "version": 1, "etag": "1-00000000", "body": {}} for i in range(10000)]
        answer = {"format": "coffer-backup/1", "made_at": "x", "collections": [{"path": "c/s",
                                                                               "documents": documents}]}
        server = FakeServer(self, lambda req: json_answer(200, answer))
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}
        for target in (["-o", "b.json"], ["--dir", "snap"]):
            ran = self.coffer("backup", "c", *target, env=env, expect=EXIT["too_large"])
            self.assertIn("the backup holds 10001 collections and documents together", ran.err)
        self.assertFalse(os.path.exists(self.path_of("b.json")) or os.path.exists(self.path_of("snap")))
        self.coffer("backup", "c", "-o", "b.json", "--no-local-limits", env=env)
        refused = FakeServer(self, lambda req: json_answer(413, {"error": "too_large", "message": "m"}))
        ran = self.coffer("backup", "c", "-o", "c.json", env={"COFFER_URL": f"http://127.0.0.1:{refused.port}",
                                                               "COFFER_TOKEN": self.admin}, expect=EXIT["too_large"])
        self.assertIn("raise max_restore_bytes, and the database's own backups cover everything", ran.err)


if __name__ == "__main__":
    unittest.main()

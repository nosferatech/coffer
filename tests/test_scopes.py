"""The path and scope rules (design.md §2 and §3). Pure: no database."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from coffer_service import scopes  # noqa: E402
from coffer_service.scopes import MINT, READ, WRITE, covers  # noqa: E402


class PathTest(unittest.TestCase):
    # §2: "A segment starts with a-z or 0-9 and continues with a-z, 0-9, -, _ and ., at most 64 characters. So .
    # and .. are not segments. A whole path is at most 200 characters."

    def test_valid_paths_pass(self):
        for path in ("games", "0", "games/sheets", "games/sheets/alice", "a.b-c_d", "9lives/x.json", "a..b",
                     "a" * 64, "x/" + "a" * 64):
            with self.subTest(path=path):
                self.assertTrue(scopes.valid_path(path))

    def test_a_path_of_exactly_200_characters_passes_and_201_does_not(self):
        p200 = "/".join(["a" * 64] * 3) + "/" + "b" * 5          # 64*3 + 3 slashes + 5 = 200
        self.assertEqual(len(p200), 200)
        self.assertTrue(scopes.valid_path(p200))
        self.assertFalse(scopes.valid_path(p200 + "b"))

    def test_a_segment_of_64_characters_passes_and_65_does_not(self):
        self.assertTrue(scopes.valid_segment("a" * 64))
        self.assertFalse(scopes.valid_segment("a" * 65))
        self.assertFalse(scopes.valid_path("x/" + "a" * 65))

    def test_invalid_paths_are_refused(self):
        for path in ("", "/", "/games", "games/", "games//sheets", ".", "..", "games/..", "games/.", ".hidden",
                     "-x", "_x", "Games", "games/Sheets", "gam es", "games%2Fsheets", "games/%2e%2e", "zażółć",
                     "games\\sheets", "games\n", "games?x", "games#x", "games:x", None, 7):
            with self.subTest(path=path):
                self.assertFalse(scopes.valid_path(path))


class ScopeStringTest(unittest.TestCase):
    # §3: scopes are admin, write:<path>, read:<path> and mint:<path>.

    def test_valid_scopes_parse(self):
        self.assertEqual(scopes.parse_scope("admin"), ("admin", None))
        self.assertEqual(scopes.parse_scope("read:games"), ("read", "games"))
        self.assertEqual(scopes.parse_scope("write:games/sheets/alice"), ("write", "games/sheets/alice"))
        self.assertEqual(scopes.parse_scope("mint:games/sheets"), ("mint", "games/sheets"))

    def test_invalid_scopes_are_refused(self):
        for scope in ("", "Admin", "admin:games", "read", "read:", "read:/games", "read:games/", "read:Games",
                      "delete:games", "READ:games", "read: games", " read:games", "read:games ", "read:games:x",
                      "read:..", "write:a//b", None, ["read:games"]):
            with self.subTest(scope=scope):
                self.assertFalse(scopes.valid_scope(scope))
                self.assertIsNone(scopes.parse_scope(scope))


class CoversTest(unittest.TestCase):
    # §3: "One rule makes the scopes nest: a permission covers everything weaker or narrower than itself."

    def test_admin_covers_every_action_on_every_path(self):
        # "admin covers everything: every write, read and mint on every path"
        for action in (READ, WRITE, MINT):
            for path in ("games", "games/sheets/alice", "other"):
                self.assertTrue(covers(["admin"], action, path))
        self.assertTrue(scopes.is_admin(["read:games", "admin"]))
        self.assertFalse(scopes.is_admin(["write:games", "mint:games"]))

    def test_write_covers_read_and_write_but_not_mint(self):
        # "write:<path> covers read:<path>"
        self.assertTrue(covers(["write:games/sheets"], READ, "games/sheets"))
        self.assertTrue(covers(["write:games/sheets"], WRITE, "games/sheets"))
        self.assertFalse(covers(["write:games/sheets"], MINT, "games/sheets"))

    def test_read_covers_only_read(self):
        self.assertTrue(covers(["read:games/sheets"], READ, "games/sheets"))
        self.assertFalse(covers(["read:games/sheets"], WRITE, "games/sheets"))
        self.assertFalse(covers(["read:games/sheets"], MINT, "games/sheets"))

    def test_mint_covers_only_mint(self):
        # §3: mint lets a token make tokens; the organiser's token holds write and mint side by side.
        self.assertTrue(covers(["mint:games/sheets"], MINT, "games/sheets/alice"))
        self.assertFalse(covers(["mint:games/sheets"], READ, "games/sheets"))
        self.assertFalse(covers(["mint:games/sheets"], WRITE, "games/sheets"))

    def test_a_scope_covers_every_path_below_it(self):
        # "A scope on a path covers the same scope on every path below it ... read:games covers every collection
        # under games."
        self.assertTrue(covers(["read:games"], READ, "games/sheets"))
        self.assertTrue(covers(["read:games"], READ, "games/sheets/alice"))
        self.assertTrue(covers(["write:games"], READ, "games/notes/x"))

    def test_below_is_counted_a_whole_segment_at_a_time(self):
        # "a whole segment at a time": read:games/sheets does not cover games/sheets-old (§2's own example pair).
        self.assertFalse(covers(["read:games/sheets"], READ, "games/sheets-old"))
        self.assertFalse(covers(["read:games/sheets"], READ, "games/sheets-old/alice"))
        self.assertFalse(covers(["read:game"], READ, "games"))
        self.assertTrue(covers(["read:games/sheets"], READ, "games/sheets/alice"))

    def test_a_scope_does_not_cover_a_path_above_it_or_beside_it(self):
        # "read:games/sheets/alice covers one document."
        self.assertFalse(covers(["read:games/sheets/alice"], READ, "games/sheets"))
        self.assertFalse(covers(["read:games/sheets/alice"], READ, "games/sheets/bob"))
        self.assertFalse(covers(["read:games/sheets"], READ, "games"))
        self.assertTrue(covers(["read:games/sheets/alice"], READ, "games/sheets/alice"))

    def test_scopes_together_cover_what_any_one_of_them_covers(self):
        held = ["read:games/notes", "write:games/sheets/alice"]
        self.assertTrue(covers(held, READ, "games/notes/x"))
        self.assertTrue(covers(held, WRITE, "games/sheets/alice"))
        self.assertFalse(covers(held, WRITE, "games/notes/x"))
        self.assertFalse(covers([], READ, "games"))

    def test_an_invalid_scope_string_covers_nothing(self):
        for bad in ("Admin", "admin:games", "read:Games", "read:", "write:games/", "read:gam%65s"):
            with self.subTest(scope=bad):
                self.assertFalse(covers([bad], READ, "games"))
                self.assertFalse(covers([bad], READ, "games/sheets"))

    def test_an_invalid_path_or_action_is_a_caller_error(self):
        with self.assertRaises(ValueError):
            covers(["admin"], READ, "games/../x")
        with self.assertRaises(ValueError):
            covers(["admin"], READ, "")
        with self.assertRaises(ValueError):
            covers(["admin"], "admin", "games")
        with self.assertRaises(ValueError):
            covers(["admin"], "delete", "games")


if __name__ == "__main__":
    unittest.main()

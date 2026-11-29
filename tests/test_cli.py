"""The `coffer` tool end to end (design.md §9): the real tool run as a subprocess against the real service, which the
harness starts on a free port against a throwaway database as the login with exactly the design's grants; and
against small stand-in servers for the answers the service never gives. Every run is scanned for every secret the
test knows (ToolRunner), so each test is also a test that the token never shows."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

from cli_support import (COFFER, FakeServer, Recorder, SilentServer, ToolRunner, clean_environ, fake_token,
                         json_answer, self_signed_cert)
from harness import DAY, DocsTestCase, free_port

EXIT = {"usage": 2, "config": 3, "unreachable": 4, "bad_answer": 5, "token_in_output": 6, "secret_not_shown": 7,
        "output_failed": 8, "bad_request": 10, "unauthorized": 11,
        "forbidden": 12, "not_found": 13, "version_conflict": 14, "collection_conflict": 15, "too_large": 16,
        "rate_limited": 17, "database_full": 18}


class CliTestCase(DocsTestCase):
    """A running service with an admin token, and the tool configured for it: profile "local" (the default) holds
    the admin token."""

    def setUp(self) -> None:
        super().setUp()
        self.tool = ToolRunner(self)
        self.tool.hide(self.admin)
        self.url = f"http://127.0.0.1:{self.port}"
        self.tool.write_config({"local": {"url": self.url, "token": self.admin}}, default="local")

    def coffer(self, *args: str, expect: int = 0, **kw):
        ran = self.tool.run(*args, **kw)
        self.assertEqual(ran.code, expect, ran)
        return ran

    def as_token(self, token: str, *args: str, expect: int = 0, **kw):
        """Run with the environment pair pointing at the service with `token`."""
        return self.coffer(*args, expect=expect, env={"COFFER_URL": self.url, "COFFER_TOKEN": token}, **kw)

    def write_file(self, name: str, content) -> str:
        path = os.path.join(self.tool.home, name)
        with open(path, "wb") as f:
            f.write(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def versions(self, path: str):
        status, _, body = self.call("GET", "/v1/history/" + path, token=self.admin)
        return body["versions"] if status == 200 else []


class CollectionsTest(CliTestCase):
    """§9: coffer collections create | drop | undrop | ls."""

    def test_create_list_drop_undrop(self):
        ran = self.coffer("collections", "create", "games/sheets")
        self.assertIn("created the collection games/sheets", ran.out)
        self.coffer("collections", "create", "games/notes")
        ls = self.coffer("collections", "ls").out.splitlines()
        self.assertEqual(ls[0].split(), ["PATH", "CREATED_AT", "DROPPED_AT"])
        self.assertEqual([line.split()[0] for line in ls[1:]], ["games/notes", "games/sheets"])
        self.assertIn("dropped the collection games/sheets", self.coffer("collections", "drop", "games/sheets").out)
        listed = json.loads(self.coffer("collections", "ls", "--json").out)
        dropped = {c["path"]: c["dropped_at"] for c in listed["collections"]}
        self.assertIsNotNone(dropped["games/sheets"])
        self.assertIsNone(dropped["games/notes"])
        self.coffer("collections", "undrop", "games/sheets")
        self.assertEqual(self.get("games/sheets/x")[2]["error"], "not_found")   # reachable again

    def test_refusals_by_kind(self):
        self.coffer("collections", "create", "games/sheets")
        ran = self.coffer("collections", "create", "games", expect=EXIT["collection_conflict"])
        self.assertIn("collection_clash", ran.err)
        self.assertIn("the existing collection: games/sheets", ran.err)
        self.coffer("collections", "undrop", "games/sheets", expect=EXIT["collection_conflict"])
        self.coffer("collections", "drop", "games/none", expect=EXIT["not_found"])
        self.coffer("collections", "create", "Games", expect=EXIT["usage"])
        self.coffer("collections", expect=EXIT["usage"])

    def test_json_create_is_the_servers_answer(self):
        data = json.loads(self.coffer("collections", "create", "games/sheets", "--json").out)
        self.assertEqual(sorted(data), ["created_at", "dropped_at", "path"])


class TokensTest(CliTestCase):
    """§9: coffer tokens mint | ls | revoke; the new secret alone on standard output, once."""

    def test_mint_prints_the_secret_alone_and_the_rest_on_stderr(self):
        self.create("games/sheets")
        ran = self.tool.run("tokens", "mint", "--label", "Alice's sheet", "--scope", "write:games/sheets/alice",
                            minted=True)
        self.assertEqual(ran.code, 0, ran)
        self.assertRegex(ran.err, r"id: [0-9a-f]{16}")
        self.assertIn("label: Alice's sheet", ran.err)
        self.assertIn("scopes: write:games/sheets/alice", ran.err)
        secret = ran.out.strip()
        who = self.as_token(secret, "whoami")
        self.assertIn("label: Alice's sheet", who.out)

    def test_mint_json_keeps_stdout_for_the_secret(self):
        ran = self.tool.run("tokens", "mint", "--label", "Reader", "--scope", "read:games", "--scope",
                            "read:notes", "--json", minted=True)
        self.assertEqual(ran.code, 0, ran)
        entry = json.loads(ran.err)
        self.assertNotIn("token", entry)
        self.assertEqual(entry["scopes"], ["read:games", "read:notes"])

    def test_relative_expiry_is_shown_and_the_servers_expiry_printed(self):
        ran = self.tool.run("tokens", "mint", "--label", "Week", "--scope", "read:games", "--expires", "7d",
                            minted=True)
        self.assertEqual(ran.code, 0, ran)
        asked = re.search(r"asking for the expiry (\S+Z) \(7d from now, in UTC\)", ran.err).group(1)
        self.assertIn(f"expires: {asked}", ran.err)
        self.assertNotIn("note:", ran.err)

    def test_a_relative_expiry_is_counted_in_utc_whatever_the_local_zone(self):
        ran = self.tool.run("tokens", "mint", "--label", "Zone", "--scope", "read:games", "--expires", "7d",
                            env={"TZ": "Pacific/Chatham"}, minted=True)
        self.assertEqual(ran.code, 0, ran)
        asked = re.search(r"asking for the expiry (\S+Z)", ran.err).group(1)
        moment = datetime.strptime(asked, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertLess(abs((moment - datetime.now(timezone.utc) - 7 * DAY).total_seconds()), 300)

    def test_a_shortened_expiry_is_said(self):
        _, short_admin = self.make_token(["admin"], "Short", expires_in=10 * DAY)
        ran = self.tool.run("tokens", "mint", "--label", "Long", "--scope", "read:games", "--expires", "90d",
                            env={"COFFER_URL": self.url, "COFFER_TOKEN": short_admin}, minted=True)
        self.assertEqual(ran.code, 0, ran)
        self.assertIn("note: the server set the expiry to", ran.err)

    def test_list_follows_to_the_end_with_a_limit_and_revoke(self):
        for i in range(4):
            self.tool.run("tokens", "mint", "--label", f"T{i}", "--scope", "read:games", minted=True)
        rows = self.coffer("tokens", "ls").out.splitlines()
        self.assertEqual(rows[0].split()[:3], ["ID", "ACTIVE", "EXPIRES"])
        self.assertEqual(len(rows), 1 + 5)          # four minted and the admin token itself
        two = self.coffer("tokens", "ls", "--limit", "2")
        self.assertEqual(len(two.out.splitlines()), 3)
        self.assertIn("more tokens follow", two.err)
        data = json.loads(self.coffer("tokens", "ls", "--limit", "2", "--json").out)
        self.assertEqual(len(data["tokens"]), 2)
        self.assertEqual(data["next"], data["tokens"][-1]["id"])
        victim = data["tokens"][0]["id"]
        self.assertIn(f"revoked the token {victim}", self.coffer("tokens", "revoke", victim).out)
        self.coffer("tokens", "revoke", "0123456789abcdef", expect=EXIT["not_found"])
        self.coffer("tokens", "revoke", "nothex", expect=EXIT["usage"])

    def test_a_revoked_token_is_unauthorized(self):
        token_id, secret = self.make_token(["read:games"])
        self.revoke(token_id)
        ran = self.as_token(secret, "whoami", expect=EXIT["unauthorized"])
        self.assertIn("401 unauthorized", ran.err)

    def test_mint_scope_refusals(self):
        self.coffer("tokens", "mint", "--label", "x", "--scope", "read:Games", expect=EXIT["usage"])
        self.coffer("tokens", "mint", "--label", "x", "--scope", "read:g", "--expires", "soon", expect=EXIT["usage"])
        self.coffer("tokens", "mint", "--label", " padded", "--scope", "read:g", expect=EXIT["bad_request"])
        _, reader = self.make_token(["read:games"])
        self.as_token(reader, "tokens", "mint", "--label", "x", "--scope", "read:games", expect=EXIT["forbidden"])


class DocumentsTest(CliTestCase):
    """§9: ls, get, put, rm, history, with the version always named."""

    def setUp(self) -> None:
        super().setUp()
        self.create("games/sheets")

    def put_file(self, path: str, body, *how: str, expect: int = 0):
        return self.coffer("put", path, self.write_file("doc.json", body), *how, expect=expect)

    def test_create_get_change_delete(self):
        self.assertIn("created games/sheets/alice: version 1", self.put_file("games/sheets/alice", '{"hp": 7}',
                                                                              "--create").out)
        self.assertEqual(json.loads(self.coffer("get", "games/sheets/alice").out), {"hp": 7})
        meta = self.coffer("get", "games/sheets/alice", "--meta").out
        etag = re.search(r"^etag: (\S+)$", meta, re.M).group(1)
        self.assertIn("version: 1", meta)
        self.assertIn("writer: Operator", meta)
        self.assertIn("saved games/sheets/alice: version 2", self.put_file("games/sheets/alice", '{"hp": 6}',
                                                                            "--if-match", etag).out)
        etag2 = json.loads(self.coffer("get", "games/sheets/alice", "--json").out)["etag"]
        self.assertEqual(json.loads(self.coffer("get", "games/sheets/alice", "--version", "1").out), {"hp": 7})
        self.assertIn("deleted games/sheets/alice: version 3", self.coffer("rm", "games/sheets/alice",
                                                                         "--if-match", etag2).out)
        gone = self.coffer("get", "games/sheets/alice", expect=EXIT["not_found"])
        self.assertIn("the document is deleted: its newest version is 3", gone.err)
        tomb = self.coffer("get", "games/sheets/alice", "--version", "3", expect=EXIT["not_found"])
        self.assertIn("is a deletion", tomb.err)
        self.assertIn("deleted: true", self.coffer("get", "games/sheets/alice", "--version", "3", "--meta").out)
        history = self.coffer("history", "games/sheets/alice").out.splitlines()
        self.assertEqual([line.split()[0] for line in history[1:]], ["3", "2", "1"])
        self.assertEqual(history[0].split(), ["VERSION", "ETAG", "WRITTEN_AT", "DELETED", "WRITER_ID", "WRITER"])
        self.assertIn("deleted", history[1].split())
        self.assertTrue(history[1].endswith("Operator"))

    def test_put_from_standard_input_and_get_round_trip(self):
        self.coffer("put", "games/sheets/bob", "-", "--create", stdin=b'{"name": "Bob", "tags": ["a"]}')
        got = self.coffer("get", "games/sheets/bob").out
        etag = json.loads(self.coffer("get", "games/sheets/bob", "--json").out)["etag"]
        self.coffer("put", "games/sheets/bob", "-", "--if-match", etag, stdin=got.encode())
        self.assertEqual(json.loads(self.coffer("get", "games/sheets/bob").out), {"name": "Bob", "tags": ["a"]})

    def test_listing(self):
        self.created("games/sheets/a", {"x": 1})
        etag = self.created("games/sheets/b", {"x": 2})
        self.delete("games/sheets/b", etag)
        rows = self.coffer("ls", "games/sheets").out.splitlines()
        self.assertEqual([r.split()[0] for r in rows[1:]], ["games/sheets/a"])
        rows = self.coffer("ls", "games/sheets", "--deleted").out.splitlines()
        self.assertEqual([r.split()[0] for r in rows[1:]], ["games/sheets/a", "games/sheets/b"])
        self.assertEqual(rows[0].split(), ["PATH", "VERSION", "ETAG", "WRITTEN_AT", "DELETED", "WRITER"])
        self.assertIn("deleted", rows[2].split())
        self.assertTrue(rows[2].endswith("Operator"))
        data = json.loads(self.coffer("ls", "games/sheets", "--json").out)
        self.assertEqual(data["collection"], "games/sheets")
        self.coffer("ls", "games/sheets/a", expect=EXIT["usage"])
        self.coffer("get", "games/sheets", expect=EXIT["usage"])
        self.coffer("ls", "games/none", expect=EXIT["not_found"])

    def test_history_limit_and_json(self):
        etag = self.created("games/sheets/h", {"v": 1})
        for v in range(2, 6):
            etag = self.put("games/sheets/h", {"v": v}, etag=etag)[2]["etag"]
        two = self.coffer("history", "games/sheets/h", "--limit", "2")
        self.assertEqual([r.split()[0] for r in two.out.splitlines()[1:]], ["5", "4"])
        self.assertIn("older versions follow", two.err)
        data = json.loads(self.coffer("history", "games/sheets/h", "--json", "--limit", "3").out)
        self.assertEqual([v["version"] for v in data["versions"]], [5, 4, 3])
        self.assertEqual(data["next"], 3)
        everything = json.loads(self.coffer("history", "games/sheets/h", "--json").out)
        self.assertEqual(len(everything["versions"]), 5)
        self.assertIsNone(everything["next"])

    def test_put_needs_exactly_one_way_and_rm_needs_if_match(self):
        path = self.write_file("doc.json", "{}")
        for how in ([], ["--create", "--force"], ["--if-match", "1-00000000", "--create"]):
            with self.subTest(how=how):
                self.coffer("put", "games/sheets/x", path, *how, expect=EXIT["usage"])
        self.coffer("rm", "games/sheets/x", expect=EXIT["usage"])
        self.coffer("put", "games", path, "--create", expect=EXIT["usage"])
        self.assertEqual(self.versions("games/sheets/x"), [])

    def test_a_file_that_is_not_an_object_is_refused_before_sending(self):
        for content in ("[1]", "{bad", '{"a": NaN}', b"\xef\xbb\xbf{}"):
            with self.subTest(content=content):
                ran = self.put_file("games/sheets/x", content, "--create", expect=EXIT["usage"])
                self.assertNotIn("server", ran.err)
        self.coffer("put", "games/sheets/x", os.path.join(self.tool.home, "missing.json"), "--create",
                    expect=EXIT["usage"])
        self.assertEqual(self.versions("games/sheets/x"), [])

    def test_a_key_given_twice_is_left_for_the_service_to_refuse(self):
        ran = self.put_file("games/sheets/x", '{"a": 1, "a": 2}', "--create", expect=EXIT["bad_request"])
        self.assertIn("400 bad_request", ran.err)

    def test_a_version_conflict_shows_what_is_there_never_a_body(self):
        etag1 = self.created("games/sheets/c", {"secret_marker": "first"})
        self.put("games/sheets/c", {"secret_marker": "second"}, etag=etag1)
        ran = self.put_file("games/sheets/c", '{"mine": 1}', "--if-match", etag1, expect=EXIT["version_conflict"])
        self.assertIn("412 version_conflict", ran.err)
        self.assertIn("version: 2", ran.err)
        self.assertRegex(ran.err, r"etag: 2-[0-9a-f]{8}")
        self.assertIn("writer: Operator", ran.err)
        self.assertRegex(ran.err, r"written_at: \S+Z")
        self.assertNotIn("secret_marker", ran.out + ran.err)
        self.coffer("put", "games/sheets/new", self.write_file("d.json", "{}"), "--if-match", etag1,
                    expect=EXIT["version_conflict"])
        self.coffer("put", "games/sheets/c", self.write_file("d.json", "{}"), "--create",
                    expect=EXIT["version_conflict"])
        self.coffer("rm", "games/sheets/c", "--if-match", etag1, expect=EXIT["version_conflict"])

    def test_numbers_survive_exactly(self):
        big, long_ = "12345678901234567890", "3.14159265358979323846264338327950288419716939937510"
        self.put_file("games/sheets/n", '{"big": %s, "long": %s, "tiny": 1e-30, "list": [%s]}' % (big, long_, big),
                      "--create")
        out = self.coffer("get", "games/sheets/n").out
        self.assertIn(f'"big": {big}', out)
        self.assertIn(f'"long": {long_}', out)
        self.assertIn(big + "\n", out)
        as_json = self.coffer("get", "games/sheets/n", "--json").out
        self.assertIn(long_, as_json)
        stored = self.as_service("select body->>'long', body->>'big' from versions where path = 'games/sheets/n'")
        self.assertEqual(stored, [(long_, big)])

    def test_force_names_the_version_there_now(self):
        etag = self.created("games/sheets/f", {"v": 1})
        self.assertIn("saved games/sheets/f: version 2", self.put_file("games/sheets/f", '{"v": 2}', "--force").out)
        self.assertEqual(self.versions("games/sheets/f")[0]["etag"].split("-")[0], "2")
        self.delete("games/sheets/f", self.versions("games/sheets/f")[0]["etag"])
        self.assertIn("created games/sheets/f: version 4", self.put_file("games/sheets/f", '{"v": 4}', "--force").out)
        self.assertIn("created games/sheets/new: version 1", self.put_file("games/sheets/new", "{}", "--force").out)
        self.assertNotEqual(etag, self.versions("games/sheets/f")[0]["etag"])
        self.put_file("games/none/x", "{}", "--force", expect=EXIT["not_found"])
        self.drop("games/sheets")
        ran = self.put_file("games/sheets/f", "{}", "--force", expect=EXIT["not_found"])
        self.assertIn("collection_dropped", ran.err)


class RestoreVersionTest(CliTestCase):
    """§9: restore-version puts an older version back on top, naming the version there now (cases a to d)."""

    def setUp(self) -> None:
        super().setUp()
        self.create("games/sheets")
        etag = self.created("games/sheets/r", {"v": "one", "n": 12345678901234567890})
        self.etag2 = self.put("games/sheets/r", {"v": "two"}, etag=etag)[2]["etag"]

    def test_d_an_older_version_goes_back_on_top(self):
        ran = self.coffer("restore-version", "games/sheets/r", "1")
        self.assertIn("restored version 1 of games/sheets/r as version 3", ran.out)
        self.assertEqual(self.coffer("get", "games/sheets/r").out,
                         '{\n  "n": 12345678901234567890,\n  "v": "one"\n}\n')

    def test_a_the_newest_version_writes_nothing(self):
        ran = self.coffer("restore-version", "games/sheets/r", "2")
        self.assertIn("already the newest version", ran.out)
        self.assertEqual(len(self.versions("games/sheets/r")), 2)

    def test_b_a_tombstone_version_is_refused(self):
        self.delete("games/sheets/r", self.etag2)
        etag = self.put("games/sheets/r", {"v": "four"}, create=True)[2]["etag"]
        ran = self.coffer("restore-version", "games/sheets/r", "3", expect=EXIT["usage"])
        self.assertIn("version 3 of games/sheets/r is a deletion", ran.err)
        self.assertEqual(self.versions("games/sheets/r")[0]["etag"], etag)

    def test_c_onto_a_deleted_document_it_comes_back(self):
        self.delete("games/sheets/r", self.etag2)
        ran = self.coffer("restore-version", "games/sheets/r", "2")
        self.assertIn("as version 4", ran.out)
        self.assertIn("had been deleted", ran.out)
        self.assertEqual(json.loads(self.coffer("get", "games/sheets/r").out), {"v": "two"})

    def test_missing_versions_and_documents(self):
        self.coffer("restore-version", "games/sheets/r", "9", expect=EXIT["not_found"])
        self.coffer("restore-version", "games/sheets/none", "1", expect=EXIT["not_found"])
        self.coffer("restore-version", "games/sheets/r", "0", expect=EXIT["usage"])


class RefusalsTest(CliTestCase):
    """§9 (care point 4): each refusal by the service has its exit code and a message that says what to do."""

    def test_wrong_token_and_missing_scope(self):
        self.create("games/sheets")
        self.created("games/sheets/a", {"x": 1})
        self.as_token(fake_token("w"), "whoami", expect=EXIT["unauthorized"])
        _, reader = self.make_token(["read:games/sheets"], "Reader")
        self.assertEqual(json.loads(self.as_token(reader, "get", "games/sheets/a").out), {"x": 1})
        ran = self.as_token(reader, "put", "games/sheets/a", self.write_file("d.json", "{}"), "--force",
                            expect=EXIT["forbidden"])
        self.assertIn("403 forbidden", ran.err)
        self.as_token(reader, "collections", "ls", expect=EXIT["forbidden"])
        self.as_token(reader, "get", "games/other/a", expect=EXIT["forbidden"])

    def test_unreachable_server(self):
        port = free_port()
        ran = self.coffer("whoami", env={"COFFER_URL": f"http://127.0.0.1:{port}", "COFFER_TOKEN": self.admin},
                          expect=EXIT["unreachable"])
        self.assertIn(f"could not reach 127.0.0.1:{port}", ran.err)


class RateLimitTest(CliTestCase):
    """§9: 429 has its own exit code and says how long to wait."""

    extra_settings = {"writes_per_minute": 2}

    def test_rate_limited_with_the_wait(self):
        self.create("games/sheets")
        _, writer = self.make_token(["write:games/sheets"], "Writer")
        doc = self.write_file("d.json", "{}")
        self.as_token(writer, "put", "games/sheets/a", doc, "--create")
        self.as_token(writer, "put", "games/sheets/b", doc, "--create")
        ran = self.as_token(writer, "put", "games/sheets/c", doc, "--create", expect=EXIT["rate_limited"])
        self.assertIn("429 too_many_writes", ran.err)
        self.assertRegex(ran.err, r"\n  the server asks to wait \d+ s before the next write \(Retry-After\)\n")


class PublicInstanceTest(CliTestCase):
    """§8, §9: the public instance refuses an admin token; admin commands go to the admin instance."""

    serves_admin = False

    def test_admin_token_refused_and_a_narrow_token_works(self):
        ran = self.coffer("whoami", expect=EXIT["forbidden"])
        self.assertIn("admin_not_served", ran.err)
        self.coffer("collections", "ls", expect=EXIT["forbidden"])
        _, reader = self.make_token(["read:games"], "Reader")
        self.assertIn("label: Reader", self.as_token(reader, "whoami").out)


class ConfigEndToEndTest(CliTestCase):
    """§9 (care points 1 and 2): profiles, the environment pair, and what the configuration refuses."""

    def test_named_profiles_choose_address_and_token_together(self):
        _, reader = self.make_token(["read:games"], "Reader")
        self.tool.write_config({"admin": {"url": self.url, "token": self.admin},
                                "public": {"url": self.url, "token": reader}}, default="public")
        self.assertIn("label: Reader", self.coffer("whoami").out)
        who = self.coffer("--server", "admin", "whoami").out
        self.assertIn("label: Operator", who)
        self.assertIn("(the server admin in", who)
        self.assertIn("label: Operator", self.coffer("whoami", "--server", "admin").out)
        self.coffer("--server", "nope", "whoami", expect=EXIT["config"])
        env = {"COFFER_URL": self.url, "COFFER_TOKEN": self.admin}
        self.assertIn("label: Reader", self.coffer("--server", "public", "whoami", env=env).out)
        self.assertIn("label: Operator", self.coffer("whoami", env=env).out)

    def test_half_an_environment_pair_is_refused(self):
        ran = self.coffer("whoami", env={"COFFER_URL": "http://127.0.0.1:1"}, expect=EXIT["config"])
        self.assertIn("COFFER_TOKEN is not set", ran.err)
        self.coffer("whoami", env={"COFFER_TOKEN": self.admin}, expect=EXIT["config"])

    def test_a_config_file_others_can_read_is_refused(self):
        self.tool.write_config({"local": {"url": self.url, "token": self.admin}}, default="local", mode=0o644)
        ran = self.coffer("whoami", expect=EXIT["config"])
        self.assertIn("chmod 600", ran.err)
        os.chmod(self.tool.config_file, 0o600)
        self.coffer("whoami")

    def test_http_beyond_loopback_needs_plain_http_in_the_file(self):
        far = "http://192.0.2.1:9"      # a documentation address (RFC 5737): nothing answers there
        self.tool.write_config({"far": {"url": far, "token": self.admin}}, default="far")
        ran = self.coffer("whoami", expect=EXIT["config"])
        self.assertIn("not a loopback address", ran.err)
        self.tool.write_config({"far": {"url": far, "token": self.admin, "plain_http": True}}, default="far")
        ran = self.coffer("whoami", "--timeout", "1", expect=EXIT["unreachable"])     # allowed: it tried
        self.assertIn("warning: sending the token without TLS to 192.0.2.1", ran.err)
        self.assertEqual(ran.err.count("without TLS"), 1)
        env = {"COFFER_URL": far, "COFFER_TOKEN": self.admin}
        ran = self.coffer("whoami", env=env, expect=EXIT["config"])                  # never from the environment
        self.assertIn("not a loopback address", ran.err)
        self.tool.write_config({"far": {"url": "https://192.0.2.1:9", "token": self.admin, "plain_http": True}},
                               default="far")
        self.assertIn("plain_http", self.coffer("whoami", expect=EXIT["config"]).err)

    def test_loopback_http_has_no_warning(self):
        self.assertNotIn("warning", self.coffer("whoami").err)


class TerminalSafetyTest(CliTestCase):
    """§9 (care point 4): text from the server cannot rewrite the terminal or fake a line of output."""

    def test_a_documents_control_characters_are_escaped_and_survive_a_round_trip(self):
        self.create("games/sheets")
        body = {"t": "a\u001b[2Jb\u009b31mc\u202ed\u2028e\u0007f\u200bg", "nl": "line\nfake: line"}
        self.created("games/sheets/esc", body)
        for args in (["get", "games/sheets/esc"], ["get", "games/sheets/esc", "--json"]):
            ran = self.coffer(*args)
            for ch in "\u001b\u009b\u202e\u2028\u0007\u200b":
                self.assertNotIn(ch, ran.out)
            self.assertNotIn("\nfake: line", ran.out)
            self.assertIn("\\u001b[2J", ran.out)
        out = self.coffer("get", "games/sheets/esc").out
        etag = self.versions("games/sheets/esc")[0]["etag"]
        self.coffer("put", "games/sheets/esc", "-", "--if-match", etag, stdin=out.encode())
        self.assertEqual(self.get("games/sheets/esc")[2]["body"], body)

    def test_labels_and_messages_from_a_hostile_server(self):
        evil = "Operator\u001b[2J\nid: 0000000000000000\u202e\u009b"
        entries = [{"id": "0123456789abcdef", "label": evil, "scopes": ["read:x\u001b]0;title\u0007"],
                    "minted_by": None, "created_at": "2026-11-28T10:00:00Z", "expires": None, "revoked_at": None,
                    "active": True}]

        def answer(req):
            if req.path.startswith("/v1/tokens"):
                return json_answer(200, {"tokens": entries, "next": None})
            if req.path.startswith("/v1/whoami"):
                return json_answer(200, {"id": "0123456789abcdef", "label": evil, "scopes": [], "expires": None})
            return json_answer(400, {"error": "bad\u001b[31m", "message": "echo\nfake line\u001b[2J"})
        server = FakeServer(self, answer)
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": fake_token("h")}
        runs = [self.coffer("tokens", "ls", env=env), self.coffer("whoami", env=env),
                self.coffer("tokens", "ls", "--json", env=env),
                self.coffer("get", "a/b", env=env, expect=EXIT["bad_request"])]
        for ran in runs:
            for ch in "\u001b\u009b\u202e\u0007":
                self.assertNotIn(ch, ran.out + ran.err)
            self.assertNotIn("\nid: 0000000000000000", ran.out)
            self.assertNotIn("\nfake line", ran.err)
        self.assertEqual(json.loads(runs[2].out)["tokens"][0]["label"], evil)


class TransportTest(CliTestCase):
    """§9 (care point 2): the token goes only to the configured server; every request has a deadline."""

    def env(self, port: int, scheme: str = "http") -> dict:
        return {"COFFER_URL": f"{scheme}://127.0.0.1:{port}", "COFFER_TOKEN": self.admin}

    def test_a_redirect_is_not_followed_and_the_token_goes_nowhere_else(self):
        elsewhere = Recorder(self)
        target = f"http://127.0.0.1:{elsewhere.port}/v1/whoami"
        for status in (301, 302, 303, 307, 308):
            server = FakeServer(self, lambda req, s=status: (s, {"Location": target}, b""))
            ran = self.coffer("whoami", env=self.env(server.port), expect=EXIT["bad_answer"])
            self.assertIn(f"answered {status}, a redirect", ran.err)
            self.assertNotIn(str(elsewhere.port), ran.err)
            self.assertEqual(len(server.requests), 1)
        self.assertEqual((elsewhere.connections, elsewhere.received), (0, []))

    def test_an_answer_that_is_not_json(self):
        for body in (b"<html>hello</html>", b"", b"[1, 2]", b"\xff\xfe"):
            server = FakeServer(self, lambda req, b=body: (200, {"Content-Type": "text/html"}, b))
            ran = self.coffer("whoami", env=self.env(server.port), expect=EXIT["bad_answer"])
            self.assertIn("is not one JSON object", ran.err)

    def test_an_unexpected_status_and_a_server_error(self):
        server = FakeServer(self, lambda req: json_answer(500, {"error": "internal", "message": "the service failed"}))
        self.assertIn("500 internal", self.coffer("whoami", env=self.env(server.port),
                                                  expect=EXIT["bad_answer"]).err)
        server = FakeServer(self, lambda req: json_answer(503, {"error": "busy", "message": "m"}, {"Retry-After": "1"}))
        self.coffer("whoami", env=self.env(server.port), expect=19)

    def test_an_answer_too_large_is_refused(self):
        huge = b"{" + b" " * (64 * 1024 * 1024) + b"}"
        server = FakeServer(self, lambda req: (200, {"Content-Type": "application/json"}, huge))
        ran = self.coffer("whoami", env=self.env(server.port), expect=EXIT["bad_answer"])
        self.assertIn("larger than", ran.err)

    def test_a_slow_answer_hits_the_timeout(self):
        server = SilentServer(self)
        ran = self.coffer("whoami", "--timeout", "1", env=self.env(server.port), expect=EXIT["unreachable"])
        self.assertIn("no complete answer from 127.0.0.1", ran.err)
        self.assertIn("within 1 s", ran.err)

    def test_the_timeout_bounds_the_whole_answer_not_one_read(self):
        server = SilentServer(self, drip=True, interval=0.2)
        ran = self.coffer("whoami", "--timeout", "1", env=self.env(server.port), expect=EXIT["unreachable"])
        self.assertIn("within 1 s", ran.err)

    def test_proxy_settings_are_not_used(self):
        proxy = Recorder(self)
        p = f"http://127.0.0.1:{proxy.port}"
        env = dict(self.env(self.port), HTTP_PROXY=p, HTTPS_PROXY=p, ALL_PROXY=p, http_proxy=p, https_proxy=p,
                   all_proxy=p)
        self.assertIn("label: Operator", self.coffer("whoami", env=env).out)
        self.assertEqual(proxy.connections, 0)

    def test_tls_certificates_are_verified_and_ca_file_is_the_only_authority(self):
        folder = tempfile.mkdtemp(dir=self.tool.home)
        cert, key = self_signed_cert(folder, "localhost")
        server = FakeServer(self, lambda req: json_answer(200, {"id": "0123456789abcdef", "label": "TLS",
                                                                 "scopes": [], "expires": None}), tls=(cert, key))
        url = f"https://localhost:{server.port}"
        ran = self.coffer("whoami", env={"COFFER_URL": url, "COFFER_TOKEN": self.admin}, expect=EXIT["unreachable"])
        self.assertIn("TLS certificate is not trusted", ran.err)
        self.tool.write_config({"tls": {"url": url, "token": self.admin, "ca_file": cert}}, default="tls")
        self.assertIn("label: TLS", self.coffer("whoami").out)
        # The right authority, the wrong name: still refused.
        self.tool.write_config({"tls": {"url": f"https://127.0.0.1:{server.port}", "token": self.admin,
                                        "ca_file": cert}}, default="tls")
        self.assertIn("not trusted", self.coffer("whoami", expect=EXIT["unreachable"]).err)
        self.assertEqual([r for r in server.requests if r[1] == "/v1/whoami"], [server.requests[0]])
        # A trust planted through the environment is not taken.
        for planted in ({"SSL_CERT_FILE": cert}, {"SSL_CERT_DIR": folder}):
            ran = self.coffer("whoami", env=dict(planted, COFFER_URL=url, COFFER_TOKEN=self.admin),
                              expect=EXIT["unreachable"])
            self.assertIn("not trusted", ran.err)
        self.assertEqual(len([r for r in server.requests if r[1] == "/v1/whoami"]), 1)


class NoRetryTest(CliTestCase):
    """§9 (care point 3): put --force and restore-version name the version they read, and a write that lands in
    between fails with 412 and is not retried. The stand-in server plays the store with a write landing between
    the tool's read and its write."""

    V1 = {"path": "g/s/d", "version": 1, "etag": "1-aaaaaaaa", "written_at": "2026-11-28T10:00:00Z",
          "writer": "Me", "writer_id": None}
    V2 = {"path": "g/s/d", "version": 2, "etag": "2-bbbbbbbb", "written_at": "2026-11-28T10:00:01Z",
          "writer": "Someone else", "writer_id": "0123456789abcdef"}

    def store(self):
        def answer(req):
            if req.path.startswith("/v1/history/"):
                return json_answer(200, {"path": "g/s/d", "versions": [self.V1], "next": None})
            if req.command == "GET" and "version=" in req.path:
                return json_answer(200, dict(self.V1, body={"old": 1}))
            if req.command == "PUT":       # the other writer's version 2 landed after the tool's read
                return json_answer(412, {"error": "version_conflict", "message": "m", "current": self.V2})
            return json_answer(404, {"error": "not_found", "message": "m"})
        server = FakeServer(self, answer)
        return server, {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}

    def puts(self, server):
        return [r for r in server.requests if r[0] == "PUT"]

    def test_put_force_fails_with_the_conflict_and_does_not_retry(self):
        server, env = self.store()
        ran = self.coffer("put", "g/s/d", self.write_file("d.json", "{}"), "--force", env=env,
                          expect=EXIT["version_conflict"])
        self.assertIn("writer: Someone else", ran.err)
        puts = self.puts(server)
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][2].get("If-Match"), '"1-aaaaaaaa"')
        self.assertNotIn("If-None-Match", puts[0][2])

    def test_restore_version_fails_with_the_conflict_and_does_not_retry(self):
        self.V1 = dict(self.V1, version=3, etag="3-cccccccc")
        server, env = self.store()
        ran = self.coffer("restore-version", "g/s/d", "1", env=env, expect=EXIT["version_conflict"])
        self.assertIn("etag: 2-bbbbbbbb", ran.err)
        puts = self.puts(server)
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][2].get("If-Match"), '"3-cccccccc"')
        self.assertEqual(puts[0][3], b'{"old":1}')


class PagingTest(CliTestCase):
    """§9: history and tokens ls follow the pages to the end, or stop at --limit (the service's pages hold up to
    1000, so a stand-in server with small pages shows the following)."""

    def store(self):
        entries = [{"id": "%016x" % i, "label": f"T{i}", "scopes": ["read:g"], "minted_by": None,
                    "created_at": "2026-11-28T10:00:00Z", "expires": None, "revoked_at": None, "active": True}
                   for i in range(7)]

        def answer(req):
            from urllib.parse import parse_qs, urlsplit
            q = parse_qs(urlsplit(req.path).query)
            start = int(q["before"][0], 16) + 1 if "before" in q else 0
            size = min(2, int(q["limit"][0]))
            page = entries[start:start + size]
            following = page[-1]["id"] if start + size < len(entries) else None
            return json_answer(200, {"tokens": page, "next": following})
        server = FakeServer(self, answer)
        return server, {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}

    def test_followed_to_the_end(self):
        server, env = self.store()
        rows = self.coffer("tokens", "ls", env=env).out.splitlines()
        self.assertEqual([r.split()[0] for r in rows[1:]], ["%016x" % i for i in range(7)])
        self.assertEqual(len(server.requests), 4)
        data = json.loads(self.coffer("tokens", "ls", "--json", env=env).out)
        self.assertEqual(len(data["tokens"]), 7)
        self.assertIsNone(data["next"])

    def test_stopped_at_the_limit(self):
        server, env = self.store()
        data = json.loads(self.coffer("tokens", "ls", "--json", "--limit", "3", env=env).out)
        self.assertEqual([t["id"] for t in data["tokens"]], ["%016x" % i for i in range(3)])
        self.assertEqual(data["next"], "%016x" % 2)
        self.assertIn("limit=1", server.requests[-1][1])


class OutputRulesTest(CliTestCase):
    """§9: standard output is exactly the server's value or nothing; a lost secret says to revoke its token."""

    def test_a_document_holding_the_token_in_use_is_not_printed(self):
        self.create("games/sheets")
        self.created("games/sheets/leak", {"note": "someone pasted " + self.admin})
        for args in (["get", "games/sheets/leak"], ["get", "games/sheets/leak", "--json"]):
            ran = self.coffer(*args, expect=EXIT["token_in_output"])
            self.assertEqual(ran.out, "")
            self.assertIn("the token this tool is using is in the document", ran.err)
            self.assertIn("revoke", ran.err)
        self.assertIn("version: 1", self.coffer("get", "games/sheets/leak", "--meta").out)

    def run_with_closed_stdout(self, *args):
        read_end, write_end = os.pipe()
        os.close(read_end)                     # whatever the tool writes to standard output fails with EPIPE
        try:
            env = clean_environ(HOME=self.tool.home)
            done = subprocess.run([sys.executable, COFFER] + list(args), stdout=write_end, stderr=subprocess.PIPE,
                                  env=env, timeout=60)
        finally:
            os.close(write_end)
        self.assertNotIn(self.admin.encode(), done.stderr)
        return done.returncode, done.stderr.decode()

    def test_a_mint_whose_secret_cannot_be_written_says_to_revoke(self):
        code, err = self.run_with_closed_stdout("tokens", "mint", "--label", "Lost", "--scope", "read:games")
        self.assertEqual(code, EXIT["secret_not_shown"], err)
        token_id = re.search(r"coffer tokens revoke ([0-9a-f]{16})", err).group(1)
        self.assertNotRegex(err, r"coffer_[A-Za-z0-9_-]{43}")
        listed = {t["id"]: t for t in json.loads(self.coffer("tokens", "ls", "--json").out)["tokens"]}
        self.assertTrue(listed[token_id]["active"])           # the token exists: hence the advice
        self.coffer("tokens", "revoke", token_id)

    def test_a_closed_pipe_after_a_read_is_success(self):
        self.create("games/sheets")
        self.created("games/sheets/a", {"x": 1})
        code, err = self.run_with_closed_stdout("get", "games/sheets/a")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Traceback", err)

    def test_the_same_expiry_written_another_way_is_not_called_shorter(self):
        ran = self.tool.run("tokens", "mint", "--label", "Same", "--scope", "read:games", "--expires",
                            "2030-01-01T01:00:00+01:00", minted=True)
        self.assertEqual(ran.code, 0, ran)
        self.assertIn("expires: 2030-01-01T00:00:00Z", ran.err)
        self.assertNotIn("note:", ran.err)

    def test_options_between_group_and_action(self):
        self.assertIn('"collections"', self.coffer("collections", "--json", "ls").out)
        self.coffer("--server", "local", "whoami", "--server", "local", expect=EXIT["usage"])


class GluedTokenTest(CliTestCase):
    """§9 (care point 1): the token in use glued to other text in an argument is refused and never sent or shown;
    standard error hides anything of a token's form wherever it is."""

    def token_count(self):
        return len(json.loads(self.coffer("tokens", "ls", "--json").out)["tokens"])

    def test_glued_to_a_label_a_scope_or_a_path(self):
        self.create("games/sheets")
        before = self.token_count()
        doc = self.write_file("d.json", "{}")
        for args in (["tokens", "mint", "--label", "x" + self.admin, "--scope", "read:games"],
                     ["tokens", "mint", "--label", self.admin + "x", "--scope", "read:games"],
                     ["tokens", "mint", "--label", "note", "--scope", "read:games/" + self.admin],
                     ["get", "games/sheets/a" + self.admin],
                     ["put", "games/sheets/x" + self.admin, doc, "--create"]):
            with self.subTest(args=[a[:12] for a in args]):
                ran = self.coffer(*args, expect=EXIT["usage"])
                # After a "/" the token is a whole word, so the check made before any profile refuses it first.
                self.assertTrue("an argument holds the token this tool is using" in ran.err
                                or "no token on the command line" in ran.err, ran.err)
        self.assertEqual(self.token_count(), before)
        self.assertEqual(self.versions("games/sheets/x"), [])

    def test_glued_to_a_server_name_before_any_profile(self):
        ran = self.tool.run("--server", "prod-" + self.admin, "whoami", echoed=True)
        self.assertEqual(ran.code, EXIT["config"], ran)
        self.assertIn("[token]", ran.err)

    def test_a_label_that_merely_starts_like_a_token(self):
        ran = self.tool.run("tokens", "mint", "--label", "coffer_migration_service_account", "--scope", "read:games",
                            minted=True)
        self.assertEqual(ran.code, 0, ran)
        self.assertIn("label: coffer_migration_service_account", ran.err)

    def test_put_refuses_a_file_holding_the_token(self):
        self.create("games/sheets")
        for content in ('{"pasted": "%s"}' % self.admin, '{"a": "\\u0063' + self.admin[1:] + '"}'):
            with self.subTest(escaped=content.startswith('{"a"')):
                ran = self.coffer("put", "games/sheets/t", self.write_file("t.json", content), "--create",
                                  expect=EXIT["usage"])
                self.assertIn("the file holds the token this tool is using", ran.err)
        self.assertEqual(self.versions("games/sheets/t"), [])


class OutputFailureEndToEndTest(CliTestCase):
    """§9: standard output closed when the tool starts, or a file that may not grow, is exit 8 with a message."""

    def setUp(self) -> None:
        super().setUp()
        self.create("games/sheets")
        self.created("games/sheets/a", {"text": "more than a few bytes of content"})

    def run_raw(self, preexec, stdout):
        done = subprocess.run([sys.executable, COFFER, "get", "games/sheets/a"], stdout=stdout,
                              stderr=subprocess.PIPE, env=clean_environ(HOME=self.tool.home), timeout=60,
                              preexec_fn=preexec)
        self.assertNotIn(self.admin.encode(), done.stderr)
        return done.returncode, done.stderr.decode()

    def test_a_closed_standard_output(self):
        code, err = self.run_raw(lambda: os.close(1), None)
        self.assertEqual(code, EXIT["output_failed"], err)
        self.assertIn("could not write to standard output", err)
        self.assertNotIn("internal error", err)

    def test_a_file_too_large(self):
        import resource
        import signal

        def small():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)     # a write past the limit then fails instead of killing
            resource.setrlimit(resource.RLIMIT_FSIZE, (8, 8))
        with tempfile.TemporaryFile(dir=self.tool.home) as f:
            code, err = self.run_raw(small, f)
        self.assertEqual(code, EXIT["output_failed"], err)
        self.assertIn("could not write to standard output", err)
        self.assertNotIn("internal error", err)


class TokenNeverShownTest(CliTestCase):
    """§9 (care point 1): the token appears in no output, whatever the server sends back and whatever fails. Every
    run of every test here is scanned by ToolRunner; these are the paths built to tempt it."""

    def test_a_server_that_echoes_the_authorization_header(self):
        def answer(req):
            auth = req.headers.get("Authorization", "")
            if req.path.startswith("/v1/whoami"):
                return json_answer(200, {"id": auth, "label": auth, "scopes": [auth], "expires": auth},
                                   {"X-Echo": auth})
            if req.path.startswith("/v1/history"):
                return json_answer(412, {"error": "version_conflict", "message": auth,
                                         "current": {"path": auth, "etag": auth, "writer": auth}})
            if req.path.startswith("/v1/tokens") and req.command == "POST":
                return json_answer(201, {"token": auth[7:], "id": auth, "label": auth})
            return json_answer(400, {"error": auth, "message": "you sent " + auth, "detail": auth})
        server = FakeServer(self, answer)
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": self.admin}
        doc = self.write_file("d.json", "{}")
        commands = [["whoami"], ["whoami", "--json"], ["get", "a/b"], ["get", "a/b", "--json"],
                    ["put", "a/b", doc, "--force"], ["tokens", "ls"], ["collections", "create", "a"]]
        for args in commands:
            ran = self.tool.run(*args, env=env, echoed=True)
            self.assertNotEqual(ran.code, 1, ran)
            if ran.code == EXIT["token_in_output"]:          # an answer that would go to stdout: none of it
                self.assertEqual(ran.out, "", args)
            else:
                self.assertIn("[token]", ran.err, args)
        mint = self.tool.run("tokens", "mint", "--label", "x", "--scope", "read:a", env=env, echoed=True)
        self.assertEqual(mint.code, EXIT["bad_answer"], mint)      # the "new" secret is the token in use

    def test_every_failure_path_with_a_real_token(self):
        self.create("games/sheets")
        etag = self.created("games/sheets/a", {"x": 1})
        doc = self.write_file("d.json", "{}")
        bad = self.write_file("bad.json", "[")
        for args, code in [
                (["get", "games/sheets/none"], EXIT["not_found"]),
                (["put", "games/sheets/a", doc, "--if-match", "9-00000000"], EXIT["version_conflict"]),
                (["put", "games/sheets/a", bad, "--if-match", etag], EXIT["usage"]),
                (["rm", "games/sheets/a", "--if-match", "zz"], EXIT["usage"]),
                (["collections", "create", "games/sheets"], EXIT["collection_conflict"]),
                (["tokens", "revoke", "0123456789abcdef"], EXIT["not_found"]),
                (["history", "games/sheets/none"], EXIT["not_found"]),
                (["whoami", "--timeout", "0"], EXIT["usage"]),
                (["nosuchcommand"], EXIT["usage"]),
                (["get"], EXIT["usage"]),
                (["--help"], 0), (["put", "--help"], 0)]:
            with self.subTest(args=args):
                self.coffer(*args, expect=code)

    def test_a_token_typed_on_the_command_line(self):
        ran = self.coffer("whoami", "--token", self.admin, expect=EXIT["usage"])
        self.assertIn("no token on the command line", ran.err)


if __name__ == "__main__":
    unittest.main()

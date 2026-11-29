"""The `coffer` tool's own logic, without a service (design.md §9): escaping, JSON kept as its source text, the
checks made before sending, the configuration and the exit codes. bin/coffer is loaded as a module."""
import io
import json
import os
import re
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from cli_support import ROOT, fake_token, load_tool

cli = load_tool()


def runs(fn, *args):
    """The failure `fn(*args)` raises, as (exit code name, message)."""
    try:
        fn(*args)
    except cli.Fail as e:
        return next(name for code, name, _ in cli.EXIT_CODES if code == e.code), e.message
    raise AssertionError(f"{fn.__name__}{args} did not fail")


UNSAFE = ["\x1b[2J", "\x07", "\r", "\n", "\x7f", "\x9b31m", "\u202e", "\u200b", "\u2028", "\u2029", "\ufeff",
          "\ue000", "\U000e0041"]


class EscapeTest(unittest.TestCase):
    """§9: text from the server is printed so that it cannot rewrite the terminal or fake a line of output."""

    def test_nothing_a_terminal_acts_on_survives_clean(self):
        for text in UNSAFE:
            with self.subTest(text=text):
                shown = cli.clean("label" + text + "end")
                self.assertTrue(shown.isprintable(), shown)
                self.assertNotIn(text, shown)
                self.assertTrue(shown.startswith("label\\u") or shown.startswith("label\\"), shown)

    def test_ordinary_text_passes_through(self):
        for text in ("Alice's sheet", "Zoë Łukasz 日本", "emoji \U0001f600", 'quote "x"', "tab-free"):
            with self.subTest(text=text):
                self.assertEqual(cli.clean(text), text)

    def test_a_backslash_is_doubled_so_an_escape_cannot_be_faked(self):
        self.assertEqual(cli.clean("a\\u001b"), "a\\\\u001b")
        self.assertNotEqual(cli.clean("a\\u001b"), cli.clean("a\x1b"))

    def test_shown_json_keeps_the_value_and_escapes_the_unsafe(self):
        for text in UNSAFE + ["é", "\U0001f600", "\\", '"']:
            with self.subTest(text=text):
                written = cli.dump({"s": text}, shown=True)
                self.assertTrue(written.isprintable(), written)
                self.assertEqual(json.loads(written), {"s": text})

    def test_sent_json_writes_non_ascii_as_utf8(self):
        self.assertEqual(cli.dump({"s": "é\u202e"}, shown=False), '{"s":"é\u202e"}')
        self.assertEqual(cli.dump({"s": "é\u202e"}, shown=True), '{"s":"é\\u202e"}')
        self.assertEqual(cli.dump(["\ud800"], shown=False), '["\\ud800"]')


BIG = "12345678901234567890"
LONG = "3.14159265358979323846264338327950288419716939937510"
NUMBERS = [BIG, LONG, "-0", "1e400", "1E+2", "-2.50", "0.000000000000000000000001", "9" * 5000]


class NumberTest(unittest.TestCase):
    """§9 (care point 3): a document's numbers are kept exactly, never round-tripped through float or int."""

    def test_numbers_keep_their_spelling_in_and_out(self):
        for n in NUMBERS:
            with self.subTest(n=n[:30]):
                text = '{"n":' + n + ',"list":[' + n + "]}"
                self.assertEqual(cli.dump(cli.parse_json(text), shown=False), text)
                self.assertEqual(cli.document_from_bytes(text.encode(), "f"), text.encode())
                self.assertIn(n, cli.dump(cli.parse_json(text), shown=True, indent=2))

    def test_a_float_round_trip_would_have_lost_them(self):
        # What the guard is against: json's own defaults change these numbers.
        self.assertNotEqual(json.dumps(json.loads(LONG)), LONG)
        self.assertNotEqual(json.dumps(json.loads("1e400")), "1e400")


class DocumentFileTest(unittest.TestCase):
    """§9: the file given to put is checked to be a JSON object before anything is sent, and sent as compact UTF-8."""

    def test_refused_before_sending(self):
        cases = {
            b"\xef\xbb\xbf{}": "byte order mark", b"{\"a\": \"\xff\"}": "not UTF-8", b"{\"a\": NaN}": "not valid JSON",
            b"{\"a\": Infinity}": "not valid JSON", b"{\"a\": -Infinity}": "not valid JSON",
            b"[1, 2]": "array, not an object", b"\"text\"": "string, not an object", b"7": "number, not an object",
            b"null": "not an object", b"{\"a\": 1} x": "not valid JSON", b"": "not valid JSON",
            b"{\"a\":" * 100000 + b"1" + b"}" * 100000: "nests too deeply",
        }
        for raw, says in cases.items():
            with self.subTest(raw=raw[:20]):
                code, message = runs(cli.document_from_bytes, raw, "f.json")
                self.assertEqual(code, "usage")
                self.assertIn(says, message)

    def test_an_object_is_sent_compact_with_its_keys_in_order_and_twice_given_keys_kept(self):
        raw = '{\n  "z": 1,\n  "a": {"é": [true, false, null]},\n  "z": 2\n}\n'.encode()
        self.assertEqual(cli.document_from_bytes(raw, "f"), '{"z":1,"a":{"é":[true,false,null]},"z":2}'.encode())

    def test_a_lone_surrogate_is_sent_escaped_for_the_service_to_judge(self):
        self.assertEqual(cli.document_from_bytes(b'{"a":"\\ud800"}', "f"), b'{"a":"\\ud800"}')


class ArgumentTest(unittest.TestCase):
    """§9 (care point 5): paths, scopes, etags and expiries checked locally for a clear message; nothing corrected."""

    def test_paths(self):
        for bad in ("", "Games", "games/", "/games", "games//sheets", "games/%2e", ".", "..", "games/.hidden",
                    "a" * 65, "/".join(["abcdefghij"] * 19), "games sheets", "games/sheets?x"):
            with self.subTest(bad=bad):
                self.assertEqual(runs(cli.check_path, bad)[0], "usage")
        for good in ("games", "games/sheets", "a" * 64, "0.9_x-y/z"):
            with self.subTest(good=good):
                self.assertEqual(cli.check_path(good), good)
        self.assertIn("not a document's path", runs(cli.check_path, "games", True)[1])
        self.assertEqual(cli.check_path("games/alice", True), "games/alice")

    def test_scopes(self):
        for bad in ("Admin", "read", "read:", "own:games", "write:Games", "mint:games/", "admin:games"):
            with self.subTest(bad=bad):
                self.assertEqual(runs(cli.check_scope, bad)[0], "usage")
        for good in ("admin", "read:games", "write:games/sheets/alice", "mint:games/sheets"):
            self.assertEqual(cli.check_scope(good), good)

    def test_etags(self):
        for given in ("7-3fa9c2e1", '"7-3fa9c2e1"', 'W/"7-3fa9c2e1"'):
            self.assertEqual(cli.check_etag(given), "7-3fa9c2e1")
        for bad in ("7", "*", "07-3fa9c2e1", "7-3FA9C2E1", "7-3fa9c2e", '"7-3fa9c2e1', "7-3fa9c2e1\r\nX: y"):
            with self.subTest(bad=bad):
                self.assertEqual(runs(cli.check_etag, bad)[0], "usage")

    def test_numbers_and_token_ids(self):
        self.assertEqual(cli.check_number("12", "v"), 12)
        for bad in ("0", "-1", "01", "x", "2147483648", "1.0"):
            self.assertEqual(runs(cli.check_number, bad, "v")[0], "usage")
        self.assertEqual(cli.check_token_id("0123456789abcdef"), "0123456789abcdef")
        for bad in ("0123456789ABCDEF", "0123456789abcde", "../whoami"):
            self.assertEqual(runs(cli.check_token_id, bad)[0], "usage")

    def test_expiry_absolute_is_passed_on_as_written(self):
        for t in ("2027-06-30T00:00:00Z", "2027-06-30T02:00:00+02:00", "2027-06-30T00:00:00.123456Z"):
            self.assertEqual(cli.expiry(t), (t, False))
        for bad in ("2027-06-30T00:00:00", "2027-06-30", "tomorrow", "0d", "90w", "-5d", "1000000d"):
            with self.subTest(bad=bad):
                self.assertEqual(runs(cli.expiry, bad)[0], "usage")

    def test_expiry_relative_is_computed_in_utc(self):
        now = datetime(2026, 11, 28, 23, 30, 5, 999, tzinfo=timezone.utc)
        self.assertEqual(cli.expiry("90d", now), ("2027-02-26T23:30:05Z", True))
        self.assertEqual(cli.expiry("12h", now), ("2026-11-29T11:30:05Z", True))
        self.assertEqual(cli.expiry("45m", now), ("2026-11-29T00:15:05Z", True))


class AddressTest(unittest.TestCase):
    """§9 (care point 2): https always; plain http only to loopback, or for a config profile with plain_http."""

    def test_https_anywhere_and_http_only_to_loopback(self):
        self.assertEqual(cli.parse_url("https://coffer.example.org", False, "x"), ("https", "coffer.example.org", 443, ""))
        self.assertEqual(cli.parse_url("https://example.org:8443/coffer/", False, "x"),
                         ("https", "example.org", 8443, "/coffer"))
        for url in ("http://localhost:8080", "http://127.0.0.1:8080", "http://127.8.9.10", "http://[::1]:8080",
                    "http://LOCALHOST"):
            with self.subTest(url=url):
                self.assertEqual(cli.parse_url(url, False, "x")[0], "http")
        for url in ("http://example.org", "http://10.0.0.5:8081", "http://192.168.1.2", "http://[fd00::1]",
                    "http://localhost.example.org", "http://127.0.0.1.example.org", "http://0.0.0.0"):
            with self.subTest(url=url):
                code, message = runs(cli.parse_url, url, False, "x")
                self.assertEqual(code, "config")
                self.assertIn("without TLS", message)

    def test_plain_http_allows_http_and_refuses_https(self):
        self.assertEqual(cli.parse_url("http://10.0.0.5:8081", True, "x"), ("http", "10.0.0.5", 8081, ""))
        code, message = runs(cli.parse_url, "https://example.org", True, "x")
        self.assertEqual(code, "config")
        self.assertIn("plain_http", message)

    def test_other_malformed_addresses(self):
        for url in ("ftp://example.org", "example.org", "https://", "https://user:pw@example.org",
                    "https://user@example.org", "https://example.org/?x=1", "https://example.org/#f",
                    "https://example.org:99999", "https://example.org/a b"):
            with self.subTest(url=url):
                code, message = runs(cli.parse_url, url, False, "x")
                self.assertEqual(code, "config")
                self.assertNotIn("pw", message)


class ConfigTest(unittest.TestCase):
    """§9 (care point 1): the configuration file, its profiles, and the environment pair."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "config")
        self.admin, self.public = fake_token("a"), fake_token("p")

    def write(self, data, mode=0o600):
        with open(self.path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))
        os.chmod(self.path, mode)

    def two(self, **extra):
        servers = {"public": {"url": "https://coffer.example.org", "token": self.public},
                   "admin": dict({"url": "http://127.0.0.1:8081", "token": self.admin}, **extra)}
        return {"default": "public", "servers": servers}

    def load(self, server=None, environ=None):
        return cli.load_profile(server, environ or {}, self.path)

    def test_the_default_profile_and_server_name(self):
        self.write(self.two())
        p = self.load()
        self.assertEqual((p.host, p.token), ("coffer.example.org", self.public))
        p = self.load("admin")
        self.assertEqual((p.scheme, p.host, p.port, p.token), ("http", "127.0.0.1", 8081, self.admin))
        self.assertIn("no server named", runs(self.load, "other")[1])

    def test_the_environment_pair_comes_together_and_server_wins_over_it(self):
        self.write(self.two())
        env = {"COFFER_URL": "https://env.example.org", "COFFER_TOKEN": fake_token("e")}
        self.assertEqual(self.load(environ=env).host, "env.example.org")
        self.assertEqual(self.load("admin", env).token, self.admin)
        for one in ({"COFFER_URL": "https://env.example.org"}, {"COFFER_TOKEN": fake_token("e")}):
            with self.subTest(one=list(one)):
                code, message = runs(self.load, None, one)
                self.assertEqual(code, "config")
                self.assertIn("used together", message)

    def test_the_environment_never_has_plain_http(self):
        self.write(self.two(plain_http=True))
        env = {"COFFER_URL": "http://10.0.0.5:8081", "COFFER_TOKEN": fake_token("e")}
        self.assertEqual(runs(self.load, None, env)[0], "config")

    def test_plain_http_in_a_profile(self):
        data = self.two()
        data["servers"]["admin"]["url"] = "http://10.0.0.5:8081"
        self.write(data)
        self.assertEqual(runs(self.load, "admin")[0], "config")
        data["servers"]["admin"]["plain_http"] = True
        self.write(data)
        self.assertTrue(self.load("admin").plain_http)
        data["servers"]["public"]["plain_http"] = True
        self.write(data)
        self.assertIn("plain_http", runs(self.load, "public")[1])

    def test_a_file_others_can_read_is_refused(self):
        self.write(self.two(), mode=0o644)
        code, message = runs(self.load)
        self.assertEqual(code, "config")
        self.assertIn("chmod 600", message)
        for mode in (0o640, 0o604, 0o620, 0o602):
            self.write(self.two(), mode=mode)
            self.assertEqual(runs(self.load)[0], "config", oct(mode))
        self.write(self.two(), mode=0o600)
        self.assertEqual(self.load().token, self.public)
        self.write(self.two(), mode=0o400)
        self.assertEqual(self.load().token, self.public)

    def test_a_file_of_another_user_is_refused(self):
        st = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 4242, 0, 0, 0, 0, 0))
        self.assertIn("another user", cli.private_file_problem(st, 1000))
        self.assertIsNone(cli.private_file_problem(st, 4242))

    def test_a_symbolic_link_is_not_followed(self):
        self.write(self.two())
        link = os.path.join(self.dir.name, "link")
        os.symlink(self.path, link)
        self.assertEqual(runs(cli.load_profile, None, {}, link)[0], "config")

    def test_malformed_files_never_quote_their_content(self):
        bad = [
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%s"}}' % self.public,
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%s", '
            '"token": "%s"}}}'
            % (self.public, self.admin),
            '{"servers": {}, "%s": 1}' % self.public,
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%s", "%s": 1}}}'
            % (self.public, self.admin),
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%s\\r\\nX: y"}}}'
            % self.public,
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%sZZ"}}}'
            % self.public,
            '{"default": "public", "servers": {"public": {"token": "%s"}}}' % self.public,
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%s", '
            '"timeout": "9"}}}' % self.public,
            '{"default": "public", "servers": {"public": {"url": "https://x.example.org", "token": "%s", '
            '"plain_http": "yes"}}}' % self.public,
            '[]',
        ]
        for text in bad:
            with self.subTest(text=text[:60]):
                self.write(text)
                code, message = runs(self.load)
                self.assertEqual(code, "config")
                self.assertNotIn(self.public, message)
                self.assertNotIn(self.admin, message)
                self.assertNotIn(self.public[7:30], message)

    def test_a_missing_file_says_how_to_configure(self):
        code, message = runs(self.load)
        self.assertEqual(code, "config")
        self.assertIn("COFFER_URL and COFFER_TOKEN", message)


class ExitCodeTest(unittest.TestCase):
    """§9: the exit codes are listed in the help and in the README, and both lists are the code's own."""

    def test_the_readme_table_is_the_codes_table(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        section = readme[readme.index("### Exit codes"):]
        rows = re.findall(r"^\| (\d+) \| `(\w+)` \| (.+?) \|$", section, re.M)
        self.assertEqual([(int(c), n, t) for c, n, t in rows], cli.EXIT_CODES)

    def test_the_help_lists_every_code(self):
        out = io.BytesIO()
        with mock.patch("sys.stdout", io.TextIOWrapper(out, encoding="utf-8")) as text:
            self.assertEqual(cli.main(["--help"], {}, out, io.BytesIO()), 0)
            text.flush()
        shown = out.getvalue().decode()
        for code, _, meaning in cli.EXIT_CODES:
            self.assertRegex(shown, r"\n\s+%d  %s\n" % (code, re.escape(meaning)))
        self.assertIn("no option to give a token on the command\nline", shown)

    def test_every_status_maps_to_a_listed_code(self):
        names = {n for _, n, _ in cli.EXIT_CODES}
        self.assertLessEqual(set(cli.STATUS_EXIT.values()), names)
        self.assertEqual(len({c for c, _, _ in cli.EXIT_CODES}), len(cli.EXIT_CODES))


class InternalErrorTest(unittest.TestCase):
    """§9 (care point 1): an unexpected exception prints its type and the line of the tool, never its message or a
    traceback, so a token in it cannot show."""

    def test_a_bug_with_the_token_in_its_message_prints_type_and_line_only(self):
        token = fake_token("s")
        env = {"COFFER_URL": "http://127.0.0.1:9", "COFFER_TOKEN": token}

        def broken(*args, **kwargs):
            raise RuntimeError("request failed: Authorization: Bearer " + token)

        out, err = io.BytesIO(), io.BytesIO()
        # As when run as a program, where sys.tracebacklimit is 0: the line must still be found.
        with mock.patch.object(cli.Client, "request", broken), mock.patch.object(cli.sys, "tracebacklimit", 0,
                                                                                 create=True):
            code = cli.main(["whoami"], env, out, err)
        shown = (out.getvalue() + err.getvalue()).decode()
        self.assertEqual(code, 1)
        self.assertNotIn(token, shown)
        self.assertNotIn("Bearer", shown)
        self.assertNotIn("Traceback", shown)
        self.assertRegex(shown, r"internal error: RuntimeError at coffer line \d+; this is a bug")

    def test_the_line_named_is_where_it_was_raised(self):
        try:
            cli.check_number(None, "x")      # a TypeError inside the tool
        except TypeError as e:
            self.assertRegex(cli.where_raised(e), r"^coffer line \d+$")

    def test_token_typed_on_the_command_line_is_refused_and_not_repeated(self):
        token = fake_token("t")
        for argv in (["whoami", "--token", token], ["--token=" + token, "whoami"], ["get", token]):
            with self.subTest(argv=argv[0]):
                out, err = io.BytesIO(), io.BytesIO()
                self.assertEqual(cli.main(argv, {}, out, err), 2)
                shown = (out.getvalue() + err.getvalue()).decode()
                self.assertNotIn(token, shown)
                self.assertIn("no token on the command line", shown)


class OutputTest(unittest.TestCase):
    """§9: the token in use is replaced wherever it would appear, and a minted secret goes alone to stdout once."""

    def test_the_known_secrets_are_replaced(self):
        out, err = io.BytesIO(), io.BytesIO()
        o = cli.Output(out, err)
        token = fake_token("q")
        o.hide(token)
        o.out("a " + token + " b")
        o.err(token)
        self.assertEqual(out.getvalue(), b"a [token] b\n")
        self.assertEqual(err.getvalue(), b"[token]\n")
        self.assertTrue(o.redacted)

    def test_a_new_secret_once_on_stdout_then_hidden(self):
        out, err = io.BytesIO(), io.BytesIO()
        o = cli.Output(out, err)
        secret = fake_token("n")
        o.new_secret(secret)
        o.err("the secret was " + secret)
        o.out(secret)
        self.assertEqual(out.getvalue(), (secret + "\n[token]\n").encode())
        self.assertNotIn(secret.encode(), err.getvalue())


if __name__ == "__main__":
    unittest.main()

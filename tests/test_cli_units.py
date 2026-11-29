"""The `coffer` tool's own logic, without a service (design.md §9): escaping, JSON kept as its source text, the
checks made before sending, the configuration and the exit codes. bin/coffer is loaded as a module."""
import io
import json
import os
import re
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from cli_support import FakeServer, ROOT, SilentServer, fake_token, json_answer, load_tool, self_signed_cert

cli = load_tool()


def runs(fn, *args):
    """The failure `fn(*args)` raises, as (exit code name, message)."""
    try:
        fn(*args)
    except cli.Fail as e:
        return next(name for code, name, _ in cli.EXIT_CODES if code == e.code), e.message
    raise AssertionError(f"{fn.__name__}{args} did not fail")


UNSAFE = ["\x1b[2J", "\x07", "\r", "\n", "\x7f", "\x9b31m", "\u202e", "\u200b", "\u2028", "\u2029", "\ufeff",
          "\ue000", "\U000e0041", "\u3164", "\u115f", "\ufe0f", "\u034f", "\u2800", "\u00a0", "\u3000",
          "\U0001bca0", "\ufff9"]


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


class FileCapTest(unittest.TestCase):
    """§9: a file given to put is read only up to just past the largest document the service takes."""

    def test_reading_stops_at_the_cap(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        pipe = os.path.join(folder, "endless")
        os.mkfifo(pipe)
        release = threading.Event()
        self.addCleanup(release.set)

        def writer():                          # 20 bytes, then the pipe stays open, as an endless file would
            with open(pipe, "wb") as f:
                f.write(b"{" + b" " * 19)
                f.flush()
                release.wait(30)
        threading.Thread(target=writer, daemon=True).start()
        result = []
        with mock.patch.object(cli, "MAX_FILE", 10):
            reader = threading.Thread(target=lambda: result.append(runs(cli.read_input, pipe)), daemon=True)
            reader.start()
            reader.join(10)
        self.assertEqual(len(result), 1, "reading the file did not stop at the cap")
        self.assertEqual(result[0][0], "usage")
        self.assertIn("larger than any document", result[0][1])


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
        for url in ("http://example.org", "http://192.0.2.5:8081", "http://198.51.100.2", "http://[2001:db8::1]",
                    "http://localhost.example.org", "http://127.0.0.1.example.org", "http://0.0.0.0"):
            with self.subTest(url=url):
                code, message = runs(cli.parse_url, url, False, "x")
                self.assertEqual(code, "config")
                self.assertIn("without TLS", message)

    def test_plain_http_allows_http_and_refuses_https(self):
        self.assertEqual(cli.parse_url("http://192.0.2.5:8081", True, "x"), ("http", "192.0.2.5", 8081, ""))
        code, message = runs(cli.parse_url, "https://example.org", True, "x")
        self.assertEqual(code, "config")
        self.assertIn("plain_http", message)

    def test_other_malformed_addresses(self):
        for url in ("ftp://example.org", "example.org", "https://", "https://user:pw@example.org",
                    "https://user@example.org", "https://example.org/?x=1", "https://example.org/#f",
                    "https://example.org:99999", "https://example.org/a b", "https://example.org:0"):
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
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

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
        env = {"COFFER_URL": "http://192.0.2.5:8081", "COFFER_TOKEN": fake_token("e")}
        self.assertEqual(runs(self.load, None, env)[0], "config")

    def test_plain_http_in_a_profile(self):
        data = self.two()
        data["servers"]["admin"]["url"] = "http://192.0.2.5:8081"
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

    def test_a_name_from_the_file_is_never_quoted(self):
        # A token pasted into "default" by mistake must not come back in the message.
        self.write({"default": self.public, "servers": {"public": {"url": "https://x.example.org",
                                                                   "token": self.admin}}})
        code, message = runs(self.load)
        self.assertEqual(code, "config")
        self.assertNotIn(self.public, message)
        self.assertIn('"default"', message)

    def test_a_token_from_the_environment_must_have_the_form(self):
        for bad in (fake_token("e")[:-1], fake_token("e") + "\r\nX-Injected: 1", "Bearer " + fake_token("e"),
                    fake_token("e").replace("e", "!", 1)):
            with self.subTest(bad=bad[-12:]):
                code, message = runs(self.load, None, {"COFFER_URL": "https://x.example.org", "COFFER_TOKEN": bad})
                self.assertEqual(code, "config")
                self.assertIn("not a Coffer token", message)
                self.assertNotIn(fake_token("e")[7:30], message)
        self.assertEqual(self.load(environ={"COFFER_URL": "https://x.example.org",
                                            "COFFER_TOKEN": fake_token("e")}).token, fake_token("e"))

    def test_a_config_path_that_is_not_a_regular_file(self):
        os.mkdir(self.path)
        code, message = runs(self.load)
        self.assertEqual(code, "config")
        self.assertIn("not a regular file", message)

    def test_a_config_that_is_a_named_pipe_does_not_hang(self):
        os.mkfifo(self.path, 0o600)
        result = []
        # A blocking open would never return, since nothing writes to the pipe: run it where it cannot hang the test.
        worker = threading.Thread(target=lambda: result.append(runs(self.load)), daemon=True)
        worker.start()
        worker.join(10)
        self.assertEqual(len(result), 1, "opening a named pipe as the config file did not return")
        self.assertEqual(result[0][0], "config")
        self.assertIn("not a regular file", result[0][1])

    def test_ca_file_must_be_absolute(self):
        for given, ok in (("ca.pem", False), ("./ca.pem", False), ("certs/ca.pem", False),
                          ("/etc/coffer/ca.pem", True), ("~/ca.pem", True)):
            with self.subTest(given=given):
                self.write({"default": "s", "servers": {"s": {"url": "https://x.example.org", "token": self.public,
                                                              "ca_file": given}}})
                if ok:
                    self.assertTrue(os.path.isabs(self.load().ca_file))
                else:
                    code, message = runs(self.load)
                    self.assertEqual(code, "config")
                    self.assertIn("absolute path", message)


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
            cli.dump(object())               # a TypeError inside the tool
        except TypeError as e:
            self.assertRegex(cli.where_raised(e), r"^coffer line \d+$")

    def test_token_typed_on_the_command_line_is_refused_and_not_repeated(self):
        token = fake_token("t")
        for argv in (["whoami", "--token", token], ["--token=" + token, "whoami"], ["get", token],
                     ["tokens", "mint", "--label=" + token, "--scope", "read:a"]):
            with self.subTest(argv=argv[0]):
                out, err = io.BytesIO(), io.BytesIO()
                self.assertEqual(cli.main(argv, {}, out, err), 2)
                shown = (out.getvalue() + err.getvalue()).decode()
                self.assertNotIn(token, shown)
                self.assertIn("no token on the command line", shown)

    def test_only_the_exact_form_of_a_token_is_refused(self):
        for argv in (["tokens", "mint", "--label", "coffer_migration_service_account", "--scope", "read:a"],
                     ["tokens", "mint", "--label", "x" + fake_token("t"), "--scope", "read:a"],
                     ["tokens", "mint", "--label", fake_token("t") + "x", "--scope", "read:a"]):
            with self.subTest(label=argv[3][:20]):
                cli.check_arguments(argv)


class ArgumentPlacementTest(unittest.TestCase):
    """§9: options go before the command, after it, or between collections or tokens and the action; --server and
    --timeout may each be given once."""

    def parse(self, argv):
        cli.check_arguments(argv)
        return cli.build_parser().parse_args(argv)

    def test_options_in_every_place(self):
        for argv in (["--json", "collections", "ls"], ["collections", "--json", "ls"], ["collections", "ls", "--json"],
                     ["--server", "a", "tokens", "ls"], ["tokens", "--server", "a", "ls"],
                     ["tokens", "ls", "--server", "a"], ["whoami", "--timeout", "3"]):
            with self.subTest(argv=argv):
                args = self.parse(argv)
                self.assertTrue(getattr(args, "json", None) or getattr(args, "server", None) == "a"
                                or getattr(args, "timeout", None) == 3)

    def test_a_repeated_server_or_timeout_is_refused(self):
        for argv in (["--server", "a", "whoami", "--server", "b"], ["--server=a", "tokens", "--server", "b", "ls"],
                     ["--timeout", "1", "whoami", "--timeout=2"]):
            with self.subTest(argv=argv):
                self.assertIn("more than once", runs(self.parse, argv)[1])

    def test_an_abbreviated_option_is_not_taken(self):
        self.assertEqual(runs(self.parse, ["--serv", "a", "whoami"])[0], "usage")


class OutputTest(unittest.TestCase):
    """§9: standard output is the server's value or nothing; standard error never shows a token."""

    def test_standard_output_waits_and_is_written_whole(self):
        out, err = io.BytesIO(), io.BytesIO()
        o = cli.Output(out, err)
        o.out("one")
        o.out("two")
        self.assertEqual(out.getvalue(), b"")
        o.finish()
        self.assertEqual(out.getvalue(), b"one\ntwo\n")

    def test_standard_output_holding_the_token_in_use_is_not_written(self):
        out, err = io.BytesIO(), io.BytesIO()
        o = cli.Output(out, err)
        token = fake_token("q")
        o.hide(token)
        o.out("a line")
        o.out('{"stored": "' + token + '"}')
        code, message = runs(o.finish)
        self.assertEqual(code, "token_in_output")
        self.assertIn("revoke", message)
        self.assertEqual(out.getvalue(), b"")
        other = fake_token("o")            # another token in a document is the document's value: printed as it is
        o.out('{"stored": "' + other + '"}')
        o.finish()
        self.assertEqual(out.getvalue(), ('{"stored": "' + other + '"}\n').encode())

    def test_standard_error_replaces_every_token(self):
        out, err = io.BytesIO(), io.BytesIO()
        o = cli.Output(out, err)
        token, other = fake_token("q"), fake_token("o")
        o.hide(token)
        o.err("a " + token + " b " + other + " c coffer_migration_service_account")
        self.assertEqual(err.getvalue(), b"a [token] b [token] c coffer_migration_service_account\n")
        self.assertTrue(o.redacted)

    def test_a_new_secret_once_on_stdout_then_hidden(self):
        out, err = io.BytesIO(), io.BytesIO()
        o = cli.Output(out, err)
        secret = fake_token("n")
        o.new_secret(secret, "0123456789abcdef")
        o.err("the secret was " + secret)
        self.assertEqual(out.getvalue(), (secret + "\n").encode())
        self.assertNotIn(secret.encode(), err.getvalue())
        o.out(secret)
        self.assertEqual(runs(o.finish)[0], "token_in_output")

    def test_a_new_secret_that_cannot_be_written_says_to_revoke_it(self):
        class Closed(io.BytesIO):
            def write(self, b):
                raise BrokenPipeError(32, "Broken pipe")
        o = cli.Output(Closed(), io.BytesIO())
        code, message = runs(o.new_secret, fake_token("n"), "0123456789abcdef")
        self.assertEqual(code, "secret_not_shown")
        self.assertIn("coffer tokens revoke 0123456789abcdef", message)

    def test_tables_put_free_text_last_and_keep_spaces_in_their_cell(self):
        out = io.BytesIO()
        o = cli.Output(out, io.BytesIO())
        o.table(("A", "B", "LABEL"), [("x y", "admin", "free text   admin")])
        o.finish()
        row = out.getvalue().decode().splitlines()[1]
        self.assertEqual(row.split(), ["x\\u0020y", "admin", "free", "text", "admin"])


class InstantTest(unittest.TestCase):
    """§9: the expiry the server set is compared with the one asked for as moments, not as text."""

    def test_the_same_moment_written_two_ways(self):
        self.assertEqual(cli.instant("2030-01-01T01:00:00+01:00"), cli.instant("2030-01-01T00:00:00Z"))
        self.assertEqual(cli.instant("2030-01-01T00:00:00.000Z"), cli.instant("2030-01-01T00:00:00Z"))
        self.assertLess(cli.instant("2029-12-31T23:59:59Z"), cli.instant("2030-01-01T00:00:00Z"))
        for bad in (None, 5, "2030-01-01", "2030-02-30T00:00:00Z", "2030-01-01T00:00:00+01:99"):
            self.assertIsNone(cli.instant(bad))


class TlsContextTest(unittest.TestCase):
    """§9 (care point 2): the TLS context verifies, writes no key log and reads no trust from the environment."""

    def test_it_verifies_and_reads_nothing_from_the_environment(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        keylog = os.path.join(folder, "keys.log")
        cert, _ = self_signed_cert(folder)
        with mock.patch.dict(os.environ, {"SSLKEYLOGFILE": keylog, "SSL_CERT_FILE": cert, "SSL_CERT_DIR": folder}):
            ctx = cli.tls_context(None)
        only = cli.tls_context(cert)                # outside the patch: the planted file must not stand in for it
        self.assertEqual((ctx.verify_mode, ctx.check_hostname), (ssl.CERT_REQUIRED, True))
        self.assertIsNone(getattr(ctx, "keylog_filename", None))
        self.assertFalse(os.path.exists(keylog))
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        plain = cli.tls_context(None)               # built without the variables
        self.assertEqual(ctx.cert_store_stats(), plain.cert_store_stats())    # the planted SSL_CERT_FILE was not read
        self.assertEqual(only.cert_store_stats()["x509"], 1)                  # with ca_file, the only authority


class TlsDefaultsTest(unittest.TestCase):
    """§9: the tool's TLS context is never more permissive than this Python's ssl.create_default_context(), field by
    field, so that a Python that tightens its default makes this test fail rather than leave the tool behind."""

    def test_at_least_as_strict_as_the_default(self):
        environ = {k: v for k, v in os.environ.items() if k not in ("SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR")}
        with mock.patch.dict(os.environ, environ, clear=True):
            default = ssl.create_default_context()
        tool = cli.tls_context(None)
        self.assertEqual(default.options & ~tool.options, 0, "an option of the default is missing")
        self.assertEqual(default.verify_flags & ~tool.verify_flags, 0, "a verify flag of the default is missing")
        self.assertEqual(tool.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(tool.check_hostname)
        self.assertGreaterEqual(tool.minimum_version, default.minimum_version)
        self.assertGreaterEqual(tool.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_an_empty_system_store_is_not_called_a_ca_file_problem(self):
        nowhere = ssl.DefaultVerifyPaths("/nonexistent/cert.pem", "/nonexistent/certs", "SSL_CERT_FILE",
                                         "/nonexistent/cert.pem", "SSL_CERT_DIR", "/nonexistent/certs")
        with mock.patch.object(ssl, "get_default_verify_paths", return_value=nowhere):
            code, message = runs(cli.tls_context, None)
        self.assertEqual(code, "config")
        self.assertIn("install the system's certificates", message)
        self.assertNotIn("cannot read the ca_file", message)


class OutputFailureTest(unittest.TestCase):
    """§9: a standard output that cannot be written is exit 8 with a clear message, never a bug."""

    def test_a_full_disk_or_a_closed_stream(self):
        class Full(io.BytesIO):
            def write(self, b):
                raise OSError(28, "No space left on device")
        for stream, says in ((Full(), "No space left on device"), (None, "it is closed")):
            o = cli.Output(stream, io.BytesIO())
            o.out("some output")
            code, message = runs(o.finish)
            self.assertEqual(code, "output_failed")
            self.assertIn(says, message)


class TokenWhereTest(unittest.TestCase):
    """§9: exit 6 says where the token in use was found."""

    def test_the_message_names_the_place(self):
        token = fake_token("i")
        doc = {"path": "a/b", "version": 1, "etag": "1-aaaaaaaa", "written_at": "2026-11-28T10:00:00Z",
               "writer": "W", "writer_id": None, "body": {"pasted": token}}
        listed = {"tokens": [dict(ENTRY, id="0123456789abcdef", label="x" + token)], "next": None}
        for argv, answer, says in ((["get", "a/b"], doc, "the document's content"),
                                   (["tokens", "ls"], listed, "a token's label")):
            with self.subTest(argv=argv):
                code, out, err, _ = in_process(argv, lambda req, a=answer: json_answer(200, a), self)
                self.assertEqual(code, 6, err)
                self.assertEqual(out, "")
                self.assertIn(says, err)
                self.assertNotIn(token, err)


class WriteTimeoutTest(unittest.TestCase):
    """§9: a write that ends at the deadline says it may still have reached the server."""

    def test_only_writes_say_so(self):
        server = SilentServer(self)
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": fake_token("w")}
        for argv, says in ((["collections", "create", "a", "--timeout", "1"], True),
                           (["whoami", "--timeout", "1"], False)):
            with self.subTest(argv=argv[0]):
                out, err = io.BytesIO(), io.BytesIO()
                self.assertEqual(cli.main(argv, env, out, err), 4)
                self.assertEqual(b"may still have reached the server" in err.getvalue(), says, err.getvalue())


class DeadlineTest(unittest.TestCase):
    """§9 (care point 2): the tool returns within its timeout, with exit code 4, whatever blocks: the name lookup,
    the connection, the TLS handshake, an answer that drips in, or a server that accepts and never answers. The
    bounds are wide (a 1 s timeout must end within 8 s) so that a slow machine cannot make them flake."""

    BOUND = 8

    def setUp(self):
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def run_tool(self, url):
        out, err = io.BytesIO(), io.BytesIO()
        result = []
        started = time.monotonic()
        # In a thread of its own, so that a tool that does not keep its deadline fails the test instead of hanging it.
        runner = threading.Thread(target=lambda: result.append(cli.main(
            ["whoami", "--timeout", "1"], {"COFFER_URL": url, "COFFER_TOKEN": fake_token("d")}, out, err)),
            daemon=True)
        runner.start()
        runner.join(self.BOUND)
        elapsed = time.monotonic() - started
        self.assertEqual(len(result), 1, "the tool did not return within the bound")
        code = result[0]
        self.assertEqual(code, 4, err.getvalue())
        self.assertIn(b"within 1 s", err.getvalue())
        self.assertLess(elapsed, self.BOUND)
        return elapsed

    def workers_end(self):
        """The worker thread gives up on its own, soon after the deadline, and is not left blocked."""
        for t in [t for t in threading.enumerate() if t.name == "coffer-request"]:
            t.join(self.BOUND)
            self.assertFalse(t.is_alive(), "a request's worker is still blocked after the deadline")

    def test_a_name_lookup_that_hangs(self):
        real = socket.getaddrinfo

        def slow(*args, **kwargs):
            self.release.wait(60)
            return real(*args, **kwargs)
        with mock.patch.object(socket, "getaddrinfo", slow):
            self.run_tool("http://localhost:9")

    def test_a_connection_that_hangs(self):
        def hanging_connect(sock, address):
            timeout = sock.gettimeout()             # what a dropped SYN does: wait as long as the socket allows
            self.release.wait(60 if timeout is None else timeout)
            raise socket.timeout("timed out")
        with mock.patch.object(socket.socket, "connect", hanging_connect):
            self.run_tool("http://127.0.0.1:9")
            self.workers_end()

    def test_a_tls_handshake_that_hangs(self):
        server = SilentServer(self)
        self.run_tool(f"https://localhost:{server.port}")
        self.workers_end()

    def test_an_answer_that_drips(self):
        server = SilentServer(self, drip=True, interval=0.2)
        self.run_tool(f"http://127.0.0.1:{server.port}")
        self.workers_end()

    def test_a_server_that_never_answers(self):
        server = SilentServer(self)
        self.run_tool(f"http://127.0.0.1:{server.port}")
        self.workers_end()


def in_process(argv, answer, test, env_extra=None):
    """Run the tool in this process against a stand-in server answering `answer(request)`: (code, stdout, stderr)."""
    server = FakeServer(test, answer)
    env = dict({"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": fake_token("i")}, **(env_extra or {}))
    out, err = io.BytesIO(), io.BytesIO()
    code = cli.main(argv, env, out, err)
    return code, out.getvalue().decode("utf-8", "replace"), err.getvalue().decode("utf-8", "replace"), server


ENTRY = {"label": "T", "scopes": ["read:g"], "minted_by": None, "created_at": "2026-11-28T10:00:00Z",
         "expires": None, "revoked_at": None, "active": True}


def token(i):
    return dict(ENTRY, id="%016x" % i)


class HostilePagingTest(unittest.TestCase):
    """§9: paging stops with exit 5 when the server's pages do not move on, and never holds more than asked for."""

    def page(self, pages):
        it = iter(pages)
        return lambda req: json_answer(200, next(it, pages[-1]))

    def test_a_next_that_repeats(self):
        with mock.patch.object(cli, "MAX_ENTRIES", 40):          # so that a tool without the check still ends
            code, out, err, server = in_process(["tokens", "ls"], lambda req: json_answer(
                200, {"tokens": [token(1), token(2)], "next": "%016x" % 2}), self)
        self.assertEqual(code, 5, err)
        self.assertIn("repeat or are out of order", err)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(out, "")

    def test_an_empty_page_that_says_more_follow(self):
        code, out, err, server = in_process(["history", "a/b"], lambda req: json_answer(
            200, {"path": "a/b", "versions": [], "next": 5}), self)
        self.assertEqual(code, 5, err)
        self.assertIn("holds no entry", err)
        self.assertEqual(len(server.requests), 1)

    def test_a_next_that_is_not_the_last_entry(self):
        bogus = iter(range(100, 10 ** 6))
        with mock.patch.object(cli, "MAX_ENTRIES", 40):
            code, out, err, server = in_process(["tokens", "ls"], lambda req: json_answer(
                200, {"tokens": [token(1), token(2)], "next": "%016x" % next(bogus)}), self)
        self.assertEqual(code, 5, err)
        self.assertIn("does not move on", err)
        self.assertEqual(len(server.requests), 1)

    def test_the_ceiling_without_limit(self):
        counter = iter(range(10 ** 6))

        def endless(req):
            a, b = next(counter), next(counter)
            more = b < 100                     # a tool without the ceiling stops here, and the test then fails
            return json_answer(200, {"tokens": [token(a), token(b)], "next": "%016x" % b if more else None})
        with mock.patch.object(cli, "MAX_ENTRIES", 7):
            code, out, err, server = in_process(["tokens", "ls"], endless, self)
        self.assertEqual(code, 5, err)
        self.assertIn("more than 7 entries", err)
        self.assertLessEqual(len(server.requests), 4)

    def test_a_large_limit_is_still_bounded(self):
        counter = iter(range(10 ** 6))

        def endless(req):
            a, b = next(counter), next(counter)
            more = b < 100
            return json_answer(200, {"tokens": [token(a), token(b)], "next": "%016x" % b if more else None})
        with mock.patch.object(cli, "MAX_ENTRIES", 7):
            code, out, err, server = in_process(["tokens", "ls", "--limit", "2147483647"], endless, self)
        self.assertEqual(code, 5, err)
        self.assertIn("more than 7 entries", err)
        self.assertLessEqual(len(server.requests), 4)

    def test_repeated_or_out_of_order_entries(self):
        def version(n):
            return {"path": "a/b", "version": n, "etag": "%d-aaaaaaaa" % n, "written_at": "2026-11-28T10:00:00Z",
                    "writer": "W", "writer_id": None}
        cases = [
            (["tokens", "ls"], [{"tokens": [token(1), token(1)], "next": None}]),
            (["history", "a/b"], [{"path": "a/b", "versions": [version(3), version(5)], "next": None}]),
            # the second page does not start below the first page's last version
            (["history", "a/b"], [{"path": "a/b", "versions": [version(9), version(8)], "next": 8},
                                  {"path": "a/b", "versions": [version(8), version(7)], "next": None}]),
            (["history", "a/b"], [{"path": "a/b", "versions": [version(9), version(8)], "next": 8},
                                  {"path": "a/b", "versions": [version(12), version(11)], "next": None}]),
        ]
        for argv, pages in cases:
            with self.subTest(argv=argv, pages=len(pages)):
                code, out, err, server = in_process(argv, self.page(pages), self)
                self.assertEqual(code, 5, err)
                self.assertIn("repeat or are out of order", err)
                self.assertEqual(len(server.requests), len(pages))

    def test_more_entries_than_asked_are_cut_to_the_limit(self):
        code, out, err, server = in_process(["tokens", "ls", "--json", "--limit", "3"], lambda req: json_answer(
            200, {"tokens": [token(i) for i in range(50)], "next": None}), self)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual([t["id"] for t in data["tokens"]], ["%016x" % i for i in range(3)])
        self.assertEqual(data["next"], "%016x" % 2)
        self.assertEqual(len(server.requests), 1)


class MalformedAnswerTest(unittest.TestCase):
    """§9: an answer the tool cannot use is exit 5 (or the service's refusal), never reported as a bug in the tool.
    Every command meets every malformed answer here."""

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.doc = os.path.join(folder, "d.json")
        with open(self.doc, "w") as f:
            f.write("{}")

    def commands(self):
        return [["whoami"], ["collections", "ls"], ["collections", "create", "a"], ["collections", "drop", "a"],
                ["collections", "undrop", "a"], ["tokens", "ls"], ["tokens", "mint", "--label", "x", "--scope", "read:a"],
                ["tokens", "revoke", "0123456789abcdef"], ["ls", "a"], ["ls", "a", "--deleted"], ["get", "a/b"],
                ["get", "a/b", "--meta"], ["get", "a/b", "--version", "2"], ["put", "a/b", self.doc, "--force"],
                ["put", "a/b", self.doc, "--create"], ["rm", "a/b", "--if-match", "1-aaaaaaaa"],
                ["history", "a/b"], ["restore-version", "a/b", "1"], ["whoami", "--json"], ["tokens", "ls", "--json"],
                ["history", "a/b", "--json"], ["ls", "a", "--json"]]

    ANSWERS = [
        (200, "{}"), (200, '{"versions": 5, "next": 1}'), (200, '{"versions": [1, "x", null], "next": null}'),
        (200, '{"versions": [{"version": "x", "etag": 5}], "next": null}'),
        (200, '{"versions": [{"version": 1e400, "etag": "1-aaaaaaaa"}], "next": null}'),
        (200, '{"versions": [{"version": 1, "etag": "1-aaaaaaaa"}], "next": "zz"}'),
        (200, '{"versions": [{"version": 1, "etag": 7}], "next": null}'),
        (200, '{"versions": [{"version": 1, "etag": "1-aaaaaaaa\\r\\nX-Injected: 1"}], "next": null}'),
        (200, '{"tokens": [{"id": 5}], "next": 7}'), (200, '{"tokens": {"a": 1}, "next": null}'),
        (200, '{"documents": "x"}'), (200, '{"documents": [{"path": {"a": [1]}, "version": [], "deleted": "yes"}]}'),
        (200, '{"collections": 7}'), (200, '{"collections": [{"path": 5, "created_at": null, "dropped_at": {"x": 1}}]}'),
        (200, '{"id": [1], "label": {"a": 2}, "scopes": "admin", "expires": 5}'),
        (201, '{"token": 7}'), (201, '{"token": "coffer_' + "z" * 43 + '", "id": {"x": 1}, "expires": [1]}'),
        (200, '{"body": 5, "version": "1"}'), (200, '{"path": "a/b", "version": 1, "etag": 7, "deleted": "no"}'),
        (200, '{"path": "a/b", "version": 1, "etag": "1-aaaaaaaa", "body": {"n": ' + "9" * 5000 + '}}'),
        (200, '{"label": "' + "a" * 300000 + '"}'),
        (200, '{"a": 1, "a": 2}'), (200, "[" * 900 + "]" * 900), (200, '{"x":' * 900 + "1" + "}" * 900),
        (404, '{"error": "deleted", "version": {"a": 1}, "message": 5}'),
        (412, '{"error": "version_conflict", "current": 7}'),
        (412, '{"error": "version_conflict", "current": {"path": [1], "version": {"x": null}}}'),
        (429, '{"error": "too_many_writes", "message": 5}'), (409, '{"error": "collection_clash", "collection": [1]}'),
        (404, '{"error": 5, "message": "x"}'), (302, "{}"), (200, '"text"'), (200, "nope"), (204, ""),
        (500, '{"error": "internal", "message": "m"}'), (418, '{"error": "teapot", "message": "m"}'),
    ]

    def test_no_malformed_answer_is_called_a_bug(self):
        holder = {}
        server = FakeServer(self, lambda req: (holder["status"], {"Content-Type": "application/json",
                                                                  "Retry-After": "soon"}, holder["body"]))
        env = {"COFFER_URL": f"http://127.0.0.1:{server.port}", "COFFER_TOKEN": fake_token("i")}
        for status, body in self.ANSWERS:
            holder["status"], holder["body"] = status, body.encode()
            for argv in self.commands():
                with self.subTest(answer=body[:40], status=status, argv=argv):
                    out, err = io.BytesIO(), io.BytesIO()
                    code = cli.main(argv, env, out, err)
                    self.assertNotEqual(code, 1, err.getvalue()[-300:])
                    self.assertNotIn(b"internal error", err.getvalue())

    def test_the_named_cases_are_unusable_answers(self):
        for status, body, argv in [(200, '{"x":' * 900 + "1" + "}" * 900, ["whoami"]),
                                   (200, '{"versions": [{"version": "x", "etag": "1-aaaaaaaa"}], "next": null}',
                                    ["restore-version", "a/b", "1"]),
                                   (200, '{"id": "a", "id": "b"}', ["whoami"])]:
            with self.subTest(argv=argv):
                code, out, err, _ = in_process(argv, lambda req, s=status, b=body: (s, {}, b.encode()), self)
                self.assertEqual(code, 5, err)


if __name__ == "__main__":
    unittest.main()

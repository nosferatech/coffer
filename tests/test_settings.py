"""The settings file (design.md §8) and the connection string rule. No database."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from coffer_service import settings  # noqa: E402
from coffer_service.connstr import PasswordInConnectionString, refuse_password  # noqa: E402
from coffer_service.settings import SettingsError, parse  # noqa: E402

GOOD = {"database": "host=localhost dbname=coffer user=coffer", "listen_address": "127.0.0.1",
        "listen_port": 8080, "serves_admin": False}


def with_(**changes):
    doc = dict(GOOD)
    doc.update(changes)
    return doc


class SettingsTest(unittest.TestCase):
    def test_the_required_settings_alone_give_the_design_defaults(self):
        # §5: "A document is at most 256 KiB ... a restore file at most 16 MiB"; "30 writes a minute";
        # "1 GiB by default".
        s = parse(GOOD)
        self.assertEqual((s.database, s.listen_address, s.listen_port, s.serves_admin),
                         (GOOD["database"], "127.0.0.1", 8080, False))
        self.assertEqual(s.max_document_bytes, 256 * 1024)
        self.assertEqual(s.max_restore_bytes, 16 * 1024 * 1024)
        self.assertEqual(s.writes_per_minute, 30)
        self.assertEqual(s.max_database_bytes, 1024 ** 3)
        self.assertEqual(s.max_restore_documents, 10000)               # §6: "at most 10,000 documents"

    def test_every_known_setting_is_accepted(self):
        s = parse(with_(serves_admin=True, max_document_bytes=1024, max_restore_bytes=2048, writes_per_minute=5,
                        max_database_bytes=2 * 1024 ** 2, pool_size=3, max_connections=4, max_restore_documents=7))
        self.assertEqual((s.serves_admin, s.max_document_bytes, s.max_restore_bytes, s.writes_per_minute,
                          s.max_database_bytes, s.pool_size, s.max_connections, s.max_restore_documents),
                         (True, 1024, 2048, 5, 2 * 1024 ** 2, 3, 4, 7))

    def test_an_unknown_key_is_refused(self):
        # §8: "The settings are JSON, and an unknown key is refused".
        for key in ("serve_admin", "Database", "password", "max_document_size", ""):
            with self.subTest(key=key):
                with self.assertRaisesRegex(SettingsError, "unknown setting"):
                    parse(with_(**{key: 1}))

    def test_each_required_setting_is_required(self):
        for key in settings.REQUIRED:
            doc = dict(GOOD)
            del doc[key]
            with self.subTest(key=key):
                with self.assertRaisesRegex(SettingsError, f"{key} is required"):
                    parse(doc)

    def test_serves_admin_must_be_a_boolean(self):
        # §8: "An instance has a setting that says whether it serves admin."
        for value in ("true", "false", 1, 0, None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SettingsError, "serves_admin"):
                    parse(with_(serves_admin=value))
        self.assertTrue(parse(with_(serves_admin=True)).serves_admin)

    def test_numbers_must_be_whole_and_in_range(self):
        for key, value in (("listen_port", 65536), ("listen_port", -1), ("listen_port", "8080"),
                           ("listen_port", 80.0), ("listen_port", True), ("max_document_bytes", 0),
                           ("writes_per_minute", 0), ("pool_size", 0), ("max_connections", 0),
                           ("max_database_bytes", 1024)):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(SettingsError, key):
                    parse(with_(**{key: value}))
        self.assertEqual(parse(with_(listen_port=0)).listen_port, 0)
        self.assertEqual(parse(with_(listen_port=65535)).listen_port, 65535)

    def test_the_other_values_are_checked(self):
        for changes in ({"database": ""}, {"database": 5}, {"listen_address": ""}, {"listen_address": 1},
                        {"listen_address": " 127.0.0.1"}):
            with self.subTest(changes=changes):
                with self.assertRaises(SettingsError):
                    parse(with_(**changes))
        with self.assertRaises(SettingsError):
            parse(["not", "an", "object"])

    def test_a_connection_string_with_a_password_is_refused(self):
        # §8: "the connection string (without a password; the password comes from the login's own password file)"
        for conninfo in ("host=localhost dbname=coffer user=coffer password=not-a-secret",
                         "password=not-a-secret host=localhost", "host=localhost PASSWORD = not-a-secret",
                         "postgresql://coffer:not-a-secret@localhost/coffer", "postgres://coffer:@localhost/coffer",
                         "postgresql://localhost/coffer?user=coffer&password=not-a-secret",
                         # libpq percent-decodes URI query keys, so this is the password keyword too
                         "postgresql://localhost/coffer?%70assword=not-a-secret",
                         "postgresql://localhost/coffer?PASSWORD=not-a-secret",
                         # the password of the client certificate's key is a secret as well
                         "host=localhost dbname=coffer sslpassword=not-a-secret",
                         "postgresql://localhost/coffer?sslmode=verify-full&sslpassword=not-a-secret",
                         "postgresql://localhost/coffer?ssl%70assword=not-a-secret",
                         # libpq starts the next keyword right after a closing quote
                         "user='coffer'password=not-a-secret host=localhost",
                         "user='coffer'sslpassword=not-a-secret host=localhost",
                         # libpq has no fragment: what follows a # is still read
                         "postgresql://localhost/coffer#?password=not-a-secret",
                         "postgresql://localhost#coffer:not-a-secret@db.example.org/coffer"):
            with self.subTest(conninfo=conninfo):
                with self.assertRaises(SettingsError) as caught:
                    parse(with_(database=conninfo))
                self.assertNotIn("not-a-secret", str(caught.exception))
                with self.assertRaises(PasswordInConnectionString):
                    refuse_password(conninfo)

    def test_a_connection_string_without_a_password_passes(self):
        for conninfo in ("host=localhost dbname=coffer user=coffer", "service=coffer",
                         "host=localhost dbname=coffer passfile=/etc/coffer/pgpass",
                         "postgresql://coffer@localhost/coffer", "postgresql://localhost:5432/coffer",
                         "postgresql://coffer@db.example.org:5432,db2.example.org:5432/coffer?sslmode=require",
                         "host=localhost dbname=passwords user=coffer",
                         "postgresql://localhost/coffer?sslmode=require&application_name=password-reset",
                         "postgresql://localhost/passwords?sslcert=/etc/coffer/client.crt",
                         "postgresql://coffer%3Aops@localhost/coffer",
                         "host=localhost dbname=coffer application_name='nightly backup' user='coffer'",
                         "host=localhost options='-c search_path=public' user=coffer"):
            with self.subTest(conninfo=conninfo):
                refuse_password(conninfo)
                self.assertEqual(parse(with_(database=conninfo)).database, conninfo)


class LoadTest(unittest.TestCase):
    def write(self, raw: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        self.addCleanup(os.remove, path)
        return path

    def test_a_good_file_loads(self):
        self.assertEqual(settings.load(self.write(json.dumps(GOOD).encode())), parse(GOOD))

    def test_a_file_that_is_not_json_is_refused(self):
        for raw in (b"", b"{", b"database = x", b"\xff\xfe{}"):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(SettingsError, "not valid JSON"):
                    settings.load(self.write(raw))

    def test_a_key_given_twice_is_refused(self):
        raw = json.dumps(GOOD)[:-1] + ', "serves_admin": true}'
        with self.assertRaisesRegex(SettingsError, "given twice"):
            settings.load(self.write(raw.encode()))

    def test_a_file_over_64_kib_is_refused(self):
        raw = json.dumps(dict(GOOD)).encode()
        padded = raw[:-1] + b" " * (64 * 1024) + b"}"
        with self.assertRaisesRegex(SettingsError, "64 KiB"):
            settings.load(self.write(padded))

    def test_a_missing_file_is_refused(self):
        with self.assertRaisesRegex(SettingsError, "cannot read"):
            settings.load(os.path.join(tempfile.gettempdir(), "coffer-no-such-settings.json"))


if __name__ == "__main__":
    unittest.main()

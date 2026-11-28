"""The tables, the migration runner and the grants (design.md §7)."""
import contextlib
import io
import os
import shutil
import tempfile
import unittest
import uuid

from harness import OWNER, SERVICE, DbTestCase, ROOT, cluster  # noqa: F401  (harness puts ROOT on sys.path)

import psycopg  # noqa: E402

import migrate  # noqa: E402
from coffer_service.psql import SqlError  # noqa: E402

HASH = b"\x01" * 32


class EmptyDatabase(DbTestCase):
    """A database owned by coffer_owner with nothing in it yet (not copied from the migrated template)."""

    def setUp(self):
        self.cluster = cluster()
        self.dbname = "e_" + uuid.uuid4().hex[:16]
        self.cluster.sql("postgres", f"create database {self.dbname} owner {OWNER}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {self.dbname} with (force)")
        self.owner_dsn = self.cluster.dsn(self.dbname, OWNER)
        self.service_dsn = self.cluster.dsn(self.dbname, SERVICE)
        self.super_dsn = self.cluster.dsn(self.dbname, "postgres")

    def copy_migrations(self) -> str:
        d = tempfile.mkdtemp(prefix="coffer-migrations-")
        self.addCleanup(shutil.rmtree, d, True)
        for name in os.listdir(migrate.MIGRATIONS):
            shutil.copy(os.path.join(migrate.MIGRATIONS, name), d)
        return d


class MigrateTest(EmptyDatabase):
    def test_the_migrations_make_the_three_tables_of_section_7(self):
        # §7: collections (path, created_at, dropped_at); tokens (id, token_hash, label, scopes, minted_by,
        # created_at, expires_at, revoked_at); versions (path, version, write_id, body, kind, written_at, token_id,
        # writer).
        self.assertEqual(migrate.migrate(self.owner_dsn), ["0001_tables.sql"])
        columns = {}
        for table, column, kind in self.as_owner(
                "select table_name, column_name, data_type from information_schema.columns "
                "where table_schema = 'public' and table_name in ('collections', 'tokens', 'versions') "
                "order by table_name, ordinal_position"):
            columns.setdefault(table, []).append(f"{column}:{kind}")
        tz = "timestamp with time zone"
        self.assertEqual(columns, {
            "collections": ["path:text", f"created_at:{tz}", f"dropped_at:{tz}"],
            "tokens": ["id:text", "token_hash:bytea", "label:text", "scopes:ARRAY", "minted_by:text",
                       f"created_at:{tz}", f"expires_at:{tz}", f"revoked_at:{tz}"],
            "versions": ["path:text", "version:integer", "write_id:text", "body:jsonb", "kind:text",
                         f"written_at:{tz}", "token_id:text", "writer:text"]})
        # "path, version (together the primary key)"; token_hash unique; no sequence anywhere (ids are random).
        self.assertEqual(self.as_owner(
            "select a.attname from pg_index i join pg_attribute a on a.attrelid = i.indrelid "
            "and a.attnum = any(i.indkey) where i.indrelid = 'versions'::regclass and i.indisprimary "
            "order by a.attnum"), [("path",), ("version",)])
        self.assertEqual(self.as_owner("select count(*) from pg_class where relkind = 'S'"), [(0,)])

    def test_a_second_run_applies_nothing_and_keeps_the_rows(self):
        migrate.migrate(self.owner_dsn)
        self.as_owner("insert into collections (path) values ('games')")
        self.assertEqual(migrate.migrate(self.owner_dsn), [])
        self.assertEqual(self.as_owner("select path from collections"), [("games",)])

    def test_an_applied_file_that_changed_is_refused(self):
        d = self.copy_migrations()
        migrate.migrate(self.owner_dsn, d)
        with open(os.path.join(d, "0001_tables.sql"), "a") as f:
            f.write("\n-- an edit\n")
        with self.assertRaisesRegex(migrate.MigrationError, "has changed"):
            migrate.migrate(self.owner_dsn, d)

    def test_an_applied_file_that_is_missing_is_refused(self):
        d = self.copy_migrations()
        with open(os.path.join(d, "0002_more.sql"), "w") as f:
            f.write("create table more (x int);\n")
        migrate.migrate(self.owner_dsn, d)
        os.remove(os.path.join(d, "0002_more.sql"))
        with self.assertRaisesRegex(migrate.MigrationError, "missing"):
            migrate.migrate(self.owner_dsn, d)

    def test_a_new_file_numbered_below_an_applied_one_is_refused(self):
        d = self.copy_migrations()
        with open(os.path.join(d, "0003_more.sql"), "w") as f:
            f.write("create table more (x int);\n")
        migrate.migrate(self.owner_dsn, d)
        with open(os.path.join(d, "0002_late.sql"), "w") as f:
            f.write("create table late (x int);\n")
        with self.assertRaisesRegex(migrate.MigrationError, "numbered below"):
            migrate.migrate(self.owner_dsn, d)

    def test_a_badly_named_file_is_refused(self):
        d = self.copy_migrations()
        with open(os.path.join(d, "2_more.sql"), "w") as f:
            f.write("select 1;\n")
        with self.assertRaisesRegex(migrate.MigrationError, "NNNN_name.sql"):
            migrate.migrate(self.owner_dsn, d)

    def test_a_failing_file_leaves_nothing_behind(self):
        d = self.copy_migrations()
        migrate.migrate(self.owner_dsn, d)
        with open(os.path.join(d, "0002_bad.sql"), "w") as f:
            f.write("create table half (x int);\nselect no_such_function();\n")
        with self.assertRaises(SqlError):
            migrate.migrate(self.owner_dsn, d)
        self.assertEqual(self.as_owner("select to_regclass('half') is null"), [(True,)])
        self.assertEqual(self.as_owner("select name from schema_migrations"), [("0001_tables.sql",)])

    def test_a_connection_string_with_a_password_is_refused_before_connecting(self):
        # §8: no password in the connection string. The refusal is told apart from a failed connection by its
        # message, and the password is not repeated.
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(migrate.main(["migrate.py", self.owner_dsn + " password=not-a-secret"]), 1)
        self.assertIn("holds a password", err.getvalue())
        self.assertNotIn("not-a-secret", err.getvalue())
        self.assertEqual(self.as_owner("select to_regclass('tokens') is null"), [(True,)])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(migrate.main(["migrate.py", self.owner_dsn]), 0)
        self.assertEqual(self.as_owner("select to_regclass('tokens') is null"), [(False,)])


class TableBackstopTest(DbTestCase):
    """The tables refuse what the service never writes. These are backstops; the service checks first."""

    def token(self, token_id="0123456789abcdef", **over):
        row = {"id": token_id, "token_hash": os.urandom(32), "label": "t", "scopes": ["admin"]}
        row.update(over)
        cols = ", ".join(row)
        self.as_owner(f"insert into tokens ({cols}) values ({', '.join(['%s'] * len(row))})", list(row.values()))

    def test_bad_token_rows_are_refused_and_a_good_one_passes(self):
        for over in ({"id": "short"}, {"id": "0123456789ABCDEF"}, {"token_hash": b"\x01" * 31},
                     {"label": ""}, {"scopes": []}, {"scopes": ["admin", None]}, {"minted_by": "ffffffffffffffff"}):
            with self.subTest(over=over):
                with self.assertRaises(psycopg.Error):
                    self.token(**over)
        self.token()
        with self.assertRaises(psycopg.errors.UniqueViolation):        # token_hash is unique
            self.token("1123456789abcdef", token_hash=self.as_owner("select token_hash from tokens")[0][0])

    def test_bad_version_rows_are_refused_and_good_ones_pass(self):
        base = {"path": "games/sheets/alice", "version": 1, "write_id": "3fa9c2e1", "body": '{"a": 1}',
                "kind": "put", "writer": "w"}

        def insert(**over):
            row = dict(base)
            row.update(over)
            cols = ", ".join(row)
            self.as_owner(f"insert into versions ({cols}) values ({', '.join(['%s'] * len(row))})",
                          list(row.values()))
        for over in ({"path": "games"}, {"path": "Games/x"}, {"path": "games/../x"}, {"version": 0},
                     {"write_id": "XYZ"}, {"kind": "patch"}, {"body": None}, {"body": "[1]"},
                     {"kind": "delete"}, {"token_id": "ffffffffffffffff"}):
            with self.subTest(over=over):
                with self.assertRaises(psycopg.Error):
                    insert(**over)
        insert()
        insert(version=2, kind="delete", body=None)
        with self.assertRaises(psycopg.errors.UniqueViolation):        # (path, version) is the primary key
            insert(version=2)

    def test_bad_collection_paths_are_refused(self):
        for path in ("", "Games", "games/", "/games", "a" * 65, ".x"):
            with self.subTest(path=path):
                with self.assertRaises(psycopg.Error):
                    self.as_owner("insert into collections (path) values (%s)", (path,))
        self.as_owner("insert into collections (path) values ('games/sheets')")


class GrantsTest(DbTestCase):
    """§7: "It gets SELECT and INSERT on the three tables, UPDATE on tokens.revoked_at only and on
    collections.dropped_at only, and no DELETE anywhere." The test database was granted by db/grants.sql."""

    def setUp(self):
        super().setUp()
        self.as_owner("insert into tokens (id, token_hash, label, scopes) values "
                      "('0123456789abcdef', %s, 'owner-made', '{admin}')", (HASH,))
        self.as_owner("insert into collections (path) values ('games')")
        self.as_owner("insert into versions (path, version, write_id, body, kind, token_id, writer) values "
                      "('games/a', 1, '00000000', '{}', 'put', '0123456789abcdef', 'w')")

    def test_the_login_holds_exactly_the_granted_rights(self):
        tables = self.as_owner(
            "select table_name, privilege_type from information_schema.role_table_grants "
            "where grantee = %s order by 1, 2", (SERVICE,))
        self.assertEqual(tables, [("collections", "INSERT"), ("collections", "SELECT"), ("tokens", "INSERT"),
                                  ("tokens", "SELECT"), ("versions", "INSERT"), ("versions", "SELECT")])
        updates = self.as_owner(
            "select table_name, column_name from information_schema.column_privileges "
            "where grantee = %s and privilege_type = 'UPDATE' order by 1, 2", (SERVICE,))
        self.assertEqual(updates, [("collections", "dropped_at"), ("tokens", "revoked_at")])
        self.assertEqual(self.as_owner("select rolsuper, rolcreaterole, rolcreatedb, rolbypassrls from pg_roles "
                                       "where rolname = %s", (SERVICE,)), [(False, False, False, False)])

    def test_the_login_can_add_rows_and_change_the_two_columns(self):
        self.as_service("insert into tokens (id, token_hash, label, scopes, minted_by) values "
                        "('1123456789abcdef', %s, 'minted', '{read:games}', '0123456789abcdef')", (b"\x02" * 32,))
        self.as_service("insert into collections (path) values ('notes')")
        self.as_service("insert into versions (path, version, write_id, body, kind, token_id, writer) values "
                        "('games/a', 2, '11111111', null, 'delete', '1123456789abcdef', 'minted')")
        self.as_service("update tokens set revoked_at = now() where id = '1123456789abcdef'")
        self.as_service("update collections set dropped_at = now() where path = 'notes'")
        self.assertEqual(self.as_service("select count(*) from versions"), [(2,)])
        self.assertEqual(self.as_service("select count(*) from tokens where revoked_at is not null"), [(1,)])

    def test_the_login_cannot_rewrite_history_delete_or_widen_a_token(self):
        # §7: "So even a bug or a stolen token cannot rewrite history or widen a token's scopes."
        refused = [
            "update versions set body = '{\"x\": 1}' where path = 'games/a'",
            "update versions set writer = 'someone else'",
            "update versions set version = 9",
            "delete from versions",
            "truncate versions",
            "delete from tokens",
            "update tokens set scopes = '{admin}'",
            "update tokens set expires_at = null",
            "update tokens set minted_by = null",
            "update tokens set token_hash = '\\x00'",
            "update tokens set revoked_at = null, label = 'x'",
            "delete from collections",
            "update collections set path = 'other'",
            "truncate tokens, collections",
        ]
        for sql in refused:
            with self.subTest(sql=sql):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    self.as_service(sql)
        self.assertEqual(self.as_owner("select body::text, writer from versions"), [("{}", "w")])
        self.assertEqual(self.as_owner("select scopes from tokens"), [(["admin"],)])

    def test_running_the_grants_again_takes_back_an_extra_right(self):
        # "the login holds exactly these grants": the file is safe to run again and leaves nothing extra.
        self.as_owner(f"grant delete on versions to {SERVICE}")
        self.as_owner(f"grant update (scopes) on tokens to {SERVICE}")
        migrate.grant(self.owner_dsn, SERVICE)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.as_service("delete from versions")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.as_service("update tokens set scopes = '{admin}'")
        self.as_service("update tokens set revoked_at = null")

    def test_the_grants_refuse_a_login_with_wider_rights(self):
        # §7: "A deployment must not put the login in a group or role that holds wider rights on these tables."
        self.cluster.sql("postgres", "create role t_wide_group nologin")
        self.cluster.sql("postgres", "create role t_wide_login login")
        self.addCleanup(self.cluster.sql, "postgres", "drop role t_wide_login")
        self.addCleanup(self.cluster.sql, "postgres", "drop role t_wide_group")
        self.addCleanup(self.as_owner, "revoke all on collections, tokens, versions from t_wide_login, t_wide_group")
        migrate.grant(self.owner_dsn, "t_wide_login")                         # alone it is a legitimate login
        self.as_owner("grant delete on versions to t_wide_group")
        self.cluster.sql("postgres", "grant t_wide_group to t_wide_login")
        with self.assertRaisesRegex(SqlError, "holds DELETE on versions"):
            migrate.grant(self.owner_dsn, "t_wide_login")
        self.as_owner("revoke delete on versions from t_wide_group")
        self.as_owner("grant update (body) on versions to public")
        self.addCleanup(self.as_owner, "revoke update (body) on versions from public")
        with self.assertRaisesRegex(SqlError, "can update versions.body"):
            migrate.grant(self.owner_dsn, "t_wide_login")

    def test_the_grants_refuse_a_superuser_the_owner_and_a_missing_login(self):
        for login, message in (("postgres", "superuser"), (OWNER, "owns the tables"),
                               ("no_such_role", "no role named")):
            with self.subTest(login=login):
                with self.assertRaisesRegex(SqlError, message):
                    migrate.grant(self.owner_dsn, login)
        # The owner kept its rights: the refusal changed nothing.
        self.as_owner("delete from versions")

    def test_the_grants_file_without_a_login_fails(self):
        from coffer_service.psql import run
        with open(migrate.GRANTS, encoding="utf-8") as f:
            with self.assertRaises(SqlError):
                run(self.owner_dsn, f.read())


if __name__ == "__main__":
    unittest.main()

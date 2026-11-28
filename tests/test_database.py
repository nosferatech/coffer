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
        self.assertEqual(migrate.migrate(self.owner_dsn), ["0001_tables.sql", "0002_login_check.sql"])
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

    def test_the_tables_go_in_public_even_when_the_owner_has_a_schema_of_its_own(self):
        # migrate.py: "Coffer's tables are in the schema public". The default search_path ("$user", public) would
        # otherwise put them in the owner's own schema.
        self.cluster.sql(self.dbname, f"create schema {OWNER} authorization {OWNER}")
        migrate.migrate(self.owner_dsn)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens') is not null, "
                                       f"to_regclass('{OWNER}.tokens') is null"), [(True, True)])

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
        with open(os.path.join(d, "0902_more.sql"), "w") as f:
            f.write("create table more (x int);\n")
        migrate.migrate(self.owner_dsn, d)
        os.remove(os.path.join(d, "0902_more.sql"))
        with self.assertRaisesRegex(migrate.MigrationError, "missing"):
            migrate.migrate(self.owner_dsn, d)

    def test_a_new_file_numbered_below_an_applied_one_is_refused(self):
        d = self.copy_migrations()
        with open(os.path.join(d, "0903_more.sql"), "w") as f:
            f.write("create table more (x int);\n")
        migrate.migrate(self.owner_dsn, d)
        with open(os.path.join(d, "0901_late.sql"), "w") as f:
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
        with open(os.path.join(d, "0902_bad.sql"), "w") as f:
            f.write("create table half (x int);\nselect no_such_function();\n")
        with self.assertRaises(SqlError):
            migrate.migrate(self.owner_dsn, d)
        self.assertEqual(self.as_owner("select to_regclass('half') is null"), [(True,)])
        self.assertEqual(self.as_owner("select name from schema_migrations order by name"),
                         [("0001_tables.sql",), ("0002_login_check.sql",)])

    def test_a_second_runner_that_read_the_bookkeeping_too_early_applies_nothing(self):
        # The promise of migrate.py: two runners at once cannot both apply a file. The race is scripted: the
        # second runner read schema_migrations before the first recorded 0902, so it applies 0902 again.
        d = self.copy_migrations()
        with open(os.path.join(d, "0902_seed.sql"), "w") as f:
            f.write("create table if not exists seeds (n int);\ninsert into seeds values (1);\n")
        migrate.migrate(self.owner_dsn, d)
        stale = {name: digest for name, digest in migrate.applied(self.owner_dsn).items() if name != "0902_seed.sql"}
        real = migrate.applied
        migrate.applied = lambda conninfo: stale
        try:
            with self.assertRaisesRegex(SqlError, "schema_migrations_pkey"):
                migrate.migrate(self.owner_dsn, d)
        finally:
            migrate.applied = real
        self.assertEqual(self.as_owner("select count(*) from seeds"), [(1,)])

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
                     {"write_id": "XYZ"}, {"write_id": "3fa9c2e"}, {"write_id": "3fa9c2e1a"},
                     {"write_id": "3FA9C2E1"}, {"kind": "patch"}, {"body": None}, {"body": "[1]"},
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

    def test_the_grants_refuse_a_login_with_wider_rights_from_public(self):
        # §7: the login holds exactly these rights; a right every role gets through PUBLIC counts too.
        for grant, message in (("delete", "holds DELETE on versions"), ("truncate", "holds TRUNCATE on versions"),
                               ("trigger", "holds TRIGGER on versions"),
                               ("references", "holds REFERENCES on versions"),
                               ("update (body)", "can update versions.body")):
            with self.subTest(grant=grant):
                self.as_owner(f"grant {grant} on versions to public")
                try:
                    with self.assertRaisesRegex(SqlError, message):
                        migrate.grant(self.owner_dsn, SERVICE)
                finally:
                    self.as_owner(f"revoke {grant} on versions from public")
                migrate.grant(self.owner_dsn, SERVICE)                    # without it, the same login passes

    def test_the_grants_refuse_a_superuser_the_owner_and_a_missing_login(self):
        for login, message in (("postgres", "superuser"), (OWNER, "owns the database"),
                               ("no_such_role", "does not exist")):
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



class GrantsRefuseTest(DbTestCase):
    """§7: "A deployment must not put the login in a group or role that holds wider rights on these tables." The
    grants refuse a login that could reach wider rights by any route: owning the tables, the database or the schema,
    being a member of any role (with or without inheriting, since a member may SET ROLE), or creating roles."""

    def role(self, options: str = "login") -> str:
        name = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {name} {options}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {name}")
        self.addCleanup(self.cluster.sql, self.dbname,
                        f"revoke all on collections, tokens, versions from {name}; "
                        f"revoke all on schema public from {name}; revoke all on database {self.dbname} from {name}")
        return name

    def assertRefused(self, dsn: str, login: str, message: str) -> None:
        with self.assertRaisesRegex(SqlError, message):
            migrate.grant(dsn, login)
        migrate.grant(dsn, SERVICE)            # a plain login is still accepted in the same database

    def test_the_owner_of_the_database_is_refused(self):
        # Through pg_database_owner it owns the schema public, so it could drop the tables, whoever made them.
        login = self.role()
        dbname = "d_" + uuid.uuid4().hex[:12]
        self.cluster.sql("postgres", f"create database {dbname} owner {login}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {dbname} with (force)")
        dsn = self.cluster.dsn(dbname, "postgres")
        migrate.migrate(dsn)                   # a superuser ran the migrations, so the login owns no table
        self.assertRefused(dsn, login, "owns the database")

    def test_the_owner_of_the_schema_is_refused(self):
        login = self.role()
        self.cluster.sql(self.dbname, f"alter schema public owner to {login}")
        self.addCleanup(self.cluster.sql, self.dbname, "alter schema public owner to pg_database_owner")
        self.assertRefused(self.owner_dsn, login, "owns the schema")

    def test_the_owner_of_a_table_is_refused(self):
        login = self.role()
        self.cluster.sql(self.dbname, f"alter table versions owner to {login}")
        self.addCleanup(self.cluster.sql, self.dbname, f"alter table versions owner to {OWNER}")
        self.assertRefused(self.super_dsn, login, "owns the table versions")

    def test_a_member_of_the_owner_that_does_not_inherit_is_refused(self):
        # It holds none of the owner's rights itself, but `set role coffer_owner` gives them all.
        login = self.role()
        self.cluster.sql("postgres", f"grant {OWNER} to {login} with inherit false")
        self.assertRefused(self.owner_dsn, login, "is a member of")

    def test_a_noinherit_member_of_a_group_holding_delete_is_refused(self):
        group = self.role("nologin")
        login = self.role("login noinherit")
        self.as_owner(f"grant delete on versions to {group}")
        self.cluster.sql("postgres", f"grant {group} to {login}")
        self.assertRefused(self.owner_dsn, login, "is a member of")

    def test_a_member_of_a_predefined_role_is_refused(self):
        login = self.role()
        self.cluster.sql("postgres", f"grant pg_write_all_data to {login}")
        self.assertRefused(self.owner_dsn, login, "is a member of")

    def test_a_login_with_role_attributes_beyond_login_is_refused(self):
        for attribute, message in (("createdb", "CREATEDB"), ("replication", "REPLICATION"),
                                   ("bypassrls", "BYPASSRLS")):
            with self.subTest(attribute=attribute):
                self.assertRefused(self.owner_dsn, self.role(f"login {attribute}"), message)

    def test_a_login_that_can_create_in_the_schema_is_refused(self):
        # It could plant a function an owner's unqualified call would prefer (the CVE-2018-1058 pattern).
        login = self.role()
        self.as_owner(f"grant create on schema public to {login}")
        self.assertRefused(self.owner_dsn, login, "can create objects in the schema public")

    def test_create_in_the_schema_through_public_is_refused(self):
        self.as_owner("grant create on schema public to public")
        try:
            with self.assertRaisesRegex(SqlError, "can create objects in the schema public"):
                migrate.grant(self.owner_dsn, SERVICE)
        finally:
            self.as_owner("revoke create on schema public from public")
        migrate.grant(self.owner_dsn, SERVICE)

    def test_a_login_that_can_create_schemas_is_refused(self):
        # It could make a schema of its own name, which the default search_path ("$user", public) reads first.
        login = self.role()
        self.as_owner(f"grant create on database {self.dbname} to {login}")
        self.assertRefused(self.owner_dsn, login, "can create schemas")

    def test_a_schema_named_like_the_login_is_refused(self):
        login = self.role()
        self.cluster.sql(self.dbname, f"create schema {login}")
        self.addCleanup(self.cluster.sql, self.dbname, f"drop schema {login} cascade")
        self.assertRefused(self.owner_dsn, login, "a schema named like it")

    def test_the_owner_of_the_check_function_is_refused(self):
        login = self.role()
        self.cluster.sql(self.dbname, f"alter function public.coffer_login_problems(name) owner to {login}")
        self.addCleanup(self.cluster.sql, self.dbname,
                        f"alter function public.coffer_login_problems(name) owner to {OWNER}")
        self.assertRefused(self.super_dsn, login, "owns the function coffer_login_problems")

    def test_the_check_reports_a_right_the_login_lacks(self):
        # The service checks itself at start (design.md §8); a login missing a right of §7 cannot work either.
        self.as_owner(f"revoke select on tokens from {SERVICE}")
        self.as_owner(f"revoke update (revoked_at) on tokens from {SERVICE}")
        problems = [r[0] for r in self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,))]
        self.assertEqual(problems, ["it lacks SELECT on tokens", "it lacks UPDATE on tokens.revoked_at"])
        migrate.grant(self.owner_dsn, SERVICE)
        self.assertEqual(self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,)), [])

    def test_a_login_that_can_create_roles_is_refused(self):
        login = self.role("login createrole")
        self.assertRefused(self.owner_dsn, login, "can create roles")


if __name__ == "__main__":
    unittest.main()

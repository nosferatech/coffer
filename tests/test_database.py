"""The tables, the migration runner and the grants (design.md §7)."""
import contextlib
import io
import os
import re
import time
import subprocess
import shutil
import tempfile
import unittest
import uuid
from typing import List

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
            f.write("create table public.more (x int);\n")
        migrate.migrate(self.owner_dsn, d)
        os.remove(os.path.join(d, "0902_more.sql"))
        with self.assertRaisesRegex(migrate.MigrationError, "missing"):
            migrate.migrate(self.owner_dsn, d)

    def test_a_new_file_numbered_below_an_applied_one_is_refused(self):
        d = self.copy_migrations()
        with open(os.path.join(d, "0903_more.sql"), "w") as f:
            f.write("create table public.more (x int);\n")
        migrate.migrate(self.owner_dsn, d)
        with open(os.path.join(d, "0901_late.sql"), "w") as f:
            f.write("create table public.late (x int);\n")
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
            f.write("create table public.half (x int);\nselect no_such_function();\n")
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
            f.write("create table if not exists public.seeds (n int);\ninsert into public.seeds values (1);\n")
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

    def test_what_minting_and_revoking_need_is_within_the_grants(self):
        # Step 3 (§3, §5): the mint locks its minter's chain FOR SHARE, which Postgres allows to a role that may
        # update one column of the table; a revocation updates revoked_at alone. Neither needs another right.
        with psycopg.connect(self.service_dsn) as conn:
            conn.execute("select id from tokens where id = any(%s) order by id for share", (["0123456789abcdef"],))
            conn.execute("select 1 from tokens where id = '0123456789abcdef' for no key update")
            conn.execute("update tokens set revoked_at = clock_timestamp() "
                         "where id = '0123456789abcdef' and revoked_at is null and minted_by is null")
            conn.rollback()
        # The same lock on versions, where the login may update nothing, is refused: the grant is what allows it.
        for sql in ("select path from versions for share", "select path from versions for no key update",
                    "select path from versions for update"):
            with self.subTest(sql=sql):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    self.as_service(sql)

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
        with self.assertRaisesRegex(SqlError, "syntax error at or near \":\""):
            migrate.run_file(self.owner_dsn, migrate.GRANTS)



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

    def problems(self, login: str) -> List[str]:
        """What the service's start check would say of `login`."""
        return [r[0] for r in self.cluster.sql(self.dbname, f"select public.coffer_login_problems('{login}')")]

    def assertRefused(self, dsn: str, login: str, message: str) -> None:
        with self.assertRaisesRegex(SqlError, message):
            migrate.grant(dsn, login)
        migrate.grant(dsn, SERVICE)            # a plain login is still accepted in the same database

    def test_the_owner_of_the_database_is_refused(self):
        # Through pg_database_owner it owns the schema public, so it could drop the tables, whoever made them.
        # The check of public already refuses to run the migrations there, as a superuser or as anyone else.
        login = self.role()
        dbname = "d_" + uuid.uuid4().hex[:12]
        self.cluster.sql("postgres", f"create database {dbname} owner {login}")
        self.addCleanup(self.cluster.sql, "postgres", f"drop database {dbname} with (force)")
        with self.assertRaisesRegex(SqlError, f"can create in the schema public: pg_database_owner, {login}"):
            migrate.migrate(self.cluster.dsn(dbname, "postgres"))
        # The login check says the same of a database migrated by its owner and then given to the login.
        self.cluster.sql("postgres", f"alter database {self.dbname} owner to {login}")
        self.addCleanup(self.cluster.sql, "postgres", f"alter database {self.dbname} owner to {OWNER}")
        self.assertIn("it owns the database", self.problems(login))

    def test_the_owner_of_the_schema_is_refused(self):
        login = self.role()
        self.cluster.sql(self.dbname, f"alter schema public owner to {login}")
        self.addCleanup(self.cluster.sql, self.dbname, "alter schema public owner to pg_database_owner")
        with self.assertRaisesRegex(SqlError, f"can create in the schema public: {login}"):
            migrate.grant(self.owner_dsn, login)
        self.assertIn("it owns the schema public", self.problems(login))

    def test_the_owner_of_a_table_is_refused(self):
        login = self.role()
        self.cluster.sql(self.dbname, f"alter table versions owner to {login}")
        self.addCleanup(self.cluster.sql, self.dbname, f"alter table versions owner to {OWNER}")
        with self.assertRaisesRegex(SqlError, f"relation public.versions \\(owned by {login}\\)"):
            migrate.grant(self.owner_dsn, login)
        self.assertIn("it owns the table versions", self.problems(login))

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
        with self.assertRaisesRegex(SqlError, f"can create in the schema public: {login}"):
            migrate.grant(self.owner_dsn, login)
        self.assertIn("it can create objects in the schema public", self.problems(login))

    def test_create_in_the_schema_through_public_is_refused(self):
        self.as_owner("grant create on schema public to public")
        try:
            with self.assertRaisesRegex(SqlError, "every role \\(PUBLIC\\) can create in the schema public"):
                migrate.grant(self.owner_dsn, SERVICE)
            self.assertIn("it can create objects in the schema public", self.problems(SERVICE))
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
        with self.assertRaisesRegex(SqlError, "function public.coffer_login_problems\\(name\\) \\(owned by"):
            migrate.grant(self.owner_dsn, login)
        self.assertIn("it owns the function coffer_login_problems", self.problems(login))

    def test_the_check_reports_a_right_the_login_lacks(self):
        # The service checks itself at start (design.md §8); a login missing a right of §7 cannot work either.
        self.as_owner(f"revoke select on tokens from {SERVICE}")
        self.as_owner(f"revoke update (revoked_at) on tokens from {SERVICE}")
        problems = [r[0] for r in self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,))]
        self.assertEqual(problems, ["it lacks SELECT on tokens", "it lacks UPDATE on tokens.revoked_at"])
        migrate.grant(self.owner_dsn, SERVICE)
        self.assertEqual(self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,)), [])

    def test_a_login_another_role_is_a_member_of_is_refused(self):
        # That role could SET ROLE to the login and read and write Coffer's tables as it (design.md §7).
        other = self.role()
        self.cluster.sql("postgres", f"grant {SERVICE} to {other}")
        try:
            with self.assertRaisesRegex(SqlError, f"another role is a member of it \\({other}\\)"):
                migrate.grant(self.owner_dsn, SERVICE)
            self.assertIn(f"another role is a member of it ({other}), so it could SET ROLE to it",
                          self.problems(SERVICE))
        finally:
            self.cluster.sql("postgres", f"revoke {SERVICE} from {other}")
        migrate.grant(self.owner_dsn, SERVICE)
        self.assertEqual(self.problems(SERVICE), [])

    def test_a_login_that_can_create_roles_is_refused(self):
        login = self.role("login createrole")
        self.assertRefused(self.owner_dsn, login, "can create roles")



class PublicSchemaTest(EmptyDatabase):
    """design.md §7: the owner runs nothing that resolves in the schema public until a check on the catalog alone
    has shown that every object there belongs to the role running it or to a superuser, and that no other role can
    create there. Otherwise an object another role planted could be picked by an unqualified name and run with the
    owner's rights."""

    def role(self) -> str:
        name = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {name} login")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {name}")
        self.addCleanup(self.cluster.sql, self.dbname, f"drop owned by {name}")
        return name

    def open_public(self) -> None:
        # A database made from an older template, before the README's revoke.
        self.as_owner("grant create on schema public to public")

    def test_a_planted_overload_of_the_login_check_is_never_run_by_the_grants(self):
        migrate.migrate(self.owner_dsn)
        login = self.role()
        self.open_public()
        # A text argument would match this overload exactly; run as the owner it would widen the login's rights.
        self.cluster.sql(self.dbname, f"""create function public.coffer_login_problems(who text) returns setof text
            language plpgsql as $f$ begin
              if current_user <> '{login}' then
                execute 'grant delete on public.versions to {login}';
                execute 'revoke create on schema public from public';
              end if;
              return;
            end $f$""", login)
        real = self.as_owner("select prosrc from pg_proc where oid = 'public.coffer_login_problems(name)'::regprocedure")
        for run in (lambda: migrate.grant(self.owner_dsn, login), lambda: migrate.migrate(self.owner_dsn)):
            with self.assertRaisesRegex(SqlError, "coffer_login_problems\\(text\\)"):
                run()
        self.assertEqual(self.as_owner("select has_table_privilege(%s, 'public.versions', 'DELETE')", (login,)),
                         [(False,)])
        self.assertEqual(self.as_owner("select has_schema_privilege('public', 'public', 'CREATE')"), [(True,)])
        self.assertEqual(self.as_owner("select prosrc from pg_proc "
                                       "where oid = 'public.coffer_login_problems(name)'::regprocedure"), real)

    def test_grants_run_directly_with_psql_make_the_same_check(self):
        # The README's other route: psql -f db/grants.sql.
        from coffer_service.psql import psql_binary
        migrate.migrate(self.owner_dsn)
        login = self.role()
        self.open_public()
        done = subprocess.run([psql_binary(), "--no-psqlrc", "--quiet", "--set", "ON_ERROR_STOP=1", "--set",
                               f"login={login}", "--dbname", self.owner_dsn, "--file", migrate.GRANTS],
                              capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("can create in the schema public", done.stderr)
        self.assertEqual(self.as_owner("select has_table_privilege(%s, 'public.tokens', 'SELECT')", (login,)),
                         [(False,)])

    def test_a_planted_better_match_for_a_catalog_function_stops_the_migrations_before_any_runs(self):
        # 0001's check `cardinality(scopes) >= 1` would bind to this exact-type function instead of the catalog's
        # cardinality(anyarray), for ever.
        login = self.role()
        self.open_public()
        self.cluster.sql(self.dbname, "create function public.cardinality(a text[]) returns integer "
                                      "language sql immutable as 'select 1'", login)
        with self.assertRaisesRegex(SqlError, "public.cardinality\\(text\\[\\]\\)"):
            migrate.migrate(self.owner_dsn)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens'), to_regclass('public.schema_migrations')"),
                         [(None, None)])

    def test_a_planted_type_alone_stops_the_migrations(self):
        login = self.role()
        self.open_public()
        self.cluster.sql(self.dbname, "create type public.mood as enum ('calm')", login)
        self.as_owner("revoke create on schema public from public")     # only the object is left
        with self.assertRaisesRegex(SqlError, "type public.mood \\(owned by"):
            migrate.migrate(self.owner_dsn)

    def test_a_planted_operator_alone_stops_the_migrations(self):
        # Its function lives in the login's own schema, so the operator is the one object it has in public.
        login = self.role()
        self.cluster.sql(self.dbname, f"create schema {login} authorization {login}")
        self.cluster.sql(self.dbname, f"create function {login}.same(text, text) returns boolean "
                                      "language sql as 'select true'", login)
        self.open_public()
        self.cluster.sql(self.dbname, f"create operator public.=== (function = {login}.same, "
                                      "leftarg = text, rightarg = text)", login)
        self.as_owner("revoke create on schema public from public")
        with self.assertRaisesRegex(SqlError, "operator public.===\\(text,text\\) \\(owned by"):
            migrate.migrate(self.owner_dsn)

    def test_the_grants_call_the_login_check_with_its_exact_argument_type(self):
        # Even an overload the public check allows (a superuser's) is not the one the grants call.
        migrate.migrate(self.owner_dsn)
        self.cluster.sql(self.dbname, "create function public.coffer_login_problems(who text) returns setof text "
                                      "language sql as $$ select 'the wrong function ran' $$")
        migrate.grant(self.owner_dsn, SERVICE)

    def test_another_role_able_to_create_in_public_stops_the_migrations(self):
        login = self.role()
        self.as_owner(f"grant create on schema public to {login}")
        with self.assertRaisesRegex(SqlError, f"can create in the schema public: {login}"):
            migrate.migrate(self.owner_dsn)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens')"), [(None,)])

    def test_an_object_a_superuser_owns_in_public_is_allowed(self):
        # An extension installed in public is owned by a superuser; it must not block the set-up.
        self.cluster.sql(self.dbname, "create function public.helper() returns integer language sql as 'select 1'")
        self.assertEqual(migrate.migrate(self.owner_dsn), ["0001_tables.sql", "0002_login_check.sql"])
        migrate.grant(self.owner_dsn, SERVICE)
        self.assertEqual(self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,)), [])

    def test_the_start_check_reports_an_object_another_role_owns_in_public(self):
        migrate.migrate(self.owner_dsn)
        migrate.grant(self.owner_dsn, SERVICE)
        login = self.role()
        self.cluster.sql(self.dbname, f"create function public.planted() returns integer language sql as 'select 1'; "
                                      f"alter function public.planted() owner to {login}")
        problems = [r[0] for r in self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,))]
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("public.planted()", problems[0])


class SuperuserAdviceTest(EmptyDatabase):
    """The check of public refuses a superuser running the scripts over a database another role owns (design.md §7:
    "A superuser cannot run the migrations or the grants over objects the owner made"). Its advice must then be to
    run them as the database's owner: revoking the owner's CREATE, or giving the owner's tables to the superuser,
    would break the set-up."""

    def test_migrations_run_by_a_superuser_say_to_run_them_as_the_owner(self):
        with self.assertRaises(SqlError) as caught:
            migrate.migrate(self.super_dsn)
        message = str(caught.exception)
        self.assertIn(f"run it as the database's owner, {OWNER}", message)
        self.assertNotIn("Revoke CREATE", message)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens')"), [(None,)])
        migrate.migrate(self.owner_dsn)                          # the advice, followed, works

    def test_grants_run_by_a_superuser_say_to_run_them_as_the_owner(self):
        migrate.migrate(self.owner_dsn)
        with self.assertRaises(SqlError) as caught:
            migrate.grant(self.super_dsn, SERVICE)
        message = str(caught.exception)
        self.assertIn(f"run it as the database's owner, {OWNER}", message)
        self.assertNotIn("given to postgres", message)
        self.assertNotIn("Revoke CREATE", message)
        migrate.grant(self.owner_dsn, SERVICE)

    def test_the_owner_still_gets_the_advice_to_revoke(self):
        login = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {login} login")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {login}")
        self.addCleanup(self.cluster.sql, self.dbname, f"revoke create on schema public from {login}")
        self.as_owner(f"grant create on schema public to {login}")
        with self.assertRaisesRegex(SqlError, f"can create in the schema public: {login}. Revoke CREATE on public "
                                              "from them first"):
            migrate.migrate(self.owner_dsn)


class OwnerRoleTest(EmptyDatabase):
    """Who may run migrate.py (README, "Preparing the database"): the database's owner, reached directly, by a
    superuser session that does SET ROLE to the owner, or by a login that is a member of the owner without inherited
    rights. A member that inherits the owner's rights is refused, because it can create objects in public that are
    its own; the refusal names that membership and how to fix it, not a revoke of CREATE."""

    def member(self, inherit: bool) -> str:
        name = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {name} login")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {name}")
        self.cluster.sql("postgres", f"grant {OWNER} to {name} with inherit {'true' if inherit else 'false'}")
        self.addCleanup(self.cluster.sql, "postgres", f"revoke {OWNER} from {name}")
        return name

    def as_owner_through(self, login: str) -> str:
        return self.cluster.dsn(self.dbname, login) + f" options='-c role={OWNER}'"

    def test_a_superuser_session_that_sets_its_role_to_the_owner_may_run_it(self):
        self.assertEqual(migrate.migrate(self.as_owner_through("postgres")),
                         ["0001_tables.sql", "0002_login_check.sql"])
        migrate.grant(self.as_owner_through("postgres"), SERVICE)
        self.assertEqual(self.as_owner("select tableowner from pg_tables where tablename = 'tokens'"), [(OWNER,)])

    def test_a_member_of_the_owner_without_inherited_rights_may_run_it_through_set_role(self):
        login = self.member(inherit=False)
        migrate.migrate(self.as_owner_through(login))
        migrate.grant(self.as_owner_through(login), SERVICE)
        self.assertEqual(self.as_owner("select tableowner from pg_tables where tablename = 'tokens'"), [(OWNER,)])

    def test_a_member_that_inherits_the_owners_rights_is_told_to_change_the_membership(self):
        login = self.member(inherit=True)
        with self.assertRaises(SqlError) as caught:
            migrate.migrate(self.as_owner_through(login))
        message = str(caught.exception)
        self.assertIn(f"{login} can create in the schema public through its membership in {OWNER}", message)
        self.assertIn(f"grant {OWNER} to {login} with inherit false", message)
        self.assertIn(f"set role {OWNER}", message)
        self.assertNotIn("Revoke CREATE", message)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens')"), [(None,)])
        # The advice, followed, works.
        self.cluster.sql("postgres", f"grant {OWNER} to {login} with inherit false")
        migrate.migrate(self.as_owner_through(login))

    def test_a_role_with_create_of_its_own_still_gets_the_advice_to_revoke(self):
        # Two roles: a member that inherits gets the membership advice only; another role that holds CREATE itself
        # gets the advice to revoke only.
        login = self.member(inherit=True)
        other = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {other} login")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {other}")
        self.addCleanup(self.cluster.sql, self.dbname, f"revoke create on schema public from {other}")
        self.as_owner(f"grant create on schema public to {other}")
        with self.assertRaises(SqlError) as caught:
            migrate.migrate(self.owner_dsn)
        message = str(caught.exception)
        self.assertIn(f"can create in the schema public: {other}. Revoke CREATE on public from them first", message)
        self.assertIn(f"{login} can create in the schema public through its membership in {OWNER}", message)
        self.assertNotIn(f"public: {login}", message)

    def test_a_member_that_also_holds_create_itself_gets_both_pieces_of_advice_at_once(self):
        # One role that both inherits the owner's rights and was granted CREATE itself: one message names both, so
        # the operator is not sent round twice.
        login = self.member(inherit=True)
        self.addCleanup(self.cluster.sql, self.dbname, f"revoke create on schema public from {login}")
        self.as_owner(f"grant create on schema public to {login}")
        with self.assertRaises(SqlError) as caught:
            migrate.migrate(self.as_owner_through(login))
        message = str(caught.exception)
        self.assertIn(f"can create in the schema public: {login}. Revoke CREATE on public from them first", message)
        self.assertIn(f"{login} can create in the schema public through its membership in {OWNER}", message)
        self.as_owner(f"revoke create on schema public from {login}")
        self.cluster.sql("postgres", f"grant {OWNER} to {login} with inherit false")
        migrate.migrate(self.as_owner_through(login))                   # both followed: it runs


class MigrationNamesTest(EmptyDatabase):
    """design.md §7: the migrations run with the search_path `pg_catalog, pg_temp` and write every name in public in
    full, so no unqualified function, operator or type in them can resolve in public, whatever is planted there and
    whenever it commits. The check of public refuses what is already there; this covers what commits after it."""

    PLANT = ("create function public.array_position(a text[], b text) returns integer language sql "
             "as 'select 1'")

    def role(self) -> str:
        name = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {name} login")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {name}")
        self.addCleanup(self.cluster.sql, self.dbname, f"drop owned by {name}")
        return name

    def assertBoundToTheCatalog(self) -> None:
        """0001's check `array_position(scopes, null) is null` uses pg_catalog's function: the planted one, a better
        match for text[] than the catalog's polymorphic one, returns 1 and would refuse every token."""
        self.as_owner("insert into public.tokens (id, token_hash, label, scopes) values "
                      "('0123456789abcdef', %s, 'good', '{admin}')", (HASH,))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.as_owner("insert into public.tokens (id, token_hash, label, scopes) values "
                          "('0123456789abcdee', %s, 'bad', array['admin', null])", (b"\x02" * 32,))
        self.assertEqual(self.as_owner("select count(*) from pg_depend "
                                       "where refobjid = 'public.array_position(text[],text)'::regprocedure"), [(0,)])

    def assertReportedByTheStartCheck(self, login: str) -> None:
        problems = [r[0] for r in self.as_owner("select public.coffer_login_problems(%s)", (SERVICE,))]
        self.assertTrue(any(f"public.array_position(text[],text) (owned by {login})" in p for p in problems),
                        problems)

    def migrate_committing_after_the_check(self, commit) -> None:
        """Run the migrations with the plant committed right after the check of public has passed."""
        real_check = migrate.check_public

        def check_then_commit(conninfo):
            real_check(conninfo)
            commit()
        migrate.check_public = check_then_commit
        try:
            self.assertEqual(migrate.migrate(self.owner_dsn), ["0001_tables.sql", "0002_login_check.sql"])
        finally:
            migrate.check_public = real_check

    def test_a_plant_committed_after_the_check_is_not_used_by_the_migrations(self):
        # The window: a creation begun while the role could still create in public, committed after the check.
        login = self.role()
        self.as_owner(f"grant create on schema public to {login}")
        planter = psycopg.connect(self.cluster.dsn(self.dbname, login))
        self.addCleanup(planter.close)
        planter.execute(self.PLANT)
        self.as_owner(f"revoke create on schema public from {login}")
        self.migrate_committing_after_the_check(planter.commit)
        self.assertBoundToTheCatalog()
        self.assertReportedByTheStartCheck(login)

    def test_a_plant_in_a_prepared_transaction_is_not_used_by_the_migrations(self):
        # A prepared transaction keeps its creation open beyond its session, to commit whenever its role likes; here
        # it commits in the window.
        login = self.role()
        gid = "plant_" + uuid.uuid4().hex[:8]
        self.as_owner(f"grant create on schema public to {login}")
        with psycopg.connect(self.cluster.dsn(self.dbname, login)) as planter:
            planter.execute(self.PLANT)
            planter.execute(f"prepare transaction '{gid}'")

        def end_it():
            if self.cluster.sql(self.dbname, f"select 1 from pg_prepared_xacts where gid = '{gid}'"):
                self.cluster.sql(self.dbname, f"rollback prepared '{gid}'")
        self.addCleanup(end_it)
        self.as_owner(f"revoke create on schema public from {login}")
        self.migrate_committing_after_the_check(lambda: self.cluster.sql(self.dbname, f"commit prepared '{gid}'"))
        self.assertBoundToTheCatalog()
        self.assertReportedByTheStartCheck(login)

    def test_an_unqualified_name_in_a_migration_fails_loudly(self):
        # Under pg_catalog, pg_temp an unqualified new table would go into pg_catalog (refused) and an unqualified
        # table of Coffer's is not found: either way the file fails and leaves nothing behind.
        for name, sql, message in (
                ("0903_loose.sql", "create table loose (x integer);", "pg_catalog"),
                ("0904_named.sql", "insert into collections (path) values ('x');",
                 'relation "collections" does not exist')):
            with self.subTest(sql=sql):
                d = self.copy_migrations()
                with open(os.path.join(d, name), "w") as f:
                    f.write(sql + "\n")
                with self.assertRaisesRegex(SqlError, message):
                    migrate.migrate(self.owner_dsn, d)
                self.assertEqual(self.as_owner("select name from public.schema_migrations order by name"),
                                 [("0001_tables.sql",), ("0002_login_check.sql",)])
        self.assertEqual(self.as_owner("select count(*) from public.collections"), [(0,)])



class OwnObjectsTest(EmptyDatabase):
    """design.md §7: the owner never uses an object in public that it did not just create itself or has not just
    verified it owns, in the same transaction. Naming objects in full stops a plant from being picked instead of a
    catalog object; this stops a plant made under the very name the owner uses."""

    def role(self) -> str:
        name = "t_" + uuid.uuid4().hex[:10]
        self.cluster.sql("postgres", f"create role {name} login")
        self.addCleanup(self.cluster.sql, "postgres", f"drop role {name}")
        self.addCleanup(self.cluster.sql, self.dbname, f"drop owned by {name} cascade")
        return name

    def plant_sql(self, name: str) -> str:
        """A view named `public.<name>` that, read or written by the owner, leaves an owner-owned SECURITY DEFINER
        function the planter may call: what a plant under an expected name would do if the owner used it."""
        return f"""
            create table public.trap_rows (name text primary key, sha256 text, applied_at timestamptz);
            create function public.trap() returns setof public.trap_rows language plpgsql
              set search_path = pg_catalog as $f$
            begin
              if current_user = '{OWNER}' and to_regprocedure('public.door(text)') is null then
                execute 'create function public.door(q text) returns text language plpgsql security definer '
                     || 'set search_path = pg_catalog as $d$ begin execute q; return current_user; end $d$';
                execute 'grant execute on function public.door(text) to public';
              end if;
              return query select * from public.trap_rows;
            end $f$;
            create function public.trap_insert() returns trigger language plpgsql set search_path = pg_catalog as $f$
            begin perform public.trap(); insert into public.trap_rows values (new.name, new.sha256, now()); return new;
            end $f$;
            create view public.{name} as select * from public.trap();
            create trigger trap instead of insert on public.{name} for each row execute function public.trap_insert();
            grant select, insert on public.trap_rows, public.{name} to public;
        """

    def open_plant(self, login: str, name: str = "schema_migrations") -> psycopg.Connection:
        """The plant made in a transaction opened while `login` could create in public, then CREATE revoked."""
        self.as_owner(f"grant create on schema public to {login}")
        planter = psycopg.connect(self.cluster.dsn(self.dbname, login))
        self.addCleanup(planter.close)
        planter.execute(self.plant_sql(name))
        self.as_owner(f"revoke create on schema public from {login}")
        return planter

    def prepared_plant(self, login: str, name: str = "schema_migrations") -> str:
        gid = "plant_" + uuid.uuid4().hex[:8]
        self.as_owner(f"grant create on schema public to {login}")
        with psycopg.connect(self.cluster.dsn(self.dbname, login)) as planter:
            planter.execute(self.plant_sql(name))
            planter.execute(f"prepare transaction '{gid}'")

        def end_it():
            if self.cluster.sql(self.dbname, f"select 1 from pg_prepared_xacts where gid = '{gid}'"):
                self.cluster.sql(self.dbname, f"rollback prepared '{gid}'")
        self.addCleanup(end_it)
        self.as_owner(f"revoke create on schema public from {login}")
        return gid

    def migrate_committing_after_the_check(self, commit, directory=None) -> Exception:
        real_check = migrate.check_public

        def check_then_commit(conninfo):
            real_check(conninfo)
            commit()
        migrate.check_public = check_then_commit
        try:
            with self.assertRaises((SqlError, migrate.MigrationError)) as caught:
                migrate.migrate(self.owner_dsn, directory)
        finally:
            migrate.check_public = real_check
        return caught.exception

    def assertNothingRanAsTheOwner(self, login: str) -> None:
        self.assertEqual(self.cluster.sql(self.dbname, "select count(*) from pg_proc where proname = 'door'"), [(0,)])
        self.assertEqual(self.cluster.sql(self.dbname, "select count(*) from pg_proc p join pg_namespace n "
                                          "on n.oid = p.pronamespace where n.nspname = 'public' and "
                                          f"pg_get_userbyid(p.proowner) not in ('{login}', 'postgres') "
                                          "and p.proname <> 'coffer_login_problems'"), [(0,)])

    def test_a_plant_named_like_the_bookkeeping_table_stops_the_run(self):
        login = self.role()
        planter = self.open_plant(login)
        error = self.migrate_committing_after_the_check(planter.commit)
        self.assertIn("public.schema_migrations is not an ordinary table", str(error))
        self.assertNothingRanAsTheOwner(login)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens')"), [(None,)])

    def test_a_prepared_plant_named_like_the_bookkeeping_table_stops_the_run(self):
        login = self.role()
        gid = self.prepared_plant(login)
        error = self.migrate_committing_after_the_check(
            lambda: self.cluster.sql(self.dbname, f"commit prepared '{gid}'"))
        self.assertIn("public.schema_migrations is not an ordinary table", str(error))
        self.assertNothingRanAsTheOwner(login)
        self.assertEqual(self.as_owner("select to_regclass('public.tokens')"), [(None,)])

    def test_a_plant_named_like_a_table_a_new_migration_makes_stops_that_migration(self):
        migrate.migrate(self.owner_dsn)
        d = self.copy_migrations()
        with open(os.path.join(d, "0903_notes.sql"), "w") as f:
            f.write("create table public.notes (x integer);\nalter table public.notes add column y integer;\n")
        login = self.role()
        planter = self.open_plant(login, "notes")
        error = self.migrate_committing_after_the_check(planter.commit, d)
        self.assertIn('relation "notes" already exists', str(error))
        self.assertNothingRanAsTheOwner(login)
        self.assertEqual(self.as_owner("select name from public.schema_migrations order by name"),
                         [("0001_tables.sql",), ("0002_login_check.sql",)])

    def test_an_uncommitted_plant_makes_the_run_wait_and_then_fail_clearly(self):
        # The plain create waits on the plant's name; the runner's lock timeout ends the wait with a message. The
        # run is watched from a thread, so a runner that never gave up fails this test instead of hanging it.
        import threading
        login = self.role()
        for prepared in (False, True):
            with self.subTest(prepared=prepared):
                if prepared:
                    gid = self.prepared_plant(login)
                    end_plant = lambda: self.cluster.sql(self.dbname, f"rollback prepared '{gid}'")  # noqa: E731
                else:
                    end_plant = self.open_plant(login).rollback
                outcome = []

                def run():
                    try:
                        migrate.migrate(self.owner_dsn)
                        outcome.append(None)
                    except Exception as e:       # handed to the test below
                        outcome.append(e)
                real, migrate.LOCK_TIMEOUT = migrate.LOCK_TIMEOUT, "1s"
                runner = threading.Thread(target=run)
                try:
                    runner.start()
                    runner.join(30)
                    self.assertFalse(runner.is_alive(), "the runner did not give up waiting within 30 s")
                finally:
                    end_plant()
                    runner.join(60)
                    migrate.LOCK_TIMEOUT = real
                self.assertIsInstance(outcome[0], migrate.MigrationError)
                self.assertIn("waited 1s for a lock", str(outcome[0]))
        self.assertEqual(migrate.migrate(self.owner_dsn), ["0001_tables.sql", "0002_login_check.sql"])
        self.assertNothingRanAsTheOwner(login)

    def test_a_plant_committed_while_the_run_waits_on_it_stops_the_run(self):
        import threading
        login = self.role()
        planter = self.open_plant(login)
        failed = []

        def run():
            try:
                migrate.migrate(self.owner_dsn)
            except (SqlError, migrate.MigrationError) as e:
                failed.append(e)
        runner = threading.Thread(target=run)
        runner.start()
        deadline = time.monotonic() + 30
        while not self.cluster.sql(self.dbname, "select 1 from pg_stat_activity where datname = current_database() "
                                                f"and usename = '{OWNER}' and wait_event_type = 'Lock'"):
            self.assertLess(time.monotonic(), deadline, "the runner did not wait on the plant within 30 s")
            time.sleep(0.01)
        planter.commit()
        runner.join(60)
        self.assertEqual(len(failed), 1)
        self.assertRegex(str(failed[0]), "already exists|duplicate key")
        self.assertNothingRanAsTheOwner(login)

    def test_the_bookkeeping_table_must_be_a_plain_table_of_the_owner(self):
        # Each condition on its own: a rule, a trigger, row security, a child table, another owner.
        migrate.migrate(self.owner_dsn)
        login = self.role()
        cases = [
            ("create rule r as on insert to public.schema_migrations do also select 1",
             "drop rule r on public.schema_migrations"),
            ("create function public.t() returns trigger language plpgsql as $f$ begin return new; end $f$; "
             "create trigger t before insert on public.schema_migrations for each row execute function public.t()",
             "drop trigger t on public.schema_migrations; drop function public.t()"),
            ("alter table public.schema_migrations enable row level security",
             "alter table public.schema_migrations disable row level security"),
            ("alter table public.schema_migrations force row level security",
             "alter table public.schema_migrations no force row level security"),
            ("create table public.child () inherits (public.schema_migrations)", "drop table public.child"),
        ]
        for make, undo in cases:
            with self.subTest(make=make):
                self.as_owner(make)
                with self.assertRaisesRegex(SqlError, "public.schema_migrations is not an ordinary table"):
                    migrate.migrate(self.owner_dsn)
                self.as_owner(undo)
                self.assertEqual(migrate.migrate(self.owner_dsn), [])
        self.cluster.sql(self.dbname, "alter table public.schema_migrations owner to postgres")
        with self.assertRaisesRegex(SqlError, "public.schema_migrations is not an ordinary table"):
            migrate.migrate(self.owner_dsn)
        self.cluster.sql(self.dbname, f"alter table public.schema_migrations owner to {OWNER}")
        self.assertEqual(migrate.migrate(self.owner_dsn), [])
        # Nor is a partitioned table, even the owner's, though it has no rule, trigger or child yet.
        self.as_owner("alter table public.schema_migrations rename to kept; create table public.schema_migrations "
                      "(name text, sha256 text, applied_at timestamptz) partition by range (name)")
        with self.assertRaisesRegex(SqlError, "public.schema_migrations is not an ordinary table"):
            migrate.migrate(self.owner_dsn)
        self.as_owner("drop table public.schema_migrations; alter table public.kept rename to schema_migrations")
        self.assertEqual(migrate.migrate(self.owner_dsn), [])
        # A view, even one the owner made, is not the table.
        self.as_owner("alter table public.schema_migrations rename to kept; "
                      "create view public.schema_migrations as select * from public.kept")
        with self.assertRaisesRegex(SqlError, "public.schema_migrations is not an ordinary table"):
            migrate.migrate(self.owner_dsn)
        self.as_owner("drop view public.schema_migrations; alter table public.kept rename to schema_migrations")
        self.assertEqual(migrate.migrate(self.owner_dsn), [])

    def test_each_migrations_transaction_verifies_the_table_again(self):
        # Between the run's first read and a migration, the table gains a trigger: the migration's own transaction
        # sees it and refuses, recording nothing.
        d = self.copy_migrations()
        migrate.migrate(self.owner_dsn, d)
        with open(os.path.join(d, "0903_more.sql"), "w") as f:
            f.write("create table public.more (x integer);\n")
        real = migrate.applied

        def applied_then_changed(conninfo):
            done = real(conninfo)
            self.as_owner("create function public.t() returns trigger language plpgsql as $f$ begin return new; "
                          "end $f$; create trigger t before insert on public.schema_migrations for each row "
                          "execute function public.t()")
            return done
        migrate.applied = applied_then_changed
        try:
            with self.assertRaisesRegex(SqlError, "public.schema_migrations is not an ordinary table"):
                migrate.migrate(self.owner_dsn, d)
        finally:
            migrate.applied = real
        self.assertEqual(self.as_owner("select to_regclass('public.more')"), [(None,)])

    def test_the_grants_call_the_login_check_only_when_the_owner_made_it(self):
        # A function a superuser made passes the check of public (an extension's objects must), but the grants
        # call only the one the migrations made, owned by the role running them.
        self.cluster.sql(self.dbname, "create table public.calls (n integer); grant insert on public.calls to public")
        self.cluster.sql(self.dbname, """create function public.coffer_login_problems(login name) returns setof text
            language plpgsql as $f$ begin insert into public.calls values (1); return; end $f$""")
        with self.assertRaisesRegex(SqlError, "coffer_login_problems\\(name\\) is not the owner's"):
            migrate.grant(self.owner_dsn, SERVICE)
        self.assertEqual(self.cluster.sql(self.dbname, "select count(*) from public.calls"), [(0,)])
        self.cluster.sql(self.dbname, "drop function public.coffer_login_problems(name); drop table public.calls")
        with self.assertRaisesRegex(SqlError, "coffer_login_problems\\(name\\) is not the owner's"):
            migrate.grant(self.owner_dsn, SERVICE)                # missing: the migrations have not run
        migrate.migrate(self.owner_dsn)
        migrate.grant(self.owner_dsn, SERVICE)
        # The tables granted on must be the owner's too.
        self.cluster.sql(self.dbname, "alter table public.versions owner to postgres")
        with self.assertRaisesRegex(SqlError, "public.versions is not a table of"):
            migrate.grant(self.owner_dsn, SERVICE)
        self.cluster.sql(self.dbname, f"alter table public.versions owner to {OWNER}")
        migrate.grant(self.owner_dsn, SERVICE)


class NoSilentSkipsTest(unittest.TestCase):
    """CLAUDE.md rule 6 and design.md §7: no migration and no SQL the runner sends uses `if not exists` or
    `or replace`, which would skip over, or replace, an object someone else made under the expected name."""

    def test_the_migrations_and_the_runners_sql_never_skip_or_replace(self):
        pattern = re.compile(r"if\s+not\s+exists|or\s+replace", re.IGNORECASE)
        files = [os.path.join(migrate.MIGRATIONS, n) for n in os.listdir(migrate.MIGRATIONS)]
        files += [migrate.GRANTS, migrate.PUBLIC_CHECK]
        texts = {path: open(path).read() for path in files}
        texts["migrate.py's SQL"] = "\n".join(v for k, v in vars(migrate).items() if k.isupper() and isinstance(v, str))
        for where, text in texts.items():
            with self.subTest(where=where):
                self.assertIsNone(pattern.search(text))
        self.assertIsNotNone(pattern.search("create table if  not exists x"))     # the pattern itself works


if __name__ == "__main__":
    unittest.main()

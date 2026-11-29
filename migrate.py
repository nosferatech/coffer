#!/usr/bin/env python3
"""Prepare Coffer's database: apply the migrations, and optionally the service login's grants (design.md §7).

    python3 migrate.py "<connection string>"                    apply the migrations not applied yet
    python3 migrate.py "<connection string>" --grant <login>    the same, then db/grants.sql for <login>

Run it as the database's owner, never as the service's login. The connection string carries no password (the
login's password file supplies it). Standard library only; the SQL goes through `psql` ($PSQL, or the one on the
PATH).

What it promises:
- The files in db/migrations/ are named NNNN_name.sql and applied in name order, each one in a single transaction
  together with the row in `schema_migrations` that records it, so a file that fails leaves nothing behind.
- Every script it runs uses the search_path `pg_catalog, pg_temp`, and every name in the schema public is written in
  full (`public.tokens`), so no unqualified function, operator or type can resolve in public, whatever another role
  put there and whenever it committed (design.md §7).
- The owner never uses an object in public that it did not just create or has not just verified it owns, in the same
  transaction: the bookkeeping table is created plainly when the catalog shows it missing and otherwise verified
  (OWN_BOOKKEEPING), and no SQL here or in a migration skips an existing object or replaces one (no IF-NOT-EXISTS, no
  OR-REPLACE), so an object someone else made under an expected name makes the run fail instead of being used.
- Every statement waits for a lock at most LOCK_TIMEOUT, so a transaction left open or prepared cannot stop it for
  ever. A migration that leaves a name unqualified fails: a new table
  would go into pg_catalog (refused), and one of Coffer's is not found. Once a release is deployed, its migrations
  are frozen: change the schema with a new file.
- Nothing runs on a database whose encoding is not UTF8 (design.md §8).
- Nothing runs until db/public_check.sql has found the schema public clean: every object in it belongs to the
  connecting role or a superuser, and no other role can create in it (design.md §7). The grants make the same
  check themselves.
- Two runners at once cannot both apply a file: the second fails when it records the file (the name is the
  primary key of `schema_migrations`), and its transaction leaves nothing behind.
- A file that was applied and has changed since is refused (its SHA-256 is recorded): add a new migration instead.
  So is an applied file that has gone missing, and a new file numbered below one already applied.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from typing import Dict, List, Optional

from coffer_service.connstr import PasswordInConnectionString
from coffer_service.psql import SqlError, run as psql

HERE = os.path.dirname(os.path.abspath(__file__))
MIGRATIONS = os.path.join(HERE, "db", "migrations")
GRANTS = os.path.join(HERE, "db", "grants.sql")
PUBLIC_CHECK = os.path.join(HERE, "db", "public_check.sql")
NAME = re.compile(r"^[0-9]{4}_[a-z0-9_]+\.sql$")

# Every script below starts with this: nothing in them resolves in public unless written in full.
CATALOG_PATH = "set search_path = pg_catalog, pg_temp;\n"

# How long a statement of the runner waits for a lock before it gives up: a transaction left open (or prepared) that
# holds a name or a table the runner needs would otherwise stop it for ever.
LOCK_TIMEOUT = "30s"

# The bookkeeping table, created plainly when the catalog shows it missing, and otherwise used only once the catalog
# shows it is an ordinary table of the role running this, with no rule, trigger, row security or child table: none of
# those can run another role's code when the runner reads or writes it. It runs in the transaction of the statements
# that use the table, so what it saw holds for them (design.md §7). A table someone else made under this name makes
# the create fail, or this check refuse, instead of being used.
OWN_BOOKKEEPING = """
do $own$
declare
  rel record;
begin
  -- Rules, triggers and child tables are looked up in their own catalogs: the flags in pg_class say "has or once
  -- had", and only VACUUM clears them.
  select c.relkind, c.relowner, c.relrowsecurity, c.relforcerowsecurity,
         exists (select 1 from pg_rewrite r where r.ev_class = c.oid) as has_rules,
         exists (select 1 from pg_trigger t where t.tgrelid = c.oid) as has_triggers,
         exists (select 1 from pg_inherits i where i.inhparent = c.oid) as has_children
    into rel
    from pg_class c
   where c.relnamespace = 'public'::regnamespace and c.relname = 'schema_migrations';
  if not found then
    create table public.schema_migrations (
      name       text primary key,
      sha256     text not null,
      applied_at timestamptz not null default now()
    );
  elsif rel.relkind <> 'r' or rel.relowner <> current_user::regrole::oid or rel.has_rules or rel.has_triggers
        or rel.relrowsecurity or rel.relforcerowsecurity or rel.has_children then
    raise exception 'public.schema_migrations is not an ordinary table of %: it is not used. It must be a table that % '
                    'owns, with no rule, trigger, row security or child table; find out who made it, and why',
                    current_user, current_user;
  end if;
end
$own$;
"""


def begin() -> str:
    """The start of every transaction the runner sends: the catalog's search_path and the lock timeout."""
    return ("begin;\nset local search_path = pg_catalog, pg_temp;\n"
            f"set local lock_timeout = '{LOCK_TIMEOUT}';\n")


class MigrationError(RuntimeError):
    pass


def migration_files(directory: str) -> List[str]:
    names = sorted(n for n in os.listdir(directory) if not n.startswith("."))
    for n in names:
        if not NAME.match(n):
            raise MigrationError(f"{n}: a migration file is named NNNN_name.sql")
    return names


def run_file(conninfo: str, path: str, variables: Optional[Dict[str, str]] = None) -> str:
    """Run a SQL file with psql's own include, so that the file's relative includes (\\ir) find their files."""
    if "'" in path or "\\" in path:
        raise MigrationError(f"{path}: the repository's path may not hold a quote or a backslash")
    return psql(conninfo, f"\\i '{path}'\n", variables)


def check_encoding(conninfo: str) -> None:
    """Coffer needs a UTF8 database (design.md §8); raises MigrationError, saying how to make one, for any other."""
    encoding = psql(conninfo, CATALOG_PATH + "select pg_encoding_to_char(encoding) from pg_database "
                              "where datname = current_database()")
    if encoding != "UTF8":
        raise MigrationError(f"the database's encoding is {encoding}; Coffer needs UTF8 (design.md section 8). "
                             "Create the database with encoding 'UTF8', for example: create database coffer owner "
                             "coffer_owner encoding 'UTF8' locale 'C' template template0")


def check_public(conninfo: str) -> None:
    """db/public_check.sql: raises SqlError, naming them, when the schema public holds an object that belongs to
    neither the connecting role nor a superuser, or when another role can create there (design.md §7)."""
    run_file(conninfo, PUBLIC_CHECK)


def run(conninfo: str, sql: str, variables: Optional[Dict[str, str]] = None) -> str:
    """psql, with a lock timeout turned into a message that says what to look for."""
    try:
        return psql(conninfo, sql, variables)
    except SqlError as e:
        if "canceling statement due to lock timeout" in str(e):
            raise MigrationError(f"waited {LOCK_TIMEOUT} for a lock and gave up: another session holds a lock on "
                                 "something this needs, such as an unfinished or prepared transaction (see pg_locks "
                                 "and pg_prepared_xacts); run it again once that has ended") from None
        raise


def applied(conninfo: str) -> Dict[str, str]:
    """The migrations recorded as applied, by name, with their SHA-256; creates the bookkeeping table on a first
    run. The table is created or verified in the same transaction that reads it."""
    out = {}
    script = (begin() + OWN_BOOKKEEPING
              + "select name || ' ' || sha256 from only public.schema_migrations order by name;\ncommit;\n")
    for line in run(conninfo, script).splitlines():
        name, digest = line.split(" ")
        out[name] = digest
    return out


def migrate(conninfo: str, directory: Optional[str] = None) -> List[str]:
    """Apply the pending migrations in `directory` (default db/migrations); return the names applied, in order."""
    directory = directory or MIGRATIONS
    names = migration_files(directory)
    check_encoding(conninfo)
    check_public(conninfo)                 # before anything that resolves in public runs as this role
    done = applied(conninfo)
    for name in sorted(done):
        if name not in names:
            raise MigrationError(f"{name} was applied but is missing from {directory}")
    newest = max(done) if done else ""
    result = []
    for name in names:
        with open(os.path.join(directory, name), "rb") as f:
            raw = f.read()
        digest = hashlib.sha256(raw).hexdigest()
        if name in done:
            if done[name] != digest:
                raise MigrationError(f"{name} was applied and has changed since; add a new migration instead")
            continue
        if name < newest:
            raise MigrationError(f"{name} is new but numbered below {newest}, which is applied; renumber it")
        script = (begin()                       # names in public are written in full
                  + OWN_BOOKKEEPING              # verified again in this transaction, which writes to it
                  + raw.decode("utf-8") + "\n;\n"
                  "insert into public.schema_migrations (name, sha256) values (:'coffer_name', :'coffer_sha256');\n"
                  "commit;\n")
        run(conninfo, script, {"coffer_name": name, "coffer_sha256": digest})
        result.append(name)
    return result


def grant(conninfo: str, login: str) -> None:
    """Give `login` exactly the rights of db/grants.sql. Fails, changing nothing, when the login is a superuser,
    owns the tables, or would keep wider rights through PUBLIC or another role."""
    try:
        run_file(conninfo, GRANTS, {"login": login})     # it includes db/public_check.sql first
    except SqlError as e:
        if "canceling statement due to lock timeout" in str(e):
            raise MigrationError("the grants waited for a lock and gave up: another session holds a lock on one of "
                                 "Coffer's tables (see pg_locks and pg_prepared_xacts); run them again once that has "
                                 "ended") from None
        raise


def main(argv: List[str]) -> int:
    args = argv[1:]
    login = None
    if len(args) == 3 and args[1] == "--grant":
        login = args[2]
    elif len(args) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    conninfo = args[0]
    try:
        names = migrate(conninfo)
        print("migrations applied: " + (", ".join(names) if names else "none (up to date)"))
        if login is not None:
            grant(conninfo, login)
            print(f"grants given to {login}")
    except (MigrationError, SqlError, PasswordInConnectionString) as e:
        print(f"migrate: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

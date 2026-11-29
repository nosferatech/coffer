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
  put there and whenever it committed (design.md §7). A migration that leaves a name unqualified fails: a new table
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

BOOKKEEPING = CATALOG_PATH + """
create table if not exists public.schema_migrations (
  name       text primary key,
  sha256     text not null,
  applied_at timestamptz not null default now()
);
"""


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


def applied(conninfo: str) -> Dict[str, str]:
    psql(conninfo, BOOKKEEPING)
    out = {}
    for line in psql(conninfo, CATALOG_PATH + "select name || ' ' || sha256 from public.schema_migrations").splitlines():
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
        script = ("begin;\n"
                  "set local search_path = pg_catalog, pg_temp;\n"  # names in public are written in full
                  + raw.decode("utf-8") + "\n;\n"
                  "insert into public.schema_migrations (name, sha256) values (:'coffer_name', :'coffer_sha256');\n"
                  "commit;\n")
        psql(conninfo, script, {"coffer_name": name, "coffer_sha256": digest})
        result.append(name)
    return result


def grant(conninfo: str, login: str) -> None:
    """Give `login` exactly the rights of db/grants.sql. Fails, changing nothing, when the login is a superuser,
    owns the tables, or would keep wider rights through PUBLIC or another role."""
    run_file(conninfo, GRANTS, {"login": login})     # it includes db/public_check.sql first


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

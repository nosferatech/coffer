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
- Coffer's tables are in the schema public: each file runs with the search_path `public, pg_temp`.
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
NAME = re.compile(r"^[0-9]{4}_[a-z0-9_]+\.sql$")

BOOKKEEPING = """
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


def applied(conninfo: str) -> Dict[str, str]:
    psql(conninfo, BOOKKEEPING)
    out = {}
    for line in psql(conninfo, "select name || ' ' || sha256 from public.schema_migrations").splitlines():
        name, digest = line.split(" ")
        out[name] = digest
    return out


def migrate(conninfo: str, directory: Optional[str] = None) -> List[str]:
    """Apply the pending migrations in `directory` (default db/migrations); return the names applied, in order."""
    directory = directory or MIGRATIONS
    names = migration_files(directory)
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
                  "set local search_path = public, pg_temp;\n"      # the tables go in public, whoever runs this
                  + raw.decode("utf-8") + "\n;\n"
                  "insert into public.schema_migrations (name, sha256) values (:'coffer_name', :'coffer_sha256');\n"
                  "commit;\n")
        psql(conninfo, script, {"coffer_name": name, "coffer_sha256": digest})
        result.append(name)
    return result


def grant(conninfo: str, login: str) -> None:
    """Give `login` exactly the rights of db/grants.sql. Fails, changing nothing, when the login is a superuser,
    owns the tables, or would keep wider rights through PUBLIC or another role."""
    with open(GRANTS, encoding="utf-8") as f:
        psql(conninfo, f.read(), {"login": login})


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

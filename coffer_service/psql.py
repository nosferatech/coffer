"""Run a SQL script through the `psql` command line tool (standard library only).

The migration runner uses this rather than a driver so that it needs nothing beyond Python and the Postgres client.
psql reads the login's password file itself, so no password passes through this code, and it stops at the first
error (ON_ERROR_STOP).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Dict, Optional

from .connstr import refuse_password


class SqlError(RuntimeError):
    pass


def psql_binary() -> str:
    """The psql to run: $PSQL when set, otherwise the first `psql` on the PATH."""
    found = os.environ.get("PSQL") or shutil.which("psql")
    if not found:
        raise SqlError("psql was not found: put it on the PATH or set PSQL")
    return found


def run(conninfo: str, sql: str, variables: Optional[Dict[str, str]] = None, timeout: int = 300) -> str:
    """Run `sql` against `conninfo` and return what it printed (unaligned, without headers).
    `variables` become psql variables (`-v name=value`), for scripts that use `:name` or `:"name"`.
    Raises SqlError with psql's message when a statement fails."""
    refuse_password(conninfo)
    args = [psql_binary(), "--no-psqlrc", "--quiet", "--no-align", "--tuples-only",
            "--set", "ON_ERROR_STOP=1", "--dbname", conninfo, "--file", "-"]
    for name, value in (variables or {}).items():
        args += ["--set", f"{name}={value}"]
    env = dict(os.environ, PGCLIENTENCODING="UTF8")
    done = subprocess.run(args, input=sql, capture_output=True, text=True, encoding="utf-8",
                          timeout=timeout, env=env)
    if done.returncode != 0:
        raise SqlError(done.stderr.strip() or f"psql exited with {done.returncode}")
    return done.stdout.strip()


def literal(value: str) -> str:
    """`value` as a SQL string literal (standard_conforming_strings, the default since Postgres 9.1)."""
    if "\x00" in value:
        raise ValueError("a SQL string cannot hold NUL")
    return "'" + value.replace("'", "''") + "'"

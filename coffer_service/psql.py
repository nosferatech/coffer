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
    `variables` become psql variables, for a script that uses `:'name'` (a quoted literal) or `:"name"` (a quoted
    identifier): psql does the quoting. Raises SqlError with psql's message when a statement fails."""
    refuse_password(conninfo)
    command = [psql_binary(), "--no-psqlrc", "--quiet", "--no-align", "--tuples-only", "--file", "-",
               "--dbname", conninfo, "--set", "ON_ERROR_STOP=1"]
    command += [f"--set={name}={value}" for name, value in sorted((variables or {}).items())]
    script = "\\encoding UTF8\n" + sql          # the text below is sent and read back as UTF-8
    done = subprocess.run(command, input=script.encode("utf-8"), capture_output=True, timeout=timeout)
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip()
        raise SqlError(message or f"psql exited with {done.returncode}")
    return done.stdout.decode("utf-8").strip()

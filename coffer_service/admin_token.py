"""Make an admin token on the server, not through the API (design.md §3 and §8).

    python3 -m coffer_service.admin_token SETTINGS.json --label "Operator"

It reads the same settings file as the service and connects to the database as the service's login, which may add
rows to `tokens` (§7); so whoever runs it needs what the service needs to start, nothing more. It prints the
token's secret once, alone on standard output, and its id on standard error. The secret is not stored and cannot be
shown again.

It is meant for the first admin token, and works again later (for example when every admin token is lost): each run
makes one more admin token. Revoke one you no longer need (step 3 of §12 adds revoking over the API).
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import scopes, tokens
from .settings import SettingsError, load


class LoginProblems(Exception):
    pass


class WrongEncoding(Exception):
    pass


def make(conninfo: str, label: str) -> "tuple[str, str]":
    """Store a new admin token (no minter, no expiry); return (id, secret). Refuses, storing nothing, when the
    database is not UTF8 (§8) or the login's rights are wider than design.md §7 allows, as the service refuses to
    start."""
    import psycopg
    from .server import encoding_problem, login_problems, prepare_session
    with psycopg.connect(conninfo, autocommit=True, connect_timeout=10) as conn:
        prepare_session(conn)
        wrong_encoding = encoding_problem(conn)
        if wrong_encoding is not None:
            raise WrongEncoding(wrong_encoding)
        problems = login_problems(conn)
        if problems:
            raise LoginProblems("; ".join(problems))
        return tokens.create(conn, label, [scopes.ADMIN])


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m coffer_service.admin_token",
                                     description="Make an admin token and print its secret once.")
    parser.add_argument("settings", help="the service's settings file")
    parser.add_argument("--label", required=True, help="a name for the token, shown in logs and in history")
    args = parser.parse_args(argv)
    if not tokens.valid_label(args.label):
        print(f"admin_token: a label has 1 to {tokens.MAX_LABEL} characters, no spaces around it, no control "
              "characters and no line separators", file=sys.stderr)
        return 2
    try:
        settings = load(args.settings)
    except SettingsError as e:
        print(f"admin_token: settings refused: {e}", file=sys.stderr)
        return 2
    import psycopg
    try:
        token_id, secret = make(settings.database, args.label)
    except WrongEncoding as e:
        print(f"admin_token: {e}", file=sys.stderr)
        return 2
    except LoginProblems as e:
        print(f"admin_token: the service login has rights beyond design.md section 7: {e}", file=sys.stderr)
        return 2
    except psycopg.Error as e:
        print(f"admin_token: the database refused: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}",
              file=sys.stderr)
        return 1
    print(secret)
    sys.stdout.flush()
    print(f"admin token {token_id} made; its secret is on standard output above and is not shown again",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Paths and scopes (design.md §2 and §3): what a path may look like, and whether a set of scopes covers an action.

Everything here is pure: no database, no clock, no request.

A scope string is `admin`, or `<action>:<path>` where the action is `read`, `write` or `mint`. The one rule
(§3): a permission covers everything weaker or narrower than itself.

- `admin` covers every action on every path.
- `write:<p>` covers `write` and `read` on `<p>` and every path below it.
- `read:<p>` covers `read` on `<p>` and below; `mint:<p>` covers `mint` on `<p>` and below.
- "Below" is counted a whole segment at a time: `read:games` covers `games/sheets/alice`, while
  `read:games/sheets` does not cover `games/sheets-old`.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional, Tuple

ADMIN = "admin"
READ, WRITE, MINT = "read", "write", "mint"
ACTIONS = (READ, WRITE, MINT)

MAX_SEGMENT = 64
MAX_PATH = 200
_SEGMENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,%d}" % (MAX_SEGMENT - 1))

# Which held action covers which asked one: write covers read; nothing else covers another action.
_COVERS = {READ: (READ, WRITE), WRITE: (WRITE,), MINT: (MINT,)}


def valid_segment(segment: str) -> bool:
    """True when `segment` starts with a-z or 0-9, continues with a-z, 0-9, '-', '_' or '.', and has at most 64
    characters (§2). So '.' and '..' are not segments."""
    return isinstance(segment, str) and _SEGMENT.fullmatch(segment) is not None


def valid_path(path: str) -> bool:
    """True when `path` is one or more valid segments joined by '/', at most 200 characters in all (§2).
    No leading or trailing '/', no empty segment, no percent sign."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH:
        return False
    return all(valid_segment(s) for s in path.split("/"))


def parse_scope(scope: str) -> Optional[Tuple[str, Optional[str]]]:
    """(action, path) for a valid scope string, (ADMIN, None) for `admin`, None for anything else."""
    if scope == ADMIN:
        return ADMIN, None
    if not isinstance(scope, str):
        return None
    action, sep, path = scope.partition(":")
    if not sep or action not in ACTIONS or not valid_path(path):
        return None
    return action, path


def valid_scope(scope: str) -> bool:
    """True when `scope` is `admin` or `read:`, `write:` or `mint:` followed by a valid path."""
    return parse_scope(scope) is not None


def at_or_below(base: str, path: str) -> bool:
    """True when `path` is `base` or lies below it, compared a whole segment at a time.
    Both must be valid paths."""
    return path == base or path.startswith(base + "/")


def is_admin(scopes: Iterable[str]) -> bool:
    """True when the scopes include `admin`."""
    return ADMIN in scopes


def covers(scopes: Iterable[str], action: str, path: str) -> bool:
    """True when the scopes together allow `action` (READ, WRITE or MINT) on `path`.

    Raises ValueError for an unknown action or an invalid path: a caller checks the path first (§5, the path's
    syntax is checked before the token). A scope string that is not valid covers nothing.
    """
    if action not in ACTIONS:
        raise ValueError("unknown action")
    if not valid_path(path):
        raise ValueError("invalid path")
    for scope in scopes:
        parsed = parse_scope(scope)
        if parsed is None:
            continue
        held, base = parsed
        if held == ADMIN:
            return True
        if held in _COVERS[action] and at_or_below(base, path):
            return True
    return False

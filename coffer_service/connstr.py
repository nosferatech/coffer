"""Connection strings: the one rule that a connection string never carries a password (design.md §8).

The password comes from the login's own password file (`~/.pgpass`, or `passfile=` in the connection string), so
it never sits in the settings file, in a process listing or in a log. Standard library only: the migration runner
uses this too.
"""
from __future__ import annotations

import re

# key=value form: a `password` keyword anywhere (also catches `?password=` in a URI's query).
_KEYWORD = re.compile(r"(?i)(^|[\s?&])password\s*=")
# URI form: `scheme://user:secret@host`, the part between `//` and `@` holding a colon.
_URI_SECRET = re.compile(r"://[^/@?]*:[^/@?]*@")


class PasswordInConnectionString(ValueError):
    pass


def refuse_password(conninfo: str) -> None:
    """Raise PasswordInConnectionString when `conninfo` (key=value or URI form) carries a password.
    The message never repeats the connection string."""
    if _KEYWORD.search(conninfo) or _URI_SECRET.search(conninfo):
        raise PasswordInConnectionString(
            "the connection string holds a password; remove it and put the password in the login's password "
            "file (~/.pgpass, or passfile=...)")

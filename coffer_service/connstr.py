"""Connection strings: the one rule that a connection string never carries a password (design.md §8).

The password comes from the login's own password file (`~/.pgpass`, or `passfile=` in the connection string), so
it never sits in the settings file, in a process listing or in a log. Standard library only: the migration runner
uses this too.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

# The libpq keywords whose value is a secret: the login's password, and the password of the client key.
SECRET_KEYWORDS = ("password", "sslpassword")
_URI = re.compile(r"(?i)^postgres(?:ql)?://")
# A keyword starts the string, follows white space, or follows the closing quote of the value before it.
_KEYWORD = re.compile(r"(?i)(?:^|[\s'])(?:ssl)?password\s*=")


class PasswordInConnectionString(ValueError):
    pass


def holds_password(conninfo: str) -> bool:
    """True when `conninfo` gives a password, in either of libpq's forms.

    URI form: a `user:secret@` part, or a query key that is a secret keyword once percent-decoded (libpq decodes it,
    so `?%70assword=` is a password). Key=value form: a secret keyword at the start, after white space or right after
    a quoted value (`user='x'password=y`). Keywords are compared without regard to case, and a keyword-like text
    inside a quoted value is refused too: a little more than libpq would read, never less.
    """
    if _URI.match(conninfo):
        parts = urlsplit(conninfo)
        userinfo = parts.netloc.rpartition("@")[0]
        if ":" in userinfo:
            return True
        keys = (key.lower() for key, _ in parse_qsl(parts.query, keep_blank_values=True))
        return any(key in SECRET_KEYWORDS for key in keys)
    return _KEYWORD.search(conninfo) is not None


def refuse_password(conninfo: str) -> None:
    """Raise PasswordInConnectionString when `conninfo` gives a password, or is a URI holding `#` (libpq has no
    fragment and reads on past it, while a URI parser stops there, so a `#` could hide a password from this check).
    The message never repeats the string."""
    if _URI.match(conninfo) and "#" in conninfo:
        raise PasswordInConnectionString(
            "a connection string in URI form may not hold '#': libpq would read what follows it, which this check "
            "cannot see")
    if holds_password(conninfo):
        raise PasswordInConnectionString(
            "the connection string holds a password; remove it and put the password in the login's password "
            "file (~/.pgpass, or passfile=...)")

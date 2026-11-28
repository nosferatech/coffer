"""Tokens (design.md §3): their form, how one is made and stored, and whether a presented one is good.

A token is `coffer_` followed by 43 characters (32 random bytes, base64url without padding). Only its SHA-256 hash
is stored, with a random 16-hex-digit id that lists and revokes it.

Whether a stored token is good is decided by `judge`, a pure function of the token's row, the rows of its minters
and the time. The minter rule (§3): a token depends on the token that minted it unless that minter holds `admin`.
A token that depends on its minter stops working when the minter is revoked or expired, and its effective expiry is
the earlier of its own and the minter's.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence, Tuple

from . import scopes as scope_rules

PREFIX = "coffer_"
SECRET_BYTES = 32
FORM = re.compile(r"coffer_[A-Za-z0-9_-]{43}")
MAX_LABEL = 200
MAX_CHAIN = 8  # minters followed at most; a valid store needs one (only an admin mints a mint token)

# Why a presented token is refused. The answer to the client does not say which (§3: 401 for all of them); the
# log line does.
MISSING, MALFORMED, UNKNOWN, REVOKED, EXPIRED = "missing", "malformed", "unknown", "revoked", "expired"
MINTER_REVOKED, MINTER_EXPIRED, BROKEN_CHAIN = "minter revoked", "minter expired", "minter chain broken"


@dataclass(frozen=True)
class Row:
    """One row of the `tokens` table, as far as checking needs it."""
    id: str
    label: str
    scopes: Tuple[str, ...]
    minted_by: Optional[str]
    expires_at: Optional[datetime]
    revoked_at: Optional[datetime]


@dataclass(frozen=True)
class Token:
    """A token that was accepted: its id, label, scopes and effective expiry (None: it does not expire)."""
    id: str
    label: str
    scopes: Tuple[str, ...]
    expires: Optional[datetime]


@dataclass(frozen=True)
class Refused:
    """A token that was refused, and why (one of the reasons above). `row` is the token's row when it was found."""
    reason: str
    row: Optional[Row] = None


def new_secret() -> str:
    """A fresh token secret: `coffer_` and 43 base64url characters."""
    raw = secrets.token_bytes(SECRET_BYTES)
    return PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_id() -> str:
    return secrets.token_hex(8)


def hash_secret(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("ascii")).digest()


def from_header(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(secret, None) for `Bearer coffer_...` (the scheme in any case, RFC 6750), else (None, MISSING or
    MALFORMED). The secret is only checked for its form here."""
    if value is None:
        return None, MISSING
    scheme, _, rest = value.partition(" ")
    secret = rest.strip(" ")
    if scheme.lower() != "bearer" or FORM.fullmatch(secret) is None:
        return None, MALFORMED
    return secret, None


def judge(chain: Sequence[Row], now: datetime) -> "Token | Refused":
    """Whether the token `chain[0]` is good at `now`.

    `chain` is the token's row followed by the row of its minter, that minter's minter, and so on, as far as it was
    read. A minter that holds `admin` ends the chain: the token does not depend on it or on anything above it.
    Every other minter must be neither revoked nor expired, and its expiry caps the token's.
    A chain that ends before such an admin minter or a token made on the server (minted_by null) is refused.
    """
    if not chain:
        return Refused(UNKNOWN)
    token = chain[0]
    if token.revoked_at is not None:
        return Refused(REVOKED, token)
    expires = token.expires_at
    reason_if_expired = EXPIRED
    current = token
    for minter in chain[1:]:
        if minter.id != current.minted_by:
            return Refused(BROKEN_CHAIN, token)
        if scope_rules.is_admin(minter.scopes):
            break
        if minter.revoked_at is not None:
            return Refused(MINTER_REVOKED, token)
        if minter.expires_at is not None and (expires is None or minter.expires_at < expires):
            expires = minter.expires_at
            reason_if_expired = MINTER_EXPIRED
        current = minter
    else:
        if current.minted_by is not None:
            return Refused(BROKEN_CHAIN, token)
    if expires is not None and expires <= now:
        return Refused(reason_if_expired, token)
    return Token(token.id, token.label, tuple(token.scopes), expires)


# -- the database side ---------------------------------------------------------------------------------------------

_CHAIN_SQL = """
with recursive chain (depth, id, label, scopes, minted_by, expires_at, revoked_at) as (
    select 0, id, label, scopes, minted_by, expires_at, revoked_at
      from tokens where token_hash = %s
  union all
    select c.depth + 1, t.id, t.label, t.scopes, t.minted_by, t.expires_at, t.revoked_at
      from chain c join tokens t on t.id = c.minted_by
     where c.depth < %s
)
select id, label, scopes, minted_by, expires_at, revoked_at, now() from chain order by depth
"""


def check(conn, secret: str) -> "Token | Refused":
    """Look the secret up by its hash and judge it at the database's time."""
    rows = conn.execute(_CHAIN_SQL, (hash_secret(secret), MAX_CHAIN)).fetchall()
    if not rows:
        return Refused(UNKNOWN)
    chain = [Row(r[0], r[1], tuple(r[2]), r[3], r[4], r[5]) for r in rows]
    return judge(chain, rows[0][6])


def _breaks_a_line(ch: str) -> bool:
    """A control character (C0, DEL or C1), or the line or paragraph separator: none belongs in a log line."""
    code = ord(ch)
    return code < 0x20 or 0x7f <= code < 0xa0 or ch in "\u2028\u2029"


def valid_label(label: str) -> bool:
    """1 to 200 characters, no spaces around it, no control characters, no line or paragraph separator."""
    return (isinstance(label, str) and 1 <= len(label) <= MAX_LABEL and label.strip() == label
            and not any(_breaks_a_line(ch) for ch in label))


def create(conn, label: str, scopes: List[str], expires_at: Optional[datetime] = None,
           minted_by: Optional[str] = None) -> Tuple[str, str]:
    """Store a new token and return (id, secret). The secret exists only in the return value.

    Checks the label (`valid_label`) and that every scope is valid (at least one);
    it does not check who may mint what (§3, the mint rules belong to the API that mints).
    """
    if not valid_label(label):
        raise ValueError(f"a label has 1 to {MAX_LABEL} characters, no spaces around it and no control characters "
                         "or line separators")
    if not scopes or not all(scope_rules.valid_scope(s) for s in scopes):
        raise ValueError("every scope must be admin, or read:, write: or mint: followed by a valid path")
    token_id, secret = new_id(), new_secret()
    with conn.transaction():
        conn.execute("insert into tokens (id, token_hash, label, scopes, minted_by, expires_at) "
                     "values (%s, %s, %s, %s, %s, %s)",
                     (token_id, hash_secret(secret), label, list(scopes), minted_by, expires_at))
    return token_id, secret

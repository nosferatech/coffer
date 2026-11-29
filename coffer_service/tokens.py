"""Tokens (design.md §3): their form, how one is made and stored, whether a presented one is good, and minting,
listing and revoking them.

A token is `coffer_` followed by 43 characters (32 random bytes, base64url without padding). Only its SHA-256 hash
is stored, with a random 16-hex-digit id that lists and revokes it. `insert` is the one place a secret is made: the
admin token command (through `create`) and the mint call both go through it.

Whether a stored token is good is decided by `judge`, a pure function of the token's row, the rows of its minters
and the time. The minter rule (§3): a token depends on the token that minted it unless that minter holds `admin`.
A token that depends on its minter stops working when the minter is revoked or expired, and its effective expiry is
the earlier of its own and the minter's. The token check, the mint's second look at the minter and every entry of
a token listing all ask `judge`.

Minting (`mint`) runs in one transaction that locks FOR SHARE the rows of the minter's chain that it depends on (up
to the first minter holding `admin`; allowed by the login's UPDATE right on `revoked_at`, nothing more), reads them
again and judges the minter again at that statement's time. A revocation takes the row FOR NO KEY UPDATE, which
waits for that lock and is waited for by it, and reads the clock only once it holds the row; so a token is never
minted by a minter whose revocation committed first, and no token is dated after its minter's revocation. This
matters for an admin minter: what it mints does not depend on its revocation. Share locks never wait for each other,
and a revocation locks one row only, so no two of these can deadlock.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import scopes as scope_rules, store

PREFIX = "coffer_"
SECRET_BYTES = 32
FORM = re.compile(r"coffer_[A-Za-z0-9_-]{43}")
ID_FORM = re.compile(r"[0-9a-f]{16}")
MAX_LABEL = 200
MAX_SCOPES = 32  # scopes one token may hold when minted over the API (§3)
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
    """A token that was refused, and why (one of the reasons above). `row` is the token's row when it was found;
    `expires` its effective expiry, as far as its chain was read."""
    reason: str
    row: Optional[Row] = None
    expires: Optional[datetime] = None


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
    """Whether the token `chain[0]` is good at `now`, and its effective expiry either way.

    `chain` is the token's row followed by the row of its minter, that minter's minter, and so on, as far as it was
    read. A minter that holds `admin` ends the chain: the token does not depend on it or on anything above it.
    Every other minter must be neither revoked nor expired, and its expiry caps the token's.
    A chain that ends before such an admin minter or a token made on the server (minted_by null) is refused.
    The whole chain is walked even when the token is already refused, so that a listing shows the effective expiry
    of a revoked token too; the reason given is the first one met.
    """
    if not chain:
        return Refused(UNKNOWN)
    token = chain[0]
    refused = REVOKED if token.revoked_at is not None else None
    expires = token.expires_at
    reason_if_expired = EXPIRED
    current = token
    for minter in chain[1:]:
        if minter.id != current.minted_by:
            refused = refused or BROKEN_CHAIN
            break
        if scope_rules.is_admin(minter.scopes):
            break
        if minter.revoked_at is not None:
            refused = refused or MINTER_REVOKED
        if minter.expires_at is not None and (expires is None or minter.expires_at < expires):
            expires = minter.expires_at
            reason_if_expired = MINTER_EXPIRED
        current = minter
    else:
        if current.minted_by is not None:
            refused = refused or BROKEN_CHAIN
    if refused is None and expires is not None and expires <= now:
        refused = reason_if_expired
    if refused is not None:
        return Refused(refused, token, expires)
    return Token(token.id, token.label, tuple(token.scopes), expires)


# -- the database side ---------------------------------------------------------------------------------------------

_COLUMNS = "id, label, scopes, minted_by, expires_at, revoked_at"


def _chain_sql(start: str, clock: str) -> str:
    """The rows of every chain that starts at the tokens `start` selects, with each chain's first id (`root`) and
    depth, and the time `clock` gives."""
    return f"""
with recursive chain (root, depth, created_at, {_COLUMNS}) as (
    select id, 0, created_at, {_COLUMNS}
      from tokens where {start}
  union all
    select c.root, c.depth + 1, t.created_at, t.id, t.label, t.scopes, t.minted_by, t.expires_at, t.revoked_at
      from chain c join tokens t on t.id = c.minted_by
     where c.depth < {MAX_CHAIN}
)
select root, created_at, {_COLUMNS}, {clock} from chain order by root, depth
"""


def _chains(rows: Sequence[Sequence[Any]]) -> Dict[str, List[Tuple[Row, datetime]]]:
    """The rows of `_chain_sql`, grouped by root: each chain as (row, created_at) in depth order."""
    out: Dict[str, List[Tuple[Row, datetime]]] = {}
    for r in rows:
        out.setdefault(r[0], []).append((Row(r[2], r[3], tuple(r[4]), r[5], r[6], r[7]), r[1]))
    return out


def check(conn, secret: str) -> "Token | Refused":
    """Look the secret up by its hash and judge it at the database's time."""
    rows = conn.execute(_chain_sql("token_hash = %s", "now()"), (hash_secret(secret),)).fetchall()
    if not rows:
        return Refused(UNKNOWN)
    chain = [row for row, _ in _chains(rows)[rows[0][0]]]
    return judge(chain, rows[0][8])


def _breaks_a_line(ch: str) -> bool:
    """A control character (C0, DEL or C1), the line or paragraph separator, or a format character (Unicode
    category Cf: the bidirectional overrides and isolates, zero-width characters, the soft hyphen, the byte order
    mark): none belongs in a log line or in history, where a label is written, and a format character can make a
    label read as another one."""
    code = ord(ch)
    return (code < 0x20 or 0x7f <= code < 0xa0 or ch in "\u2028\u2029"
            or unicodedata.category(ch) == "Cf")


def valid_label(label: str) -> bool:
    """1 to 200 characters, no spaces around it, no control or format characters, no line or paragraph separator
    (§3). The one check of a label: the mint call and the admin token command both use it."""
    return (isinstance(label, str) and 1 <= len(label) <= MAX_LABEL and label.strip() == label
            and not any(_breaks_a_line(ch) for ch in label))


def insert(conn, label: str, scopes: List[str], expires_at: Optional[datetime] = None,
           minted_by: Optional[str] = None) -> Tuple[str, str, datetime]:
    """Make a new token's id and secret and insert its row, in the caller's transaction; return (id, secret,
    created_at). The secret exists only in the return value. This is the one place a secret is made.

    Checks the label (`valid_label`) and that every scope is valid (at least one);
    it does not check who may mint what (§3, the mint rules belong to the API that mints).
    """
    if not valid_label(label):
        raise ValueError(f"a label has 1 to {MAX_LABEL} characters, no spaces around it and no control or format "
                         "characters or line separators")
    if not scopes or not all(scope_rules.valid_scope(s) for s in scopes):
        raise ValueError("every scope must be admin, or read:, write: or mint: followed by a valid path")
    token_id, secret = new_id(), new_secret()
    (created_at,) = conn.execute(
        "insert into tokens (id, token_hash, label, scopes, minted_by, expires_at) "
        "values (%s, %s, %s, %s, %s, %s) returning created_at",
        (token_id, hash_secret(secret), label, list(scopes), minted_by, expires_at)).fetchone()
    return token_id, secret, created_at


def create(conn, label: str, scopes: List[str], expires_at: Optional[datetime] = None,
           minted_by: Optional[str] = None) -> Tuple[str, str]:
    """Store a new token in a transaction of its own and return (id, secret): `insert`, for the admin token command
    and the tests."""
    with conn.transaction():
        token_id, secret, _ = insert(conn, label, scopes, expires_at, minted_by)
    return token_id, secret


# -- minting, listing and revoking (design.md §3, §5) ---------------------------------------------------------------

def entry(chain: Sequence[Tuple[Row, datetime]], now: datetime) -> Dict[str, Any]:
    """A token as a listing shows it: never its secret or hash. `expires` is the effective expiry and `active`
    whether the token check would accept it now, both from `judge`."""
    row, created_at = chain[0]
    verdict = judge([r for r, _ in chain], now)
    return {"id": row.id, "label": row.label, "scopes": list(row.scopes), "minted_by": row.minted_by,
            "created_at": store.iso(created_at), "expires": store.iso(verdict.expires),
            "revoked_at": store.iso(row.revoked_at), "active": isinstance(verdict, Token)}


class PastExpiry(ValueError):
    """The expiry asked for, or the one the minter's caps it to, is not after the database's current time."""


class NeverAccepted(ValueError):
    """The token asked for could never pass the token check: its chain of minters would be longer than the check
    follows (MAX_CHAIN), which only rows the API does not write can lead to."""


def _depends_on(chain: Sequence[Row]) -> List[str]:
    """The ids of the rows `judge` reads the revocation and expiry of: the token itself, and its minters up to, not
    including, the first that holds `admin` (whose tokens do not depend on it)."""
    ids = [chain[0].id]
    for minter in chain[1:]:
        if scope_rules.is_admin(minter.scopes):
            break
        ids.append(minter.id)
    return ids


def mint(conn, minter_id: str, label: str, scopes: List[str], asked: Optional[datetime]) -> "Dict[str, Any] | Refused":
    """Mint a token for the minter `minter_id`, which the token check accepted and whose right to mint these scopes
    was judged from its scopes (§5, step 7). Returns the new token's entry with its secret under "token", or the
    minter's Refused when it is no longer good (revoked or expired since the check). Raises PastExpiry and
    NeverAccepted, storing nothing.

    In one write transaction: the rows of the minter's chain that it depends on (`_depends_on`) are locked FOR
    SHARE, read again and judged again at that statement's time (see the module's notes). Every minter's effective
    expiry caps the expiry of what it mints, an admin's included, and a token asked for without expiry gets that one
    (§3). The new token is judged too, on the chain the token check will read for it, and its entry's `active` is
    that verdict.
    """
    with conn.transaction():
        store._begin_write(conn)
        first = [row for row, _ in _chains(conn.execute(_chain_sql("id = %s", "null"), (minter_id,)).fetchall())
                 .get(minter_id, [])]
        if not first:
            return Refused(UNKNOWN)
        conn.execute("select id from tokens where id = any(%s) order by id for share", (_depends_on(first),))
        rows = conn.execute(_chain_sql("id = %s", "statement_timestamp()"), (minter_id,)).fetchall()
        now = rows[0][8]
        chain = [row for row, _ in _chains(rows)[minter_id]]
        verdict = judge(chain, now)
        if isinstance(verdict, Refused):
            return verdict
        # The depth rule first, before anything about the expiry: what the token check will read for the new token is
        # it and MAX_CHAIN minters. Judged here without an expiry, so only its chain can refuse it.
        if isinstance(judge(([Row("", label, tuple(scopes), minter_id, None, None)] + chain)[:MAX_CHAIN + 1], now),
                      Refused):
            raise NeverAccepted("this token's chain of minters is too long for a token it mints to be accepted")
        expires = asked
        if verdict.expires is not None and (expires is None or expires > verdict.expires):
            expires = verdict.expires
        if expires is not None and expires <= now:
            raise PastExpiry("an expiry must be later than now")
        token_id, secret, created_at = insert(conn, label, scopes, expires, minter_id)
        new = Row(token_id, label, tuple(scopes), minter_id, expires, None)
        child = judge(([new] + chain)[:MAX_CHAIN + 1], now)       # the answer's `active`, as the check will judge it
        if isinstance(child, Refused):
            raise NeverAccepted("a token minted now could not be accepted")
    return {"id": token_id, "label": label, "scopes": list(scopes), "minted_by": minter_id,
            "created_at": store.iso(created_at), "expires": store.iso(expires), "revoked_at": None,
            "active": isinstance(child, Token), "token": secret}


def _visible(caller: Token) -> Tuple[str, Tuple[Any, ...]]:
    """The tokens `caller` may list and revoke, as a condition on `tokens`: an admin all of them, any other token
    the ones it minted (§3)."""
    if scope_rules.is_admin(caller.scopes):
        return "true", ()
    return "minted_by = %s", (caller.id,)


def _entries(conn, ids: Sequence[str]) -> List[Dict[str, Any]]:
    """The entries of the tokens `ids`, in that order, judged at the database's time."""
    if not ids:
        return []
    rows = conn.execute(_chain_sql("id = any(%s)", "statement_timestamp()"), (list(ids),)).fetchall()
    chains = _chains(rows)
    return [entry(chains[i], rows[0][8]) for i in ids]


class BadCursor(ValueError):
    """`before` names no token this caller may list."""


def listing(conn, caller: Token, limit: int, before: Optional[str]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Up to `limit` of the tokens `caller` may see, newest first (by creation time, then id), after the token
    `before` when given; and the `before` of the next page (None when there is none). Revoked and expired tokens
    are included. Raises BadCursor when `before` is not a token this caller may see, the same whether it is
    another's or none at all."""
    where, params = _visible(caller)
    after = ""
    if before is not None:
        row = conn.execute(f"select created_at from tokens where id = %s and {where}",
                           (before,) + params).fetchone()
        if row is None:
            raise BadCursor("before names no token in this list")
        after = " and (created_at, id) < (%s, %s)"
        params = params + (row[0], before)
    ids = [r[0] for r in conn.execute(f"select id from tokens where {where}{after} "
                                      "order by created_at desc, id desc limit %s", params + (limit + 1,))]
    page = _entries(conn, ids[:limit])
    return page, (ids[limit - 1] if len(ids) > limit else None)


def revoke(conn, caller: Token, token_id: str) -> Optional[Dict[str, Any]]:
    """Revoke the token `token_id` if `caller` may see it: set `revoked_at`, the one column the login may change,
    unless it is set already (revoking twice keeps the first time). Returns the token's entry, or None when the
    caller may not see such a token, the same whether it is another's or none at all.

    The row is taken first (FOR NO KEY UPDATE, which waits for the share locks of mints in progress, and for mints
    that begin while it waits), and only then is the clock read: so `revoked_at` is later than the creation of
    every token minted ahead of the revocation, and every mint that judges the token after it commits refuses."""
    where, params = _visible(caller)
    with conn.transaction():
        store._begin_write(conn)
        if conn.execute(f"select 1 from tokens where id = %s and {where} for no key update",
                        (token_id,) + params).fetchone() is None:
            return None
        conn.execute("update tokens set revoked_at = clock_timestamp() where id = %s and revoked_at is null",
                     (token_id,))
        return _entries(conn, [token_id])[0]

"""Collections and versions in the database (design.md §4 and §7): every query the document and collection calls make.

Each function takes a connection from the pool (autocommit, `search_path` public) and raises ApiError for the
answers of §5 that depend on what is stored: 404 (`not_found`, `deleted`, `collection_dropped`), 409, 428 and 412.
The caller has already checked the route, the path's syntax, the token, the scope, the limits and the body.

Writes (§4):
- Each write is one transaction that first turns `synchronous_commit` on for itself, so a confirmed write is on disk.
- A document write reads its collection's row `FOR SHARE` and checks the dropped mark on the row that read returned;
  a drop or undrop reads the row `FOR UPDATE`. So a write cannot slip into a collection that is being dropped.
- The version check: the new version is the newest read plus one, and (path, version) is the primary key. Of two
  writers racing from the same version, the second insert fails on the key once the first commits, and its writer
  gets 412 with what the first wrote. Nothing else is read under a lock, and no row is ever updated or deleted.
- Creating a collection takes one transaction-scoped advisory lock shared by all creations (it needs no table
  privilege) before the prefix check, so two creations cannot both pass it.
"""
from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

import psycopg

from .errors import ApiError

# The key of the advisory lock every collection creation takes (§4): the ASCII of "coffer:c", fixed for ever, so that
# two versions of the service running at once share it.
CREATE_LOCK = 0x636F666665723A63


def iso(moment: Optional[datetime]) -> Optional[str]:
    """A time as ISO 8601 in UTC with a `Z` (§5)."""
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class RawJson:
    """JSON text placed into an answer as it is: a document's body exactly as Postgres returns it, so its numbers
    keep their decimal value (no round trip through Python floats)."""

    __slots__ = ("text",)

    def __init__(self, text: str):
        self.text = text


def dumps(value: Any) -> str:
    """The JSON text of an answer's body, compact; a RawJson goes in as it is."""
    if isinstance(value, RawJson):
        return value.text
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(k), ensure_ascii=False) + ":" + dumps(v) for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(dumps(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def parent(path: str) -> Optional[str]:
    """The path without its last segment; None for a single segment."""
    head, sep, _ = path.rpartition("/")
    return head if sep else None


@dataclass(frozen=True)
class Version:
    path: str
    version: int
    write_id: str
    kind: str                     # 'put' or 'delete'
    written_at: datetime
    writer: str
    writer_id: Optional[str]      # the writing token's id; None for a version written by no token (a restore)
    body: Optional[str] = None    # the JSON text, when it was read

    @property
    def etag(self) -> str:
        return f"{self.version}-{self.write_id}"

    @property
    def deleted(self) -> bool:
        return self.kind == "delete"

    def envelope(self, with_body: bool = False) -> Dict[str, Any]:
        """The document's shape of §5: path, version, etag, written_at, writer, writer_id; `deleted` on a tombstone;
        `body` when asked for and there is one."""
        out: Dict[str, Any] = {"path": self.path, "version": self.version, "etag": self.etag,
                               "written_at": iso(self.written_at), "writer": self.writer,
                               "writer_id": self.writer_id}
        if self.deleted:
            out["deleted"] = True
        elif with_body and self.body is not None:
            out["body"] = RawJson(self.body)
        return out


_COLUMNS = "path, version, write_id, kind, written_at, writer, token_id"


def _version(row: Tuple[Any, ...]) -> Version:
    return Version(*row)


# -- errors that depend on what is stored --------------------------------------------------------------------------

def not_found(what: str = "there is no such document or collection") -> ApiError:
    return ApiError(404, "not_found", what)


def dropped() -> ApiError:
    return ApiError(404, "collection_dropped", "the collection is dropped")


def deleted(v: Version) -> ApiError:
    return ApiError(404, "deleted", "the document's newest version is a tombstone",
                    extra={"version": v.version, "etag": v.etag})


def conflict(current: Optional[Version]) -> ApiError:
    return ApiError(412, "version_conflict", "the document is not at the version the request names",
                    extra={"current": current.envelope() if current is not None else None})


def precondition_required(delete: bool) -> ApiError:
    how = ("send If-Match with the etag of the version to delete" if delete
           else "send If-Match with the etag it was edited from, or If-None-Match: * to create it")
    return ApiError(428, "precondition_required", f"a write must name the version it is based on: {how}")


# -- reading -------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Place:
    """What a path under /v1/docs/ is (§5): a collection (`collection == path`) or a document of `collection`."""
    collection: str
    is_collection: bool


def locate(conn: Any, path: str) -> Place:
    """The collection the path is, or the one it is a document of; 404 `not_found` for anything else and
    `collection_dropped` for a dropped one. The rule that no collection path is a prefix of another (§2) makes the
    answer unique."""
    up = parent(path)
    rows = conn.execute("select path, dropped_at from collections where path = %s or path = %s",
                        (path, up if up is not None else path)).fetchall()
    if not rows:
        raise not_found()
    (found, dropped_at), = rows
    if dropped_at is not None:
        raise dropped()
    return Place(found, found == path)


def newest(conn: Any, path: str, with_body: bool = False) -> Optional[Version]:
    body = ", body::text" if with_body else ""
    row = conn.execute(f"select {_COLUMNS}{body} from versions where path = %s order by version desc limit 1",
                       (path,)).fetchone()
    return _version(row) if row else None


def read(conn: Any, path: str, version: Optional[int]) -> Version:
    """The document's newest version, or `version`, with its body. 404 `not_found` when there is none, 404
    `deleted` when the newest is a tombstone; an older version that is a tombstone is returned (§5)."""
    if version is None:
        v = newest(conn, path, with_body=True)
        if v is None:
            raise not_found("there is no such document")
        if v.deleted:
            raise deleted(v)
        return v
    row = conn.execute(f"select {_COLUMNS}, body::text from versions where path = %s and version = %s",
                       (path, version)).fetchone()
    if row is None:
        raise not_found("there is no such version of this document")
    return _version(row)


def listing(conn: Any, collection: str, include_deleted: bool, with_bodies: bool) -> Iterator[Version]:
    """The newest version of every document in the collection, in path order; tombstoned documents only when
    `include_deleted`. Streamed, so a caller can stop when the bodies grow too large."""
    body = ", v.body::text" if with_bodies else ""
    # The paths below `collection/`: from 'c/' up to 'c0' ('0' follows '/' in ASCII), one segment only.
    sql = (f"select v.path, v.version, v.write_id, v.kind, v.written_at, v.writer, v.token_id{body} "
           "from (select path, max(version) as version from versions "
           "      where path > %(c)s || '/' and path < %(c)s || '0' "
           "        and strpos(substr(path, length(%(c)s) + 2), '/') = 0 group by path) n "
           "join versions v using (path, version) "
           + ("" if include_deleted else "where v.kind = 'put' ")
           + "order by v.path")
    with conn.cursor() as cur:
        for row in cur.stream(sql, {"c": collection}):
            yield _version(row)


def history(conn: Any, path: str, limit: int, before: Optional[int]) -> Tuple[List[Version], Optional[int]]:
    """Up to `limit` versions of the document, newest first, below `before` when given; and the `before` of the next
    page (None when there is none). 404 `not_found` for a document that never had a version."""
    rows = conn.execute(f"select {_COLUMNS} from versions where path = %s and version < %s "
                        "order by version desc limit %s",
                        (path, before if before is not None else 2 ** 31 - 1, limit + 1)).fetchall()
    if not rows and (before is None or newest(conn, path) is None):
        raise not_found("there is no such document")
    versions = [_version(r) for r in rows[:limit]]
    following = versions[-1].version if len(rows) > limit else None
    return versions, following


# -- writing documents ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Condition:
    """The version a write names (§4): `etag` from If-Match, or `create` for If-None-Match: *; neither is None."""
    etag: Optional[str] = None
    create: bool = False


def _locked_collection(conn: Any, path: str) -> None:
    """Read the document's collection row with a shared lock and judge the row that read returned (§4)."""
    up = parent(path)
    row = conn.execute("select dropped_at from collections where path = %s for share", (up,)).fetchone()
    if row is None:
        raise not_found("there is no such collection")
    if row[0] is not None:
        raise dropped()


def _begin_write(conn: Any) -> None:
    conn.execute("set local synchronous_commit = on")


def write(conn: Any, path: str, body: Optional[str], condition: Optional[Condition], token_id: str,
          writer: str) -> Tuple[Version, bool]:
    """Add a version: a put of `body` (JSON text), or a tombstone when `body` is None. Returns the new version
    (without its body) and whether the put created the document. Raises ApiError for §5's checks 8 and 9, in that
    order: the collection, the document's existence for a delete, then 428 and 412."""
    is_delete = body is None
    try:
        with conn.transaction():
            _begin_write(conn)
            _locked_collection(conn, path)
            current = newest(conn, path)
            live = current is not None and not current.deleted
            if is_delete:
                if current is None:
                    raise not_found("there is no such document")
                if current.deleted:
                    raise deleted(current)
            if condition is None:
                raise precondition_required(is_delete)
            if condition.create:
                if live:
                    raise conflict(current)
            elif not live or current.etag != condition.etag:
                raise conflict(current)
            number = current.version + 1 if current is not None else 1
            write_id = secrets.token_hex(4)
            (written_at,) = conn.execute(
                "insert into versions (path, version, write_id, body, kind, token_id, writer) "
                "values (%s, %s, %s, %s::jsonb, %s, %s, %s) returning written_at",
                (path, number, write_id, body, "delete" if is_delete else "put", token_id, writer)).fetchone()
    except psycopg.errors.UniqueViolation:
        # Another writer added this version number first (§4): the loser gets 412 with what is there now.
        raise conflict(newest(conn, path)) from None
    except psycopg.errors.DataError:
        # A backstop behind values.document: Postgres refused the value. Its message quotes the body, so it is
        # neither logged nor passed on (§8: the service never logs a document's body).
        raise ApiError(400, "bad_request", "the body holds a value that cannot be stored") from None
    return (Version(path, number, write_id, "delete" if is_delete else "put", written_at, writer, token_id),
            condition.create and not is_delete)


# -- collections ---------------------------------------------------------------------------------------------------

def _collection(row: Tuple[Any, ...]) -> Dict[str, Any]:
    return {"path": row[0], "created_at": iso(row[1]), "dropped_at": iso(row[2])}


def collections(conn: Any) -> List[Dict[str, Any]]:
    rows = conn.execute("select path, created_at, dropped_at from collections order by path").fetchall()
    return [_collection(r) for r in rows]


def clash(path: str, existing: str) -> ApiError:
    return ApiError(409, "collection_clash", "the path equals an existing collection's, or one is a prefix of the "
                    "other (dropped collections count)", extra={"collection": existing})


def create(conn: Any, path: str) -> Dict[str, Any]:
    """Create a collection; 409 `collection_clash` when its path equals another collection's or one is a prefix of
    the other, a whole segment at a time, dropped collections included (§2, §5)."""
    try:
        with conn.transaction():
            _begin_write(conn)
            conn.execute("select pg_advisory_xact_lock(%s)", (CREATE_LOCK,))
            row = conn.execute(
                "select path from collections where path = %(p)s or starts_with(%(p)s, path || '/') "
                "or starts_with(path, %(p)s || '/') order by path limit 1", {"p": path}).fetchone()
            if row is not None:
                raise clash(path, row[0])
            row = conn.execute("insert into collections (path) values (%s) returning path, created_at, dropped_at",
                               (path,)).fetchone()
    except psycopg.errors.UniqueViolation:
        raise clash(path, path) from None
    return _collection(row)


def set_dropped(conn: Any, path: str, drop: bool) -> Dict[str, Any]:
    """Drop (`drop`) or undrop a collection: set or clear its mark, with the row read FOR UPDATE (§4). 404
    `not_found` for a missing collection; dropping a dropped one is 404 `collection_dropped`, undropping a live one
    409 `not_dropped`."""
    with conn.transaction():
        _begin_write(conn)
        row = conn.execute("select dropped_at from collections where path = %s for update", (path,)).fetchone()
        if row is None:
            raise not_found("there is no such collection")
        if drop and row[0] is not None:
            raise dropped()
        if not drop and row[0] is None:
            raise ApiError(409, "not_dropped", "the collection is not dropped")
        row = conn.execute("update collections set dropped_at = " + ("now()" if drop else "null")
                           + " where path = %s returning path, created_at, dropped_at", (path,)).fetchone()
    return _collection(row)

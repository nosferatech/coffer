"""Everything between a parsed HTTP request and its answer: routing, the checks in their fixed order, and the handlers.

The checks run in the order of design.md §5, so an answer never tells a caller more than its token allows:
1. the route and method (404, 405);
2. the path's syntax and the query's (400);
3. the token (401), and whether this instance serves it (403 `admin_not_served`, §8);
4. the scope, from the address (403 `forbidden`); for the token calls, `admin` or any `mint:` scope; for a backup,
   `read` on every path of its query (and `admin` for history); for a restore, `admin` or any `write:` scope;
5. the limits (411, 413, 429, 507);
6. for a backup or a restore, once the body has arrived and before it is parsed, a place among the bulk calls in
   flight (503 `busy` past `max_bulk_requests`, or a second from one token); then the body's syntax and the
   conditional headers (400; 413 for a document whose numbers, written out in full, pass the limit);
7. the scope from the body: for a mint, every scope asked for; for a restore, `write` on every document of the file
   (403 `forbidden`);
8. whether the collection exists and is not dropped, and for a read or a delete whether the document does (404);
9. the version check (428, then 412).
Steps 8 and 9 are in `store`; the rest is here.
"""
from __future__ import annotations

import logging
import re
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl

import psycopg
import psycopg_pool

from . import backupfile, scopes, store, tokens, values
from .errors import ApiError
from .limits import BulkGuard, RateLimiter, SizeGuard
from .settings import Settings

log = logging.getLogger("coffer")

ADMIN = "admin"                   # a route's scope: the token must hold `admin`
MINTER = "minter"                 # a route's scope: the token must hold `admin` or a `mint:` scope (the token calls)
BACKUP = "backup"                 # a route's scope: `read` on every `path` of the query, and `admin` for history
WRITER = "writer"                 # a route's scope: the token must hold `admin` or a `write:` scope (a restore)
MAX_HISTORY_PAGE, HISTORY_PAGE = 1000, 100
MAX_VERSION = 2 ** 31 - 1         # the versions.version column is an integer
FORBIDDEN = "this token's scopes do not allow this call on this path"


def _no_body(n: int) -> bytes:
    raise RuntimeError("this request has no body reader")


@dataclass
class Request:
    method: str
    path: str                     # the request target without its query
    query: str
    headers: Any                  # an email.message.Message, as the standard library's server gives it
    read_body: Callable[[int], bytes] = _no_body   # reads exactly n bytes of the body, or raises ApiError


@dataclass
class Response:
    status: int
    body: Dict[str, Any]
    headers: Dict[str, str] = field(default_factory=dict)
    raw: Optional[bytes] = None   # the body already encoded, sent as it is (a listing, built part by part)


@dataclass
class Trace:
    """What the request's log line says besides method, status and duration. Never a secret or a body."""
    route: str = "-"
    token_id: Optional[str] = None
    label: Optional[str] = None
    refused: Optional[str] = None  # why a token or a write was refused
    bulk: Optional[str] = None     # the token whose bulk call holds a place in BulkGuard until its answer is ready
    slot: Optional[float] = None   # when the request's write slot was counted (to give it back on a 503)


@dataclass(frozen=True)
class Route:
    method: str
    pattern: str                  # an exact path, or one holding `{path}` once
    handler: str                  # the App method that answers it
    needs_token: bool = True
    scope: Optional[str] = None   # ADMIN, MINTER, or scopes.READ or scopes.WRITE on the address's path; None: none
    token_id: bool = False        # the `{path}` part is a token's id, not a path
    document: bool = False        # the path must be a document path (at least two segments)
    query: Tuple[str, ...] = ()   # the query parameters it takes; ("*",) ignores the query (step 1's calls)
    repeated: Tuple[str, ...] = ()  # those it takes more than once (a backup's `path`), given as a list
    body: bool = False            # it reads a JSON body (and so needs Content-Length, §5)
    restore_file: bool = False    # its body is a restore file, capped at max_restore_bytes instead of a document's
    bulk: bool = False            # a backup or a restore: bounded by max_bulk_requests (§5)
    adds_row: bool = False        # it adds a row: 507 when the database is too large (§5)
    counts: bool = False          # a write the rate limit counts (§5)

    def match(self, target: str) -> Optional[str]:
        """The `{path}` part of `target` when it fits the pattern ("" for an exact pattern), else None."""
        head, sep, tail = self.pattern.partition("{path}")
        if not sep:
            return "" if target == head else None
        if len(target) >= len(head) + len(tail) and target.startswith(head) and target.endswith(tail):
            return target[len(head):len(target) - len(tail)]
        return None


RESTORE_OPTIONS = ("dry_run", "skip_existing", "no_create", "force")

ROUTES: List[Route] = [
    Route("GET", "/v1/health", "health", needs_token=False, query=("*",)),
    Route("GET", "/v1/whoami", "whoami", query=("*",)),
    Route("GET", "/v1/docs/{path}", "get_docs", scope=scopes.READ, query=("version", "expand", "deleted")),
    Route("PUT", "/v1/docs/{path}", "put_document", scope=scopes.WRITE, document=True, body=True, adds_row=True,
          counts=True),
    Route("DELETE", "/v1/docs/{path}", "delete_document", scope=scopes.WRITE, document=True, adds_row=True,
          counts=True),
    Route("GET", "/v1/history/{path}", "history", scope=scopes.READ, document=True, query=("limit", "before")),
    Route("GET", "/v1/backup", "backup", scope=BACKUP, query=("path", "history"), repeated=("path",), bulk=True),
    Route("POST", "/v1/restore", "restore", scope=WRITER, body=True, restore_file=True, bulk=True, adds_row=True,
          counts=True, query=RESTORE_OPTIONS),
    Route("GET", "/v1/collections", "list_collections", scope=ADMIN),
    Route("POST", "/v1/collections", "create_collection", scope=ADMIN, body=True, adds_row=True),
    Route("POST", "/v1/collections/{path}/undrop", "undrop_collection", scope=ADMIN),
    Route("DELETE", "/v1/collections/{path}", "drop_collection", scope=ADMIN),
    Route("POST", "/v1/tokens", "mint_token", scope=MINTER, body=True, adds_row=True, counts=True),
    Route("GET", "/v1/tokens", "list_tokens", scope=MINTER, query=("limit", "before")),
    Route("DELETE", "/v1/tokens/{path}", "revoke_token", scope=MINTER, token_id=True),
]

_ETAG = re.compile(r"[1-9][0-9]{0,9}-[0-9a-f]{8}")
_WHOLE = re.compile(r"[1-9][0-9]{0,9}")
_LENGTH = re.compile(r"[0-9]{1,18}")
# An expiry (RFC 3339): a date and a time with seconds, up to six digits of fraction, and a zone that must be given.
_TIME = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,6}))?"
                   r"(?:(Z)|([+-])([0-9]{2}):([0-9]{2}))")
# The latest expiry taken: before the year 9999 ends anywhere, so that every time zone can still write it out.
LATEST_EXPIRY = datetime(9999, 1, 1, tzinfo=timezone.utc)
MINT_KEYS = {"label", "scopes", "expires"}


def iso(moment: Optional[datetime]) -> Optional[str]:
    return store.iso(moment)


def bad_request(message: str) -> ApiError:
    return ApiError(400, "bad_request", message)


class Capped:
    """An answer built part by part from encoded bytes and joined once (a listing, a backup): 413 `too_large` with
    `message` as soon as its length would pass `cap`, or the documents counted with `document` would pass
    `max_documents`, so an answer that is too large is refused before it is all in memory (§5, §6)."""

    def __init__(self, cap: int, message: str, max_documents: Optional[int] = None):
        self.cap, self.message, self.max_documents = cap, message, max_documents
        self.parts: List[bytes] = []
        self.total = 0
        self.documents = 0

    def document(self) -> None:
        self.documents += 1
        if self.max_documents is not None and self.documents > self.max_documents:
            raise ApiError(413, "too_large", self.message)

    def add(self, part: bytes) -> None:
        self.total += len(part)
        if self.total > self.cap:
            raise ApiError(413, "too_large", self.message)
        self.parts.append(part)

    def join(self) -> bytes:
        return b"".join(self.parts)


@dataclass(frozen=True)
class Call:
    """A request that passed the checks of steps 1 to 6: what its handler needs."""
    req: Request
    path: str
    query: Dict[str, Any]         # each parameter's value; a list for a repeated one (a backup's `path`)
    token: Optional[tokens.Token]
    body: Any = None              # a document's text, a parsed JSON object, a MintRequest or a RestoreFile
    condition: Optional[store.Condition] = None
    trace: Optional[Trace] = None


@dataclass(frozen=True)
class MintRequest:
    """A mint body that passed step 6."""
    label: str
    scopes: Tuple[str, ...]
    expires: Optional[datetime]


def expiry(value: Any) -> datetime:
    """An expiry asked for in a mint body: an RFC 3339 time with its zone (`Z` or `+hh:mm`), whole seconds or up to
    six digits of fraction, no later than LATEST_EXPIRY; in UTC. 400 for anything else."""
    m = _TIME.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        raise bad_request("expires must be a time such as 2026-11-28T10:00:00Z, with its zone, or null")
    year, month, day, hour, minute, second = (int(g) for g in m.groups()[:6])
    if second == 60:
        raise bad_request("expires may not fall on a leap second (seconds 00 to 59)")
    fraction = int((m.group(7) or "0").ljust(6, "0"))
    try:
        if m.group(8):
            zone = timezone.utc
        else:
            offset = timedelta(hours=int(m.group(10)), minutes=int(m.group(11)))
            if int(m.group(11)) > 59:
                raise ValueError("minutes")
            zone = timezone(-offset if m.group(9) == "-" else offset)
        moment = datetime(year, month, day, hour, minute, second, fraction, tzinfo=zone).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise bad_request("expires is not a time that exists") from None
    if moment >= LATEST_EXPIRY:
        raise bad_request("expires must be before the year 9999")
    return moment


class App:
    def __init__(self, settings: Settings, pool: "psycopg_pool.ConnectionPool", health_timeout: float = 2.0):
        self.settings = settings
        self.pool = pool
        self.health_timeout = health_timeout
        self.limiter = RateLimiter(settings.writes_per_minute)
        self.size = SizeGuard(settings.max_database_bytes, self._database_size)
        self.bulk = BulkGuard(settings.max_bulk_requests)

    def release(self, trace: Trace) -> None:
        """Give back the bulk call's place, if the request took one. `handle` calls it once the answer is ready,
        whatever it is (a body that never arrived and the request deadline are answers too), so every way out of a
        request releases it. Not after the answer is sent: a client that reads one answer and at once sends its next
        bulk call with the same token could then arrive before the place is given back, and get 503."""
        if trace.bulk is not None:
            self.bulk.leave(trace.bulk)
            trace.bulk = None

    def _database_size(self) -> int:
        with self.pool.connection() as conn:
            return conn.execute("select pg_database_size(current_database())").fetchone()[0]

    def handle(self, req: Request) -> Tuple[Response, Trace]:
        """The answer to `req`, and what its log line records. Never raises."""
        trace = Trace()
        try:
            return self._handle(req, trace)
        finally:
            self.release(trace)

    def _handle(self, req: Request, trace: Trace) -> Tuple[Response, Trace]:
        try:
            route, path = self.route(req)                                          # 1
            trace.route = route.pattern
            query = self.check_address(route, path, req.query)                     # 2
            token = self.authenticate(req, trace) if route.needs_token else None   # 3
            self.authorize(route, token, path, query)                              # 4
            length = self.check_limits(route, req, token, trace, query)            # 5
            call = self.parse(route, req, path, query, token, length, trace)       # 6
            self.authorize_body(route, call)                                       # 7
            handler: Callable[[Call], Response] = getattr(self, route.handler)
            return handler(call), trace                                            # 8, 9
        except ApiError as e:
            return Response(e.status, e.body(), e.headers), trace
        except psycopg.OperationalError:
            # This includes the pool's timeout (a PoolTimeout is an OperationalError): no connection in time means
            # the database is down or every connection is in use, and the answer is the same as health's.
            e = ApiError(503, "unavailable", "the database cannot be reached; try again", headers={"Retry-After": "5"})
            return Response(e.status, e.body(), e.headers), trace
        except Exception as e:  # a bug: answer 500 and keep serving
            log.error("unhandled %s on %s", type(e).__name__, trace.route, exc_info=True)
            e = ApiError(500, "internal", "the service failed")
            return Response(e.status, e.body(), e.headers), trace

    # -- 1: the route and method -------------------------------------------------------------------------------

    @staticmethod
    def route(req: Request) -> Tuple[Route, str]:
        """The route for the request's path and method, with the path it carries; 404 for an unknown path, 405 for
        a known path with another method (with `Allow`)."""
        allowed = set()
        for r in ROUTES:
            path = r.match(req.path)
            if path is None:
                continue
            if r.method == req.method:
                return r, path
            allowed.add(r.method)
        if allowed:
            raise ApiError(405, "method_not_allowed", "this address does not take that method",
                           headers={"Allow": ", ".join(sorted(allowed))})
        raise ApiError(404, "not_found", "there is nothing at this address")

    # -- 2: the address's syntax -------------------------------------------------------------------------------

    @staticmethod
    def check_address(route: Route, path: str, query: str) -> Dict[str, Any]:
        """400 for a path that breaks §2's rules (a percent sign included), a document address whose path has one
        segment, or a query the route does not take: an unknown or repeated parameter, or a bad value. A backup
        takes `path` once or more (each a valid path); a restore's `skip_existing` and `force` contradict."""
        if route.token_id:
            if not tokens.ID_FORM.fullmatch(path):
                raise bad_request("a token's id is 16 lowercase hexadecimal digits")
        elif "{path}" in route.pattern:
            if not scopes.valid_path(path):
                raise bad_request("the path breaks the rules of a path: segments of a-z, 0-9, '-', '_' and '.', "
                                  "starting with a letter or digit, at most 64 characters each and 200 in all")
            if route.document and "/" not in path:
                raise bad_request("a document's path has at least two segments: its collection's and its own")
        if route.query == ("*",):
            return {}                 # health and whoami ignore their query, as in step 1
        out: Dict[str, Any] = {}
        for name, value in parse_qsl(query, keep_blank_values=True):
            if name not in route.query:
                raise bad_request("this call does not take that query parameter")
            if name in route.repeated:
                if not scopes.valid_path(value):
                    raise bad_request("a path breaks the rules of a path")
                out.setdefault(name, []).append(value)
                continue
            if name in out:
                raise bad_request("a query parameter is given twice")
            if name == "before" and route.handler == "list_tokens":
                if not tokens.ID_FORM.fullmatch(value):
                    raise bad_request("before must be a token's id, as next gives it")
            elif name in ("version", "before", "limit"):
                if not _WHOLE.fullmatch(value) or int(value) > MAX_VERSION:
                    raise bad_request(f"{name} must be a whole number from 1 to {MAX_VERSION}")
                if name == "limit" and int(value) > MAX_HISTORY_PAGE:
                    raise bad_request(f"limit is at most {MAX_HISTORY_PAGE}")
            elif value not in ("0", "1"):
                raise bad_request(f"{name} must be 1 or 0")
            out[name] = value
        if route.handler == "backup" and "path" not in out:
            raise bad_request("a backup names at least one path: ?path=<collection or subtree>")
        if out.get("skip_existing") == "1" and out.get("force") == "1":
            raise bad_request("skip_existing and force contradict each other: give one of them")
        return out

    # -- 3: the token ------------------------------------------------------------------------------------------

    def authenticate(self, req: Request, trace: Trace) -> tokens.Token:
        """The request's token, if it is good and this instance serves it.

        401 for a missing, malformed, unknown, revoked or expired token, or one whose minter is revoked or expired
        (§3); the answer does not say which, the log line does. 403 `admin_not_served` for a token with the `admin`
        scope on an instance that does not serve admin (§8).
        """
        headers = req.headers.get_all("Authorization") or []
        if len(headers) > 1:
            secret, reason = None, tokens.MALFORMED
        else:
            secret, reason = tokens.from_header(headers[0] if headers else None)
        if secret is None:
            trace.refused = reason
            raise self._unauthorized(reason)
        with self.pool.connection() as conn:
            verdict = tokens.check(conn, secret)
        if isinstance(verdict, tokens.Refused):
            trace.refused = verdict.reason
            if verdict.row is not None:
                trace.token_id, trace.label = verdict.row.id, verdict.row.label
            raise self._unauthorized(verdict.reason)
        trace.token_id, trace.label = verdict.id, verdict.label
        if not self.settings.serves_admin and scopes.is_admin(verdict.scopes):
            trace.refused = "admin not served"
            raise ApiError(403, "admin_not_served", "this instance does not accept admin tokens")
        return verdict

    @staticmethod
    def _unauthorized(reason: Optional[str]) -> ApiError:
        if reason == tokens.MISSING:
            message = "a token is required: send Authorization: Bearer <token>"
        elif reason == tokens.MALFORMED:
            message = "the Authorization header does not hold a Coffer token"
        else:
            message = "the token is unknown, revoked or expired"
        return ApiError(401, "unauthorized", message, headers={"WWW-Authenticate": "Bearer"})

    # -- 4: the scope from the address -------------------------------------------------------------------------

    @staticmethod
    def authorize(route: Route, token: Optional[tokens.Token], path: str, query: Dict[str, Any]) -> None:
        """403 `forbidden` when the token's scopes do not cover the call. It looks at nothing stored, so the answer
        is the same, byte for byte, whether or not anything is at the path (§5). A backup needs `read` on every path
        it names, and `admin` for history (§6); a restore needs `admin` or some `write:` scope here, and the rest at
        step 7."""
        if route.scope is None:
            return
        assert token is not None
        if route.scope == ADMIN:
            allowed = scopes.is_admin(token.scopes)
        elif route.scope == MINTER:
            allowed = scopes.may_mint_at_all(token.scopes)
        elif route.scope == BACKUP:
            allowed = (all(scopes.covers(token.scopes, scopes.READ, p) for p in query["path"])
                       and (query.get("history") != "1" or scopes.is_admin(token.scopes)))
        elif route.scope == WRITER:
            allowed = scopes.may_write_at_all(token.scopes)
        else:
            allowed = scopes.covers(token.scopes, route.scope, path)
        if not allowed:
            raise ApiError(403, "forbidden", FORBIDDEN)

    # -- 5: the limits -----------------------------------------------------------------------------------------

    def check_limits(self, route: Route, req: Request, token: Optional[tokens.Token], trace: Trace,
                     query: Dict[str, Any]) -> int:
        """§5's limits, in their order: 411 for a body without Content-Length (or sent with Transfer-Encoding), 413
        for one larger than the document limit, or for a restore the restore file limit (judged from
        Content-Length, before anything is read), 429 for a token past its writes a minute, 507 when the database
        is larger than its limit. A restore takes one slot here, a dry run included, before its body is read, as
        every write request does, so a token that sends bodies slowly pays for each attempt; the documents it would
        write
        take theirs once it knows them (`restore`). A dry run adds no row, so it is not refused with 507. Returns
        the body's length (0 for a route without a body)."""
        length = 0
        if route.body:
            if req.headers.get_all("Transfer-Encoding"):
                raise ApiError(411, "length_required", "send the body with Content-Length, not Transfer-Encoding")
            given = req.headers.get_all("Content-Length") or []
            if not given:
                raise ApiError(411, "length_required", "a body needs Content-Length")
            if len(given) > 1 or not _LENGTH.fullmatch(given[0].strip()):
                raise bad_request("Content-Length must be given once, as a whole number")
            length = int(given[0].strip())
            if route.restore_file and length > self.settings.max_restore_bytes:
                raise ApiError(413, "too_large", f"a restore file is at most {self.settings.max_restore_bytes} bytes")
            if not route.restore_file and length > self.settings.max_document_bytes:
                raise ApiError(413, "too_large", f"a document is at most {self.settings.max_document_bytes} bytes")
        if route.adds_row:
            assert token is not None
            dry_run = route.handler == "restore" and query.get("dry_run") == "1"
            full = not dry_run and self.size.over()
            exempt = not route.counts or scopes.is_admin(token.scopes)
            stamps: List[float] = []
            wait = None if exempt else self.limiter.take(token.id, record=not full, stamps=stamps)
            trace.slot = stamps[0] if stamps else None
            if wait is not None:
                trace.refused = "write limit"
                raise ApiError(429, "too_many_writes",
                               f"this token may make {self.settings.writes_per_minute} writes a minute; "
                               f"try again in {wait} s", headers={"Retry-After": str(wait)})
            if full:
                trace.refused = "database full"
                raise ApiError(507, "database_full", "the database is larger than its limit; an admin must make "
                               "room before anything more is written")
        return length

    # -- 6: the body's syntax and the conditional headers ------------------------------------------------------

    def parse(self, route: Route, req: Request, path: str, query: Dict[str, str], token: Optional[tokens.Token],
              length: int, trace: Optional[Trace] = None) -> Call:
        body: Any = None
        raw = req.read_body(length) if route.body else b""
        if route.bulk:
            assert token is not None and trace is not None
            self.enter_bulk(token, trace)
        if route.body:
            if route.restore_file:
                return Call(req, path, query, token, self.restore_file(raw), None, trace)
            try:
                if route.handler == "put_document":
                    body = values.document(raw, self.settings.max_document_bytes)
                else:
                    body = values.json_object(raw)
            except values.TooLarge as e:
                raise ApiError(413, "too_large", str(e)) from None
            except values.Refused as e:
                raise bad_request(str(e)) from None
            if route.handler == "mint_token":
                body = self.mint_request(body)
        condition = None
        if route.handler in ("put_document", "delete_document"):
            condition = self.condition(req, delete=route.handler == "delete_document")
        return Call(req, path, query, token, body, condition, trace)

    def enter_bulk(self, token: tokens.Token, trace: Trace) -> None:
        """A place among the bulk calls in flight (§5), taken once the body has arrived and before it is parsed: a
        body that arrives slowly, or never, holds no place, so slow senders cannot keep others from backing up and
        restoring. 503 `busy` past `max_bulk_requests`, or for a token that already has one in flight; that refusal
        gives back the write slot step 5 took, so a 503 takes none. The place is given back when the answer is
        ready (`release`)."""
        if not self.bulk.enter(token.id):
            if trace.slot is not None:
                self.limiter.give_back(token.id, trace.slot)
                trace.slot = None
            trace.refused = "bulk calls in flight"
            raise ApiError(503, "busy", "the instance is serving as many backups and restores as it may, or this "
                           "token already has one in flight; try again in a moment", headers={"Retry-After": "1"})
        trace.bulk = token.id

    def restore_file(self, raw: bytes) -> backupfile.RestoreFile:
        """The restore file (§6): 400 when it is not one a restore takes; when documents in it break the rules of
        §2, 413 if every problem is a size and 400 otherwise, listing each document and the rule it broke."""
        try:
            return backupfile.parse(raw, self.settings.max_document_bytes, self.settings.max_restore_documents)
        except backupfile.FileError as e:
            raise bad_request(str(e)) from None
        except backupfile.TooManyDocuments as e:
            raise ApiError(413, "too_large", str(e)) from None
        except backupfile.Problems as e:
            status, code = (413, "too_large") if e.too_large else (400, "bad_request")
            raise ApiError(status, code, "documents in the file break the rules of a document (design.md section 2)",
                           extra={"problems": e.problems, "problems_total": e.total}) from None

    @staticmethod
    def mint_request(body: Dict[str, Any]) -> "MintRequest":
        """The mint body (§3, §5): `label` and `scopes`, and `expires` when one is asked for, nothing else. 400 for
        an unknown key, a label that breaks §3's rules, a scope list that is empty, longer than MAX_SCOPES, holds
        something that is not a valid scope or holds one scope twice, and an expiry that is not an RFC 3339 time
        with its zone or is later than LATEST_EXPIRY. Who may mint these scopes is step 7's question."""
        if not set(body) <= MINT_KEYS or not {"label", "scopes"} <= set(body):
            raise bad_request('the body is {"label": "...", "scopes": [...]} with an optional "expires", and '
                              "nothing else")
        label, asked, expires = body["label"], body["scopes"], body.get("expires")
        if not tokens.valid_label(label):
            raise bad_request(f"label must have 1 to {tokens.MAX_LABEL} characters, no spaces around it, no control "
                              "or format characters and no line separators")
        if not isinstance(asked, list) or not 1 <= len(asked) <= tokens.MAX_SCOPES:
            raise bad_request(f"scopes must be a list of 1 to {tokens.MAX_SCOPES} scopes")
        if not all(isinstance(s, str) and scopes.valid_scope(s) for s in asked):
            raise bad_request("every scope must be admin, or read:, write: or mint: followed by a valid path")
        if len(set(asked)) != len(asked):
            raise bad_request("scopes holds a scope twice")
        return MintRequest(label, tuple(asked), None if expires is None else expiry(expires))

    # -- 7: the scope from the body ----------------------------------------------------------------------------

    @staticmethod
    def authorize_body(route: Route, call: Call) -> None:
        """403 `forbidden` when a mint asks for a scope its token may not mint (§3), or when a restore names a
        document its token may not write (§6): every document of the file, whether or not the restore would write
        it, and the path of a collection that lists no documents. Judged from the token's scopes and the body
        alone, never from anything stored, so the answer is the same, byte for byte, as step 4's and whatever is or
        is not at the paths. Creating a collection needs `admin`, which step 8 judges: a missing collection stops
        the restore (§6)."""
        if route.handler == "mint_token":
            assert call.token is not None
            if not all(scopes.may_mint(call.token.scopes, s) for s in call.body.scopes):
                raise ApiError(403, "forbidden", FORBIDDEN)
        elif route.handler == "restore":
            assert call.token is not None
            held = call.token.scopes
            for c in call.body.collections:
                paths = [d.path for d in c.documents] or [c.path]
                if not all(scopes.covers(held, scopes.WRITE, p) for p in paths):
                    raise ApiError(403, "forbidden", FORBIDDEN)

    @staticmethod
    def condition(req: Request, delete: bool) -> Optional[store.Condition]:
        """The version a write names (§4, §5). `If-Match` holds one etag, with or without quotes and with or without
        `W/`. Refused with 400: `If-Match: *`, a list, a malformed etag, both headers at once, `If-None-Match` other
        than `*`, and `If-None-Match` on a delete. Neither header gives None (428 comes at step 9)."""
        match = req.headers.get_all("If-Match") or []
        none_match = req.headers.get_all("If-None-Match") or []
        if match and none_match:
            raise bad_request("send If-Match or If-None-Match, not both")
        if none_match:
            if delete:
                raise bad_request("a delete names its version with If-Match; it does not take If-None-Match")
            if len(none_match) > 1 or none_match[0].strip() != "*":
                raise bad_request("If-None-Match takes only *, to create a document")
            return store.Condition(create=True)
        if match:
            value = match[0].strip()
            if len(match) > 1 or value == "*":
                raise bad_request("If-Match must name one version by its etag; * is not taken")
            if value.startswith("W/"):
                value = value[2:]
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            if not _ETAG.fullmatch(value):
                raise bad_request("If-Match must hold one etag, such as \"7-3fa9c2e1\"")
            return store.Condition(etag=value)
        return None

    # -- handlers: steps 8 and 9 -------------------------------------------------------------------------------

    def health(self, call: Call) -> Response:
        """200 when the service and the database answer, 503 when the database does not (§5)."""
        try:
            with self.pool.connection(timeout=self.health_timeout) as conn:
                conn.execute("select 1").fetchone()
        except psycopg.Error:              # the pool's timeout included
            raise ApiError(503, "unavailable", "the database does not answer", headers={"Retry-After": "5"}) from None
        return Response(200, {"status": "ok"})

    def whoami(self, call: Call) -> Response:
        """The token's id, label, scopes and effective expiry (§3, §5)."""
        token = call.token
        assert token is not None
        return Response(200, {"id": token.id, "label": token.label, "scopes": list(token.scopes),
                              "expires": iso(token.expires)})

    def get_docs(self, call: Call) -> Response:
        """A collection's listing or a document (§5): the collections decide which the path is."""
        with self.pool.connection() as conn:
            place = store.locate(conn, call.path)
            if place.is_collection:
                if "version" in call.query:
                    raise bad_request("version is taken by a document, not a collection")
                return self._listing(conn, call)
            if "expand" in call.query or "deleted" in call.query:
                raise bad_request("expand and deleted are taken by a collection, not a document")
            version = int(call.query["version"]) if "version" in call.query else None
            v = store.read(conn, call.path, version)
        return Response(200, v.envelope(with_body=True), {"ETag": f'"{v.etag}"'})

    def _listing(self, conn: Any, call: Call) -> Response:
        """The collection's documents, with their bodies when `expand=1`. The whole answer is at most
        `max_restore_bytes`, the rule of a backup (§5, §6): each document's part is encoded to bytes as it is read
        and counted, so a listing that would pass the cap is refused with 413 `too_large` before it is all in
        memory, and the answer is joined once."""
        expand = call.query.get("expand") == "1"
        cap = self.settings.max_restore_bytes
        out = Capped(cap, f"the listing is larger than {cap} bytes: "
                     + ("list without expand and read the documents one at a time" if expand
                        else "the collection holds more than one answer may carry"))
        out.add(store.dumps({"collection": call.path, "documents": []}).encode("utf-8")[:-2])   # without "]}"
        # Closed before the 413 leaves, so that the connection's stream is ended before it goes back to the pool.
        with closing(store.listing(conn, call.path, include_deleted=call.query.get("deleted") == "1",
                                   with_bodies=expand)) as rows:
            for i, v in enumerate(rows):
                out.add((b"," if i else b"") + store.dumps(v.envelope(with_body=expand)).encode("utf-8"))
        out.add(b"]}")
        return Response(200, {}, raw=out.join())

    def put_document(self, call: Call) -> Response:
        return self._write(call, call.body)

    def delete_document(self, call: Call) -> Response:
        return self._write(call, None)

    def _write(self, call: Call, body: Optional[str]) -> Response:
        token = call.token
        assert token is not None
        with self.pool.connection() as conn:
            v, created = store.write(conn, call.path, body, call.condition, token.id, token.label)
        return Response(201 if created else 200, v.envelope(), {"ETag": f'"{v.etag}"'})

    def history(self, call: Call) -> Response:
        """The document's versions without bodies, newest first, a page at a time (§5)."""
        limit = int(call.query.get("limit", HISTORY_PAGE))
        before = int(call.query["before"]) if "before" in call.query else None
        with self.pool.connection() as conn:
            if store.locate(conn, call.path).is_collection:
                raise store.not_found("there is no such document")
            versions, following = store.history(conn, call.path, limit, before)
        return Response(200, {"path": call.path, "versions": [v.envelope() for v in versions], "next": following})

    def backup(self, call: Call) -> Response:
        """A backup file of the collections at or below each path (§6), from one read-only snapshot, so that it is a
        state the store was in. Counted as it is encoded: a backup larger than `max_restore_bytes` is refused with
        413 `too_large`, as a listing is, before it is all in memory."""
        history = call.query.get("history") == "1"
        cap = self.settings.max_restore_bytes
        most = self.settings.max_restore_documents
        out = Capped(cap, f"the backup is larger than {cap} bytes or holds more than {most} collections and "
                     "documents together, the most one restore takes: back up fewer paths at a time", most)
        with self.pool.connection() as conn:
            with conn.transaction():
                made_at = store.begin_snapshot(conn)
                chosen = store.backup_collections(conn, call.query["path"], history)
                out.add(store.dumps({"format": backupfile.FORMAT, "made_at": iso(made_at),
                                     "collections": []}).encode("utf-8")[:-2])                # without "]}"
                for i, (path, dropped_at) in enumerate(chosen):
                    out.document()                   # a collection entry counts as a restore counts it
                    head: Dict[str, Any] = {"path": path}
                    if dropped_at is not None:
                        head["dropped_at"] = iso(dropped_at)
                    head["documents"] = []
                    out.add((b"," if i else b"") + store.dumps(head).encode("utf-8")[:-2])   # without "]}"
                    with closing(store.backup_documents(conn, path, history)) as rows:
                        if history:
                            self._history_documents(out, rows)
                        else:
                            for j, v in enumerate(rows):
                                out.document()
                                out.add((b"," if j else b"") + store.dumps(v.envelope(with_body=True)).encode("utf-8"))
                    out.add(b"]}")
                out.add(b"]}")
        return Response(200, {}, raw=out.join())

    @staticmethod
    def _history_documents(out: Capped, rows: Any) -> None:
        """Every version of each document, grouped: `{"path": ..., "versions": [...]}`, oldest first (§6)."""
        current = None
        for v in rows:
            if v.path != current:
                out.document()                       # a document, not a version, counts
                if current is not None:
                    out.add(b"]},")
                out.add(b'{"path":' + store.dumps(v.path).encode("utf-8") + b',"versions":[')
                current = v.path
            else:
                out.add(b",")
            out.add(store.dumps(v.envelope(with_body=True)).encode("utf-8"))
        if current is not None:
            out.add(b"]}")

    def restore(self, call: Call) -> Response:
        """Load a restore file by the table of §6, all or nothing. 200 with the report; 409 `restore_stopped` with
        the report when it stopped (a conflict, a dropped, missing or clashing collection), nothing written; a dry
        run answers what the real restore would, and writes nothing.

        The documents a restore writes count toward the token's writes a minute (§5): it took one slot at step 5,
        and a real restore that would write n documents takes n - 1 more before it writes, all or nothing, or is
        refused whole with 429 (the slot of step 5 stays taken). Admin tokens are exempt."""
        token = call.token
        assert token is not None
        admin = scopes.is_admin(token.scopes)
        options = store.RestoreOptions(**{name: call.query.get(name) == "1" for name in RESTORE_OPTIONS})
        per_minute = self.settings.writes_per_minute

        def take_slots(n: int) -> None:
            if admin or n <= 1:
                return
            wait = self.limiter.take(token.id, n - 1)
            if wait is not None:
                if call.trace is not None:
                    call.trace.refused = "write limit"
                if n > per_minute:
                    message = (f"this restore would write {n} documents, and this token may write at most "
                               f"{per_minute} a minute: restore fewer documents at a time, or ask an admin")
                else:
                    message = (f"this restore would write {n} documents, more than this token may write now "
                               f"({per_minute} a minute); try again in {wait} s")
                raise ApiError(429, "too_many_writes", message, headers={"Retry-After": str(wait)})

        with self.pool.connection() as conn:
            stopped, report = store.restore(conn, call.body, token.id, token.label, admin, options, take_slots)
        if stopped:
            return Response(409, {"error": "restore_stopped",
                                  "message": "the restore stopped and wrote nothing: see the report", "report": report})
        return Response(200, report)

    def list_collections(self, call: Call) -> Response:
        with self.pool.connection() as conn:
            return Response(200, {"collections": store.collections(conn)})

    def create_collection(self, call: Call) -> Response:
        body = call.body
        if set(body) != {"path"}:
            raise bad_request('the body is {"path": "<collection path>"} and nothing else')
        path = body["path"]
        if not isinstance(path, str) or not scopes.valid_path(path):
            raise bad_request("path breaks the rules of a path")
        with self.pool.connection() as conn:
            return Response(201, store.create(conn, path))

    def mint_token(self, call: Call) -> Response:
        """A new token, minted by the calling one; the answer carries its secret, the one time it is shown (§3)."""
        token, asked = call.token, call.body
        assert token is not None
        with self.pool.connection() as conn:
            try:
                minted = tokens.mint(conn, token.id, asked.label, list(asked.scopes), asked.expires)
            except tokens.PastExpiry as e:
                raise bad_request(str(e)) from None
            except tokens.NeverAccepted:
                # A token the token check would refuse is not minted (§3): the caller may not mint it.
                raise ApiError(403, "forbidden", FORBIDDEN) from None
        if isinstance(minted, tokens.Refused):
            # The minter was revoked or expired between the token check and the mint (§3): it is no longer good.
            if call.trace is not None:
                call.trace.refused = minted.reason
            raise self._unauthorized(minted.reason)
        return Response(201, minted)

    def list_tokens(self, call: Call) -> Response:
        """The tokens the calling one may see, newest first, a page at a time (§3, §5)."""
        token = call.token
        assert token is not None
        limit = int(call.query.get("limit", HISTORY_PAGE))
        with self.pool.connection() as conn:
            try:
                page, following = tokens.listing(conn, token, limit, call.query.get("before"))
            except tokens.BadCursor as e:
                raise bad_request(str(e)) from None
        return Response(200, {"tokens": page, "next": following})

    def revoke_token(self, call: Call) -> Response:
        """Revoke a token the calling one may see (§3); 404 `not_found` alike for another's token and for none."""
        token = call.token
        assert token is not None
        with self.pool.connection() as conn:
            revoked = tokens.revoke(conn, token, call.path)
        if revoked is None:
            raise ApiError(404, "not_found", "there is no such token among those this token may revoke")
        return Response(200, revoked)

    def drop_collection(self, call: Call) -> Response:
        with self.pool.connection() as conn:
            return Response(200, store.set_dropped(conn, call.path, drop=True))

    def undrop_collection(self, call: Call) -> Response:
        with self.pool.connection() as conn:
            return Response(200, store.set_dropped(conn, call.path, drop=False))

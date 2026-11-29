"""Everything between a parsed HTTP request and its answer: routing, the token check and the handlers.

The checks run in the order of design.md §5: the route and method (404, 405), then the token (401), then whether
this instance serves the token (403 `admin_not_served`, §8), then the handler. Steps 2 and 3 of §12 add the path
syntax, the scopes, the limits and the body between these.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import psycopg
import psycopg_pool

from . import scopes, tokens
from .errors import ApiError
from .settings import Settings

log = logging.getLogger("coffer")


@dataclass
class Request:
    method: str
    path: str                     # the request target without its query
    query: str
    headers: Any                  # an email.message.Message, as the standard library's server gives it


@dataclass
class Response:
    status: int
    body: Dict[str, Any]
    headers: Dict[str, str] = field(default_factory=dict)


@dataclass
class Trace:
    """What the request's log line says besides method, status and duration. Never a secret or a body."""
    route: str = "-"
    token_id: Optional[str] = None
    label: Optional[str] = None
    refused: Optional[str] = None  # why a token was refused


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    handler: str                  # the App method that answers it
    needs_token: bool


ROUTES: List[Route] = [
    Route("GET", "/v1/health", "health", needs_token=False),
    Route("GET", "/v1/whoami", "whoami", needs_token=True),
]


def iso(moment: Optional[datetime]) -> Optional[str]:
    """A time as ISO 8601 in UTC with a `Z`, as the design's examples write it."""
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class App:
    def __init__(self, settings: Settings, pool: "psycopg_pool.ConnectionPool", health_timeout: float = 2.0):
        self.settings = settings
        self.pool = pool
        self.health_timeout = health_timeout

    def handle(self, req: Request) -> Tuple[Response, Trace]:
        """The answer to `req`, and what its log line records. Never raises."""
        trace = Trace()
        try:
            route = self.route(req)
            trace.route = route.path
            token = self.authenticate(req, trace) if route.needs_token else None
            handler: Callable[[Request, Optional[tokens.Token]], Response] = getattr(self, route.handler)
            return handler(req, token), trace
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

    # -- the checks, in order ----------------------------------------------------------------------------------

    @staticmethod
    def route(req: Request) -> Route:
        """The route for the request's path and method; 404 for an unknown path, 405 for a known path with another
        method (with `Allow`)."""
        allowed = sorted({r.method for r in ROUTES if r.path == req.path})
        for r in ROUTES:
            if r.path == req.path and r.method == req.method:
                return r
        if allowed:
            raise ApiError(405, "method_not_allowed", "this address does not take that method",
                           headers={"Allow": ", ".join(allowed)})
        raise ApiError(404, "not_found", "there is nothing at this address")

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

    # -- handlers: (request, token or None) -> Response ----------------------------------------------------------

    def health(self, req: Request, token: None) -> Response:
        """200 when the service and the database answer, 503 when the database does not (§5)."""
        try:
            with self.pool.connection(timeout=self.health_timeout) as conn:
                conn.execute("select 1").fetchone()
        except psycopg.Error:              # the pool's timeout included
            raise ApiError(503, "unavailable", "the database does not answer", headers={"Retry-After": "5"}) from None
        return Response(200, {"status": "ok"})

    def whoami(self, req: Request, token: tokens.Token) -> Response:
        """The token's id, label, scopes and effective expiry (§3, §5)."""
        return Response(200, {"id": token.id, "label": token.label, "scopes": list(token.scopes),
                              "expires": iso(token.expires)})

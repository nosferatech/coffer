"""The one exception a handler raises to answer with an error (design.md §5)."""
from __future__ import annotations

from typing import Any, Dict, Optional


class ApiError(Exception):
    """An error answer: the HTTP status, a short code a client can act on, a sentence for people, and optional extra
    fields and headers. The answer's body is `{"error": code, "message": message, **extra}`. A message never repeats
    what the client sent."""

    def __init__(self, status: int, code: str, message: str, *, extra: Optional[Dict[str, Any]] = None,
                 headers: Optional[Dict[str, str]] = None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message
        self.extra = extra or {}
        self.headers = headers or {}

    def body(self) -> Dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.extra}

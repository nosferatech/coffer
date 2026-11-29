"""Document values (design.md §2): whether a request body is a document Coffer can keep, and how large it counts.

Pure: no database, no request. `document` takes the body's bytes and returns the text to store, or raises Refused
(400) or TooLarge (413).

A document is one JSON object. Coffer keeps the value, not the bytes, in a Postgres `jsonb` column, so the body must
be a value Postgres can store and whose meaning is not left open:
- valid UTF-8 without a byte order mark, and valid JSON (RFC 8259): no NaN or Infinity;
- an object at the top level, with no key given twice in any object (RFC 8259 leaves their meaning open, and
  Postgres would keep the last one silently);
- no `\\u0000` and no lone surrogate escape (`\\ud800`) in any string or key: Postgres cannot store either;
- nested at most MAX_DEPTH arrays and objects deep;
- numbers that Postgres `numeric` can hold: at most 131072 digits before the decimal point and 16383 after it.

The size limit measures the bytes sent, with each number counted at the length it has written out in full, because
Postgres keeps a number's value and returns it that way: the 8-byte `1e131071` comes back as 131,072 digits. That
length is computed from the literal's digits and exponent, never by writing the number out.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, List

MAX_DEPTH = 100
MAX_INTEGER_DIGITS = 131072      # Postgres numeric: digits before the decimal point
MAX_FRACTION_DIGITS = 16383      # Postgres numeric: digits after the decimal point

# A string (so that brackets inside one are skipped), or a bracket. Used only to count depth before parsing, so that
# the parser never recurses deeper than MAX_DEPTH + 1.
_DEPTH_TOKENS = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[\[\]{}]', re.DOTALL)


class Refused(ValueError):
    """The body is not a document Coffer can keep (400). The message says why and never repeats the body."""


class TooLarge(ValueError):
    """The document counts as larger than the limit (413)."""


def written_length(literal: str) -> int:
    """The length of a JSON number as Postgres writes it out in full: every digit before the decimal point, and as
    many after it as the literal's scale. Raises Refused for a number Postgres numeric cannot hold.
    Computed from the digits and the exponent; the number is never written out."""
    try:
        sign, digits, exponent = Decimal(literal).as_tuple()
    except InvalidOperation:          # not reachable for what the JSON parser hands over; kept as a guard
        raise Refused("the body holds a number that is not valid") from None
    assert isinstance(exponent, int)
    count = len(digits)
    if exponent >= 0:
        integer = 1 if digits == (0,) else count + exponent
        scale = 0
    else:
        scale = -exponent
        integer = max(count - scale, 1)
    if integer > MAX_INTEGER_DIGITS or scale > MAX_FRACTION_DIGITS:
        raise Refused("the body holds a number too large or too precise to store")
    return sign + integer + (1 + scale if scale else 0)


def _check_depth(text: str) -> None:
    depth = 0
    for m in _DEPTH_TOKENS.finditer(text):
        c = m.group()[0]
        if c in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise Refused(f"the body is nested more than {MAX_DEPTH} levels deep")
        elif c in "]}":
            depth -= 1


def _check_string(s: str) -> None:
    if "\x00" in s:
        raise Refused("the body holds the character \\u0000, which cannot be stored")
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        raise Refused("the body holds a lone surrogate escape (such as \\ud800), which cannot be stored") from None


def document(raw: bytes, max_bytes: int) -> str:
    """The body as the text to store, when it is a document Coffer keeps (see the module's rules).
    Raises Refused (400) or TooLarge (413)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the body is not valid UTF-8") from None
    if text.startswith("\ufeff"):
        raise Refused("the body starts with a byte order mark")
    _check_depth(text)
    extra = [0]                       # bytes the numbers add when written out in full

    def number(literal: str) -> None:
        extra[0] += max(0, written_length(literal) - len(literal))

    def constant(name: str) -> None:
        raise Refused(f"the body holds {name}, which is not JSON")

    def obj(pairs: List[Any]) -> dict:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise Refused("the body gives a key twice in one object")
        return out

    try:
        value = json.loads(text, parse_int=number, parse_float=number, parse_constant=constant,
                           object_pairs_hook=obj)
    except Refused:
        raise
    except (ValueError, RecursionError):
        raise Refused("the body is not valid JSON") from None
    if not isinstance(value, dict):
        raise Refused("a document is a JSON object")
    stack: List[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, v in item.items():
                _check_string(key)
                stack.append(v)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            _check_string(item)
    if len(raw) + extra[0] > max_bytes:
        raise TooLarge(f"a document is at most {max_bytes} bytes, counting each number written out in full")
    return text


def json_object(raw: bytes) -> dict:
    """A small JSON object body (the body of a call other than a put), or Refused. The same rules as a document
    except the size, which the caller has checked from Content-Length."""
    return json.loads(document(raw, len(raw) * 2 + 2 ** 20))

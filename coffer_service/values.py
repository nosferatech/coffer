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

The size limit holds twice (§2): for the bytes sent, and for the stored form, the text Postgres returns for the value.
So the body of any read, sent back byte for byte, is accepted, and no document reads back larger than the limit. The
stored length is computed while parsing, never by building the text, the way Postgres writes `jsonb`:
- objects and arrays with ", " between members and ": " after a key, `{}` and `[]` when empty, and no other white
  space;
- strings in double quotes, with `"`, `\\` and the controls \\b \\f \\n \\r \\t as two characters, every other
  control character as six (`\\u0001`), and everything else as its UTF-8 bytes (`/` and non-ASCII unescaped);
- numbers written out in full: the 8-byte `1e131071` comes back as 131,072 digits, `-0` as `0`. That length is
  computed from the literal's digits and exponent, never by writing the number out;
- `true`, `false` and `null` as themselves.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, List

MAX_DEPTH = 100
MAX_INTEGER_DIGITS = 131072      # Postgres numeric: digits before the decimal point
MAX_FRACTION_DIGITS = 16383      # Postgres numeric: digits after the decimal point

# A quote or a bracket: what the depth count looks for. A plain character class, so a search keeps no state.
_STRUCTURE = re.compile(r'["\[\]{}]')


def string_end(text: "str | bytes", start: int, end: int) -> int:
    """Where the JSON string that opens with the quote at `text[start]` ends: the index just after its closing quote,
    or -1 when none comes before `end`. It finds the next quote, then any backslash before it, and skips the escaped
    character after each backslash; each part of the text is looked at a fixed number of times, and nothing is kept
    per escape. (A regular expression with a repeated group, such as `"[^"\\]*(?:\\.[^"\\]*)*"`, keeps state for
    every pass of the group in Python's engine: about 80 bytes per escape, so 16 MiB of escaped quotes cost more
    than a GiB.) What is between the quotes is not checked here."""
    quote, backslash = ('"', "\\") if isinstance(text, str) else (b'"', b"\\")
    i, q = start + 1, -1
    while True:
        if q < i:
            q = text.find(quote, i, end)
            if q < 0:
                return -1
        b = text.find(backslash, i, q)
        if b < 0:
            return q + 1
        i = b + 2


class Refused(ValueError):
    """The body is not a document Coffer can keep (400). The message says why and never repeats the body."""


class TooLarge(ValueError):
    """The document counts as larger than the limit (413)."""


class Number(Decimal):
    """A JSON number as parsed: its exact decimal value, and `written`, its length as Postgres writes it out."""

    __slots__ = ("written",)


def number(literal: str) -> Number:
    """The JSON number `literal` with its written-out length: every digit before the decimal point, and as many after
    it as the literal's scale; no sign for zero, which Postgres keeps as 0. Raises Refused for a number Postgres
    numeric cannot hold. Computed from the digits and the exponent; the number is never written out."""
    try:
        value = Number(literal)
    except InvalidOperation:          # an exponent beyond what Decimal holds is beyond numeric too
        raise Refused("the body holds a number too large or too precise to store") from None
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    count = len(digits)
    zero = digits == (0,)
    if exponent >= 0:
        integer = 1 if zero else count + exponent
        scale = 0
    else:
        scale = -exponent
        integer = max(count - scale, 1)
    if integer > MAX_INTEGER_DIGITS or scale > MAX_FRACTION_DIGITS:
        raise Refused("the body holds a number too large or too precise to store")
    value.written = (0 if zero else sign) + integer + (1 + scale if scale else 0)
    return value


def written_length(literal: str) -> int:
    """The length of the JSON number `literal` as Postgres writes it out (see `number`)."""
    return number(literal).written


def _check_depth(text: str) -> None:
    """Refuse a body nested more than MAX_DEPTH deep, before it is parsed, so that the parser never recurses deeper
    than MAX_DEPTH + 1. Brackets inside strings do not count. A string that never ends refuses the body at once: it
    is not JSON. The scan is linear in the body and keeps nothing per character."""
    depth, i, n = 0, 0, len(text)
    while True:
        m = _STRUCTURE.search(text, i)
        if m is None:
            return
        at = m.start()
        c = text[at]
        if c == '"':
            i = string_end(text, at, n)
            if i < 0:
                raise Refused("the body is not valid JSON")
            continue
        i = at + 1
        if c in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise Refused(f"the body is nested more than {MAX_DEPTH} levels deep")
        else:
            depth -= 1


# Characters jsonb writes escaped: two characters for these, six (\\u00XX) for every other control character.
_SHORT_ESCAPES = {'"': 1, "\\": 1, "\b": 1, "\f": 1, "\n": 1, "\r": 1, "\t": 1}
_ESCAPED = re.compile("[" + re.escape('"\\') + chr(0) + "-" + chr(31) + "]")


def stored_string_length(s: str) -> int:
    """The length of the string `s` as jsonb writes it, quotes included. Raises Refused for `\\u0000` or a lone
    surrogate, neither of which Postgres can store."""
    if "\x00" in s:
        raise Refused("the body holds the character \\u0000, which cannot be stored")
    try:
        length = len(s.encode("utf-8"))
    except UnicodeEncodeError:
        raise Refused("the body holds a lone surrogate escape (such as \\ud800), which cannot be stored") from None
    for m in _ESCAPED.finditer(s):
        length += _SHORT_ESCAPES.get(m.group(), 5)
    return length + 2


_CONSTANTS = {True: 4, False: 5}      # "true", "false"; null is 4 as well


class Parsed:
    """A body that passed the rules: its value (numbers as Number), its text, and the length of its stored form."""

    __slots__ = ("value", "text", "stored")

    def __init__(self, value: Any, text: str, stored: int):
        self.value, self.text, self.stored = value, text, stored


def parse(raw: bytes) -> Parsed:
    """The body as a JSON object Coffer can keep (see the module's rules), with the length of its stored form.
    Raises Refused, and nothing else, for anything else."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the body is not valid UTF-8") from None
    if text.startswith("\ufeff"):
        raise Refused("the body starts with a byte order mark")
    _check_depth(text)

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
    stored = 0
    stack: List[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stored += 2 + 2 * max(len(item) - 1, 0)                 # {} and ", " between members
            for key, v in item.items():
                stored += stored_string_length(key) + 2             # the key and ": "
                stack.append(v)
        elif isinstance(item, list):
            stored += 2 + 2 * max(len(item) - 1, 0)                 # [] and ", " between elements
            stack.extend(item)
        elif isinstance(item, str):
            stored += stored_string_length(item)
        elif isinstance(item, Number):
            stored += item.written
        else:
            stored += _CONSTANTS.get(item, 4)                       # true, false, null
    return Parsed(value, text, stored)


def document(raw: bytes, max_bytes: int) -> str:
    """The body as the text to store, when it is a document Coffer keeps and fits `max_bytes` both as sent and as
    stored (see the module's rules). Raises Refused (400) or TooLarge (413)."""
    parsed = parse(raw)
    if len(raw) > max_bytes or parsed.stored > max_bytes:
        raise TooLarge(f"a document is at most {max_bytes} bytes, both as sent and as stored (with the store's "
                       "spacing, and each number written out in full)")
    return parsed.text


def json_object(raw: bytes) -> dict:
    """A JSON object body of a call other than a put, by the same rules as a document except the size, which the
    caller has checked from Content-Length; numbers keep their exact value (as Number). Raises Refused only."""
    return parse(raw).value

"""The file a restore loads (design.md §6): a backup file without history, parsed from its bytes.

Pure: no database, no request. `parse` takes the body of `POST /v1/restore` and returns a RestoreFile, or raises
FileError (400: the file is not a backup file a restore takes), TooManyDocuments (413: more collection entries and
documents together than `max_restore_documents`, counted as they are met, so the parse stops at the first one over)
or Problems (one or more documents break the rules of §2: 413 when every problem is a size, else 400).

What a restore file holds (§6):
- at the top, `format` ("coffer-backup/1") and `collections`, and optionally `made_at` (a string, ignored);
- in each collection, `path` and `documents`;
- in each document, `path` (its collection's path plus one segment) and `body` (a document, §2), and optionally
  `etag` (`<version>-<8 hexadecimal digits>`), and `version`, `written_at`, `writer` and `writer_id`, which are
  checked for their type and otherwise ignored (a restore records its own writer, §6).
Any other key, a key given twice in one object, a document path given twice, and two collections whose paths are
equal or one below the other are refused. So is a file with history (a document's `versions`, a collection's
`dropped_at`): loading one is not built (§12, step 5). So is a document marked `deleted`: a restore never deletes.

Memory and time. A file may be as large as `max_restore_bytes` (16 MiB), and as Python objects a JSON value can take
tens of times its size. So the file is never parsed as a whole: this parser reads only the envelope's few fields into
Python values and finds each document's body as a span of the bytes. Every scan is bounded by what its field may be
and keeps nothing per character: an envelope string or number (a key, a path, an etag, a label, a time) is at most
MAX_ENVELOPE_FIELD bytes and is refused, unscanned past that, when longer; a body, of any kind, is scanned at most one
byte past the document limit and is "too large" when it goes on, never handed on. Strings are scanned by
`values.string_end`, not by a regular expression with a repeated group, which in Python's engine keeps state for
every escape. Each body is then checked alone by `values.document` (every rule of §2, its size both as sent and as
stored) and its parsed value dropped. What is kept is the file's bytes and, per document, its path, its etag and
where its body lies.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set

from . import scopes, values

FORMAT = "coffer-backup/1"
MAX_PROBLEMS = 100                   # documents listed in one refusal; the total is given as well
MAX_ENVELOPE_FIELD = 4096            # bytes: the longest key, string or number of the envelope (outside the bodies)

_WS = re.compile(rb"[ \t\n\r]*")
_NUMBER = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_LITERAL = re.compile(rb"true|false|null")
# What the scan for the end of an object or array looks for: a quote or a bracket (a plain class: no state is kept).
_STRUCTURE = re.compile(rb'["\[\]{}]')
_ETAG = re.compile(r"[1-9][0-9]{0,9}-[0-9a-f]{8}")
_WHOLE = re.compile(rb"[1-9][0-9]*")

HISTORY = ("this is a backup with history; loading one is not built yet (design.md section 12, step 5): restore a "
           "backup made without history")


class FileError(ValueError):
    """The body is not a restore file (400). The message says why and never repeats the file's content."""


class TooManyDocuments(ValueError):
    """The file holds more collection entries and documents together than one restore takes (413)."""


class Problems(ValueError):
    """Documents in the file break the rules of §2. `problems` lists up to MAX_PROBLEMS of them as {"path", "problem"},
    or {"at", "problem"} with the document's place (`collections[0].documents[2]`) when its path is not known yet;
    `total` counts them all; and `too_large` is true when every one is a size (413), false when any is another rule
    (400)."""

    def __init__(self, problems: List[Dict[str, Any]], total: int, too_large: bool):
        super().__init__(f"{total} documents in the file break the rules of a document")
        self.problems, self.total, self.too_large = problems, total, too_large


class Document(NamedTuple):
    path: str
    etag: Optional[str]           # None when the file gives none
    start: int                    # where its body lies in the file's bytes
    end: int


class Collection(NamedTuple):
    path: str
    documents: List[Document]


class RestoreFile:
    """A parsed restore file: its collections in the file's order, and the bytes the bodies are read from."""

    __slots__ = ("raw", "collections")

    def __init__(self, raw: bytes, collections: List[Collection]):
        self.raw, self.collections = raw, collections

    def body(self, d: Document) -> str:
        """The document's body as sent, already checked by `values.document`."""
        return self.raw[d.start:d.end].decode("utf-8")


def _invalid() -> FileError:
    return FileError("the file is not valid JSON")


class _Parser:
    def __init__(self, raw: bytes, max_document_bytes: int, max_documents: int):
        self.raw, self.pos, self.max = raw, 0, max_document_bytes
        self.max_documents, self.entries = max_documents, 0
        self.at_collection = self.at_document = 0          # where the parse is, for a problem without a path
        self.problems: List[Dict[str, Any]] = []
        self.total = 0
        self.only_sizes = True

    # -- tokens --------------------------------------------------------------------------------------------------

    def ws(self) -> None:
        self.pos = _WS.match(self.raw, self.pos).end()

    def peek(self) -> bytes:
        return self.raw[self.pos:self.pos + 1]

    def expect(self, c: bytes) -> None:
        self.ws()
        if self.peek() != c:
            raise _invalid()
        self.pos += 1

    def too_long(self) -> FileError:
        return FileError(f"a key or field of the file's envelope is longer than {MAX_ENVELOPE_FIELD} bytes")

    def string(self) -> str:
        """A string of the envelope (a key or a field): at most MAX_ENVELOPE_FIELD bytes between its quotes, and a
        longer one is refused without being scanned past that bound."""
        self.ws()
        start = self.pos
        if self.peek() != b'"':
            raise _invalid()
        bound = start + MAX_ENVELOPE_FIELD + 2
        end = values.string_end(self.raw, start, min(bound, len(self.raw)))
        if end < 0:
            raise self.too_long() if bound <= len(self.raw) else _invalid()
        self.pos = end
        try:
            return json.loads(self.raw[start:end].decode("utf-8"))
        except ValueError:            # invalid UTF-8, a bad escape, a control character
            raise _invalid() from None

    def scalar(self) -> Any:
        """A string, number, true, false or null of the envelope, as its Python value (a number as its literal's
        bytes), at most MAX_ENVELOPE_FIELD bytes long."""
        self.ws()
        c = self.peek()
        if c == b'"':
            return self.string()
        if c in (b"{", b"["):
            raise FileError("a field of the file's envelope holds an object or array where a single value belongs")
        bound = self.pos + MAX_ENVELOPE_FIELD + 1
        m = _NUMBER.match(self.raw, self.pos, bound) or _LITERAL.match(self.raw, self.pos, bound)
        if m is None:
            raise _invalid()
        if m.end() >= bound:
            raise self.too_long()
        self.pos = m.end()
        literal = m.group()
        return {b"true": True, b"false": False, b"null": None}.get(literal, literal)

    def skip_value(self, where: Callable[[], Dict[str, Any]]) -> int:
        """Move past one JSON value, a document's body, without making it a Python value, and return where it
        starts. Whatever its kind, it is scanned at most one byte past the document limit: one that goes on past it
        stops the parse as too large (413), with what was found so far."""
        self.ws()
        start = self.pos
        limit = start + self.max + 1
        bound = min(limit, len(self.raw))
        c = self.peek()
        if c == b'"':
            end = values.string_end(self.raw, start, bound)
        elif c in (b"{", b"["):
            end = self.container_end(start, bound)
        else:
            m = _NUMBER.match(self.raw, start, bound) or _LITERAL.match(self.raw, start, bound)
            if m is None:
                raise FileError("a document's body is not a JSON value")
            end = m.end() if m.end() < limit else -1
        if end < 0:
            if bound == limit:
                self.problem(where(), f"larger than {self.max} bytes", size=True)
                raise Problems(self.problems, self.total, self.only_sizes)
            raise FileError("the file ends inside a document's body")
        self.pos = end
        return start

    def container_end(self, start: int, bound: int) -> int:
        """The end of the object or array at `start` (just after its closing bracket), or -1 when it does not end
        before `bound`. Brackets inside strings are skipped; the kinds of brackets are not matched here, which
        `values.document` judges on the span."""
        raw, depth, i = self.raw, 0, start
        while True:
            m = _STRUCTURE.search(raw, i, bound)
            if m is None:
                return -1
            at = m.start()
            c = raw[at]
            if c == 0x22:                                    # a quote
                i = values.string_end(raw, at, bound)
                if i < 0:
                    return -1
                continue
            i = at + 1
            if c in (0x7B, 0x5B):                            # { [
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    return i

    def obj(self, on_key: Callable[[str], None], what: str) -> None:
        """An object (`what` names it in a refusal): each key once, its value read by `on_key`."""
        self.ws()
        if self.peek() != b"{":
            raise FileError(f"{what} must be an object")
        self.pos += 1
        self.ws()
        if self.peek() == b"}":
            self.pos += 1
            return
        seen: Set[str] = set()
        while True:
            key = self.string()
            if key in seen:
                raise FileError("the file gives a key twice in one object")
            seen.add(key)
            self.expect(b":")
            on_key(key)
            self.ws()
            if self.peek() == b",":
                self.pos += 1
                continue
            self.expect(b"}")
            return

    def array(self, on_item: Callable[[], None], what: str) -> None:
        """A list (`what` names it in a refusal), each item read by `on_item`."""
        self.ws()
        if self.peek() != b"[":
            raise FileError(f"{what} must be a list")
        self.pos += 1
        self.ws()
        if self.peek() == b"]":
            self.pos += 1
            return
        while True:
            on_item()
            self.ws()
            if self.peek() == b",":
                self.pos += 1
                continue
            self.expect(b"]")
            return

    # -- the format ----------------------------------------------------------------------------------------------

    def file(self) -> List[Collection]:
        if self.raw.startswith(b"\xef\xbb\xbf"):
            raise FileError("the file starts with a byte order mark")
        top: Dict[str, Any] = {}
        collections: List[Collection] = []

        def key(k: str) -> None:
            if k == "format":
                top[k] = self.scalar()
                if top[k] != FORMAT:
                    raise FileError(f'format must be "{FORMAT}"')
            elif k == "made_at":
                top[k] = self.scalar()
                if not isinstance(top[k], str):
                    raise FileError("made_at must be a string")
            elif k == "collections":
                top[k] = True

                def item() -> None:
                    self.at_collection = len(collections)
                    collections.append(self.collection())
                self.array(item, "collections")
            else:
                raise FileError('a backup file holds "format", "made_at" and "collections", and nothing else')
        self.obj(key, "a backup file")
        self.ws()
        if self.pos != len(self.raw):
            raise _invalid()
        if "format" not in top or "collections" not in top:
            raise FileError('a backup file needs "format" and "collections"')
        return collections

    def count(self) -> None:
        """Count one collection entry or document toward `max_restore_documents`: the parse stops at the first over."""
        self.entries += 1
        if self.entries > self.max_documents:
            raise TooManyDocuments(f"a restore file holds at most {self.max_documents} collections and documents "
                                   "together: restore fewer at a time")

    def collection(self) -> Collection:
        self.count()
        fields: Dict[str, Any] = {}
        documents: List[Document] = []

        def key(k: str) -> None:
            if k == "path":
                fields[k] = self.scalar()
                if not scopes.valid_path(fields[k]):
                    raise FileError("a collection's path breaks the rules of a path")
            elif k == "documents":
                fields[k] = True

                def item() -> None:
                    self.at_document = len(documents)
                    documents.append(self.document())
                self.array(item, "documents")
            elif k == "dropped_at":
                raise FileError(HISTORY)
            else:
                raise FileError('a collection in a backup file holds "path" and "documents", and nothing else')
        self.obj(key, "each collection")
        if "path" not in fields or "documents" not in fields:
            raise FileError('each collection needs "path" and "documents"')
        for d in documents:
            if d.path.rpartition("/")[0] != fields["path"]:
                raise FileError("a document's path must be its collection's path and one more segment")
        return Collection(fields["path"], documents)

    def document(self) -> Document:
        self.count()
        fields: Dict[str, Any] = {}

        def where() -> Dict[str, Any]:
            if "path" in fields:
                return {"path": fields["path"]}
            return {"at": f"collections[{self.at_collection}].documents[{self.at_document}]"}

        def key(k: str) -> None:
            if k == "body":
                start = self.skip_value(where)
                fields[k] = (start, self.pos)
                return
            if k == "versions":
                raise FileError(HISTORY)
            if k == "deleted":
                raise FileError("the file holds a deleted document; a restore never deletes, and a backup without "
                                "history holds none")
            if k not in ("path", "etag", "version", "written_at", "writer", "writer_id"):
                raise FileError('a document in a backup file holds "path", "body" and optionally "etag", '
                                '"version", "written_at", "writer" and "writer_id", and nothing else')
            value = fields[k] = self.scalar()
            if k == "path":
                if not scopes.valid_path(value) or "/" not in value:
                    raise FileError("a document's path breaks the rules of a document's path")
            elif k == "etag":
                if not isinstance(value, str) or not _ETAG.fullmatch(value):
                    raise FileError('an etag must be a version and 8 hexadecimal digits, such as "7-3fa9c2e1"')
            elif k == "version":
                if not isinstance(value, bytes) or not _WHOLE.fullmatch(value):
                    raise FileError("a document's version must be a whole number from 1")
            elif k == "writer_id":
                if value is not None and not isinstance(value, str):
                    raise FileError("writer_id must be a string or null")
            elif not isinstance(value, str):
                raise FileError(f"a document's {k} must be a string")
        self.obj(key, "each document")
        if "path" not in fields or "body" not in fields:
            raise FileError('each document needs "path" and "body"')
        start, end = fields["body"]
        self.check_body(fields["path"], start, end)
        return Document(fields["path"], fields.get("etag"), start, end)

    def check_body(self, path: str, start: int, end: int) -> None:
        """Every rule of §2 for the body at raw[start:end]. One over the document limit as sent is too large without
        being parsed."""
        if end - start > self.max:
            self.problem({"path": path}, f"larger than {self.max} bytes", size=True)
            return
        try:
            values.document(self.raw[start:end], self.max)
        except values.TooLarge:
            self.problem({"path": path}, f"larger than {self.max} bytes, as sent or as stored (with the store's "
                         "spacing, and each number written out in full)", size=True)
        except values.Refused as e:
            self.problem({"path": path}, str(e).replace("the body", "the document"), size=False)

    def problem(self, where: Dict[str, Any], problem: str, size: bool) -> None:
        self.total += 1
        self.only_sizes = self.only_sizes and size
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(dict(where, problem=problem))


def parse(raw: bytes, max_document_bytes: int, max_documents: int) -> RestoreFile:
    """The restore file in `raw` (see the module's rules). Raises FileError, TooManyDocuments or Problems, and
    nothing else."""
    p = _Parser(raw, max_document_bytes, max_documents)
    try:
        collections = p.file()
    except RecursionError:            # not reachable: the envelope's depth is fixed; kept as a backstop
        raise _invalid() from None
    if p.total:
        raise Problems(p.problems, p.total, p.only_sizes)
    _check_paths(collections)
    return RestoreFile(raw, collections)


def _check_paths(collections: List[Collection]) -> None:
    """No document path twice; no two collections equal or one below the other (§2's prefix rule, which the store
    would refuse anyway, judged here from the file alone)."""
    paths = [c.path for c in collections]
    names = set(paths)
    if len(names) != len(paths):
        raise FileError("the file names a collection twice")
    for p in paths:
        segments = p.split("/")
        if any("/".join(segments[:i]) in names for i in range(1, len(segments))):
            raise FileError("two collections in the file are one below the other")
    seen: Set[str] = set()
    for c in collections:
        for d in c.documents:
            if d.path in seen:
                raise FileError("the file names a document twice")
            seen.add(d.path)

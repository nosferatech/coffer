"""The file a restore loads (design.md §6): a backup file without history, parsed from its bytes.

Pure: no database, no request. `parse` takes the body of `POST /v1/restore` and returns a RestoreFile, or raises
FileError (400: the file is not a backup file a restore takes), TooManyDocuments (413: more documents than
`max_restore_documents`, counted as they are met, so the parse stops at the first one over) or Problems (one or more
documents break the rules of §2: 413 when every problem is a size, else 400).

What a restore file holds (§6):
- at the top, `format` ("coffer-backup/1") and `collections`, and optionally `made_at` (a string, ignored);
- in each collection, `path` and `documents`;
- in each document, `path` (its collection's path plus one segment) and `body` (a document, §2), and optionally
  `etag` (`<version>-<8 hexadecimal digits>`), and `version`, `written_at`, `writer` and `writer_id`, which are
  checked for their type and otherwise ignored (a restore records its own writer, §6).
Any other key, a key given twice in one object, a document path given twice, and two collections whose paths are
equal or one below the other are refused. So is a file with history (a document's `versions`, a collection's
`dropped_at`): loading one is not built (§12, step 5). So is a document marked `deleted`: a restore never deletes.

Memory. A file may be as large as `max_restore_bytes` (16 MiB), and as Python objects a JSON value can take tens of
times its size. So the file is never parsed as a whole: this parser reads only the envelope's few fields into
Python values and finds each document's body as a span of the bytes, with a scan that is linear in the body's
length and gives up once the body is larger than the document limit. Each body is then checked alone by
`values.document` (every rule of §2, its size both as sent and as stored) and its parsed value dropped. What is kept
is the file's bytes and, per document, its path, its etag and where its body lies.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set

from . import scopes, values

FORMAT = "coffer-backup/1"
MAX_PROBLEMS = 100                   # documents listed in one refusal; the total is given as well

_WS = re.compile(rb"[ \t\n\r]*")
_STRING = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)
_NUMBER = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_LITERAL = re.compile(rb"true|false|null")
# The scan for the end of an object or array: a whole string (brackets inside are skipped), a quote that starts a
# string which never ends (the scan stops there, so it never retries the string pattern at every later quote), or a
# bracket. The characters between these are skipped by the search itself.
_TOKENS = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"|"|[\[\]{}]', re.DOTALL)
_ETAG = re.compile(r"[1-9][0-9]{0,9}-[0-9a-f]{8}")
_WHOLE = re.compile(rb"[1-9][0-9]*")

HISTORY = ("this is a backup with history; loading one is not built yet (design.md section 12, step 5): restore a "
           "backup made without history")


class FileError(ValueError):
    """The body is not a restore file (400). The message says why and never repeats the file's content."""


class TooManyDocuments(ValueError):
    """The file holds more documents than one restore takes (413)."""


class Problems(ValueError):
    """Documents in the file break the rules of §2. `problems` lists up to MAX_PROBLEMS of them as {"path", "problem"}
    (path None when it is not a valid path), `total` counts them all, and `too_large` is true when every one is a
    size (413), false when any is another rule (400)."""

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
        self.max_documents, self.documents = max_documents, 0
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

    def string(self) -> str:
        self.ws()
        m = _STRING.match(self.raw, self.pos)
        if m is None:
            raise _invalid()
        self.pos = m.end()
        try:
            return json.loads(m.group().decode("utf-8"))
        except ValueError:            # invalid UTF-8, a bad escape, a control character
            raise _invalid() from None

    def scalar(self) -> Any:
        """A string, number, true, false or null, as its Python value (a number as its literal's bytes)."""
        self.ws()
        if self.peek() == b'"':
            return self.string()
        m = _NUMBER.match(self.raw, self.pos) or _LITERAL.match(self.raw, self.pos)
        if m is None:
            raise FileError("a field of the file's envelope holds an object or array where a single value belongs")
        self.pos = m.end()
        literal = m.group()
        return {b"true": True, b"false": False, b"null": None}.get(literal, literal)

    def skip_value(self, path: Callable[[], Optional[str]]) -> int:
        """Move past one JSON value without making it a Python value, and return where it starts. An object or array
        is scanned linearly for its end; one larger than the document limit stops the parse (413)."""
        self.ws()
        start = self.pos
        c = self.peek()
        if c == b'"':
            self.string()
            return start
        if c not in (b"{", b"["):
            self.scalar()
            return start
        depth = 0
        limit = start + self.max
        for m in _TOKENS.finditer(self.raw, start):
            if m.start() >= limit:
                # Larger than any document may be: the parse stops here, with what it found so far.
                self.problem(path(), f"larger than {self.max} bytes", size=True)
                raise Problems(self.problems, self.total, self.only_sizes)
            token = m.group()
            if token == b'"':
                raise _invalid()
            if token in (b"{", b"["):
                depth += 1
            elif token in (b"}", b"]"):
                depth -= 1
                if depth == 0:
                    self.pos = m.end()
                    return start
        raise _invalid()              # the file ends inside the value

    def obj(self, on_key: Callable[[str], None]) -> None:
        """An object: each key once, its value read by `on_key`."""
        self.expect(b"{")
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

    def array(self, on_item: Callable[[], None]) -> None:
        self.expect(b"[")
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
                self.array(lambda: collections.append(self.collection()))
            else:
                raise FileError('a backup file holds "format", "made_at" and "collections", and nothing else')
        self.obj(key)
        self.ws()
        if self.pos != len(self.raw):
            raise _invalid()
        if "format" not in top or "collections" not in top:
            raise FileError('a backup file needs "format" and "collections"')
        return collections

    def collection(self) -> Collection:
        fields: Dict[str, Any] = {}
        documents: List[Document] = []

        def key(k: str) -> None:
            if k == "path":
                fields[k] = self.scalar()
                if not scopes.valid_path(fields[k]):
                    raise FileError("a collection's path breaks the rules of a path")
            elif k == "documents":
                fields[k] = True
                self.array(lambda: documents.append(self.document()))
            elif k == "dropped_at":
                raise FileError(HISTORY)
            else:
                raise FileError('a collection in a backup file holds "path" and "documents", and nothing else')
        self.obj(key)
        if "path" not in fields or "documents" not in fields:
            raise FileError('each collection needs "path" and "documents"')
        for d in documents:
            if d.path.rpartition("/")[0] != fields["path"]:
                raise FileError("a document's path must be its collection's path and one more segment")
        return Collection(fields["path"], documents)

    def document(self) -> Document:
        self.documents += 1
        if self.documents > self.max_documents:
            raise TooManyDocuments(f"a restore file holds at most {self.max_documents} documents: restore fewer "
                                   "documents at a time")
        fields: Dict[str, Any] = {}

        def key(k: str) -> None:
            if k == "body":
                start = self.skip_value(lambda: fields.get("path"))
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
        self.obj(key)
        if "path" not in fields or "body" not in fields:
            raise FileError('each document needs "path" and "body"')
        start, end = fields["body"]
        self.check_body(fields["path"], start, end)
        return Document(fields["path"], fields.get("etag"), start, end)

    def check_body(self, path: str, start: int, end: int) -> None:
        try:
            values.document(self.raw[start:end], self.max)
        except values.TooLarge:
            self.problem(path, f"larger than {self.max} bytes, as sent or as stored (with the store's spacing, "
                               "and each number written out in full)", size=True)
        except values.Refused as e:
            self.problem(path, str(e).replace("the body", "the document"), size=False)

    def problem(self, path: Optional[str], problem: str, size: bool) -> None:
        self.total += 1
        self.only_sizes = self.only_sizes and size
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append({"path": path, "problem": problem})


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

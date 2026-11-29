"""The settings file (design.md §8): JSON, checked strictly, so that a typo stops the start instead of being ignored.

    {
      "database": "host=localhost dbname=coffer user=coffer",
      "listen_address": "127.0.0.1",
      "listen_port": 8080,
      "serves_admin": true
    }

Required: `database` (a libpq connection string without a password), `listen_address`, `listen_port` and
`serves_admin` (whether this instance accepts admin tokens, §8; there is no default, so that a public instance
never serves admin by omission). The other keys are optional and have the defaults in OPTIONAL.
An unknown key, a key given twice, or a value of the wrong type or outside its range is refused.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from .connstr import PasswordInConnectionString, refuse_password

KiB, MiB, GiB = 1024, 1024 ** 2, 1024 ** 3
MAX_FILE = 64 * KiB

# name: (default, lowest, highest)
OPTIONAL: Dict[str, Tuple[int, int, int]] = {
    # The limits of §5. Defined and checked here; the service enforces them from step 2 of §12.
    "max_document_bytes": (256 * KiB, 1 * KiB, 64 * MiB),
    "max_restore_bytes": (16 * MiB, 1 * KiB, 1 * GiB),
    # Documents in one restore file, and in one backup (so that every backup can be restored).
    "max_restore_documents": (10000, 1, 10000000),
    # Backups and restores in flight at once in an instance (a token may have one at a time).
    "max_bulk_requests": (2, 1, 1000),
    "writes_per_minute": (30, 1, 100000),
    "max_database_bytes": (1 * GiB, 1 * MiB, 1024 ** 5),
    # How much the process does at once: database connections, and client connections served at once (more get
    # an immediate 503).
    "pool_size": (8, 1, 100),
    "max_connections": (32, 1, 1000),
}
REQUIRED = ("database", "listen_address", "listen_port", "serves_admin")


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    database: str
    listen_address: str
    listen_port: int
    serves_admin: bool
    max_document_bytes: int = OPTIONAL["max_document_bytes"][0]
    max_restore_bytes: int = OPTIONAL["max_restore_bytes"][0]
    max_restore_documents: int = OPTIONAL["max_restore_documents"][0]
    max_bulk_requests: int = OPTIONAL["max_bulk_requests"][0]
    writes_per_minute: int = OPTIONAL["writes_per_minute"][0]
    max_database_bytes: int = OPTIONAL["max_database_bytes"][0]
    pool_size: int = OPTIONAL["pool_size"][0]
    max_connections: int = OPTIONAL["max_connections"][0]


def _whole(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise SettingsError(f"{name} must be a whole number from {low} to {high}")
    return value


def parse(doc: Any) -> Settings:
    """Settings from a parsed JSON value; raises SettingsError naming the first problem."""
    if not isinstance(doc, dict):
        raise SettingsError("the settings must be a JSON object")
    unknown = sorted(k for k in doc if k not in REQUIRED and k not in OPTIONAL)
    if unknown:
        raise SettingsError(f"unknown setting: {unknown[0][:60]!r}")
    for name in REQUIRED:
        if name not in doc:
            raise SettingsError(f"{name} is required")
    database = doc["database"]
    if not isinstance(database, str) or not database.strip():
        raise SettingsError("database must be a connection string")
    try:
        refuse_password(database)
    except PasswordInConnectionString as e:
        raise SettingsError(f"database: {e}") from None
    address = doc["listen_address"]
    if not isinstance(address, str) or not address or address != address.strip():
        raise SettingsError("listen_address must be an address, such as 127.0.0.1")
    if not isinstance(doc["serves_admin"], bool):
        raise SettingsError("serves_admin must be true or false")
    values = {name: _whole(name, doc.get(name, default), low, high)
              for name, (default, low, high) in OPTIONAL.items()}
    return Settings(database=database, listen_address=address,
                    listen_port=_whole("listen_port", doc["listen_port"], 0, 65535),
                    serves_admin=doc["serves_admin"], **values)


def _no_duplicates(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SettingsError(f"setting given twice: {key[:60]!r}")
        out[key] = value
    return out


def load(path: str) -> Settings:
    """Read and check the settings file at `path`; raises SettingsError."""
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE + 1)
    except OSError as e:
        raise SettingsError(f"cannot read the settings file: {e.strerror}") from None
    if len(raw) > MAX_FILE:
        raise SettingsError("the settings file is larger than 64 KiB")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except SettingsError:
        raise
    except ValueError:
        raise SettingsError("the settings file is not valid JSON") from None
    return parse(doc)

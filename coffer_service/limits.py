"""Three limits of design.md §5, kept in memory by each instance: writes per minute per token, the database's size,
and the bulk calls (backups and restores) in flight.

Both take their clock as an argument (`time.monotonic` by default), so tests move time instead of waiting.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Set

WINDOW = 60.0           # seconds: the rate limit's sliding window
SIZE_EVERY = 60.0       # seconds: the database's size is measured at most this often


class RateLimiter:
    """At most `per_window` writes per token in any `window` seconds (§5: 30 a minute, counted in memory per
    instance). Every write request that passes the limit checks takes a slot, whatever its outcome; a refused one
    (429, or 507 through `record=False`) takes none."""

    def __init__(self, per_window: int, clock: Callable[[], float] = time.monotonic, window: float = WINDOW):
        self.per_window, self.clock, self.window = per_window, clock, window
        self._lock = threading.Lock()
        self._seen: Dict[str, Deque[float]] = {}

    def take(self, key: str, n: int = 1, record: bool = True, stamps: Optional[List[float]] = None) -> Optional[int]:
        """None when `key` may make `n` more writes now (and, with `record`, counts them, adding the moment they are
        counted at to `stamps` when it is given); otherwise the whole seconds until it may (at least 1), and nothing
        is counted. All or nothing: `n` writes fit or none do."""
        with self._lock:
            now = self.clock()
            if len(self._seen) > 4096:
                self._sweep(now)
            times = self._seen.get(key)
            if times is not None:
                while times and times[0] <= now - self.window:
                    times.popleft()
            count = len(times) if times else 0
            if count + n > self.per_window:
                if not times or n > self.per_window:
                    return math.ceil(self.window)
                # The slot that frees first is the (count + n - per_window)-th oldest.
                frees_at = times[count + n - self.per_window - 1] + self.window
                return max(1, math.ceil(frees_at - now))
            if record:
                if times is None:
                    times = self._seen[key] = deque()
                times.extend([now] * n)
                if stamps is not None:
                    stamps.append(now)
            elif times is not None and not times:
                del self._seen[key]
            return None

    def give_back(self, key: str, at: float) -> None:
        """Uncount one write `key` was counted for at the moment `at` (a stamp `take` gave): for a request refused
        later by a limit whose refusal takes no slot (503 `busy`, §5)."""
        with self._lock:
            times = self._seen.get(key)
            if times is not None and at in times:
                times.remove(at)

    def _sweep(self, now: float) -> None:
        for key in [k for k, t in self._seen.items() if not t or t[-1] <= now - self.window]:
            del self._seen[key]


class BulkGuard:
    """At most `limit` bulk calls (backups and restores, dry runs included) in flight in this instance, and at most one
    per token (§5). A call that would pass either is refused at once. The set holds only the tokens with a call in
    flight, so its size is the number of calls in flight and it cannot grow past `limit`."""

    def __init__(self, limit: int):
        self.limit = limit
        self._lock = threading.Lock()
        self._in_flight: Set[str] = set()

    def enter(self, token_id: str) -> bool:
        """True, and the call counted, when there is room for it; False otherwise, and nothing counted."""
        with self._lock:
            if token_id in self._in_flight or len(self._in_flight) >= self.limit:
                return False
            self._in_flight.add(token_id)
            return True

    def leave(self, token_id: str) -> None:
        with self._lock:
            self._in_flight.discard(token_id)


class SizeGuard:
    """Whether the database is larger than `limit` bytes (§5), measured with `measure` at most once every `every`
    seconds; between measurements the last answer stands."""

    def __init__(self, limit: int, measure: Callable[[], int], clock: Callable[[], float] = time.monotonic,
                 every: float = SIZE_EVERY):
        self.limit, self.measure, self.clock, self.every = limit, measure, clock, every
        self._lock = threading.Lock()
        self._measured_at: Optional[float] = None
        self._size = 0

    def over(self) -> bool:
        with self._lock:
            now = self.clock()
            if self._measured_at is None or now - self._measured_at >= self.every:
                self._size = self.measure()
                self._measured_at = now
            return self._size > self.limit

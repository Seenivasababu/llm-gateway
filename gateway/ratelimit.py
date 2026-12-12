"""Race-safe per-key requests-per-minute limiter (sliding-window log).

Check-and-record happens under one lock, so N concurrent callers can never all
observe "one slot left" and all be admitted (no read-then-write race).
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, Tuple


class SlidingWindowLimiter:
    def __init__(self, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self._window = window_s
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}

    def try_acquire(self, key: str, limit: int) -> Tuple[bool, float]:
        """Returns (admitted, retry_after_seconds)."""
        now = self._clock()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            cutoff = now - self._window
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return False, max(0.0, hits[0] + self._window - now)
            hits.append(now)
            return True, 0.0

    def current(self, key: str) -> int:
        now = self._clock()
        with self._lock:
            hits = self._hits.get(key, ())
            return sum(1 for t in hits if t > now - self._window)

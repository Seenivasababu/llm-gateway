"""Rolling per-provider health (error rate, latency) for the health endpoint and console."""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Deque, Dict, List, Tuple

from .config import Degradation


class ProviderHealth:
    def __init__(self, provider_names: List[str], degradation: Degradation):
        self._cfg = degradation
        self._lock = threading.Lock()
        self._events: Dict[str, Deque[Tuple[float, bool, float, str]]] = {n: deque() for n in provider_names}

    def record(self, provider: str, ok: bool, latency_ms: float, error_kind: str = "") -> None:
        now = time.monotonic()
        with self._lock:
            events = self._events.setdefault(provider, deque())
            events.append((now, ok, latency_ms, error_kind))
            self._trim(events, now)

    def _trim(self, events, now) -> None:
        cutoff = now - self._cfg.window_seconds
        while events and events[0][0] < cutoff:
            events.popleft()

    def snapshot(self) -> List[dict]:
        now = time.monotonic()
        out = []
        with self._lock:
            for name, events in self._events.items():
                self._trim(events, now)
                total = len(events)
                errors = sum(1 for e in events if not e[1])
                latencies = sorted(e[2] for e in events)
                p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)] if latencies else None
                error_rate = errors / total if total else 0.0
                last_error = next((e[3] for e in reversed(events) if not e[1]), None)
                healthy = error_rate < self._cfg.error_rate_threshold and (
                    p95 is None or p95 < self._cfg.p95_latency_ms)
                out.append({
                    "provider": name,
                    "window_seconds": self._cfg.window_seconds,
                    "calls": total,
                    "errors": errors,
                    "error_rate": round(error_rate, 3),
                    "p95_latency_ms": round(p95) if p95 is not None else None,
                    "last_error": last_error,
                    "healthy": healthy,
                })
        return out

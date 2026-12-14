"""Request pacing and hourly budgets for metadata providers.

Some catalogs punish bursts (ComicVine: about one request per second, and 200
requests per hour per resource). A :class:`Budget` spaces requests out and refuses
to go over the hourly allowance; callers turn that into "try again later" instead
of getting the API key blocked.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass


class BudgetExhausted(Exception):
    def __init__(self, provider: str, resource: str, retry_in: float) -> None:
        self.provider = provider
        self.resource = resource
        self.retry_in = retry_in
        mins = max(1, int(retry_in // 60) + 1)
        super().__init__(f"{provider} hourly limit reached for {resource}; retrying in about {mins} min")


@dataclass
class BudgetStatus:
    provider: str
    resource: str
    used: int
    limit: int

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used)


class Budget:
    """Min spacing between requests plus a sliding one hour cap per resource."""

    def __init__(self, provider: str, per_hour: int, min_interval: float) -> None:
        self.provider = provider
        self.per_hour = per_hour
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last = 0.0
        self._calls: dict[str, deque[float]] = {}

    def _trim(self, q: deque[float], now: float) -> None:
        while q and now - q[0] > 3600:
            q.popleft()

    def acquire(self, resource: str) -> None:
        with self._lock:
            now = time.monotonic()
            q = self._calls.setdefault(resource, deque())
            self._trim(q, now)
            if len(q) >= self.per_hour:
                raise BudgetExhausted(self.provider, resource, 3600 - (now - q[0]))
            wait = self._last + self.min_interval - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._last = now
            q.append(now)

    def status(self) -> list[BudgetStatus]:
        with self._lock:
            now = time.monotonic()
            out = []
            for res, q in sorted(self._calls.items()):
                self._trim(q, now)
                out.append(BudgetStatus(self.provider, res, len(q), self.per_hour))
            return out

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()
            self._last = 0.0

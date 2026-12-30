"""A per-process answer, measured on demand and reused for a short window."""

import logging
import threading
import time
from collections.abc import Callable
from typing import Any
from weakref import WeakSet

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 10
# While a refresh is stuck, the previous answer is served no older than this.
STALE_LIMIT_SECONDS = 15
# With no recent answer, how long after a refresh starts callers wait for it.
REFRESH_WAIT_SECONDS = 2

_instances: "WeakSet[ProbeCache[Any]]" = WeakSet()


class ProbeCache[T]:
    """At most one ``measure`` call per window, and never two at once.

    Callers that find a refresh running get the previous answer while it is recent
    enough to vouch for. Otherwise they wait for the refresh, no later than
    ``REFRESH_WAIT_SECONDS`` after its start, then get ``unconfirmed``.
    """

    def __init__(
        self,
        measure: Callable[[], T],
        unconfirmed: Callable[[], T],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._measure = measure
        self._unconfirmed = unconfirmed
        self._clock = clock
        self.reset()
        _instances.add(self)

    def reset(self) -> None:
        self._lock = threading.Lock()
        # (refresh start, answer) and (refresh start, set when it ends)
        self._last: tuple[float, T] | None = None
        self._running: tuple[float, threading.Event] | None = None

    def get(self) -> T:
        now = self._clock()
        with self._lock:
            last = self._last
            if last and now - last[0] < WINDOW_SECONDS:
                return last[1]
            running = self._running
            if running is None:
                done = threading.Event()
                self._running = (now, done)
        if running is None:
            return self._refresh(now, done)
        recent = self._recent()
        if recent is None:
            started, done = running
            done.wait(max(0, started + REFRESH_WAIT_SECONDS - now))
            recent = self._recent()
        return recent[1] if recent else self._unconfirmed()

    def _recent(self) -> tuple[float, T] | None:
        """The last answer, while it is recent enough to vouch for."""
        last = self._last
        if last and self._clock() - last[0] < STALE_LIMIT_SECONDS:
            return last
        return None

    def _refresh(self, started: float, done: threading.Event) -> T:
        answer = self._unconfirmed()
        try:
            answer = self._measure()
        except Exception:
            # Cached like any answer, so a failing check is not rerun per request.
            logger.exception("probe_refresh_failed")
        finally:
            with self._lock:
                self._last = (started, answer)
                self._running = None
            done.set()
        return answer


def reset_all() -> None:
    """Test helper: forget every cached answer in this process."""
    for instance in _instances:
        instance.reset()

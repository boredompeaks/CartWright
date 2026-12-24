"""A bounded circuit breaker whose state lives in the Django cache.

With the default LocMemCache the state is per process; a declared Redis URL
makes it shared. The key set is fixed and every key is TTL-bounded, and the
failure window keeps at most ``threshold`` timestamps, so memory cannot grow
with traffic.
"""

import logging
import time
import uuid

from django.core.cache import cache

from common import metrics

logger = logging.getLogger(__name__)

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half-open"
UNKNOWN = "unknown"


class CircuitBreaker:
    """Open after ``threshold`` failures in ``window`` seconds; one probe after
    ``open_for``. A plain success never erases the failure window - only the
    half-open probe's success closes the breaker.

    A cache outage must not become an outage of its own: state reads report
    ``unknown``, admission fails open and failure records are dropped after a
    log line. The window is a heuristic either way.
    """

    def __init__(
        self, name, *, threshold=5, window=30.0, open_for=30.0, clock=time.time
    ):
        self.name = name
        self.threshold = threshold
        self.window = window
        self.open_for = open_for
        self._clock = clock
        self._failures_key = f"breaker:{name}:failures"
        self._open_key = f"breaker:{name}:open"
        self._probe_key = f"breaker:{name}:probe"
        metrics.BREAKER_OPENINGS.labels(name)

    def _publish(self, refusing_until):
        metrics.BREAKER_OPEN_UNTIL.labels(self.name).set(refusing_until)

    def _cache_unavailable(self, operation):
        logger.warning(
            "breaker_cache_unavailable name=%s operation=%s", self.name, operation
        )

    def state(self):
        try:
            now = self._clock()
            open_until = cache.get(self._open_key)
            if open_until is not None:
                return OPEN if now < open_until else HALF_OPEN
            if cache.get(self._probe_key) is not None:
                return HALF_OPEN
        except Exception:
            self._cache_unavailable("state")
            return UNKNOWN
        return CLOSED

    def allow(self):
        """True when the request may run. In half-open exactly one probe wins;
        the probe key is the atomic arbiter across processes."""
        try:
            now = self._clock()
            open_until = cache.get(self._open_key)
            if open_until is None:
                self._publish(0)
                return True
            if now < open_until:
                self._publish(open_until)
                return False
            probing = cache.add(
                self._probe_key, uuid.uuid4().hex, timeout=self.open_for
            )
            if probing:
                # Everyone else is refused while the probe runs.
                self._publish(now + self.open_for)
            return bool(probing)
        except Exception:
            self._cache_unavailable("allow")
            return True

    def record_failure(self):
        try:
            self._record_failure()
        except Exception:
            self._cache_unavailable("record_failure")

    def _record_failure(self):
        now = self._clock()
        open_until = cache.get(self._open_key)
        probing = cache.get(self._probe_key) is not None
        if open_until is not None and now < open_until and not probing:
            # Already open: a request admitted before the trip must not extend
            # the window.
            return
        failures = [
            seen
            for seen in (cache.get(self._failures_key) or [])
            if now - seen < self.window
        ]
        failures = (failures + [now])[-self.threshold :]
        cache.set(self._failures_key, failures, timeout=self.window)
        if probing or len(failures) >= self.threshold:
            cache.set(
                self._open_key,
                now + self.open_for,
                timeout=self.open_for + self.window,
            )
            cache.delete_many([self._probe_key, self._failures_key])
            metrics.BREAKER_OPENINGS.labels(self.name).inc()
            self._publish(now + self.open_for)
            logger.warning("breaker_open name=%s failures=%s", self.name, len(failures))

    def record_success(self):
        try:
            if cache.get(self._probe_key) is None:
                return
            cache.delete_many([self._probe_key, self._open_key, self._failures_key])
        except Exception:
            self._cache_unavailable("record_success")
            return
        self._publish(0)
        logger.info("breaker_closed name=%s", self.name)

    def release_probe(self):
        """Give the probe back without a verdict: the request proved nothing.

        Unlike ``record_success`` this keeps the open window and the failure
        window, so the next request still probes instead of inheriting a
        closed breaker.
        """
        try:
            cache.delete(self._probe_key)
        except Exception:
            self._cache_unavailable("release_probe")
            return
        self._publish(0)

    def failure_count(self):
        """Failures still inside the window (never more than ``threshold``)."""
        return len(cache.get(self._failures_key) or [])

    def probe_pending(self):
        return cache.get(self._probe_key) is not None

    def reset(self):
        """Drop every key; the next request starts closed."""
        cache.delete_many([self._failures_key, self._open_key, self._probe_key])
        self._publish(0)

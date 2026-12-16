"""Bounded retry for PostgreSQL deadlocks on the sale-commit path.

A dependency-free leaf: ``orders.inventory`` re-exports this block and
``orders.refunds`` imports it directly, so the refund writer no longer has to
import the inventory module to retry a deadlocked write.
"""

import logging
import random
import time

from django.db import OperationalError

# Historical channel, kept on purpose: this block moved out of
# orders.inventory and operators/tests pin that logger name for the retry
# lines. The module is the leaf; the log channel is not renamed by the move.
logger = logging.getLogger("orders.inventory")

# Bounded sale-commit retries (#115 residual): only a PostgreSQL deadlock or
# serialization failure is retryable — any other OperationalError propagates.
SALE_COMMIT_ATTEMPTS = 3
_DEADLOCK_CODES = frozenset({"40P01", "40001"})


def _is_deadlock(exc):
    cause = getattr(exc, "__cause__", None)
    pgcode = getattr(exc, "pgcode", None) or getattr(cause, "pgcode", None)
    if pgcode in _DEADLOCK_CODES:
        return True
    text = str(exc).lower()
    return "deadlock" in text or "40p01" in text or "40001" in text


def with_deadlock_retries(fn, /, *args, attempts=SALE_COMMIT_ATTEMPTS, **kwargs):
    """Run ``fn(*args, **kwargs)``; on a PG deadlock, retry with backoff.

    The sale writer runs under its own savepoint, so a deadlocked attempt
    rolls back before this retry and the captured-state guard keeps a
    successful retry a single sale. Non-deadlock errors propagate untouched.
    """
    for attempt in range(attempts):
        try:
            return fn(*args, **kwargs)
        except OperationalError as exc:
            if not _is_deadlock(exc):
                raise
            if attempt == attempts - 1:
                # Exhaustion is the signal: transients were absorbed above.
                # Logged at ERROR with no exc_info, so Sentry's logging
                # integration reports it (an OperationalError exc_info
                # would be denylisted in common.sentry) without turning
                # every DB-outage OperationalError into an event.
                subject_pk = getattr(args[0], "pk", None) if args else None
                logger.error(
                    "Sale commit deadlock retries exhausted for %s "
                    "subject=%s after %s attempt(s): %s",
                    getattr(fn, "__name__", "callable"),
                    subject_pk,
                    attempts,
                    exc,
                )
                raise
            delay = 0.05 * (2**attempt) * (0.5 + random.random())
            logger.info(
                "Sale commit deadlocked (attempt %s/%s); retrying in %.3fs",
                attempt + 1,
                attempts,
                delay,
            )
            time.sleep(delay)

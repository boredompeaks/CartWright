"""Bounded retry for PostgreSQL deadlocks and the HTTP answer at exhaustion.

A leaf: ``orders.inventory`` re-exports the retry block and ``orders.refunds``
imports it directly, so the refund writer no longer has to import the
inventory module to retry a deadlocked write. The view-boundary mapping lives
here too, so every endpoint answers exhausted contention the same way.
"""

import logging
import random
import time
from functools import wraps

from django.db import OperationalError
from rest_framework import status
from rest_framework.response import Response

from common.metrics import record_deadlock_retry, record_retry_exhausted

# Historical channel, kept on purpose: this block moved out of
# orders.inventory and operators/tests pin that logger name for the retry
# lines. The module is the leaf; the log channel is not renamed by the move.
logger = logging.getLogger("orders.inventory")

# Bounded sale-commit retries (#115 residual): only a PostgreSQL deadlock or
# serialization failure is retryable — any other OperationalError propagates.
SALE_COMMIT_ATTEMPTS = 3
_DEADLOCK_CODES = frozenset({"40P01", "40001"})


def _sqlstate(exc):
    """The driver SQLSTATE carried by ``exc`` or its cause chain, if any.

    psycopg 3 exposes ``sqlstate``; psycopg2-style wrappers expose
    ``pgcode``. Read before any message text: driver messages are localized.
    """
    while exc is not None:
        state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if state:
            return state
        exc = getattr(exc, "__cause__", None)
    return None


def _is_deadlock(exc):
    if _sqlstate(exc) in _DEADLOCK_CODES:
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
                record_retry_exhausted(fn)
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
            record_deadlock_retry(fn)
            delay = 0.05 * (2**attempt) * (0.5 + random.random())
            logger.info(
                "Sale commit deadlocked (attempt %s/%s); retrying in %.3fs",
                attempt + 1,
                attempts,
                delay,
            )
            time.sleep(delay)


def map_deadlock_exhaustion(view):
    """Answer a deadlock that outlived its retries as 503 + Retry-After.

    Applied under ``@api_view`` so it wraps the view body: every atomic the
    body opened has rolled back by the time the error reaches here, which is
    what makes the 503 truthful (nothing partial committed) and retryable.
    Non-deadlock OperationalErrors keep their 500.
    """

    @wraps(view)
    def wrapper(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except OperationalError as exc:
            if not _is_deadlock(exc):
                raise
            logger.warning(
                "Deadlock retries exhausted at the %s boundary: %s",
                view.__name__,
                exc,
            )
            # The standard envelope, not an ad-hoc body: ERROR_ENVELOPE_STRICT
            # must accept this 503 rather than turn it into a 500.
            return Response(
                {
                    "error": "The store is busy; retry shortly",
                    "code": "server_error",
                    "details": {},
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": "1"},
            )

    return wrapper

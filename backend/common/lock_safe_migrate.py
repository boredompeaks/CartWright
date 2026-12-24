"""Migrations that wait only briefly for a lock, then back off and retry.

A statement queued for a table lock blocks every later query on that table, so
waiting long behind one slow query stalls cart, checkout and catalogue.
"""

import contextlib
import re
import time

from django.core.management.base import CommandError
from django.db import DatabaseError, OperationalError

# Below the catalogue lock_timeout (250 ms): queries queued behind us survive.
LOCK_TIMEOUT_MS = 200
GIVE_UP_AFTER_SECONDS = 300
FIRST_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 5
_LOCK_NOT_AVAILABLE = "55P03"
# Anchored after leading comments, so the word in a literal or name is no match.
_CONCURRENT_STATEMENT = re.compile(
    r"""(?:\s|--[^\n]*\n|/\*.*?\*/)*
    (?: CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY
      | DROP\s+INDEX\s+CONCURRENTLY
      | REINDEX\s*(?:\([^)]*\)\s*)?(?:INDEX|TABLE|SCHEMA|DATABASE|SYSTEM)\s+CONCURRENTLY
      | REINDEX\s*\([^)]*\bCONCURRENTLY\b
      | REFRESH\s+MATERIALIZED\s+VIEW\s+CONCURRENTLY
      | ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?\S+
        \s+DETACH\s+PARTITION\s+\S+\s+CONCURRENTLY
    )\b""",
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
# A build's backend is in the progress view (pid only, for another role's) and
# holds this lock on its table until it ends.
_INVALID_INDEXES = """
SELECT i.indexrelid::regclass::text, EXISTS (
    SELECT FROM pg_stat_progress_create_index p
    JOIN pg_locks l ON l.pid = p.pid
    WHERE l.relation = i.indrelid AND l.database = p.datid
      AND l.mode = 'ShareUpdateExclusiveLock'
)
FROM pg_index i WHERE NOT i.indisvalid
"""


def _is_lock_timeout(exc):
    return getattr(exc.__cause__, "sqlstate", None) == _LOCK_NOT_AVAILABLE


def invalid_indexes(connection):
    """``(name, still_being_built)`` for every invalid index."""
    with connection.cursor() as cursor:
        cursor.execute(_INVALID_INDEXES)
        return cursor.fetchall()


def run(connection, migrate, write, replay_safe):
    """Call ``migrate`` with a short lock_timeout, retrying lock timeouts.

    Outside a transaction only the failed statement is repeated. Inside one, the
    block rolled back and ``migrate`` resumes from that migration, but only if
    ``replay_safe()`` says it is atomic: a non-atomic one may have committed
    steps that must not run twice unattended.
    """
    stuck_since = None
    delay = FIRST_DELAY_SECONDS
    timed_out = None  # the statement that last hit a lock timeout
    awaited = None  # the one that started the clock; only its success stops it

    def back_off(exc):
        nonlocal stuck_since, delay, awaited
        if not _is_lock_timeout(exc):
            raise exc
        # Wall time, so work repeated by each rerun counts too.
        if stuck_since is None:
            stuck_since, awaited = time.monotonic(), timed_out
        stuck = time.monotonic() - stuck_since
        if stuck >= GIVE_UP_AFTER_SECONDS:
            raise CommandError(
                f"migrate gave up: a table lock stayed busy through {stuck:.0f}s "
                "of retries. Migrations already applied stay applied; the running "
                "version keeps serving. End the long transaction (see "
                "pg_stat_activity) and rerun the release."
            ) from exc
        write(f"migrate: lock busy, retrying in {delay:g}s")
        time.sleep(delay)
        delay = min(delay * 2, MAX_DELAY_SECONDS)

    def guard(execute, sql, params, many, context):
        # CONCURRENTLY waits for old transactions without blocking reads or
        # writes; timing it out would only leave an invalid index behind.
        raw = context["cursor"].cursor
        text = sql.as_string(raw) if hasattr(sql, "as_string") else str(sql)
        concurrently = (
            not connection.in_atomic_block
            and _CONCURRENT_STATEMENT.match(text) is not None
        )
        if concurrently:
            raw.execute("SET lock_timeout = 0")
        nonlocal stuck_since, delay, timed_out, awaited
        try:
            while True:
                try:
                    result = execute(sql, params, many, context)
                    if awaited is not None and awaited == (text, repr(params)):
                        stuck_since, delay, awaited = None, FIRST_DELAY_SECONDS, None
                    return result
                except OperationalError as exc:
                    if _is_lock_timeout(exc):
                        timed_out = (text, repr(params))
                    if connection.in_atomic_block:
                        raise
                    back_off(exc)
        finally:
            if concurrently:
                raw.execute(f"SET lock_timeout = {LOCK_TIMEOUT_MS}")

    with connection.cursor() as cursor:
        cursor.execute(f"SET lock_timeout = {LOCK_TIMEOUT_MS}")
    try:
        with connection.execute_wrapper(guard):
            while True:
                try:
                    return migrate()
                except OperationalError as exc:
                    if _is_lock_timeout(exc) and not replay_safe():
                        raise CommandError(
                            "migrate stopped: a table lock was busy inside a "
                            "non-atomic migration, which may have committed steps. "
                            "The running version keeps serving. End the long "
                            "transaction (see pg_stat_activity) and rerun."
                        ) from exc
                    back_off(exc)
    finally:
        # A dead connection must not replace the error that killed it.
        with contextlib.suppress(DatabaseError):
            for name, building in invalid_indexes(connection):
                write(
                    f"migrate: index {name} is still being built (or another build "
                    "on its table is running); leave it and check again after"
                    if building
                    else f"migrate: WARNING index {name} is INVALID (a concurrent "
                    "build failed); drop it with DROP INDEX CONCURRENTLY and rerun"
                )
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")

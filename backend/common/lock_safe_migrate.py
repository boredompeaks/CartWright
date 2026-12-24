"""Migrations that wait only briefly for a lock, then back off and retry.

A statement queued for a table lock blocks every later query on that table, so
waiting long behind one slow query stalls cart, checkout and catalogue.
"""

import contextlib
import time

from django.core.management.base import CommandError
from django.db import DatabaseError, OperationalError

# Below the catalogue lock_timeout (250 ms): queries queued behind us survive.
LOCK_TIMEOUT_MS = 200
GIVE_UP_AFTER_SECONDS = 300
FIRST_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 5
_LOCK_NOT_AVAILABLE = "55P03"
# Applying inserts the recorder row, unapplying deletes it.
_RECORDS_A_MIGRATION = (
    'INSERT INTO "django_migrations"',
    'DELETE FROM "django_migrations"',
)


def _is_lock_timeout(exc):
    return getattr(exc.__cause__, "sqlstate", None) == _LOCK_NOT_AVAILABLE


def invalid_indexes(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexrelid::regclass::text FROM pg_index WHERE NOT indisvalid"
        )
        return [name for (name,) in cursor.fetchall()]


def run(connection, migrate, write, replay_safe):
    """Call ``migrate`` with a short lock_timeout, retrying lock timeouts.

    Outside a transaction only the failed statement is repeated. Inside one, the
    block rolled back and ``migrate`` resumes from that migration, but only if
    ``replay_safe()`` says it is atomic: a non-atomic one may have committed
    steps that must not run twice unattended.
    """
    stuck_since = None
    delay = FIRST_DELAY_SECONDS

    def back_off(exc):
        nonlocal stuck_since, delay
        if not _is_lock_timeout(exc):
            raise exc
        # Wall time, so work repeated by each rerun counts too.
        stuck_since = stuck_since or time.monotonic()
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
        concurrently = (
            not connection.in_atomic_block and "CONCURRENTLY" in str(sql).upper()
        )
        raw = context["cursor"].cursor
        if concurrently:
            raw.execute("SET lock_timeout = 0")
        nonlocal stuck_since, delay
        try:
            while True:
                try:
                    result = execute(sql, params, many, context)
                    # A migration got recorded: the next wait starts afresh.
                    if str(sql).startswith(_RECORDS_A_MIGRATION):
                        stuck_since, delay = None, FIRST_DELAY_SECONDS
                    return result
                except OperationalError as exc:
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
            for name in invalid_indexes(connection):
                write(
                    f"migrate: WARNING index {name} is INVALID (a concurrent build "
                    "failed); drop it with DROP INDEX CONCURRENTLY and rerun"
                )
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")

"""Web and Celery concurrency, sized from PostgreSQL's limits and the machine.

Each web thread and Celery child holds at most one connection. The web script
runs this module before gunicorn starts; the Celery worker calls it at boot.
"""

import contextlib
import logging
import os
import socket
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from common.capacity import detect_cpu_cores, detect_memory_mb

logger = logging.getLogger(__name__)

WEB_THREADS = 6
# The fewest threads at which search and cart each have a general slot.
WEB_THREADS_MIN = 4
WEB_WORKERS_MAX = 16
CELERY_MAX = 8
WEB_WORKER_MB = 200
CELERY_CHILD_MB = 150
# Used when the database cannot be asked.
DEFAULT_WEB_WORKERS = 2
DEFAULT_CELERY = 2
CONNECT_TIMEOUT_SECONDS = 3
# Connect and queries together.
LOOKUP_TIMEOUT_SECONDS = 5
# Between lookups while the database has not answered.
RETRY_SECONDS = 30

# Free slots are the tightest of the server, role and database limits, each less
# the sessions that are not ours. Ours is this role on this database: web, Celery,
# cron and the previous release, which the spare and the halving already cover.
_QUERY = """
WITH others AS (
    SELECT usename, datname FROM pg_stat_activity
    WHERE usesysid IS NOT NULL
      AND coalesce(backend_type, 'client backend') = 'client backend'
      AND pid <> pg_backend_pid()
      AND (datname, usename) IS DISTINCT FROM (current_database(), current_user)
)
SELECT
    current_setting('max_connections')::int
      - current_setting('superuser_reserved_connections')::int
      - coalesce(current_setting('reserved_connections', true)::int, 0)
      - (SELECT count(*) FROM others),
    (SELECT CASE WHEN rolconnlimit >= 0 THEN rolconnlimit
        - (SELECT count(*) FROM others WHERE usename = current_user) END
     FROM pg_roles WHERE rolname = current_user),
    (SELECT CASE WHEN datconnlimit >= 0 THEN datconnlimit
        - (SELECT count(*) FROM others WHERE datname = current_database()) END
     FROM pg_database WHERE datname = current_database())
"""


@dataclass(frozen=True)
class Budget:
    web_workers: int
    web_threads: int
    celery_concurrency: int
    # Slots free for this application; None when the database was not reachable.
    available: int | None = None
    # Share of ``available`` one release may hold (web plus Celery).
    per_release: int | None = None

    @property
    def connections(self):
        return self.web_workers * self.web_threads + self.celery_concurrency

    @property
    def fits(self):
        return self.per_release is None or self.connections <= self.per_release

    def describe(self):
        database = (
            "database unreachable, safe defaults"
            if self.available is None
            else f"{self.available} slots free, {self.per_release} per release"
        )
        return (
            f"connection budget: web {self.web_workers}x{self.web_threads}, "
            f"celery {self.celery_concurrency}, {self.connections} connections "
            f"({database})"
        )


def _override(env, name):
    try:
        value = int(env.get(name, ""))
    except ValueError:
        return None
    return value if value > 0 else None


def plan(available, cores, memory_mb, env):
    """Size one release. Web is served first; Celery gets at most a quarter."""
    workers = _override(env, "GUNICORN_WORKERS")
    threads = _override(env, "GUNICORN_THREADS")
    celery = _override(env, "CELERY_WORKER_CONCURRENCY")
    if available is None:
        return Budget(
            workers or DEFAULT_WEB_WORKERS,
            threads or WEB_THREADS,
            celery or DEFAULT_CELERY,
        )
    # Processes are whole, and rounding a CPU share down cannot overrun the budget.
    cores = int(cores)
    # Spare for admin, cron, migrate and dumps; the rest is halved so a release
    # can start while the previous one still holds its connections.
    spare = max(5, available // 10)
    per_release = max(0, (available - spare) // 2)
    # Each tier may plan on half the memory.
    half_mb = memory_mb // 2 if memory_mb else WEB_WORKER_MB * 2
    if celery is None:
        celery = max(
            1,
            min(
                max(2, cores),
                CELERY_MAX,
                half_mb // CELERY_CHILD_MB,
                per_release // 4,
            ),
        )
    web_share = per_release - celery
    wanted = workers or max(
        1, min(max(2, cores), WEB_WORKERS_MAX, half_mb // WEB_WORKER_MB)
    )
    if threads is None:
        # Scarce connections thin the threads to the floor before the workers.
        threads = max(2, min(WEB_THREADS, max(WEB_THREADS_MIN, web_share // wanted)))
        threads = max(2, min(threads, web_share))
    if workers is None:
        workers = max(1, min(wanted, web_share // threads))
        if not _override(env, "GUNICORN_THREADS"):
            # Workers lost to the floor leave room for more threads each.
            threads = max(threads, min(WEB_THREADS, web_share // workers))
    return Budget(workers, threads, celery, available, per_release)


def _limits_row(dsn):
    """The limits row, within a client-side deadline: a silent server obeys none."""
    import psycopg  # noqa: PLC0415 - optional: the web script survives without it

    opened: list[Any] = []
    outcome: list[Any] = []  # the row, or what the lookup raised

    def look():
        try:
            with psycopg.connect(
                dsn, connect_timeout=CONNECT_TIMEOUT_SECONDS, autocommit=True
            ) as conn:
                opened.append(conn)
                outcome.append(conn.execute(_QUERY).fetchone())
        except Exception as exc:  # re-raised by the caller's thread
            outcome.append(exc)

    thread = threading.Thread(target=look, daemon=True)
    thread.start()
    thread.join(LOOKUP_TIMEOUT_SECONDS)
    if thread.is_alive():
        # Shutting the socket ends the thread and frees the server's slot.
        with contextlib.suppress(Exception):
            for conn in opened:
                with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock:
                    sock.shutdown(socket.SHUT_RDWR)
        raise TimeoutError
    if isinstance(outcome[0], Exception):
        raise outcome[0]
    return outcome[0]


def read_available(url):
    """Free connection slots for the app, or None if the database will not say."""
    scheme, _, rest = (url or "").partition("://")
    if scheme.lower() not in ("postgres", "postgresql"):
        return None
    try:
        # libpq wants the scheme in lower case
        row = _limits_row(f"{scheme.lower()}://{rest}")
        assert row is not None  # a SELECT with no FROM returns one row
        return max(0, min(value for value in row if value is not None))
    except Exception as exc:  # never fail a boot over sizing
        # The class only: a connection error message can carry the URL.
        logger.warning("connection budget: cannot read limits (%s)", type(exc).__name__)
        return None


def compute_budget(env=None):
    env = os.environ if env is None else env
    budget = plan(
        read_available(env.get("DATABASE_URL")),
        detect_cpu_cores(),
        detect_memory_mb(),
        env,
    )
    if (
        budget.available is not None
        and budget.web_threads < WEB_THREADS_MIN
        and not _override(env, "GUNICORN_THREADS")
    ):
        logger.warning(
            "connection budget: only %s web threads because too few database "
            "connections are free (%s); there is one general slot, and higher "
            "classes run beside a search. Raise max_connections or the "
            "role/database limit.",
            budget.web_threads,
            budget.available,
        )
    if not budget.fits:
        logger.error(
            "connection budget does not fit: %s connections needed, %s available "
            "per release, so a rolling release will not fit (old and new run "
            "together). Raise max_connections or the role/database limit.",
            budget.connections,
            budget.per_release,
        )
    return budget


_lookup_lock = threading.Lock()  # never held while a lookup runs
_lookup: Future | None = None
_newest: Budget | None = None
_retry_at = 0.0


def _look(future):
    global _newest, _retry_at
    try:
        budget = compute_budget()
        logger.info(budget.describe())
    except Exception as exc:  # re-raised to whoever waits
        _retry_at = time.monotonic() + RETRY_SECONDS
        future.set_exception(exc)
    else:
        _newest = budget
        _retry_at = time.monotonic() + RETRY_SECONDS
        future.set_result(budget)


def _due(lookup):
    """Whether a finished lookup failed long enough ago to be redone."""
    if not lookup.done() or time.monotonic() < _retry_at:
        return False
    return lookup.exception() is not None or lookup.result().available is None


def budget_future():
    """This process's one lookup, on a thread. An answer is kept for good."""
    global _lookup
    with _lookup_lock:
        if _lookup is None or _due(_lookup):
            _lookup = Future()
            threading.Thread(target=_look, args=(_lookup,), daemon=True).start()
        return _lookup


def current_budget():
    """The budget, waiting for a lookup if one is running."""
    return budget_future().result()


def known_budget():
    """The last finished budget without waiting, or None before the first."""
    budget_future()
    return _newest


def reset_budget():
    """Forget the lookup, for tests."""
    global _lookup, _newest
    with _lookup_lock:
        _lookup = _newest = None


def main():
    """Print ``workers threads`` for scripts/gunicorn-web.sh."""
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    try:
        from dotenv import load_dotenv  # noqa: PLC0415 - optional here too

        load_dotenv()
    except ImportError:
        pass
    budget = current_budget()
    print(budget.web_workers, budget.web_threads)


if __name__ == "__main__":
    main()

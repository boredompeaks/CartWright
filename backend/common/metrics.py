"""Prometheus metric definitions and the helpers instrumented code calls.

Its only project import is the leaf ``metrics_store``. With ``PROMETHEUS_MULTIPROC_DIR`` set, values are
per-process mmap files that any scrape merges. Gauges that only one kind of
process writes carry a label, so others export no false zero for them.
"""

import os
from contextvars import ContextVar

from prometheus_client import (
    REGISTRY,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    values,
)

from common import metrics_store

_DIRECTORY = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
if _DIRECTORY and not metrics_store.prepare(_DIRECTORY):
    del os.environ["PROMETHEUS_MULTIPROC_DIR"]
    _DIRECTORY = None
if not _DIRECTORY:
    # prometheus_client may have picked its file class before the env was dropped.
    values.ValueClass = values.MutexValue
# Gunicorn workers arrive with a slot-named class already in place.
elif not getattr(values.ValueClass, "fail_safe", False):
    values.ValueClass = metrics_store.safe_value_class(os.getpid)

# (admission class, money path) of the work in hand; the default is anything
# outside an HTTP request, where the retried writers are money sweeps.
work_context: ContextVar[tuple[str, bool]] = ContextVar(
    "metrics_work_context", default=("task", True)
)

REQUESTS = Counter(
    "cartwright_http_requests_total", "Requests answered", ["class", "status"]
)
LATENCY = Histogram(
    "cartwright_http_request_seconds",
    "Request duration",
    ["class"],
    buckets=(0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
ADMITTED = Counter(
    "cartwright_admission_admitted_total", "Requests admitted", ["class"]
)
SHED = Counter("cartwright_admission_shed_total", "Requests shed", ["class", "reason"])
INFLIGHT = Gauge(
    "cartwright_admission_inflight", "Slots held", multiprocess_mode="livesum"
)
LIMIT = Gauge(
    "cartwright_admission_limit", "Adaptive slot limit", multiprocess_mode="livesum"
)
WAITERS = Gauge(
    "cartwright_admission_waiters", "Requests waiting", multiprocess_mode="livesum"
)
LIMIT_DECREASES = Counter(
    "cartwright_admission_limit_decreases_total", "AIMD limit decreases"
)
# Exported as cartwright_breaker_open by comparing it with the scrape time.
BREAKER_OPEN_UNTIL = Gauge(
    "cartwright_breaker_open_until_seconds",
    "Time until which a breaker refuses calls",
    ["name"],
    multiprocess_mode="livemax",
)
BREAKER_OPENINGS = Counter(
    "cartwright_breaker_openings_total", "Times a breaker opened", ["name"]
)
DB_ERRORS = Counter("cartwright_db_errors_total", "Database errors", ["code", "class"])
DEADLOCK_RETRIES = Counter(
    "cartwright_deadlock_retries_total", "Deadlock retries", ["operation"]
)
RETRY_EXHAUSTED = Counter(
    "cartwright_deadlock_retry_exhausted_total",
    "Deadlock retries exhausted",
    ["operation", "money"],
)
LOAD_LEVEL = Gauge(
    "cartwright_load_level",
    "0 ok, 1 busy, 2 overloaded",
    ["scope"],
    multiprocess_mode="mostrecent",
)
# Written by the Celery collect tick (ops.pressure_collect).
DB_CONNECTIONS = Gauge(
    "cartwright_db_connections",
    "Server connections in use and the usable limit",
    ["state"],
    multiprocess_mode="mostrecent",
)
DB_CONNECTION_BUDGET = Gauge(
    "cartwright_db_connection_budget",
    "Free slots, share per release and connections planned; unknown ones are absent",
    ["state"],
    multiprocess_mode="mostrecent",
)
BACKLOG_DEPTH = Gauge(
    "cartwright_backlog_depth",
    "Rows still owed",
    ["queue"],
    multiprocess_mode="mostrecent",
)
BACKLOG_AGE = Gauge(
    "cartwright_backlog_oldest_age_seconds",
    "Age of the oldest owed row",
    ["queue"],
    multiprocess_mode="mostrecent",
)
BACKLOG_WAITING = Gauge(
    "cartwright_backlog_waiting",
    "Recorded rows that no drain can finish yet",
    ["queue"],
    multiprocess_mode="mostrecent",
)
AGGREGATE_DRIFT = Gauge(
    "cartwright_variant_aggregate_drift_products",
    "Products whose stored variant aggregates disagree with their variants",
    ["scope"],
    multiprocess_mode="mostrecent",
)
COLLECTED_AT = Gauge(
    "cartwright_collect_timestamp_seconds",
    "Last successful collect tick",
    ["collector"],
    multiprocess_mode="mostrecent",
)


def registry():
    """Every process's values in multiprocess mode, else this process's."""
    directory = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    source = metrics_store.MergedFiles(directory) if directory else REGISTRY
    return metrics_store.Exposition(source)


def render():
    return generate_latest(registry())


def retried_operation(fn):
    """A bounded label: the enclosing function's name, never an argument."""
    return getattr(fn, "__qualname__", "callable").split(".<locals>")[0]


def record_deadlock_retry(fn):
    DEADLOCK_RETRIES.labels(retried_operation(fn)).inc()


def record_retry_exhausted(fn):
    money = "true" if work_context.get()[1] else "false"
    RETRY_EXHAUSTED.labels(retried_operation(fn), money).inc()

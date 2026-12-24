"""Is the server choking, and why: ok, busy or overloaded.

Reads the merged metrics of every web worker, compares them with samples from
the last window, and keeps the result in a file those workers share, so they
all give the same answer. A state rises at once and falls only after a calm
spell.
"""

import fcntl
import json
import logging
import os
import threading
import time
from pathlib import Path

from django.db import DatabaseError, InterfaceError, connection

from common import metrics
from common.db_metrics import count_db_error

logger = logging.getLogger(__name__)

STATES = ("ok", "busy", "overloaded")
WINDOW_SECONDS = 60
SAMPLE_SECONDS = 5
CALM_SECONDS = 60

# Events per window.
SHED_BUSY = 5
SHED_OVERLOADED = 20
SHED_OVERLOADED_RATIO = 0.25
TIMEOUTS_BUSY = 5
TIMEOUTS_OVERLOADED = 30
# Share of the usable server connections.
CONNECTIONS_BUSY = 0.80
CONNECTIONS_OVERLOADED = 0.95

_memory: dict = {}
_lock = threading.Lock()


def db_connection_usage():
    """``(in use, usable limit)`` for the whole server, or None off PostgreSQL."""
    if connection.vendor != "postgresql":
        return None
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*), current_setting('max_connections')::int"
            " - current_setting('superuser_reserved_connections')::int"
            " FROM pg_stat_activity WHERE backend_type = 'client backend'"
        )
        return cursor.fetchone()


def read_totals():
    """Running totals of the signals, plus the breakers open right now."""
    totals: dict = {"admitted": 0, "shed": {}, "errors": {}, "exhausted": 0}
    open_breakers = set()
    for family in metrics.registry().collect():
        for sample in family.samples:
            name, labels, value = sample.name, sample.labels, sample.value
            if name == "cartwright_admission_admitted_total":
                totals["admitted"] += value
            elif name == "cartwright_admission_shed_total":
                cls = labels["class"]
                totals["shed"][cls] = totals["shed"].get(cls, 0) + value
            elif name == "cartwright_db_errors_total":
                code = labels["code"]
                totals["errors"][code] = totals["errors"].get(code, 0) + value
            elif name == "cartwright_deadlock_retry_exhausted_total":
                totals["exhausted"] += value
            elif name == "cartwright_breaker_open" and value:
                open_breakers.add(labels["name"])
    return totals, sorted(open_breakers)


def _since(new, old):
    return {key: max(0, value - old.get(key, 0)) for key, value in new.items()}


def assess(window, open_breakers, used_ratio):
    """``(level, reasons)`` from one window of events and the gauges now."""
    level = 0
    reasons = []

    def raise_to(wanted, reason):
        nonlocal level
        level = max(level, wanted)
        reasons.append(reason)

    shed = window["shed"]
    if shed.get("money"):
        raise_to(2, "shedding money requests")
    others = {cls: n for cls, n in shed.items() if cls != "money" and n}
    total = sum(others.values())
    if total >= SHED_BUSY:
        ratio = total / (total + window["admitted"])
        severe = total >= SHED_OVERLOADED and ratio >= SHED_OVERLOADED_RATIO
        for cls in sorted(others):
            raise_to(2 if severe else 1, f"shedding {cls} requests")
    for name in open_breakers:
        raise_to(1, f"{name} breaker open")
    errors = window["errors"]
    for code, label in (("55P03", "lock"), ("57014", "statement")):
        count = errors.get(code, 0)
        if count >= TIMEOUTS_BUSY:
            severe = count >= TIMEOUTS_OVERLOADED
            raise_to(2 if severe else 1, f"{label} timeouts rising")
    if errors.get("53300") or errors.get("connection"):
        raise_to(2, "database connections failing")
    if window["exhausted"]:
        raise_to(1, "deadlock retries exhausted")
    if used_ratio is not None and used_ratio >= CONNECTIONS_BUSY:
        severe = used_ratio >= CONNECTIONS_OVERLOADED
        raise_to(2 if severe else 1, f"connections {used_ratio:.0%} used")
    return level, reasons


def advance(previous, level, reasons, now):
    """Hysteresis: up at once, down after ``CALM_SECONDS`` below the state."""
    held = previous.get("level", 0)
    calm_since = None
    if level < held:
        calm_since = previous.get("calm_since") or now
        if now - calm_since < CALM_SECONDS:
            reasons = previous.get("reasons", [])
            level = held
        else:
            calm_since = None
    return {"level": level, "reasons": reasons, "calm_since": calm_since}


def _used_ratio():
    try:
        usage = db_connection_usage()
    except (DatabaseError, InterfaceError) as exc:
        count_db_error(exc)
        return None
    return None if usage is None else usage[0] / usage[1]


def _resample(previous, now):
    # A state last sampled long ago says nothing about now.
    if now - previous.get("sampled_at", now) > WINDOW_SECONDS + CALM_SECONDS:
        previous = {}
    ratio = _used_ratio()
    totals, open_breakers = read_totals()
    samples = [
        sample
        for sample in previous.get("samples", [])
        if 0 <= now - sample[0] <= WINDOW_SECONDS
    ]
    old = samples[0][1] if samples else totals
    window = {
        "admitted": max(0, totals["admitted"] - old["admitted"]),
        "shed": _since(totals["shed"], old["shed"]),
        "errors": _since(totals["errors"], old["errors"]),
        "exhausted": max(0, totals["exhausted"] - old["exhausted"]),
    }
    level, reasons = assess(window, open_breakers, ratio)
    state = advance(previous, level, reasons, now)
    state["samples"] = [*samples, [now, totals]]
    state["sampled_at"] = now
    metrics.LOAD_LEVEL.labels("web").set(state["level"])
    return state


def _fresh(state, now):
    return 0 <= now - state.get("sampled_at", -SAMPLE_SECONDS) < SAMPLE_SECONDS


def _read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _shared_state(directory, now):
    path = Path(directory, "pressure.json")
    state = _read(path)
    if _fresh(state, now):
        return state
    with open(Path(directory, "pressure.lock"), "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return state
        state = _read(path)
        if not _fresh(state, now):
            state = _resample(state, now)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(state))
            temporary.replace(path)
    return state


def current(now=None):
    """``{state, reasons, window_seconds}``; never raises into a health probe."""
    now = time.time() if now is None else now
    state: dict = {}
    try:
        directory = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
        if directory:
            state = _shared_state(directory, now)
        else:
            with _lock:
                if not _fresh(_memory, now):
                    _memory.update(_resample(_memory, now))
                state = dict(_memory)
    except Exception:
        logger.warning("pressure_unavailable", exc_info=True)
    return {
        "state": STATES[state.get("level", 0)],
        "reasons": state.get("reasons", []),
        "window_seconds": WINDOW_SECONDS,
    }


def reset():
    """Test helper: forget the samples this process holds."""
    with _lock:
        _memory.clear()

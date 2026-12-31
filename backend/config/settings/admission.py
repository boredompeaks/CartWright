"""Admission control: adaptive concurrency limits per process."""

import logging

from django.core.exceptions import ImproperlyConfigured

from common.capacity import detect_cpu_cores

from .env import (
    _env_bool,
    _env_float,
    _env_int,
    _env_json_dict,
    _env_positive_int,
    _is_test_run,
    settings_logger_name,
)

# Admission control (#357): adaptive concurrency, not a fixed cap - AIMD on the
# window p99 and queue delay, so low CPU with low latency never sheds. Off under
# the test runner (its deliberate races would be shaped by the gate);
# tests/test_admission_control.py pins the mechanism and defaults.
# The gate must leave one gthread outside it (health and the shed path run
# there), so a one-thread pool defaults admission off and an explicit opt-in
# still fails the cap check below (PR364-r4).
GUNICORN_THREADS = _env_positive_int("GUNICORN_THREADS", 6)

ADMISSION_ENABLED = _env_bool(
    "ADMISSION_ENABLED", not _is_test_run() and GUNICORN_THREADS > 1
)

# Cores are detected, never hardcoded: the cgroup quota wins inside a
# container, the host count otherwise; the env override is for a wrong probe.
ADMISSION_CPU_CORES = _env_int("ADMISSION_CPU_CORES", 0) or detect_cpu_cores()

# Never below four where the pool allows: payment reserve, staff detail, cart
# and search each keep a slot when the limit shrinks.
ADMISSION_MIN_SLOTS = _env_positive_int(
    "ADMISSION_MIN_SLOTS",
    # An explicit initial limit below four lowers the floor with it.
    max(
        2,
        int(ADMISSION_CPU_CORES),
        min(4, _env_positive_int("ADMISSION_INITIAL_SLOTS", 4)),
    ),
)
_default_max_slots = max(
    ADMISSION_MIN_SLOTS,
    int(ADMISSION_CPU_CORES * 16),
    # Below one CPU, an explicit initial limit of up to 16 must still boot.
    min(16, _env_positive_int("ADMISSION_INITIAL_SLOTS", 4)),
)

if ADMISSION_ENABLED and GUNICORN_THREADS > 1:
    _default_max_slots = min(_default_max_slots, GUNICORN_THREADS - 1)

ADMISSION_MAX_SLOTS = _env_positive_int("ADMISSION_MAX_SLOTS", _default_max_slots)

if ADMISSION_MIN_SLOTS > ADMISSION_MAX_SLOTS:
    ADMISSION_MIN_SLOTS = ADMISSION_MAX_SLOTS

ADMISSION_INITIAL_SLOTS = _env_positive_int(
    "ADMISSION_INITIAL_SLOTS",
    min(ADMISSION_MAX_SLOTS, max(ADMISSION_MIN_SLOTS, int(ADMISSION_CPU_CORES * 4))),
)

if not ADMISSION_MIN_SLOTS <= ADMISSION_INITIAL_SLOTS <= ADMISSION_MAX_SLOTS:
    raise ImproperlyConfigured(
        f"ADMISSION_MIN_SLOTS ({ADMISSION_MIN_SLOTS}) <= "
        f"ADMISSION_INITIAL_SLOTS ({ADMISSION_INITIAL_SLOTS}) <= "
        f"ADMISSION_MAX_SLOTS ({ADMISSION_MAX_SLOTS}) must hold."
    )

# Only the live gate needs a thread outside it: with admission disabled no
# request enters the gate, but the staff health detail still snapshots it, so a
# disabled cap at or above the pool must boot and render instead of 500ing.
if ADMISSION_ENABLED and ADMISSION_MAX_SLOTS >= GUNICORN_THREADS:
    raise ImproperlyConfigured(
        f"ADMISSION_MAX_SLOTS ({ADMISSION_MAX_SLOTS}) must be smaller than "
        f"GUNICORN_THREADS ({GUNICORN_THREADS}); with no thread outside the gate "
        "excess requests queue in gunicorn instead of being shed and health "
        "cannot run. Lower ADMISSION_MAX_SLOTS or raise GUNICORN_THREADS."
    )

# Kept free for the protected class (money); a one-slot deployment has none.
ADMISSION_RESERVED_SLOTS = _env_int(
    "ADMISSION_RESERVED_SLOTS", min(1, ADMISSION_MIN_SLOTS - 1)
)

if ADMISSION_RESERVED_SLOTS >= ADMISSION_MIN_SLOTS:
    raise ImproperlyConfigured(
        f"ADMISSION_RESERVED_SLOTS ({ADMISSION_RESERVED_SLOTS}) must be smaller "
        f"than ADMISSION_MIN_SLOTS ({ADMISSION_MIN_SLOTS}); otherwise every "
        "ordinary request is shed even when idle."
    )

# AIMD control: p99 or queue delay over target multiplies the limit down by the
# factor; under target it adds a slot while Little's Law load uses half of it.
ADMISSION_TARGET_LATENCY_MS = _env_positive_int("ADMISSION_TARGET_LATENCY_MS", 250)

ADMISSION_TARGET_QUEUE_MS = _env_positive_int("ADMISSION_TARGET_QUEUE_MS", 50)
ADMISSION_DECREASE_FACTOR = _env_float("ADMISSION_DECREASE_FACTOR", 0.7)
ADMISSION_ADJUST_EVERY = _env_positive_int("ADMISSION_ADJUST_EVERY", 20)
ADMISSION_EWMA_ALPHA = _env_float("ADMISSION_EWMA_ALPHA", 0.2)
ADMISSION_QUEUE_DECAY = _env_float("ADMISSION_QUEUE_DECAY", 0.5)
ADMISSION_WAIT_MS = _env_int("ADMISSION_WAIT_MS", 50)
ADMISSION_PROTECTED_WAIT_MS = _env_int("ADMISSION_PROTECTED_WAIT_MS", 100)
ADMISSION_MAX_WAITERS = _env_int("ADMISSION_MAX_WAITERS", max(2, GUNICORN_THREADS))

# Emergency override; 0 turns search waiting off.
ADMISSION_SEARCH_WAIT_MS = min(max(_env_int("ADMISSION_SEARCH_WAIT_MS", 250), 0), 600)


def _admission_class_limits():
    """Shipped per-class budgets with ADMISSION_CLASS_LIMITS JSON on top.

    Every shed-able class is bounded so one burst cannot hold the whole
    ordinary pool; the staff detail keeps its single slot. An override is
    validated, not coerced: a typo or a JSON bool must not silently become a
    budget, and a budget above the adaptive ceiling is clamped because the
    global cap already bounds every class at grant time.
    """
    # Beside the thread outside the gate: money reserve, staff detail, and for
    # search also the cart's slot and a thread for a waiting cart.
    listing = max(2, GUNICORN_THREADS - 3)
    limits = {
        "catalogue_search": max(1, GUNICORN_THREADS - 5),
        "catalogue_list": listing,
        "cart": max(2, GUNICORN_THREADS - 1),
        "auth": 2,
        "admin": 1,
        "default": listing,
        "health_detail": 1,
    }
    limits = {cls: min(limit, ADMISSION_MAX_SLOTS) for cls, limit in limits.items()}
    for cls, raw in _env_json_dict("ADMISSION_CLASS_LIMITS").items():
        if cls not in limits:
            logging.getLogger(settings_logger_name).warning(
                "Ignoring unknown ADMISSION_CLASS_LIMITS[%s]=%r; classes are %s",
                cls,
                raw,
                ", ".join(sorted(limits)),
            )
            continue
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            logging.getLogger(settings_logger_name).warning(
                "Ignoring ADMISSION_CLASS_LIMITS[%s]=%r; budgets are positive ints",
                cls,
                raw,
            )
            continue
        if raw > ADMISSION_MAX_SLOTS:
            logging.getLogger(settings_logger_name).warning(
                "Clamping ADMISSION_CLASS_LIMITS[%s]=%r to ADMISSION_MAX_SLOTS=%s",
                cls,
                raw,
                ADMISSION_MAX_SLOTS,
            )
            raw = ADMISSION_MAX_SLOTS
        limits[cls] = raw
    return limits


ADMISSION_CLASS_LIMITS = _admission_class_limits()
ADMISSION_RETRY_AFTER_SECONDS = max(1, _env_int("ADMISSION_RETRY_AFTER_SECONDS", 2))

# A money lease returns its slot after this hold, so one stuck payment cannot
# pin capacity forever. The request itself keeps running (Python threads cannot
# be preempted); gunicorn's worker timeout stays the crash-stop. Exceeds the
# designed 10 s checkout/payment and 20 s webhook budgets.
ADMISSION_MONEY_HOLD_MS = _env_positive_int("ADMISSION_MONEY_HOLD_MS", 30000)

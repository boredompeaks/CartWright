"""Admission control: adaptive concurrency limits per process."""

import logging

from django.core.exceptions import ImproperlyConfigured

from common.capacity import detect_cpu_cores

from .env import (
    SETTINGS_LOGGER,
    _env_bool,
    _env_float,
    _env_int,
    _env_json_dict,
    _env_positive_int,
    _is_test_run,
)

GUNICORN_THREADS = _env_positive_int("GUNICORN_THREADS", 6)

# Off under the test runner and on a one-thread pool.
ADMISSION_ENABLED = _env_bool(
    "ADMISSION_ENABLED", not _is_test_run() and GUNICORN_THREADS > 1
)

ADMISSION_CPU_CORES = _env_int("ADMISSION_CPU_CORES", 0) or detect_cpu_cores()

ADMISSION_MIN_SLOTS = _env_positive_int(
    "ADMISSION_MIN_SLOTS",
    max(
        2, ADMISSION_CPU_CORES, min(4, _env_positive_int("ADMISSION_INITIAL_SLOTS", 4))
    ),
)

_default_max_slots = max(ADMISSION_MIN_SLOTS, ADMISSION_CPU_CORES * 16)

if ADMISSION_ENABLED and GUNICORN_THREADS > 1:
    _default_max_slots = min(_default_max_slots, GUNICORN_THREADS - 1)

ADMISSION_MAX_SLOTS = _env_positive_int("ADMISSION_MAX_SLOTS", _default_max_slots)

if ADMISSION_MIN_SLOTS > ADMISSION_MAX_SLOTS:
    ADMISSION_MIN_SLOTS = ADMISSION_MAX_SLOTS

ADMISSION_INITIAL_SLOTS = _env_positive_int(
    "ADMISSION_INITIAL_SLOTS",
    min(ADMISSION_MAX_SLOTS, max(ADMISSION_MIN_SLOTS, ADMISSION_CPU_CORES * 4)),
)

if not ADMISSION_MIN_SLOTS <= ADMISSION_INITIAL_SLOTS <= ADMISSION_MAX_SLOTS:
    raise ImproperlyConfigured(
        f"ADMISSION_MIN_SLOTS ({ADMISSION_MIN_SLOTS}) <= "
        f"ADMISSION_INITIAL_SLOTS ({ADMISSION_INITIAL_SLOTS}) <= "
        f"ADMISSION_MAX_SLOTS ({ADMISSION_MAX_SLOTS}) must hold."
    )

if ADMISSION_ENABLED and ADMISSION_MAX_SLOTS >= GUNICORN_THREADS:
    raise ImproperlyConfigured(
        f"ADMISSION_MAX_SLOTS ({ADMISSION_MAX_SLOTS}) must be smaller than "
        f"GUNICORN_THREADS ({GUNICORN_THREADS}); with no thread outside the gate "
        "excess requests queue in gunicorn instead of being shed and health "
        "cannot run. Lower ADMISSION_MAX_SLOTS or raise GUNICORN_THREADS."
    )

ADMISSION_RESERVED_SLOTS = _env_int(
    "ADMISSION_RESERVED_SLOTS", min(1, ADMISSION_MIN_SLOTS - 1)
)

if ADMISSION_RESERVED_SLOTS >= ADMISSION_MIN_SLOTS:
    raise ImproperlyConfigured(
        f"ADMISSION_RESERVED_SLOTS ({ADMISSION_RESERVED_SLOTS}) must be smaller "
        f"than ADMISSION_MIN_SLOTS ({ADMISSION_MIN_SLOTS}); otherwise every "
        "ordinary request is shed even when idle."
    )

ADMISSION_TARGET_LATENCY_MS = _env_positive_int("ADMISSION_TARGET_LATENCY_MS", 250)
ADMISSION_TARGET_QUEUE_MS = _env_positive_int("ADMISSION_TARGET_QUEUE_MS", 50)
ADMISSION_DECREASE_FACTOR = _env_float("ADMISSION_DECREASE_FACTOR", 0.7)
ADMISSION_ADJUST_EVERY = _env_positive_int("ADMISSION_ADJUST_EVERY", 20)
ADMISSION_EWMA_ALPHA = _env_float("ADMISSION_EWMA_ALPHA", 0.2)
ADMISSION_QUEUE_DECAY = _env_float("ADMISSION_QUEUE_DECAY", 0.5)
ADMISSION_WAIT_MS = _env_int("ADMISSION_WAIT_MS", 50)
ADMISSION_PROTECTED_WAIT_MS = _env_int("ADMISSION_PROTECTED_WAIT_MS", 100)
ADMISSION_MAX_WAITERS = _env_int("ADMISSION_MAX_WAITERS", max(2, GUNICORN_THREADS))
ADMISSION_SEARCH_WAIT_MS = min(max(_env_int("ADMISSION_SEARCH_WAIT_MS", 250), 0), 600)


def _admission_class_limits():
    """Per-class budgets with ADMISSION_CLASS_LIMITS JSON applied on top."""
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
            logging.getLogger(SETTINGS_LOGGER).warning(
                "Ignoring unknown ADMISSION_CLASS_LIMITS[%s]=%r; classes are %s",
                cls,
                raw,
                ", ".join(sorted(limits)),
            )
            continue
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            logging.getLogger(SETTINGS_LOGGER).warning(
                "Ignoring ADMISSION_CLASS_LIMITS[%s]=%r; budgets are positive ints",
                cls,
                raw,
            )
            continue
        if raw > ADMISSION_MAX_SLOTS:
            logging.getLogger(SETTINGS_LOGGER).warning(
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

# A money request gives its slot back after this hold; the request keeps running.
ADMISSION_MONEY_HOLD_MS = _env_positive_int("ADMISSION_MONEY_HOLD_MS", 30000)

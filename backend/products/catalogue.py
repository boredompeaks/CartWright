"""Catalogue read degradation: a versioned short cache plus a breaker.

Only anonymous-shaped responses are cached - the staff serialization differs.
The key carries the catalogue version, so a product or variant write is one
version bump, never a pattern delete. Every entry expires, so the entry set is
bounded by request rate times TTL, and an entry stays readable for the stale
window so an open breaker can still answer with ``X-Degraded`` instead of 503.
"""

import hashlib
import logging
import threading
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db import InterfaceError, OperationalError, transaction
from django.db.models.signals import post_delete, post_save
from django.http import JsonResponse
from rest_framework.response import Response

from common.breaker import HALF_OPEN, OPEN, CircuitBreaker
from common.db_timeouts import SQLSTATE_QUERY_CANCELED, sqlstate_of
from common.middleware import log_safe
from common.permissions import user_has_capability

from .models import Product, ProductImage, ProductVariant

logger = logging.getLogger(__name__)

VERSION_KEY = "catalogue:version"
PAGE_KEY = "catalogue:page:{}:{}"
DEGRADED_HEADER = "X-Degraded"

_COUNTER_KEYS = ("served", "shed", "cache_hits", "cache_misses", "degraded")
_counters = dict.fromkeys(_COUNTER_KEYS, 0)
_counter_lock = threading.Lock()
_latency_ewma_ms = 0.0


def _new_breaker(name):
    return CircuitBreaker(
        name,
        threshold=settings.CATALOGUE_BREAKER_FAILURES,
        window=settings.CATALOGUE_BREAKER_WINDOW_SECONDS,
        open_for=settings.CATALOGUE_BREAKER_OPEN_SECONDS,
    )


breaker = _new_breaker("catalogue")
# A search's cost is chosen by its caller, so its slow and canceled builds must
# not shed browsing.
search_breaker = _new_breaker("catalogue-search")


def _now():
    """Clock seam: tests move it forward without sleeping."""
    return time.time()


def _cache_get(key, default=None):
    """PR377-F1: a cache failure is a miss, never a 500.

    The build and the breaker run behind this read, so a dead cache must not
    swallow a database outage before the breaker can see it.
    """
    try:
        return cache.get(key)
    except Exception:
        logger.warning("catalogue_cache_read_failed", exc_info=True)
        return default


def _cache_set(key, value, timeout):
    """PR377-F1: losing the page write must not lose the answer built."""
    try:
        cache.set(key, value, timeout=timeout)
    except Exception:
        logger.warning("catalogue_cache_write_failed", exc_info=True)


def catalogue_version():
    return _cache_get(VERSION_KEY) or "0"


def bump_catalogue_version():
    cache.set(VERSION_KEY, uuid.uuid4().hex, timeout=None)


def invalidate_catalogue():
    """Schedule one version bump after the surrounding write commits.

    A cache error must never abort the write it observes: the callback logs
    and the short TTL bounds staleness instead.
    """
    transaction.on_commit(_safe_bump_catalogue_version)


def _safe_bump_catalogue_version():
    try:
        bump_catalogue_version()
    except Exception:
        logger.warning("catalogue_version_bump_failed", exc_info=True)


def _bump(counter):
    with _counter_lock:
        _counters[counter] += 1


def _observe_latency(milliseconds):
    """Queue-delay proxy for the health payload: one bounded EWMA, no history."""
    global _latency_ewma_ms
    with _counter_lock:
        _latency_ewma_ms = (
            milliseconds
            if _latency_ewma_ms == 0
            else 0.8 * _latency_ewma_ms + 0.2 * milliseconds
        )


def catalogue_snapshot():
    """Fixed-key counters for the staff health payload and log consumers."""
    with _counter_lock:
        counters = dict(_counters)
        latency_ms = round(_latency_ewma_ms, 1)
    return {
        "breaker_state": breaker.state(),
        "search_breaker_state": search_breaker.state(),
        "latency_ms": latency_ms,
        **counters,
    }


def reset_catalogue_state():
    """Test helper: drop the breaker and version keys, zero the counters."""
    global _latency_ewma_ms
    breaker.reset()
    search_breaker.reset()
    cache.delete(VERSION_KEY)
    with _counter_lock:
        for key in _COUNTER_KEYS:
            _counters[key] = 0
        _latency_ewma_ms = 0.0


def _page_key(query_string, page):
    digest = hashlib.sha256(
        f"{query_string}\0{page}\0{settings.PRODUCTS_PAGE_SIZE}".encode()
    ).hexdigest()
    return PAGE_KEY.format(catalogue_version(), digest)


def _deadline_ms(request):
    if request.query_params.get("facets") == "1":
        return settings.CATALOGUE_FACETS_DEADLINE_MS
    if request.query_params.get("search"):
        return settings.CATALOGUE_SEARCH_DEADLINE_MS
    return settings.CATALOGUE_LIST_DEADLINE_MS


def _shed():
    response = JsonResponse(
        {
            "error": "The catalogue is busy. Retry shortly.",
            "code": "unavailable",
            "details": {},
        },
        status=503,
    )
    response["Retry-After"] = str(settings.CATALOGUE_RETRY_AFTER_SECONDS)
    return response


def _degraded(entry, age):
    _bump("served")
    _bump("degraded")
    response = Response(entry["payload"])
    response[DEGRADED_HEADER] = "catalogue"
    logger.info("catalogue_degraded age_ms=%d", int(age * 1000))
    return response


def _served(payload):
    _bump("served")
    return Response(payload)


def _lookup(key):
    if key is None:
        return None
    entry = _cache_get(key)
    _bump("cache_hits" if entry is not None else "cache_misses")
    return entry


def _dependency_failed(exc):
    """A DB timeout or connection error: the failures the breaker counts."""
    return isinstance(exc, (InterfaceError, OperationalError))


def catalogue_get(request, build):
    """Serve one catalogue GET from cache, degradation, or the live build.

    ``build`` renders the payload; it runs only while the breaker admits and is
    never retried. A failure re-raises unless a stale entry can answer.

    A search is gated by ``search_breaker`` and is also refused while
    ``breaker`` is not closed, without ever taking its half-open probe.
    """
    staff = user_has_capability(request.user, "products.read")
    key = (
        None
        if staff
        else _page_key(
            request.META.get("QUERY_STRING", ""),
            request.query_params.get("page", "1"),
        )
    )
    entry = _lookup(key)
    if entry is not None:
        age = _now() - entry["stored_at"]
        if age <= settings.CATALOGUE_CACHE_SECONDS:
            return _served(entry["payload"])
    searching = bool(request.query_params.get("search"))
    gate = search_breaker if searching else breaker
    if searching and breaker.state() in (OPEN, HALF_OPEN):
        return _degraded_or_shed(request, entry, staff, breaker)
    if not gate.allow():
        return _degraded_or_shed(request, entry, staff, gate)
    started = time.monotonic()
    try:
        payload = build(request)
    except Exception as exc:
        # A half-open probe must always be released, or one bad exception
        # would pin every later catalogue request out; other exceptions only
        # count when they are dependency failures.
        if _dependency_failed(exc) or gate.state() == HALF_OPEN:
            gate.record_failure()
        if _dependency_failed(exc):
            if searching and sqlstate_of(exc) != SQLSTATE_QUERY_CANCELED:
                breaker.record_failure()
            logger.warning(
                "catalogue_dependency_failed error=%s path=%s",
                exc.__class__.__name__,
                log_safe(request.path),
            )
            return _degraded_or_shed(request, entry, staff, gate)
        raise
    if isinstance(payload, Response):
        # A rejected filter (400): not a catalogue answer, so neither cached
        # nor counted as goodput - and a half-open probe is released without a
        # verdict, because a client error proves nothing about the dependency.
        gate.release_probe()
        return payload
    elapsed_ms = (time.monotonic() - started) * 1000
    _observe_latency(elapsed_ms)
    if elapsed_ms > _deadline_ms(request):
        gate.record_failure()
    else:
        gate.record_success()
    if key is not None:
        _cache_set(
            key,
            {"stored_at": _now(), "payload": payload},
            settings.CATALOGUE_STALE_SECONDS,
        )
    return _served(payload)


def _degraded_or_shed(request, entry, staff, gate):
    if not staff and entry is not None:
        age = _now() - entry["stored_at"]
        if age <= settings.CATALOGUE_STALE_SECONDS:
            return _degraded(entry, age)
    _bump("shed")
    logger.warning(
        "catalogue_shed breaker=%s breaker_state=%s path=%s",
        gate.name,
        gate.state(),
        log_safe(request.path),
    )
    return _shed()


def register_cache_invalidation():
    """One version bump per product/variant/gallery write; no pattern deletes."""
    for model in (Product, ProductVariant, ProductImage):
        for signal_name, signal in (
            ("post_save", post_save),
            ("post_delete", post_delete),
        ):
            signal.connect(
                _bump_version,
                sender=model,
                dispatch_uid=f"catalogue.version.{signal_name}.{model.__name__}",
                weak=False,
            )


def _bump_version(sender, using=None, **kwargs):
    transaction.on_commit(_safe_bump_catalogue_version, using=using)

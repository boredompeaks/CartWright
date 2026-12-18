"""Admission control: a bounded, priority-aware gate in front of the app.

One controller per process. A request that cannot take a slot within its short
wait is shed at once with 503 + ``Retry-After`` instead of queueing behind a
saturated worker. Health is exempt; money is a protected class: it bypasses the
class budgets and may use the reserved slots, but still takes a global slot, so
the process total stays bounded. The degradation ladder and the catalogue
breaker are later slices; this one only bounds concurrency.
"""

import logging
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs

from django.conf import settings
from django.http import JsonResponse

from common.middleware import log_safe, v1_path_for_legacy_path

logger = logging.getLogger(__name__)

HEALTH = "health"
MONEY = "money"
AUTH = "auth"
CART = "cart"
CATALOGUE_LIST = "catalogue_list"
CATALOGUE_SEARCH = "catalogue_search"
ADMIN = "admin"
DEFAULT = "default"

# Fixed key set: counters keep the same keys for every log/metric consumer.
CLASSES = (
    ADMIN,
    CATALOGUE_SEARCH,
    CATALOGUE_LIST,
    DEFAULT,
    CART,
    AUTH,
    MONEY,
)

# Grant order when a slot frees: higher wins. Admin is shed first, money last.
CLASS_RANKS = {
    ADMIN: 1,
    CATALOGUE_SEARCH: 2,
    CATALOGUE_LIST: 3,
    DEFAULT: 3,
    CART: 4,
    AUTH: 5,
    MONEY: 6,
}

# Never shed by a class budget. The global cap still bounds them. Auth keeps
# its own 2-slot budget rather than a protected bypass: a login burst must not
# crowd payments out of the reserved slot.
PROTECTED_CLASSES = frozenset({MONEY})

# Canonical /api/v1/ paths; legacy /api/ aliases are mapped before matching.
HEALTH_PATHS = ("/health/", "/api/v1/admin/health/")
MONEY_PREFIXES = (
    "/api/v1/webhooks/",
    "/api/v1/store/shipping/webhooks/",
    "/api/v1/store/orders/checkout/",
    "/api/v1/store/orders/payment/",
)
AUTH_PREFIX = "/api/v1/account/"
CART_PREFIXES = (
    "/api/v1/store/cart/",
    "/api/v1/store/shipping/",
    # Order reads, returns and guest claim; the money doors above match first.
    "/api/v1/store/orders/",
)
CATALOGUE_PREFIX = "/api/v1/store/products/"
ADMIN_PREFIXES = ("/api/v1/admin/", "/admin/", "/api/v1/schema/")

READ_METHODS = frozenset({"GET", "HEAD"})


def classify_request(path, method, query=""):
    """The admission class for a canonical path (``request.path`` form)."""
    if path.startswith(HEALTH_PATHS):
        return HEALTH
    if path.startswith(MONEY_PREFIXES):
        return MONEY
    if path.startswith(AUTH_PREFIX):
        return AUTH
    if path.startswith(CART_PREFIXES):
        return CART
    if path.startswith(CATALOGUE_PREFIX):
        if method.upper() in READ_METHODS:
            params = parse_qs(query)
            if params.get("search", [""])[0] or params.get("facets") == ["1"]:
                return CATALOGUE_SEARCH
            return CATALOGUE_LIST
        return DEFAULT
    if path.startswith(ADMIN_PREFIXES):
        return ADMIN
    return DEFAULT


class AdmissionRejected(RuntimeError):
    """A release without a matching permit: a counter bug, never a request."""


@dataclass
class _Waiter:
    cls: str
    rank: int
    seq: int
    event: threading.Event = field(default_factory=threading.Event)
    granted: bool = False


class AdmissionController:
    """Thread-safe bounded gate with per-class budgets and priority grants.

    Waiters are capped (never an unbounded queue) and wait on an event with a
    deadline; a slot free is handed to the highest-ranked waiter that fits.
    """

    def __init__(
        self,
        global_limit,
        reserved=0,
        class_limits=None,
        wait_seconds=0.05,
        protected_wait_seconds=0.1,
        max_waiters=None,
    ):
        self.global_limit = int(global_limit)
        if self.global_limit < 1:
            raise ValueError("global_limit must be positive")
        self.reserved = max(int(reserved), 0)
        if self.reserved >= self.global_limit:
            raise ValueError("reserved must leave at least one ordinary slot")
        self.class_limits = {
            cls: int(limit)
            for cls, limit in (class_limits or {}).items()
            if int(limit) > 0
        }
        self.wait_seconds = max(float(wait_seconds), 0.0)
        self.protected_wait_seconds = max(float(protected_wait_seconds), 0.0)
        self.max_waiters = (
            self.global_limit if max_waiters is None else max(int(max_waiters), 0)
        )
        self._lock = threading.Lock()
        self._inflight = 0
        self._by_class = dict.fromkeys(CLASSES, 0)
        self._rejected = dict.fromkeys(CLASSES, 0)
        self._waiters = []
        self._seq = 0

    @property
    def ordinary_limit(self):
        """Global slots open to non-protected classes; the rest is reserved."""
        return self.global_limit - self.reserved

    def _class_limit(self, cls):
        if cls in PROTECTED_CLASSES:
            return self.global_limit
        return self.class_limits.get(cls, self.global_limit)

    def _can_grant_locked(self, cls):
        if self._inflight >= self.global_limit:
            return False
        if self._by_class[cls] >= self._class_limit(cls):
            return False
        return cls in PROTECTED_CLASSES or self._inflight < self.ordinary_limit

    def _grant_locked(self, cls):
        self._inflight += 1
        self._by_class[cls] += 1

    def _wait_seconds_for(self, cls):
        if cls in PROTECTED_CLASSES:
            return self.protected_wait_seconds
        return self.wait_seconds

    def acquire(self, cls):
        """Take a slot for ``cls``, or return False once its bounded wait ends."""
        if cls not in CLASSES:
            cls = DEFAULT
        with self._lock:
            if self._can_grant_locked(cls):
                self._grant_locked(cls)
                return True
            # Ordinary waiters never park in the threads reserved for
            # protected classes and health entry.
            if (
                cls not in PROTECTED_CLASSES
                and self._inflight + len(self._waiters) >= self.ordinary_limit
            ):
                self._rejected[cls] += 1
                return False
            if len(self._waiters) >= self.max_waiters:
                self._rejected[cls] += 1
                return False
            self._seq += 1
            waiter = _Waiter(cls, CLASS_RANKS[cls], self._seq)
            self._waiters.append(waiter)
        deadline = time.monotonic() + self._wait_seconds_for(cls)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            waiter.event.wait(remaining)
            with self._lock:
                if waiter.granted:
                    return True
        with self._lock:
            if waiter.granted:
                return True
            self._waiters.remove(waiter)
            self._rejected[cls] += 1
            return False

    def release(self, cls):
        if cls not in CLASSES:
            cls = DEFAULT
        with self._lock:
            if self._by_class[cls] <= 0 or self._inflight <= 0:
                raise AdmissionRejected(f"release without a permit: {cls}")
            self._by_class[cls] -= 1
            self._inflight -= 1
            self._grant_waiters_locked()

    def _grant_waiters_locked(self):
        if not self._waiters:
            return
        remaining = []
        for waiter in sorted(self._waiters, key=lambda w: (-w.rank, w.seq)):
            if self._can_grant_locked(waiter.cls):
                self._grant_locked(waiter.cls)
                waiter.granted = True
                waiter.event.set()
            else:
                remaining.append(waiter)
        self._waiters = remaining

    def snapshot(self):
        """Fixed-key counters for health and logs."""
        with self._lock:
            return {
                "global_limit": self.global_limit,
                "reserved": self.reserved,
                "inflight": self._inflight,
                "waiters": len(self._waiters),
                "max_waiters": self.max_waiters,
                "by_class": dict(self._by_class),
                "rejected": dict(self._rejected),
            }


_controller = None
_controller_lock = threading.Lock()


def get_admission_controller():
    """The process gate, built once from settings."""
    global _controller
    if _controller is None:
        with _controller_lock:
            if _controller is None:
                _controller = AdmissionController(
                    global_limit=settings.ADMISSION_GLOBAL_SLOTS,
                    reserved=settings.ADMISSION_RESERVED_SLOTS,
                    class_limits=settings.ADMISSION_CLASS_LIMITS,
                    wait_seconds=settings.ADMISSION_WAIT_MS / 1000,
                    protected_wait_seconds=settings.ADMISSION_PROTECTED_WAIT_MS / 1000,
                )
    return _controller


def reset_admission_controller(controller=None):
    """Swap the process gate; tests install an isolated one and restore it."""
    global _controller
    with _controller_lock:
        _controller = controller


def admission_snapshot():
    return get_admission_controller().snapshot()


def _shed_response(cls):
    response = JsonResponse(
        {
            "error": "The server is busy. Retry shortly.",
            "code": "overloaded",
            "details": {"class": cls},
        },
        status=503,
    )
    response["Retry-After"] = str(settings.ADMISSION_RETRY_AFTER_SECONDS)
    return response


class AdmissionControlMiddleware:
    """Admit or shed each request before the session/auth/DB stack runs."""

    def __init__(self, get_response, controller=None):
        self.get_response = get_response
        self.controller = controller
        if self.controller is None and settings.ADMISSION_ENABLED:
            self.controller = get_admission_controller()

    def __call__(self, request):
        if self.controller is None:
            return self.get_response(request)
        path = v1_path_for_legacy_path(request.path) or request.path
        cls = classify_request(
            path, request.method, request.META.get("QUERY_STRING", "")
        )
        if cls == HEALTH:
            return self.get_response(request)
        if not self.controller.acquire(cls):
            snapshot = self.controller.snapshot()
            logger.warning(
                "admission_rejected class=%s path=%s inflight=%s global_limit=%s",
                cls,
                log_safe(request.path),
                snapshot["inflight"],
                snapshot["global_limit"],
            )
            return _shed_response(cls)
        try:
            return self.get_response(request)
        finally:
            self.controller.release(cls)

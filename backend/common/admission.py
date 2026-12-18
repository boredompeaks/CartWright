"""Admission control: a bounded, priority-aware gate in front of the app.

One controller per process. A request that cannot take a slot within its short
wait is shed at once with 503 + ``Retry-After`` instead of queueing behind a
saturated worker. The public health probe and logout are exempt -- the probe is
the liveness signal, and logout is a security state change whose shed would
leave the HttpOnly refresh cookie valid after the client signed out -- and the
staff health detail keeps one ordinary slot of its own, so a catalogue burst
cannot shed it. Money is a protected class: it bypasses the class budgets and
may use the reserved slots, but still takes a global slot, so the process total
stays bounded, and a money lease expires after a bounded hold so one stuck
payment cannot pin a slot forever. The gate is sized below the gunicorn thread
pool so one thread always stays free to run the shed path and health. The
degradation ladder and the catalogue breaker are later slices; this one only
bounds concurrency.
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
LOGOUT = "logout"
HEALTH_DETAIL = "health_detail"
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
    HEALTH_DETAIL,
)

# Grant order when a slot frees: higher wins. Admin is shed first, money last.
CLASS_RANKS = {
    ADMIN: 1,
    CATALOGUE_SEARCH: 2,
    HEALTH_DETAIL: 2,
    CATALOGUE_LIST: 3,
    DEFAULT: 3,
    CART: 4,
    AUTH: 5,
    MONEY: 6,
}

# Never shed by a class budget. The global cap still bounds them, and a
# protected lease expires after ADMISSION_MONEY_HOLD_MS so a stuck payment
# cannot pin its slot. Auth keeps its own 2-slot budget rather than a protected
# bypass: a login burst must not crowd payments out of the reserved slot.
PROTECTED_CLASSES = frozenset({MONEY})

# The staff health detail reads the counters during a burst, so the ordinary
# pool keeps one slot only it may use; every other shed-able class is bounded
# below that slot. It stays inside ordinary_limit, so it never reaches the
# money reserve or the thread kept outside the gate.
DIAGNOSTIC_CLASSES = frozenset({HEALTH_DETAIL})

# Canonical /api/v1/ paths; legacy /api/ aliases are mapped before matching.
# The public probe is exempt; the staff detail does DB counts behind auth and
# is admitted under its own budget. Both match with or without the trailing
# slash, because APPEND_SLASH redirects the bare form through this gate first.
HEALTH_PATHS = ("/health/",)
HEALTH_DETAIL_PATHS = ("/api/v1/admin/health/",)
# A security state change, not ordinary account traffic: the client clears its
# session locally on logout, so shedding the server half would leave the
# HttpOnly refresh cookie valid for another tab to renew (PR364-r4).
LOGOUT_PATHS = ("/api/v1/account/logout/",)
EXEMPT_CLASSES = frozenset({HEALTH, LOGOUT})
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


def _matches_path(path, prefixes):
    """True for a mounted path with or without its trailing slash."""
    return any(
        path == prefix.rstrip("/") or path.startswith(prefix) for prefix in prefixes
    )


def classify_request(path, method, query=""):
    """The admission class for a canonical path (``request.path`` form)."""
    if _matches_path(path, HEALTH_PATHS):
        return HEALTH
    if _matches_path(path, HEALTH_DETAIL_PATHS):
        return HEALTH_DETAIL
    if _matches_path(path, LOGOUT_PATHS):
        return LOGOUT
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


@dataclass(eq=False)
class Permit:
    """One granted slot.

    Identity, not equality, names a lease: two permits of the same class are
    different requests. ``reaped`` marks a lease the controller already
    returned at its deadline, so the late request's release is a no-op.
    """

    cls: str
    deadline: float | None = None
    reaped: bool = False


@dataclass
class _Waiter:
    cls: str
    rank: int
    seq: int
    event: threading.Event = field(default_factory=threading.Event)
    granted: bool = False
    permit: Permit | None = None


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
        thread_limit=None,
        money_hold_seconds=30.0,
    ):
        self.global_limit = int(global_limit)
        if self.global_limit < 1:
            raise ValueError("global_limit must be positive")
        # The serving pool is gunicorn gthread; a gate that can fill every
        # thread leaves none to classify the next request, so excess queues in
        # gunicorn instead of being shed.
        self.thread_limit = None if thread_limit is None else int(thread_limit)
        if self.thread_limit is not None and self.global_limit >= self.thread_limit:
            raise ValueError(
                "global_limit must leave at least one thread outside the gate"
            )
        self.reserved = max(int(reserved), 0)
        if self.reserved >= self.global_limit:
            raise ValueError("reserved must leave at least one ordinary slot")
        # The detail keeps one ordinary slot of its own when the pool can
        # spare it; a one-slot pool cannot be split and the detail shares it.
        self.diagnostic_reserve = 1 if self.ordinary_limit >= 2 else 0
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
        # 0 or None disables the hold; the shipped gate always sets a positive
        # one so a stuck money request returns its slot.
        self.money_hold_seconds = (
            None if money_hold_seconds is None else max(float(money_hold_seconds), 0.0)
        )
        self._lock = threading.Lock()
        self._inflight = 0
        self._by_class = dict.fromkeys(CLASSES, 0)
        self._rejected = dict.fromkeys(CLASSES, 0)
        self._waiters = []
        self._permits = []
        self._expired = 0
        self._seq = 0

    @property
    def ordinary_limit(self):
        """Global slots open to non-protected classes; the rest is reserved."""
        return self.global_limit - self.reserved

    def _class_limit(self, cls):
        if cls in PROTECTED_CLASSES:
            return self.global_limit
        return self.class_limits.get(cls, self.global_limit)

    def _ordinary_inflight_locked(self):
        """Slots held in the ordinary pool, outside the protected reserve."""
        return self._inflight - sum(self._by_class[cls] for cls in PROTECTED_CLASSES)

    def _general_inflight_locked(self):
        """Ordinary slots held by everything but the staff diagnostics."""
        return self._ordinary_inflight_locked() - sum(
            self._by_class[cls] for cls in DIAGNOSTIC_CLASSES
        )

    def _pool_full_locked(self, cls, extra=0):
        """The ordinary pool, or this class's lane in it, cannot fit another.

        ``extra`` lets the waiter bound apply the same lanes, so a parked
        ordinary waiter can never occupy the diagnostic slot.
        """
        if self._ordinary_inflight_locked() + extra >= self.ordinary_limit:
            return True
        if cls in DIAGNOSTIC_CLASSES:
            return False
        return (
            self._general_inflight_locked() + extra
            >= self.ordinary_limit - self.diagnostic_reserve
        )

    def _can_grant_locked(self, cls):
        if self._inflight >= self.global_limit:
            return False
        if self._by_class[cls] >= self._class_limit(cls):
            return False
        return cls in PROTECTED_CLASSES or not self._pool_full_locked(cls)

    def _grant_locked(self, cls):
        self._inflight += 1
        self._by_class[cls] += 1
        deadline = None
        if cls in PROTECTED_CLASSES and self.money_hold_seconds:
            deadline = time.monotonic() + self.money_hold_seconds
        permit = Permit(cls, deadline)
        self._permits.append(permit)
        return permit

    def _wait_seconds_for(self, cls):
        if cls in PROTECTED_CLASSES:
            return self.protected_wait_seconds
        return self.wait_seconds

    def acquire(self, cls):
        """Take a slot for ``cls``, or return False once its bounded wait ends.

        A grant returns its Permit (truthy); releasing that object is
        idempotent after the lease expires, so a late request cannot free
        somebody else's slot.
        """
        if cls not in CLASSES:
            cls = DEFAULT
        with self._lock:
            self._reap_locked()
            if self._can_grant_locked(cls):
                return self._grant_locked(cls)
            # Ordinary waiters never park in the threads reserved for
            # protected classes and health entry, nor in the detail's slot.
            if cls not in PROTECTED_CLASSES and self._pool_full_locked(
                cls, len(self._waiters)
            ):
                self._rejected[cls] += 1
                return False
            if len(self._waiters) >= self.max_waiters or self._no_thread_left_locked():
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
                    return waiter.permit
        with self._lock:
            if waiter.granted:
                return waiter.permit
            self._waiters.remove(waiter)
            self._rejected[cls] += 1
            return False

    def _no_thread_left_locked(self):
        """True when parking another waiter could take the last free thread.

        Only enforced when the pool size is known; the shipped gate passes it
        so one thread always remains outside the gate for health and shedding.
        """
        return (
            self.thread_limit is not None
            and self._inflight + len(self._waiters) >= self.thread_limit - 1
        )

    def release(self, permit):
        """Return a Permit, or one live permit of a class name (legacy callers).

        A lease already reaped at its deadline is a no-op: the slot was
        returned when it expired and the late request owns nothing now.
        """
        with self._lock:
            self._reap_locked()
            if isinstance(permit, Permit):
                if permit.reaped:
                    return
                if permit not in self._permits:
                    raise AdmissionRejected(f"release without a permit: {permit.cls}")
                self._permits.remove(permit)
                self._drop_locked(permit.cls)
                return
            cls = permit if permit in CLASSES else DEFAULT
            for live in self._permits:
                if live.cls == cls:
                    self._permits.remove(live)
                    self._drop_locked(cls)
                    return
            raise AdmissionRejected(f"release without a permit: {cls}")

    def _drop_locked(self, cls):
        self._by_class[cls] -= 1
        self._inflight -= 1
        self._grant_waiters_locked()

    def _grant_waiters_locked(self):
        if not self._waiters:
            return
        remaining = []
        for waiter in sorted(self._waiters, key=lambda w: (-w.rank, w.seq)):
            if self._can_grant_locked(waiter.cls):
                waiter.permit = self._grant_locked(waiter.cls)
                waiter.granted = True
                waiter.event.set()
            else:
                remaining.append(waiter)
        self._waiters = remaining

    def _reap_locked(self):
        """Return leases held past their deadline; the request keeps running.

        Lazy: every acquire/release/snapshot sweeps, so a stuck request is
        unaccounted by the next admission decision without a background timer.
        """
        if not self._permits:
            return
        now = None
        expired = []
        for permit in self._permits:
            if permit.deadline is None:
                continue
            if now is None:
                now = time.monotonic()
            if permit.deadline <= now:
                expired.append(permit)
        if not expired:
            return
        for permit in expired:
            permit.reaped = True
            self._permits.remove(permit)
            self._by_class[permit.cls] -= 1
            self._inflight -= 1
            self._expired += 1
            logger.warning(
                "admission_lease_expired class=%s hold_seconds=%s",
                permit.cls,
                self.money_hold_seconds,
            )
        self._grant_waiters_locked()

    def snapshot(self):
        """Fixed-key counters for health and logs."""
        with self._lock:
            self._reap_locked()
            return {
                "global_limit": self.global_limit,
                "reserved": self.reserved,
                "inflight": self._inflight,
                "waiters": len(self._waiters),
                "max_waiters": self.max_waiters,
                "expired": self._expired,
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
                    # PR364-r2: the thread bound only guards the live gate.
                    # With admission off no request enters it, but staff
                    # health still snapshots it, and settings deliberately
                    # allows a disabled cap at or above the pool.
                    thread_limit=(
                        settings.GUNICORN_THREADS
                        if settings.ADMISSION_ENABLED
                        else None
                    ),
                    money_hold_seconds=settings.ADMISSION_MONEY_HOLD_MS / 1000,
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
        if cls in EXEMPT_CLASSES:
            return self.get_response(request)
        permit = self.controller.acquire(cls)
        if not permit:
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
            self.controller.release(permit)

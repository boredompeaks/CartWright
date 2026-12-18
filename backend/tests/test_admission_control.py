import json
import os
import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

import common.admission as admission_module
import config.settings as config_settings
from common.admission import (
    ADMIN,
    AUTH,
    CART,
    CATALOGUE_LIST,
    CATALOGUE_SEARCH,
    CLASS_RANKS,
    CLASSES,
    DEFAULT,
    HEALTH,
    HEALTH_DETAIL,
    MONEY,
    PROTECTED_CLASSES,
    AdmissionController,
    AdmissionControlMiddleware,
    AdmissionRejected,
    admission_snapshot,
    classify_request,
    get_admission_controller,
    reset_admission_controller,
)

LEGACY_PRODUCTS = "/api/products/"
LEGACY_ORDERS_PAYMENT = "/api/orders/payment/"


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return predicate()


def request_for(path, method="GET"):
    return getattr(RequestFactory(), method.lower())(path)


def ok_view(request):
    """A view that answers 200 only when it gets the real request."""
    if request is None:
        raise AssertionError("middleware passed no request to the view")
    return HttpResponse("ok")


class RecordingController:
    """Stands in for the gate: records the class and admits (or rejects)."""

    def __init__(self, admit=True):
        self.admit = admit
        self.acquired = []
        self.released = []

    def acquire(self, cls):
        self.acquired.append(cls)
        return self.admit

    def release(self, cls):
        self.released.append(cls)

    def snapshot(self):
        return {"inflight": 0, "global_limit": 1}


class ClassificationTests(SimpleTestCase):
    CASES = (
        # health wins over the admin prefix; the APPEND_SLASH bare forms
        # classify the same so the redirect is never shed as ordinary traffic
        ("/health/", "GET", "", HEALTH),
        ("/health", "GET", "", HEALTH),
        ("/api/v1/admin/health/", "GET", "", HEALTH_DETAIL),
        ("/api/v1/admin/health", "GET", "", HEALTH_DETAIL),
        ("/api/v1/store/orders/checkout/", "POST", "", MONEY),
        ("/api/v1/store/orders/payment/", "POST", "", MONEY),
        ("/api/v1/store/orders/payment/verify/", "POST", "", MONEY),
        ("/api/v1/webhooks/razorpay/", "POST", "", MONEY),
        ("/api/v1/account/login/", "POST", "", AUTH),
        # Logout is a security state change: it has its own exempt class so a
        # shed can never leave the server session valid after the client
        # signed out (PR364-r4).
        ("/api/v1/account/logout/", "POST", "", "logout"),
        ("/api/v1/account/logout", "POST", "", "logout"),
        ("/api/v1/store/cart/", "GET", "", CART),
        ("/api/v1/store/shipping/quote/", "POST", "", CART),
        ("/api/v1/store/orders/", "GET", "", CART),
        ("/api/v1/store/orders/guest/", "GET", "", CART),
        ("/api/v1/store/products/", "GET", "", CATALOGUE_LIST),
        ("/api/v1/store/products/?search=soap", "GET", "search=soap", CATALOGUE_SEARCH),
        ("/api/v1/store/products/?facets=1", "GET", "facets=1", CATALOGUE_SEARCH),
        ("/api/v1/store/products/?facets=0", "GET", "facets=0", CATALOGUE_LIST),
        ("/api/v1/store/products/soap/", "GET", "", CATALOGUE_LIST),
        ("/api/v1/admin/dashboard/", "GET", "", ADMIN),
        ("/admin/login/", "GET", "", ADMIN),
        ("/api/v1/schema/", "GET", "", ADMIN),
        ("/api/v1/store/config/", "GET", "", DEFAULT),
    )

    def test_priority_matrix_paths(self):
        for path, method, query, expected in self.CASES:
            with self.subTest(path=path, query=query):
                self.assertEqual(classify_request(path, method, query), expected)

    def test_class_ranks_are_the_documented_priority(self):
        self.assertEqual(
            CLASS_RANKS,
            {
                ADMIN: 1,
                CATALOGUE_SEARCH: 2,
                HEALTH_DETAIL: 2,
                CATALOGUE_LIST: 3,
                DEFAULT: 3,
                CART: 4,
                AUTH: 5,
                MONEY: 6,
            },
        )

    def test_legacy_aliases_map_to_the_same_class(self):
        recorder = RecordingController()
        middleware = AdmissionControlMiddleware(ok_view, controller=recorder)
        middleware(request_for(LEGACY_PRODUCTS, "GET"))
        middleware(request_for(LEGACY_ORDERS_PAYMENT, "POST"))
        middleware(request_for("/api/accounts/login/", "POST"))
        self.assertEqual(recorder.acquired, [CATALOGUE_LIST, MONEY, AUTH])

    def test_health_never_touches_the_gate(self):
        for path in ("/health/", "/health"):
            with self.subTest(path=path):
                recorder = RecordingController()
                middleware = AdmissionControlMiddleware(ok_view, controller=recorder)
                self.assertEqual(middleware(request_for(path)).status_code, 200)
                self.assertEqual(recorder.acquired, [])

    def test_logout_is_never_shed_while_the_gate_is_full(self):
        # PR364-r4: the client clears its local session on logout, so a shed
        # logout would leave the HttpOnly refresh cookie valid and let another
        # tab keep renewing access. Logout must reach the view even when every
        # slot is held; ordinary account traffic is still shed.
        controller = AdmissionController(global_limit=1, reserved=0, wait_seconds=0)
        self.assertTrue(controller.acquire(DEFAULT))
        try:
            middleware = AdmissionControlMiddleware(ok_view, controller=controller)
            for path in ("/api/v1/account/logout/", "/api/accounts/logout/"):
                with self.subTest(path=path):
                    self.assertEqual(
                        middleware(request_for(path, "POST")).status_code, 200
                    )
            self.assertEqual(
                middleware(request_for("/api/v1/account/login/", "POST")).status_code,
                503,
            )
        finally:
            controller.release(DEFAULT)

    def test_staff_health_detail_is_admitted_under_its_own_budget(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={HEALTH_DETAIL: 1},
            wait_seconds=0,
        )
        self.assertTrue(controller.acquire(HEALTH_DETAIL))
        self.assertFalse(controller.acquire(HEALTH_DETAIL))
        controller.release(HEALTH_DETAIL)
        recorder = RecordingController()
        middleware = AdmissionControlMiddleware(ok_view, controller=recorder)
        for path in ("/api/v1/admin/health/", "/api/v1/admin/health"):
            with self.subTest(path=path):
                self.assertEqual(middleware(request_for(path)).status_code, 200)
        self.assertEqual(recorder.acquired, [HEALTH_DETAIL, HEALTH_DETAIL])


class SheddingTests(SimpleTestCase):
    def setUp(self):
        self.controller = AdmissionController(
            global_limit=2,
            reserved=1,
            class_limits={CATALOGUE_LIST: 2, CART: 2, ADMIN: 1},
            wait_seconds=0.01,
            protected_wait_seconds=0.02,
            max_waiters=2,
        )
        self.entered = threading.Event()
        self.release_holder = threading.Event()
        self.holder = None

    def tearDown(self):
        self.release_holder.set()
        if self.holder is not None:
            self.holder.join(5)
        reset_admission_controller()

    def _start_holder(self):
        def view(request):
            self.entered.set()
            self.release_holder.wait(5)
            return HttpResponse("held")

        middleware = AdmissionControlMiddleware(view, controller=self.controller)
        self.holder = threading.Thread(
            target=middleware, args=(request_for("/api/v1/store/products/"),)
        )
        self.holder.start()
        self.assertTrue(self.entered.wait(5))

    def _call(self, path, method="GET"):
        middleware = AdmissionControlMiddleware(ok_view, controller=self.controller)
        return middleware(request_for(path, method))

    @override_settings(ADMISSION_RETRY_AFTER_SECONDS=2)
    def test_saturation_sheds_503_with_retry_after_but_admits_money_and_health(self):
        self._start_holder()
        with self.assertLogs("common.admission", level="WARNING") as captured:
            shed = self._call("/api/v1/store/products/")
        self.assertEqual(
            captured.output,
            [
                "WARNING:common.admission:admission_rejected "
                "class=catalogue_list path=/api/v1/store/products/ "
                "inflight=1 global_limit=2"
            ],
        )
        self.assertEqual(shed.status_code, 503)
        self.assertEqual(shed["Retry-After"], "2")
        self.assertEqual(
            json.loads(shed.content),
            {
                "error": "The server is busy. Retry shortly.",
                "code": "overloaded",
                "details": {"class": CATALOGUE_LIST},
            },
        )

        # The reserved slot keeps checkout/payment admitted under the same load.
        self.assertEqual(
            self._call("/api/v1/store/orders/payment/", "POST").status_code, 200
        )
        self.assertEqual(self._call("/health/").status_code, 200)

        snapshot = self.controller.snapshot()
        self.assertEqual(snapshot["rejected"][CATALOGUE_LIST], 1)
        self.assertEqual(snapshot["inflight"], 1)
        self.assertEqual(snapshot["by_class"][MONEY], 0)

    def test_auth_keeps_its_own_budget_and_never_takes_the_reserved_slot(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={AUTH: 2},
            wait_seconds=0,
            max_waiters=4,
        )
        self.assertTrue(controller.acquire(AUTH))
        self.assertTrue(controller.acquire(AUTH))
        outcome = []
        thread = threading.Thread(
            target=lambda: outcome.append(controller.acquire(AUTH)), daemon=True
        )
        thread.start()
        thread.join(0.2)
        still_waiting = thread.is_alive()
        # Unblocks a mutant that waits past its deadline; a no-op when correct.
        controller.release(AUTH)
        thread.join(1)
        self.assertFalse(still_waiting)
        self.assertEqual(outcome, [False])
        # Money still enters: auth never consumed the reserved slot.
        self.assertTrue(controller.acquire(MONEY))
        controller.release(AUTH)
        controller.release(MONEY)

    def test_class_budget_rejects_before_the_global_cap_is_full(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CATALOGUE_SEARCH: 1},
            wait_seconds=0,
            max_waiters=4,
        )
        self.assertTrue(controller.acquire(CATALOGUE_SEARCH))
        middleware = AdmissionControlMiddleware(ok_view, controller=controller)
        outcome = []

        def call():
            outcome.append(middleware(request_for("/api/v1/store/products/?search=x")))

        thread = threading.Thread(target=call, daemon=True)
        thread.start()
        thread.join(1)
        still_waiting = thread.is_alive()
        # Unblocks a mutant that waits past its deadline; a no-op when correct.
        controller.release(CATALOGUE_SEARCH)
        thread.join(1)
        self.assertFalse(still_waiting)
        self.assertEqual(outcome[0].status_code, 503)

        # A different class still fits: the budget is per class, not global.
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/")).status_code, 200
        )
        self.assertEqual(controller.snapshot()["rejected"][CATALOGUE_SEARCH], 1)


class PriorityTests(SimpleTestCase):
    def test_a_freed_slot_prefers_money_over_an_ordinary_waiter(self):
        # reserved=0 keeps both waiters grantable after one release; with the
        # production reserve the ordinary one would still be capped.
        controller = AdmissionController(
            global_limit=4,
            reserved=0,
            class_limits={CART: 1},
            wait_seconds=2,
            max_waiters=4,
        )
        self.assertTrue(controller.acquire(CART))
        self.assertTrue(controller.acquire(DEFAULT))
        cart_done = threading.Event()
        money_done = threading.Event()
        hold = threading.Event()

        def waiter(cls, done):
            if controller.acquire(cls):
                done.set()
                hold.wait(5)
                controller.release(cls)

        cart_thread = threading.Thread(
            target=waiter, args=(CART, cart_done), daemon=True
        )
        cart_thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        self.assertTrue(controller.acquire(DEFAULT))
        self.assertTrue(controller.acquire(MONEY))
        money_thread = threading.Thread(
            target=waiter, args=(MONEY, money_done), daemon=True
        )
        money_thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 2))

        # Both become grantable at once; money has the higher rank.
        controller.release(CART)
        self.assertTrue(wait_until(money_done.is_set))
        self.assertFalse(cart_done.is_set())

        controller.release(DEFAULT)
        self.assertTrue(wait_until(cart_done.is_set))
        hold.set()
        cart_thread.join(5)
        money_thread.join(5)
        controller.release(DEFAULT)
        controller.release(MONEY)

    def test_ordinary_waiters_never_park_in_the_reserved_thread(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CATALOGUE_SEARCH: 1},
            wait_seconds=2,
            max_waiters=4,
        )
        self.assertTrue(controller.acquire(CATALOGUE_SEARCH))

        def waiter():
            if controller.acquire(CATALOGUE_SEARCH):
                controller.release(CATALOGUE_SEARCH)

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        # The search budget is full, so the waiter parks; general entries 1 < 2
        # (the ordinary pool keeps one slot for the staff detail).
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        # A second waiter would take a reserved thread: refused at once.
        started = time.monotonic()
        self.assertFalse(controller.acquire(CATALOGUE_SEARCH))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(controller.snapshot()["waiters"], 1)

        # The reserved slot still admits money while the waiter is parked.
        self.assertTrue(controller.acquire(MONEY))
        controller.release(CATALOGUE_SEARCH)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        controller.release(MONEY)

    def test_waiters_are_capped_so_the_queue_is_bounded(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CATALOGUE_SEARCH: 1},
            wait_seconds=2,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(CATALOGUE_SEARCH))
        thread = threading.Thread(
            target=lambda: (
                controller.release(CATALOGUE_SEARCH)
                if controller.acquire(CATALOGUE_SEARCH)
                else None
            ),
            daemon=True,
        )
        thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        started = time.monotonic()
        self.assertFalse(controller.acquire(CATALOGUE_SEARCH))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(controller.acquire(CATALOGUE_SEARCH))
        self.assertEqual(controller.snapshot()["waiters"], 1)
        self.assertEqual(controller.snapshot()["rejected"][CATALOGUE_SEARCH], 2)

        controller.release(CATALOGUE_SEARCH)
        thread.join(5)
        self.assertFalse(thread.is_alive())


class DiagnosticBudgetTests(SimpleTestCase):
    """The staff detail's one-slot budget is a lane of its own."""

    def test_catalogue_load_cannot_shed_the_staff_detail(self):
        # PR364-r2: the detail reads the counters during a burst, so one
        # ordinary slot is kept for it; catalogue traffic stops below it and
        # the money reserve stays untouched.
        controller = AdmissionController(
            global_limit=3,
            reserved=1,
            class_limits={CATALOGUE_LIST: 2, HEALTH_DETAIL: 1},
            wait_seconds=0,
        )
        catalogue = controller.acquire(CATALOGUE_LIST)
        self.assertTrue(catalogue)
        self.assertFalse(
            controller.acquire(CATALOGUE_LIST), "catalogue took the detail's slot"
        )
        detail = controller.acquire(HEALTH_DETAIL)
        self.assertTrue(detail, "catalogue load shed the staff detail")
        self.assertFalse(controller.acquire(HEALTH_DETAIL), "detail budget is one")
        money = controller.acquire(MONEY)
        self.assertTrue(money, "the detail took the money reserve")
        self.assertFalse(controller.acquire(MONEY))
        self.assertEqual(controller.snapshot()["inflight"], 3)
        for permit in (catalogue, detail, money):
            controller.release(permit)
        self.assertEqual(controller.snapshot()["inflight"], 0)

        # The detail's own slot does not shrink the general lane.
        detail_first = AdmissionController(global_limit=3, reserved=1, wait_seconds=0)
        self.assertTrue(detail_first.acquire(HEALTH_DETAIL))
        self.assertTrue(detail_first.acquire(CATALOGUE_LIST))

        # Money is outside the ordinary pool: its slot does not count there.
        money_first = AdmissionController(global_limit=3, reserved=1, wait_seconds=0)
        self.assertTrue(money_first.acquire(MONEY))
        self.assertTrue(money_first.acquire(CATALOGUE_LIST))
        self.assertTrue(money_first.acquire(HEALTH_DETAIL))

        # The detail never overflows the ordinary pool into the reserve.
        wide = AdmissionController(
            global_limit=3,
            reserved=1,
            class_limits={HEALTH_DETAIL: 2},
            wait_seconds=0,
        )
        self.assertTrue(wide.acquire(CATALOGUE_LIST))
        self.assertTrue(wide.acquire(HEALTH_DETAIL))
        self.assertFalse(
            wide.acquire(HEALTH_DETAIL), "detail overflowed the ordinary pool"
        )

        # A one-slot ordinary pool cannot be split: the detail shares it and
        # is served as soon as the ordinary request returns.
        one_slot = AdmissionController(global_limit=2, reserved=1, wait_seconds=0)
        held = one_slot.acquire(CATALOGUE_LIST)
        self.assertTrue(held)
        self.assertFalse(one_slot.acquire(HEALTH_DETAIL))
        one_slot.release(held)
        self.assertTrue(one_slot.acquire(HEALTH_DETAIL))


class ThreadBudgetTests(SimpleTestCase):
    """The shipped shape against a real thread pool, not a mocked semaphore."""

    THREADS = 4

    def _controller(self, **overrides):
        kwargs = {
            "global_limit": 3,
            "reserved": 1,
            "class_limits": {CATALOGUE_LIST: 2},
            "wait_seconds": 0.05,
            "protected_wait_seconds": 0.05,
            "thread_limit": self.THREADS,
        }
        kwargs.update(overrides)
        return AdmissionController(**kwargs)

    def test_a_burst_through_a_real_thread_pool_sheds(self):
        controller = self._controller()
        peak = {"all": 0, "ordinary": 0}
        live = {"all": 0, "ordinary": 0}
        lock = threading.Lock()

        def slow_view(request):
            with lock:
                live["all"] += 1
                live["ordinary"] += 1
                peak["all"] = max(peak["all"], live["all"])
                peak["ordinary"] = max(peak["ordinary"], live["ordinary"])
            try:
                time.sleep(0.02)
                return HttpResponse("ok")
            finally:
                with lock:
                    live["all"] -= 1
                    live["ordinary"] -= 1

        def one(_):
            middleware = AdmissionControlMiddleware(slow_view, controller=controller)
            return middleware(request_for("/api/v1/store/products/")).status_code

        with ThreadPoolExecutor(max_workers=self.THREADS) as pool:
            statuses = list(pool.map(one, range(40)))

        self.assertGreater(statuses.count(503), 0, statuses)
        self.assertLessEqual(peak["all"], controller.global_limit)
        self.assertLessEqual(peak["ordinary"], controller.ordinary_limit)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_health_runs_while_money_saturates_a_real_thread_pool(self):
        controller = self._controller(money_hold_seconds=5)
        hold = threading.Event()

        def stuck_view(request):
            hold.wait(10)
            return HttpResponse("stuck")

        pool = ThreadPoolExecutor(max_workers=self.THREADS)
        holders = [
            pool.submit(
                AdmissionControlMiddleware(stuck_view, controller=controller),
                request_for("/api/v1/store/orders/payment/", "POST"),
            )
            for _ in range(3)
        ]
        self.assertTrue(
            wait_until(lambda: controller.snapshot()["by_class"][MONEY] == 3)
        )
        # The fourth thread stays outside the gate: health runs at once.
        started = time.monotonic()
        health = pool.submit(
            AdmissionControlMiddleware(ok_view, controller=controller),
            request_for("/health/"),
        )
        self.assertEqual(health.result(timeout=2).status_code, 200)
        self.assertLess(time.monotonic() - started, 0.5)
        # A fourth money request is refused at once instead of parking in
        # the last thread.
        started = time.monotonic()
        fourth = AdmissionControlMiddleware(ok_view, controller=controller)(
            request_for("/api/v1/store/orders/payment/", "POST")
        )
        self.assertEqual(fourth.status_code, 503)
        self.assertLess(time.monotonic() - started, 0.5)
        hold.set()
        for holder in holders:
            holder.result(timeout=5)
        pool.shutdown()
        self.assertEqual(controller.snapshot()["inflight"], 0)


class PermitTests(SimpleTestCase):
    def test_permit_is_released_when_the_view_raises(self):
        controller = AdmissionController(
            global_limit=1, reserved=0, wait_seconds=0, max_waiters=1
        )

        def explode(request):
            raise RuntimeError("boom")

        for path in ("/api/v1/store/cart/", "/api/v1/store/orders/payment/"):
            with self.subTest(path=path):
                middleware = AdmissionControlMiddleware(explode, controller=controller)
                with self.assertRaises(RuntimeError):
                    middleware(request_for(path, "POST"))
                self.assertEqual(controller.snapshot()["inflight"], 0)
                self.assertEqual(
                    AdmissionControlMiddleware(ok_view, controller=controller)(
                        request_for(path, "POST")
                    ).status_code,
                    200,
                )

    def test_money_bypasses_a_full_class_budget_but_auth_does_not(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=0,
            class_limits={AUTH: 1, MONEY: 1},
            wait_seconds=0,
            protected_wait_seconds=0,
        )
        self.assertTrue(controller.acquire(AUTH))
        outcome = []
        thread = threading.Thread(
            target=lambda: outcome.append(controller.acquire(AUTH)), daemon=True
        )
        thread.start()
        thread.join(0.2)
        still_waiting = thread.is_alive()
        controller.release(AUTH)
        thread.join(1)
        self.assertFalse(still_waiting)
        self.assertEqual(outcome, [False])
        self.assertTrue(controller.acquire(MONEY))
        self.assertTrue(controller.acquire(MONEY))
        for cls in (MONEY, MONEY):
            controller.release(cls)

    def test_release_without_a_permit_is_loud(self):
        controller = AdmissionController(global_limit=1, reserved=0)
        with self.assertRaisesMessage(AdmissionRejected, "release without a permit"):
            controller.release(CART)

    def test_releasing_another_class_is_loud(self):
        controller = AdmissionController(global_limit=2)
        self.assertTrue(controller.acquire(CART))
        with self.assertRaisesMessage(AdmissionRejected, "release without a permit"):
            controller.release(AUTH)
        controller.release(CART)
        self.assertEqual(controller.snapshot()["inflight"], 0)


class GateBudgetTests(SimpleTestCase):
    def test_constructor_defaults_and_clamps(self):
        controller = AdmissionController(global_limit=4)
        self.assertEqual(controller.reserved, 0)
        self.assertEqual(controller.wait_seconds, 0.05)
        self.assertEqual(controller.protected_wait_seconds, 0.1)
        self.assertEqual(controller.max_waiters, 4)
        self.assertEqual(controller.ordinary_limit, 4)
        self.assertIsNone(controller.thread_limit)
        self.assertEqual(controller.money_hold_seconds, 30.0)

        clamped = AdmissionController(
            global_limit=4,
            reserved=-5,
            wait_seconds=-1,
            protected_wait_seconds=-1,
            max_waiters=0,
        )
        self.assertEqual(clamped.reserved, 0)
        self.assertEqual(clamped.ordinary_limit, 4)
        self.assertEqual(clamped.wait_seconds, 0.0)
        self.assertEqual(clamped.protected_wait_seconds, 0.0)
        self.assertEqual(clamped.max_waiters, 0)

        explicit = AdmissionController(global_limit=4, max_waiters=1)
        self.assertEqual(explicit.max_waiters, 1)

    def test_a_reserve_that_leaves_no_ordinary_slot_is_refused(self):
        for global_limit, reserved in ((1, 1), (4, 4), (2, 3)):
            with self.subTest(global_limit=global_limit, reserved=reserved):
                with self.assertRaisesRegex(
                    ValueError, r"\Areserved must leave at least one ordinary slot\Z"
                ):
                    AdmissionController(global_limit=global_limit, reserved=reserved)

    def test_a_cap_that_fills_the_thread_pool_is_refused(self):
        for global_limit, thread_limit in ((4, 4), (5, 4), (1, 1)):
            with self.subTest(global_limit=global_limit, thread_limit=thread_limit):
                with self.assertRaisesRegex(
                    ValueError,
                    r"\Aglobal_limit must leave at least one thread outside the gate\Z",
                ):
                    AdmissionController(
                        global_limit=global_limit, thread_limit=thread_limit
                    )
        # The shipped shape: one thread stays outside the gate.
        self.assertEqual(
            AdmissionController(global_limit=3, thread_limit=4).global_limit, 3
        )

    def test_waiters_never_take_the_last_thread_outside_the_gate(self):
        controller = AdmissionController(
            global_limit=2,
            reserved=0,
            wait_seconds=2,
            max_waiters=4,
            thread_limit=4,
        )
        self.assertTrue(controller.acquire(MONEY))
        self.assertTrue(controller.acquire(MONEY))
        outcome = []
        thread = threading.Thread(
            target=lambda: outcome.append(controller.acquire(MONEY)), daemon=True
        )
        thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))
        # Two slots held plus one parked waiter == thread_limit - 1: another
        # waiter would consume the thread kept outside the gate.
        started = time.monotonic()
        self.assertFalse(controller.acquire(MONEY))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(controller.snapshot()["waiters"], 1)
        controller.release(MONEY)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(outcome[0])
        controller.release(outcome[0])
        controller.release(MONEY)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_a_stuck_money_lease_is_returned_at_its_deadline(self):
        controller = AdmissionController(
            global_limit=2,
            reserved=0,
            wait_seconds=0,
            money_hold_seconds=0.05,
        )
        stuck = controller.acquire(MONEY)
        self.assertTrue(stuck)
        self.assertEqual(controller.snapshot()["by_class"][MONEY], 1)
        time.sleep(0.08)
        snapshot = controller.snapshot()
        self.assertEqual(snapshot["by_class"][MONEY], 0)
        self.assertEqual(snapshot["inflight"], 0)
        self.assertEqual(snapshot["expired"], 1)
        # The slot is usable again while the stuck request still runs.
        live = controller.acquire(MONEY)
        self.assertTrue(live)
        # Releasing the expired lease is a no-op, never a double release of
        # the permit granted after it.
        controller.release(stuck)
        self.assertEqual(controller.snapshot()["by_class"][MONEY], 1)
        controller.release(live)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_an_expired_money_lease_reopens_the_gate_to_ordinary_traffic(self):
        controller = AdmissionController(
            global_limit=2,
            reserved=0,
            wait_seconds=0,
            money_hold_seconds=0.05,
        )
        first = controller.acquire(MONEY)
        second = controller.acquire(MONEY)
        self.assertFalse(controller.acquire(CART))
        time.sleep(0.08)
        self.assertTrue(controller.acquire(CART))
        controller.release(first)
        controller.release(second)
        controller.release(CART)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_non_positive_global_limit_is_refused(self):
        with self.assertRaisesRegex(ValueError, r"\Aglobal_limit must be positive\Z"):
            AdmissionController(global_limit=0)

    def test_wait_seconds_are_class_specific(self):
        controller = AdmissionController(
            global_limit=2, wait_seconds=0.01, protected_wait_seconds=0.02
        )
        for cls in (CART, AUTH, ADMIN, CATALOGUE_LIST):
            with self.subTest(cls=cls):
                self.assertEqual(controller._wait_seconds_for(cls), 0.01)
        self.assertEqual(controller._wait_seconds_for(MONEY), 0.02)

    def test_protected_wait_uses_the_protected_budget(self):
        controller = AdmissionController(
            global_limit=1, reserved=0, wait_seconds=2, protected_wait_seconds=0
        )
        self.assertTrue(controller.acquire(CART))
        outcome = []
        thread = threading.Thread(
            target=lambda: outcome.append(controller.acquire(MONEY)), daemon=True
        )
        thread.start()
        thread.join(1)
        still_waiting = thread.is_alive()
        # Unblocks a mutant that uses the ordinary budget; a no-op when correct.
        controller.release(CART)
        thread.join(1)
        self.assertFalse(still_waiting)
        self.assertEqual(outcome[0], False)

    def test_a_zero_class_limit_is_no_budget(self):
        controller = AdmissionController(global_limit=4, class_limits={CART: 0})
        self.assertEqual(controller.class_limits, {})
        self.assertTrue(controller.acquire(CART))
        self.assertTrue(controller.acquire(CART))

    def test_an_unknown_class_is_accounted_as_default(self):
        controller = AdmissionController(global_limit=2)
        self.assertTrue(controller.acquire("bogus"))
        self.assertEqual(controller.snapshot()["by_class"][DEFAULT], 1)
        controller.release("bogus")
        self.assertEqual(controller.snapshot()["by_class"][DEFAULT], 0)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_every_fast_path_rejection_is_counted(self):
        controller = AdmissionController(
            global_limit=1, reserved=0, wait_seconds=0, max_waiters=0
        )
        self.assertTrue(controller.acquire(CART))
        self.assertFalse(controller.acquire(CART))
        self.assertFalse(controller.acquire(CART))
        self.assertEqual(controller.snapshot()["rejected"][CART], 2)

    def test_a_timed_out_wait_is_bounded_and_counted(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CART: 1},
            wait_seconds=0.01,
            max_waiters=2,
        )
        self.assertTrue(controller.acquire(CART))
        outcome = []

        def attempt():
            started = time.monotonic()
            outcome.append((controller.acquire(CART), time.monotonic() - started))

        thread = threading.Thread(target=attempt, daemon=True)
        thread.start()
        thread.join(0.2)
        still_waiting = thread.is_alive()
        # Unblocks a mutant that waits past its deadline; a no-op when correct.
        controller.release(CART)
        thread.join(1)
        self.assertFalse(still_waiting)
        self.assertEqual(outcome[0][0], False)
        self.assertLess(outcome[0][1], 0.5)

        self.assertTrue(controller.acquire(CART))
        started = time.monotonic()
        self.assertFalse(controller.acquire(CART))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(controller.snapshot()["rejected"][CART], 2)
        controller.release(CART)

    def test_every_thread_cap_rejection_is_counted(self):
        controller = AdmissionController(
            global_limit=4, reserved=1, wait_seconds=0.01, max_waiters=4
        )
        # Two general slots: the ordinary pool keeps one for the staff detail.
        for _ in range(2):
            self.assertTrue(controller.acquire(CART))
        self.assertFalse(controller.acquire(CART))
        self.assertFalse(controller.acquire(CART))
        self.assertEqual(controller.snapshot()["rejected"][CART], 2)

    def test_equal_priority_waiters_are_granted_in_arrival_order(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=0,
            class_limits={CART: 1},
            wait_seconds=2,
            max_waiters=3,
        )
        self.assertTrue(controller.acquire(CART))
        order = []
        order_lock = threading.Lock()
        done = threading.Event()

        def waiter(tag):
            if controller.acquire(CART):
                with order_lock:
                    order.append(tag)
                done.wait(5)
                controller.release(CART)

        threads = [
            threading.Thread(target=waiter, args=(tag,), daemon=True) for tag in (0, 1)
        ]
        for thread in threads:
            thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 2))

        controller.release(CART)
        self.assertTrue(wait_until(lambda: len(order) == 1))
        self.assertEqual(order, [0])
        done.set()
        for thread in threads:
            thread.join(5)

    def test_a_waiter_never_waits_past_its_deadline(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CART: 1},
            wait_seconds=1,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(CART))
        waits = []

        class RecordingEvent:
            def wait(self, timeout):
                waits.append(timeout)
                if len(waits) > 1:
                    raise AssertionError("waited past the deadline")
                return False

            def set(self):
                pass

        class RecordingWaiter(admission_module._Waiter):
            def __init__(self, cls, rank, seq, event=None, granted=False):
                super().__init__(cls, rank, seq, RecordingEvent(), granted)

        clock = iter([0.0, 0.0, 10.0])
        with (
            mock.patch.object(admission_module, "_Waiter", RecordingWaiter),
            mock.patch.object(
                admission_module,
                "time",
                mock.Mock(monotonic=lambda: next(clock, 10.0)),
            ),
        ):
            self.assertFalse(controller.acquire(CART))
        self.assertEqual(waits, [1.0])

    def test_a_grant_at_the_wait_boundary_is_returned(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CART: 1},
            wait_seconds=0.01,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(CART))

        # The clock grants the slot on the reading that passes the deadline,
        # i.e. after the loop's last check and before the final one.
        clock = iter([0.0, 0.0, 100.0])

        def fake_monotonic():
            value = next(clock, 100.0)
            if value == 100.0:
                controller.release(CART)
            return value

        with mock.patch.object(
            admission_module, "time", mock.Mock(monotonic=fake_monotonic)
        ):
            self.assertTrue(controller.acquire(CART))
        controller.release(CART)


class CounterInvariantTests(SimpleTestCase):
    CLASS_POOL = (
        ADMIN,
        CATALOGUE_SEARCH,
        CATALOGUE_LIST,
        DEFAULT,
        CART,
        AUTH,
        MONEY,
        HEALTH_DETAIL,
    )
    LIMITS = {
        ADMIN: 1,
        CATALOGUE_SEARCH: 1,
        CATALOGUE_LIST: 2,
        DEFAULT: 2,
        CART: 2,
        AUTH: 2,
        HEALTH_DETAIL: 1,
    }

    def _assert_invariant(self, controller, global_limit, reserved):
        snapshot = controller.snapshot()
        self.assertEqual(
            set(snapshot),
            {
                "global_limit",
                "reserved",
                "inflight",
                "waiters",
                "max_waiters",
                "expired",
                "by_class",
                "rejected",
            },
        )
        self.assertEqual(snapshot["reserved"], reserved)
        self.assertEqual(snapshot["inflight"], sum(snapshot["by_class"].values()))
        self.assertGreaterEqual(snapshot["inflight"], 0)
        self.assertLessEqual(snapshot["inflight"], global_limit)
        self.assertLessEqual(snapshot["waiters"], snapshot["max_waiters"])
        for cls, count in snapshot["by_class"].items():
            self.assertGreaterEqual(count, 0)
            if cls not in PROTECTED_CLASSES:
                self.assertLessEqual(count, self.LIMITS.get(cls, global_limit))
        ordinary = sum(
            count
            for cls, count in snapshot["by_class"].items()
            if cls not in PROTECTED_CLASSES
        )
        self.assertLessEqual(ordinary, global_limit - reserved)
        self.assertEqual(set(snapshot["by_class"]), set(CLASSES))
        self.assertEqual(set(snapshot["rejected"]), set(CLASSES))

    def test_counter_invariant_over_seeded_random_sequences(self):
        rng = random.Random(20261218)
        controller = AdmissionController(
            global_limit=3,
            reserved=1,
            class_limits=self.LIMITS,
            wait_seconds=0,
            protected_wait_seconds=0,
            max_waiters=3,
        )
        held = []
        errors = []

        def run():
            try:
                for _ in range(500):
                    if held and rng.random() < 0.45:
                        controller.release(held.pop(rng.randrange(len(held))))
                    else:
                        cls = rng.choice(self.CLASS_POOL)
                        if controller.acquire(cls):
                            held.append(cls)
                    self._assert_invariant(controller, 3, 1)
                for cls in held:
                    controller.release(cls)
            except BaseException as exc:  # reported, then asserted
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_counter_invariant_under_concurrent_acquire_release(self):
        controller = AdmissionController(
            global_limit=3,
            reserved=1,
            class_limits=self.LIMITS,
            wait_seconds=0.005,
            protected_wait_seconds=0.005,
            max_waiters=4,
        )
        errors = []
        barrier = threading.Barrier(6)

        def worker(seed):
            held = []
            rng = random.Random(seed)
            try:
                barrier.wait(5)
                for _ in range(80):
                    if held and rng.random() < 0.5:
                        controller.release(held.pop())
                    else:
                        cls = rng.choice(self.CLASS_POOL)
                        if controller.acquire(cls):
                            held.append(cls)
                for cls in held:
                    controller.release(cls)
            except Exception as exc:  # reported, then asserted
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(n,), daemon=True) for n in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertFalse([thread for thread in threads if thread.is_alive()])
        snapshot = controller.snapshot()
        self.assertEqual(snapshot["inflight"], 0)
        self.assertEqual(sum(snapshot["by_class"].values()), 0)


class SettingsWiringTests(SimpleTestCase):
    def test_middleware_sits_between_request_id_and_auth(self):
        middleware = config_settings.MIDDLEWARE
        index = middleware.index("common.admission.AdmissionControlMiddleware")
        self.assertGreater(
            index, middleware.index("common.middleware.RequestIDMiddleware")
        )
        self.assertLess(
            index,
            middleware.index("django.contrib.auth.middleware.AuthenticationMiddleware"),
        )

    def test_class_budgets_follow_the_priority_matrix(self):
        limits = config_settings.ADMISSION_CLASS_LIMITS
        self.assertEqual(limits["catalogue_search"], 1)
        self.assertEqual(limits["catalogue_list"], 2)
        self.assertEqual(limits["cart"], 2)
        self.assertEqual(limits["auth"], 2)
        self.assertEqual(limits["admin"], 1)
        self.assertEqual(limits["health_detail"], 1)
        self.assertGreaterEqual(config_settings.ADMISSION_GLOBAL_SLOTS, 1)
        self.assertLess(
            config_settings.ADMISSION_GLOBAL_SLOTS,
            config_settings.GUNICORN_THREADS,
        )
        self.assertLess(
            config_settings.ADMISSION_RESERVED_SLOTS,
            config_settings.ADMISSION_GLOBAL_SLOTS,
        )

    def test_settings_refuse_a_reserve_that_blocks_ordinary_traffic(self):
        backend_dir = Path(__file__).resolve().parents[1]
        env = {
            **os.environ,
            "ADMISSION_GLOBAL_SLOTS": "1",
            "ADMISSION_RESERVED_SLOTS": "1",
            "DJANGO_DEBUG": "true",
        }
        result = subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ADMISSION_RESERVED_SLOTS", result.stderr)

    def test_settings_refuse_a_cap_that_fills_the_thread_pool(self):
        backend_dir = Path(__file__).resolve().parents[1]
        env = {
            **os.environ,
            "ADMISSION_GLOBAL_SLOTS": "4",
            "GUNICORN_THREADS": "4",
            "DJANGO_DEBUG": "true",
        }
        result = subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ADMISSION_GLOBAL_SLOTS", result.stderr)
        self.assertIn("GUNICORN_THREADS", result.stderr)

    def _boot_settings(self, overrides, script):
        """Import settings in a fresh process with the admission env isolated."""
        backend_dir = Path(__file__).resolve().parents[1]
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("ADMISSION_") and key != "GUNICORN_THREADS"
        }
        env.update({"DJANGO_DEBUG": "true", **overrides})
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_one_thread_boot_defaults_admission_off(self):
        # PR364-r4: scripts/gunicorn-web.sh accepts GUNICORN_THREADS=1, and the
        # gate needs a thread outside it, so the no-override default must be
        # admission off (not a one-slot gate that rejects its own slot).
        result = self._boot_settings(
            {"GUNICORN_THREADS": "1", "DJANGO_SETTINGS_MODULE": "config.settings"},
            "import django; django.setup(); "
            "from django.conf import settings; "
            "from common.admission import admission_snapshot; "
            "snapshot = admission_snapshot(); "
            "print("
            "settings.ADMISSION_ENABLED, "
            "snapshot['global_limit'], "
            "snapshot['reserved'],"
            ")",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["False", "1", "0"])

    def test_two_thread_boot_keeps_admission_on_with_one_slot(self):
        result = self._boot_settings(
            {"GUNICORN_THREADS": "2", "DJANGO_SETTINGS_MODULE": "config.settings"},
            "import django; django.setup(); "
            "from django.conf import settings; "
            "from common.admission import admission_snapshot; "
            "print(settings.ADMISSION_ENABLED, admission_snapshot()['global_limit'])",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["True", "1"])

    def test_one_thread_with_explicit_admission_still_refuses(self):
        # An operator who explicitly opts in is told the pool cannot serve the
        # gate instead of silently getting it disabled.
        result = self._boot_settings(
            {"GUNICORN_THREADS": "1", "ADMISSION_ENABLED": "true"},
            "import config.settings",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ADMISSION_GLOBAL_SLOTS", result.stderr)
        self.assertIn("GUNICORN_THREADS", result.stderr)

    def test_disabled_admission_boots_and_snapshots_at_the_thread_cap(self):
        # PR364-r2: turning admission off must not leave a config that boots
        # and then raises in admission_snapshot() (staff health), so the
        # serving-thread bound only guards the live gate. Covers the reported
        # 4/4 combination and the one-thread pool from the review example.
        backend_dir = Path(__file__).resolve().parents[1]
        cases = (
            ({"ADMISSION_GLOBAL_SLOTS": "4", "GUNICORN_THREADS": "4"}, "4"),
            ({"ADMISSION_GLOBAL_SLOTS": "1", "GUNICORN_THREADS": "1"}, "1"),
        )
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                env = {
                    **os.environ,
                    "ADMISSION_ENABLED": "false",
                    "DJANGO_DEBUG": "true",
                    "DJANGO_SETTINGS_MODULE": "config.settings",
                    **overrides,
                }
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import django; django.setup(); "
                        "from common.admission import admission_snapshot; "
                        "print(admission_snapshot()['global_limit'])",
                    ],
                    cwd=backend_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    @override_settings(
        ADMISSION_ENABLED=True,
        GUNICORN_THREADS=8,
        ADMISSION_GLOBAL_SLOTS=6,
        ADMISSION_RESERVED_SLOTS=2,
        ADMISSION_WAIT_MS=123,
        ADMISSION_PROTECTED_WAIT_MS=456,
        ADMISSION_CLASS_LIMITS={CART: 1},
    )
    def test_process_gate_reads_the_settings_budgets(self):
        reset_admission_controller()
        try:
            controller = get_admission_controller()
            self.assertEqual(controller.global_limit, 6)
            self.assertEqual(controller.reserved, 2)
            self.assertEqual(controller.class_limits, {CART: 1})
            self.assertEqual(controller.wait_seconds, 0.123)
            self.assertEqual(controller.protected_wait_seconds, 0.456)
            self.assertEqual(controller.thread_limit, 8)
            self.assertEqual(controller.money_hold_seconds, 30.0)
        finally:
            reset_admission_controller()

    def test_snapshot_is_the_process_gate(self):
        custom = AdmissionController(global_limit=7, reserved=0)
        reset_admission_controller(custom)
        try:
            self.assertEqual(admission_snapshot()["global_limit"], 7)
        finally:
            reset_admission_controller()

    @override_settings(ADMISSION_ENABLED=False)
    def test_disabled_gate_passes_through(self):
        middleware = AdmissionControlMiddleware(ok_view)
        self.assertIsNone(middleware.controller)
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/")).status_code, 200
        )

    @override_settings(ADMISSION_ENABLED=True)
    def test_enabled_gate_uses_the_process_controller(self):
        reset_admission_controller(AdmissionController(global_limit=1, reserved=0))
        try:
            middleware = AdmissionControlMiddleware(ok_view)
            self.assertIs(middleware.controller, get_admission_controller())
            self.assertEqual(
                middleware(request_for("/api/v1/store/products/")).status_code, 200
            )
            self.assertEqual(admission_snapshot()["inflight"], 0)
        finally:
            reset_admission_controller()

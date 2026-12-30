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
import common.capacity as capacity_module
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
    little_law_inflight,
    next_limit,
    percentile_99,
    reset_admission_controller,
)
from common.capacity import detect_cpu_cores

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


def isolated_env(**overrides):
    """A fresh-process env without this process's admission or mutation state."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ADMISSION_", "MUTMUT_"))
        and key not in ("GUNICORN_THREADS", "MUTANT_UNDER_TEST")
    }
    env.update({"DJANGO_DEBUG": "true", "DJANGO_ENV": "local", **overrides})
    return env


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

    def release(self, cls, elapsed_seconds=None):
        self.released.append(cls)

    def snapshot(self):
        return {"inflight": 0, "limit": 1}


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

    def test_legacy_aliases_are_not_remapped(self):
        # #79 removed the legacy mount: a legacy path is a plain 404 and must
        # not borrow a v1 class (money reserve, logout exemption).
        recorder = RecordingController()
        middleware = AdmissionControlMiddleware(ok_view, controller=recorder)
        middleware(request_for(LEGACY_PRODUCTS, "GET"))
        middleware(request_for(LEGACY_ORDERS_PAYMENT, "POST"))
        middleware(request_for("/api/accounts/login/", "POST"))
        middleware(request_for("/api/accounts/logout/", "POST"))
        self.assertEqual(recorder.acquired, [DEFAULT, DEFAULT, DEFAULT, DEFAULT])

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
            for path in ("/api/v1/account/logout/",):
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


class CapacityTests(SimpleTestCase):
    def test_cores_prefer_the_binding_cgroup_quota(self):
        self.assertEqual(detect_cpu_cores(host_cores=12, cgroup_limit=None), 12)
        self.assertEqual(detect_cpu_cores(host_cores=12, cgroup_limit=2.0), 2)
        self.assertEqual(detect_cpu_cores(host_cores=2, cgroup_limit=8.0), 2)
        self.assertEqual(detect_cpu_cores(host_cores=12, cgroup_limit=0.5), 0.5)
        self.assertEqual(detect_cpu_cores(host_cores=12, cgroup_limit=1.9), 1.9)
        self.assertEqual(detect_cpu_cores(host_cores=1, cgroup_limit=1.9), 1)
        self.assertEqual(detect_cpu_cores(host_cores=0, cgroup_limit=None), 1)

    def test_cgroup_v2_quota_is_parsed_and_max_falls_through(self):
        v2 = mock.Mock(read_text=mock.Mock(return_value="200000 100000"))
        with (
            mock.patch.object(capacity_module, "CGROUP_V2_CPU_MAX", v2),
            mock.patch.object(
                capacity_module,
                "CGROUP_V1_QUOTA",
                mock.Mock(read_text=mock.Mock(return_value="150000")),
            ),
            mock.patch.object(
                capacity_module,
                "CGROUP_V1_PERIOD",
                mock.Mock(read_text=mock.Mock(return_value="100000")),
            ),
        ):
            self.assertEqual(capacity_module.read_cgroup_cpu_limit(), 2.0)
            v2.read_text.return_value = "max 100000"
            self.assertEqual(capacity_module.read_cgroup_cpu_limit(), 1.5)
            v2.read_text.side_effect = OSError("no cgroup")
            self.assertEqual(capacity_module.read_cgroup_cpu_limit(), 1.5)

    def test_no_cgroup_files_means_no_limit(self):
        with (
            mock.patch.object(
                capacity_module,
                "CGROUP_V2_CPU_MAX",
                mock.Mock(read_text=mock.Mock(side_effect=OSError)),
            ),
            mock.patch.object(
                capacity_module,
                "CGROUP_V1_QUOTA",
                mock.Mock(read_text=mock.Mock(side_effect=OSError)),
            ),
        ):
            self.assertIsNone(capacity_module.read_cgroup_cpu_limit())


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
                "WARNING:common.admission:admission_shed "
                "class=catalogue_list path=/api/v1/store/products/ "
                "inflight=1 limit=2"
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
            global_limit=3,
            reserved=1,
            class_limits={CATALOGUE_SEARCH: 1},
            wait_seconds=5,
            max_waiters=4,
            thread_limit=4,
        )
        held = controller.acquire(CATALOGUE_SEARCH)
        self.assertTrue(held)
        outcomes = []
        threads = [
            threading.Thread(
                target=lambda: outcomes.append(controller.acquire(CATALOGUE_SEARCH)),
                daemon=True,
            )
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 2))

        # The reserved slot still admits money, and its thread comes off a waiter.
        money = controller.acquire(MONEY)
        self.assertTrue(money)
        self.assertEqual(controller.snapshot()["waiters"], 1)
        controller.release(held)
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sum(bool(permit) for permit in outcomes), 1)
        for permit in [money, *filter(None, outcomes)]:
            controller.release(permit)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_waiters_are_capped_so_the_queue_is_bounded(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CATALOGUE_SEARCH: 1},
            wait_seconds=5,
            max_waiters=1,
        )
        held = controller.acquire(CATALOGUE_SEARCH)
        self.assertTrue(held)
        outcomes = {}

        def waiter(name):
            outcomes[name] = controller.acquire(CATALOGUE_SEARCH)

        older = threading.Thread(target=waiter, args=("older",), daemon=True)
        older.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))
        newer = threading.Thread(target=waiter, args=("newer",), daemon=True)
        newer.start()
        older.join(5)
        self.assertIs(outcomes["older"], False)
        self.assertEqual(controller.snapshot()["waiters"], 1)
        self.assertEqual(controller.snapshot()["shed"][CATALOGUE_SEARCH], 1)

        controller.release(held)
        newer.join(5)
        self.assertTrue(outcomes["newer"])
        controller.release(outcomes["newer"])

    def test_money_evicts_an_ordinary_waiter(self):
        controller = AdmissionController(
            global_limit=5,
            reserved=1,
            class_limits={ADMIN: 1},
            wait_seconds=2,
            protected_wait_seconds=2,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(ADMIN))
        admin_outcome = []
        admin_thread = threading.Thread(
            target=lambda: admin_outcome.append(controller.acquire(ADMIN)),
            daemon=True,
        )
        admin_thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        money = [controller.acquire(MONEY) for _ in range(4)]
        self.assertTrue(all(money))
        money_outcome = []
        money_thread = threading.Thread(
            target=lambda: money_outcome.append(controller.acquire(MONEY)),
            daemon=True,
        )
        money_thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        admin_thread.join(5)
        self.assertEqual(admin_outcome, [False])
        self.assertEqual(controller.snapshot()["shed"][ADMIN], 1)

        controller.release(money[0])
        money_thread.join(5)
        self.assertTrue(money_outcome[0])
        controller.release(money_outcome[0])
        for permit in money[1:]:
            controller.release(permit)
        controller.release(ADMIN)

    def test_money_is_never_evicted(self):
        controller = AdmissionController(
            global_limit=5,
            reserved=1,
            class_limits={ADMIN: 1},
            wait_seconds=2,
            protected_wait_seconds=2,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(ADMIN))
        money = [controller.acquire(MONEY) for _ in range(4)]
        self.assertTrue(all(money))
        money_outcome = []
        money_thread = threading.Thread(
            target=lambda: money_outcome.append(controller.acquire(MONEY)),
            daemon=True,
        )
        money_thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        self.assertFalse(controller.acquire(HEALTH_DETAIL))
        self.assertEqual(controller.snapshot()["rejected"][HEALTH_DETAIL], 1)
        self.assertEqual(controller.snapshot()["waiters"], 1)

        controller.release(money[0])
        money_thread.join(5)
        self.assertTrue(money_outcome[0])
        controller.release(money_outcome[0])
        for permit in money[1:]:
            controller.release(permit)
        controller.release(ADMIN)


class DiagnosticBudgetTests(SimpleTestCase):
    """The staff detail's one-slot budget is a lane of its own."""

    def test_the_diagnostic_reserve_follows_the_adaptive_limit(self):
        controller = AdmissionController(
            global_limit=4, reserved=1, minimum=2, maximum=8, adjust_every=1
        )
        self.assertEqual(controller.ordinary_limit, 3)
        self.assertEqual(controller.diagnostic_reserve, 1)
        permit = controller.acquire(CART)
        controller.release(permit, 1.0)
        self.assertEqual(controller.global_limit, 2)
        self.assertEqual(controller.ordinary_limit, 1)
        self.assertEqual(controller.diagnostic_reserve, 0)
        # Idle ordinary work is admitted, not refused by a stale lane.
        self.assertTrue(controller.acquire(CART))

    def test_the_shipped_floor_still_admits_ordinary_work(self):
        controller = AdmissionController(
            global_limit=2, reserved=1, minimum=2, maximum=8
        )
        self.assertEqual(controller.diagnostic_reserve, 0)
        self.assertTrue(controller.acquire(CART))

    def test_catalogue_load_cannot_shed_the_staff_detail(self):
        # PR364-r2: the detail reads the counters during a burst, so one
        # ordinary slot is kept for it; catalogue traffic stops below it and
        # the money reserve stays untouched.
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CATALOGUE_LIST: 3, HEALTH_DETAIL: 1},
            wait_seconds=0,
        )
        catalogue = controller.acquire(CATALOGUE_LIST)
        self.assertTrue(catalogue)
        second = controller.acquire(CATALOGUE_LIST)
        self.assertTrue(second)
        self.assertFalse(
            controller.acquire(CATALOGUE_LIST), "catalogue took the detail's slot"
        )
        detail = controller.acquire(HEALTH_DETAIL)
        self.assertTrue(detail, "catalogue load shed the staff detail")
        self.assertFalse(controller.acquire(HEALTH_DETAIL), "detail budget is one")
        money = controller.acquire(MONEY)
        self.assertTrue(money, "the detail took the money reserve")
        self.assertFalse(controller.acquire(MONEY))
        self.assertEqual(controller.snapshot()["inflight"], 4)
        for permit in (catalogue, second, detail, money):
            controller.release(permit)
        self.assertEqual(controller.snapshot()["inflight"], 0)

        # The detail's own slot does not shrink the general lane.
        detail_first = AdmissionController(global_limit=4, reserved=1, wait_seconds=0)
        self.assertTrue(detail_first.acquire(HEALTH_DETAIL))
        self.assertTrue(detail_first.acquire(CATALOGUE_LIST))

        # Money is outside the ordinary pool: its slot does not count there.
        money_first = AdmissionController(global_limit=4, reserved=1, wait_seconds=0)
        self.assertTrue(money_first.acquire(MONEY))
        self.assertTrue(money_first.acquire(CATALOGUE_LIST))
        self.assertTrue(money_first.acquire(HEALTH_DETAIL))

        # The detail never overflows the ordinary pool into the reserve.
        wide = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={HEALTH_DETAIL: 2},
            wait_seconds=0,
        )
        self.assertTrue(wide.acquire(CATALOGUE_LIST))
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
            protected_wait_seconds=1,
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
        self.assertFalse(controller.acquire(MONEY))
        self.assertEqual(controller.snapshot()["rejected"][MONEY], 2)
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
            global_limit=2,
            wait_seconds=0.01,
            protected_wait_seconds=0.02,
            search_wait_seconds=0.03,
        )
        for cls in (AUTH, ADMIN, CATALOGUE_LIST):
            with self.subTest(cls=cls):
                self.assertEqual(controller._wait_seconds_for(cls), 0.01)
        for cls in (MONEY, CART):
            with self.subTest(cls=cls):
                self.assertEqual(controller._wait_seconds_for(cls), 0.02)
        self.assertEqual(controller._wait_seconds_for(CATALOGUE_SEARCH), 0.03)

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

    def test_equal_priority_waiters_are_granted_newest_first(self):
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
        # LIFO: the freshest queued request is served first.
        self.assertEqual(order, [1])
        done.set()
        for thread in threads:
            thread.join(5)

    def test_a_waiter_never_waits_past_its_deadline(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CART: 1},
            protected_wait_seconds=1,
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
            def __init__(self, *args, **kwargs):
                kwargs["event"] = RecordingEvent()
                super().__init__(*args, **kwargs)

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
        released = False

        def fake_monotonic():
            nonlocal released
            value = next(clock, 100.0)
            if value == 100.0 and not released:
                released = True
                controller.release(CART)
            return value

        with mock.patch.object(
            admission_module, "time", mock.Mock(monotonic=fake_monotonic)
        ):
            self.assertTrue(controller.acquire(CART))
        controller.release(CART)


class AdaptiveLimitTests(SimpleTestCase):
    LIMIT_KWARGS = {
        "minimum": 2,
        "maximum": 16,
        "target_latency_ms": 250,
        "target_queue_ms": 50,
        "decrease_factor": 0.7,
    }

    def test_little_law_is_lambda_times_w(self):
        self.assertEqual(little_law_inflight(20, 1.0, 100), 2.0)
        self.assertEqual(little_law_inflight(10, 0.5, 50), 1.0)
        self.assertEqual(little_law_inflight(5, 0, 100), 0.0)

    def test_percentile_99_is_nearest_rank(self):
        self.assertEqual(percentile_99([1]), 1)
        self.assertEqual(percentile_99([1, 2]), 2)
        self.assertEqual(percentile_99(list(range(1, 101))), 99)
        self.assertEqual(percentile_99([5, 1, 3]), 5)

    def test_next_limit_literal_cases(self):
        kwargs = self.LIMIT_KWARGS
        # Under both targets and the load uses half the limit: +1.
        self.assertEqual(
            next_limit(8, p99_ms=100, queue_ms=10, observed_inflight=4, **kwargs),
            9,
        )
        # Under target but idle: no growth.
        self.assertEqual(
            next_limit(8, p99_ms=100, queue_ms=10, observed_inflight=3, **kwargs),
            8,
        )
        # p99 over target: multiplicative decrease.
        self.assertEqual(
            next_limit(8, p99_ms=251, queue_ms=10, observed_inflight=8, **kwargs),
            5,
        )
        # Queue delay over target: the same decrease.
        self.assertEqual(
            next_limit(8, p99_ms=100, queue_ms=51, observed_inflight=8, **kwargs),
            5,
        )
        # Never below the minimum or above the maximum.
        self.assertEqual(
            next_limit(3, p99_ms=9999, queue_ms=0, observed_inflight=3, **kwargs),
            2,
        )
        self.assertEqual(
            next_limit(16, p99_ms=1, queue_ms=0, observed_inflight=16, **kwargs),
            16,
        )

    def _limits_after_fast_completions(self, queue_seed):
        # A frozen AIMD window clock: each window is exactly 0.1 ms, so the
        # Little's Law load is 10 on any machine. A real clock makes the first
        # step depend on a sub-millisecond acquire->release window.
        now = [0.0]

        def monotonic():
            now[0] += 0.0001
            return now[0]

        with mock.patch.object(
            admission_module, "time", mock.Mock(monotonic=monotonic)
        ):
            controller = AdmissionController(
                global_limit=5,
                minimum=2,
                maximum=8,
                adjust_every=1,
                target_latency_ms=5000,
                target_queue_ms=50,
            )
            controller._queue_ewma = queue_seed
            limits = []
            for _ in range(6):
                permit = controller.acquire(CART)
                controller.release(permit, 0.001)
                limits.append(controller.snapshot()["limit"])
        return limits

    def test_a_past_queue_spike_decays_instead_of_pinning_the_limit(self):
        self.assertEqual(self._limits_after_fast_completions(70), [6, 7, 8, 8, 8, 8])
        self.assertEqual(self._limits_after_fast_completions(0), [6, 7, 8, 8, 8, 8])

    def test_the_queue_spike_is_decayed_not_replaced(self):
        controller = AdmissionController(
            global_limit=5,
            minimum=2,
            maximum=8,
            adjust_every=1,
            target_latency_ms=5000,
            target_queue_ms=50,
        )
        controller._queue_ewma = 70
        permit = controller.acquire(CART)
        controller.release(permit, 0.001)
        self.assertEqual(controller.snapshot()["queue_delay_ms"], 35.0)

    def test_low_latency_load_raises_the_limit(self):
        controller = AdmissionController(
            global_limit=2, reserved=0, minimum=2, maximum=20, adjust_every=1
        )
        for _ in range(10):
            permit = controller.acquire(CART)
            controller.release(permit, 0.1)
        self.assertEqual(controller.snapshot()["limit"], 12)

    def test_high_latency_lowers_the_limit_to_its_floor(self):
        controller = AdmissionController(
            global_limit=8, reserved=0, minimum=2, maximum=16, adjust_every=1
        )
        limits = []
        for _ in range(4):
            permit = controller.acquire(CART)
            controller.release(permit, 1.0)
            limits.append(controller.snapshot()["limit"])
        # 8 -> 5 -> 3 -> 2 -> 2: latency over target shrinks, never below min.
        self.assertEqual(limits, [5, 3, 2, 2])

    def test_a_queued_grant_records_the_queue_delay(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            minimum=2,
            maximum=8,
            class_limits={ADMIN: 1},
            wait_seconds=2,
        )
        self.assertTrue(controller.acquire(ADMIN))
        outcome = []
        thread = threading.Thread(
            target=lambda: outcome.append(controller.acquire(ADMIN)), daemon=True
        )
        thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))
        controller.release(ADMIN)
        thread.join(5)
        self.assertTrue(outcome[0])
        self.assertGreater(controller.snapshot()["queue_delay_ms"], 0)
        controller.release(outcome[0])

    def test_low_latency_after_a_drop_does_not_shed(self):
        controller = AdmissionController(
            global_limit=8,
            reserved=0,
            minimum=2,
            maximum=16,
            adjust_every=1,
        )
        middleware = AdmissionControlMiddleware(ok_view, controller=controller)
        # Drive the limit down with slow completions, then recover: the gate
        # must keep admitting at the low-latency inflection, not pin low.
        for _ in range(4):
            permit = controller.acquire(CART)
            controller.release(permit, 1.0)
        floor = controller.snapshot()["limit"]
        self.assertEqual(floor, 2)
        for _ in range(6):
            permit = controller.acquire(CART)
            controller.release(permit, 0.01)
        self.assertGreater(controller.snapshot()["limit"], floor)
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/")).status_code, 200
        )
        self.assertEqual(sum(controller.snapshot()["shed"].values()), 0)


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

    def _assert_invariant(self, controller, reserved):
        snapshot = controller.snapshot()
        self.assertEqual(
            set(snapshot),
            {
                "limit",
                "min_limit",
                "max_limit",
                "reserved",
                "ordinary_limit",
                "inflight",
                "waiters",
                "max_waiters",
                "expired",
                "latency_ms",
                "p99_ms",
                "queue_delay_ms",
                "adjustments",
                "by_class",
                "admitted",
                "rejected",
                "shed",
                "completed",
            },
        )
        limit = snapshot["limit"]
        self.assertEqual(snapshot["reserved"], reserved)
        self.assertEqual(snapshot["ordinary_limit"], limit - reserved)
        self.assertGreaterEqual(limit, snapshot["min_limit"])
        self.assertLessEqual(limit, snapshot["max_limit"])
        self.assertEqual(snapshot["inflight"], sum(snapshot["by_class"].values()))
        self.assertGreaterEqual(snapshot["inflight"], 0)
        self.assertLessEqual(snapshot["inflight"], limit)
        self.assertLessEqual(snapshot["waiters"], snapshot["max_waiters"])
        for cls, count in snapshot["by_class"].items():
            self.assertGreaterEqual(count, 0)
            if cls not in PROTECTED_CLASSES:
                self.assertLessEqual(count, self.LIMITS.get(cls, limit))
            # Every admitted request is in flight or completed (no reaping).
            self.assertEqual(
                snapshot["admitted"][cls],
                snapshot["completed"][cls] + count,
            )
        ordinary = sum(
            count
            for cls, count in snapshot["by_class"].items()
            if cls not in PROTECTED_CLASSES
        )
        self.assertLessEqual(ordinary, limit - reserved)
        for key in ("by_class", "admitted", "rejected", "shed", "completed"):
            self.assertEqual(set(snapshot[key]), set(CLASSES))
        self.assertLessEqual(sum(snapshot["shed"].values()), 10_000)

    def test_counter_invariant_over_seeded_random_sequences(self):
        rng = random.Random(20261218)
        controller = AdmissionController(
            global_limit=3,
            reserved=1,
            class_limits=self.LIMITS,
            wait_seconds=0,
            protected_wait_seconds=0,
            max_waiters=3,
            money_hold_seconds=0,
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
                    self._assert_invariant(controller, 1)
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
            money_hold_seconds=0,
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

    def test_adaptive_budgets_are_core_aware_and_ordered(self):
        self.assertGreaterEqual(config_settings.ADMISSION_CPU_CORES, 1)
        self.assertGreaterEqual(
            config_settings.ADMISSION_MIN_SLOTS,
            min(2, config_settings.ADMISSION_MAX_SLOTS),
        )
        self.assertLessEqual(
            config_settings.ADMISSION_MIN_SLOTS,
            config_settings.ADMISSION_INITIAL_SLOTS,
        )
        self.assertLessEqual(
            config_settings.ADMISSION_INITIAL_SLOTS,
            config_settings.ADMISSION_MAX_SLOTS,
        )
        self.assertLess(
            config_settings.ADMISSION_RESERVED_SLOTS,
            config_settings.ADMISSION_MIN_SLOTS,
        )
        if config_settings.ADMISSION_ENABLED:
            self.assertLess(
                config_settings.ADMISSION_MAX_SLOTS,
                config_settings.GUNICORN_THREADS,
            )
        self.assertGreater(config_settings.ADMISSION_TARGET_LATENCY_MS, 0)
        self.assertGreater(config_settings.ADMISSION_TARGET_QUEUE_MS, 0)
        self.assertGreater(config_settings.ADMISSION_MAX_WAITERS, 0)
        self.assertTrue(0 < config_settings.ADMISSION_DECREASE_FACTOR <= 1)

    def test_settings_refuse_a_reserve_that_blocks_ordinary_traffic(self):
        backend_dir = Path(__file__).resolve().parents[1]
        env = isolated_env(
            ADMISSION_MIN_SLOTS="1",
            ADMISSION_RESERVED_SLOTS="1",
            ADMISSION_CPU_CORES="2",
        )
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
        env = isolated_env(
            ADMISSION_MAX_SLOTS="4", GUNICORN_THREADS="4", ADMISSION_CPU_CORES="2"
        )
        result = subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ADMISSION_MAX_SLOTS", result.stderr)
        self.assertIn("GUNICORN_THREADS", result.stderr)

    def _boot_settings(self, overrides, script):
        """Import settings in a fresh process with the admission env isolated."""
        backend_dir = Path(__file__).resolve().parents[1]
        # Pin the core probe so the derived budgets do not depend on the host.
        env = isolated_env(ADMISSION_CPU_CORES="2", **overrides)
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_a_fractional_cpu_quota_is_rounded_only_at_the_slot_counts(self):
        # quota -> (cores shown, min, initial, max) with a pool of forty threads
        cases = (
            ("0.5", "0.5 4 4 8"),
            ("1.5", "1.5 4 6 24"),
            ("1.9", "1.9 4 7 30"),
            ("2.0", "2 4 8 32"),
            ("5.7", "5.7 5 22 39"),
        )
        for quota, expected in cases:
            with self.subTest(quota=quota):
                self.assertEqual(self._slots_at_quota(quota), expected)

    def test_an_explicit_initial_limit_still_boots_below_one_cpu(self):
        self.assertEqual(
            self._slots_at_quota("0.5", ADMISSION_INITIAL_SLOTS="16"), "0.5 4 16 16"
        )

    def _slots_at_quota(self, quota, **overrides):
        env = isolated_env(GUNICORN_THREADS="40", **overrides)
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os; os.cpu_count = lambda: 64; "
                "import common.capacity as c; "
                f"c.read_cgroup_cpu_limit = lambda: {quota}; "
                "import config.settings as s; "
                "print(s.ADMISSION_CPU_CORES, s.ADMISSION_MIN_SLOTS, "
                "s.ADMISSION_INITIAL_SLOTS, s.ADMISSION_MAX_SLOTS)",
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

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
            "snapshot['limit'], "
            "snapshot['reserved'],"
            ")",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["False", "8", "1"])

    def test_two_thread_boot_keeps_admission_on_with_one_slot(self):
        result = self._boot_settings(
            {"GUNICORN_THREADS": "2", "DJANGO_SETTINGS_MODULE": "config.settings"},
            "import django; django.setup(); "
            "from django.conf import settings; "
            "from common.admission import admission_snapshot; "
            "print(settings.ADMISSION_ENABLED, admission_snapshot()['limit'])",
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
        self.assertIn("ADMISSION_MAX_SLOTS", result.stderr)
        self.assertIn("GUNICORN_THREADS", result.stderr)

    def test_disabled_admission_boots_and_snapshots_at_the_thread_cap(self):
        # PR364-r2: turning admission off must not leave a config that boots
        # and then raises in admission_snapshot() (staff health), so the
        # serving-thread bound only guards the live gate. Covers the reported
        # 4/4 combination and the one-thread pool from the review example.
        backend_dir = Path(__file__).resolve().parents[1]
        cases = (
            ({"ADMISSION_INITIAL_SLOTS": "4", "GUNICORN_THREADS": "4"}, "4"),
            ({"ADMISSION_INITIAL_SLOTS": "2", "GUNICORN_THREADS": "1"}, "2"),
        )
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                env = isolated_env(
                    ADMISSION_ENABLED="false",
                    ADMISSION_CPU_CORES="2",
                    DJANGO_SETTINGS_MODULE="config.settings",
                    **overrides,
                )
                result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import django; django.setup(); "
                        "from common.admission import admission_snapshot; "
                        "print(admission_snapshot()['limit'])",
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
        GUNICORN_THREADS=10,
        ADMISSION_MONEY_HOLD_MS=1234,
        ADMISSION_MIN_SLOTS=3,
        ADMISSION_MAX_SLOTS=7,
        ADMISSION_INITIAL_SLOTS=5,
        ADMISSION_RESERVED_SLOTS=2,
        ADMISSION_WAIT_MS=123,
        ADMISSION_PROTECTED_WAIT_MS=456,
        ADMISSION_TARGET_LATENCY_MS=111,
        ADMISSION_TARGET_QUEUE_MS=22,
        ADMISSION_DECREASE_FACTOR=0.5,
        ADMISSION_ADJUST_EVERY=7,
        ADMISSION_EWMA_ALPHA=0.25,
        ADMISSION_QUEUE_DECAY=0.25,
        ADMISSION_MAX_WAITERS=3,
        ADMISSION_CLASS_LIMITS={AUTH: 2, CART: 1},
    )
    def test_process_gate_reads_the_settings_budgets(self):
        reset_admission_controller()
        try:
            controller = get_admission_controller()
            self.assertEqual(controller.class_limits, {AUTH: 2, CART: 1})
            self.assertEqual(controller.global_limit, 5)
            self.assertEqual(controller.minimum, 3)
            self.assertEqual(controller.maximum, 7)
            self.assertEqual(controller.reserved, 2)
            self.assertEqual(controller.wait_seconds, 0.123)
            self.assertEqual(controller.protected_wait_seconds, 0.456)
            self.assertEqual(controller.target_latency_ms, 111.0)
            self.assertEqual(controller.target_queue_ms, 22.0)
            self.assertEqual(controller.decrease_factor, 0.5)
            self.assertEqual(controller.adjust_every, 7)
            self.assertEqual(controller.ewma_alpha, 0.25)
            self.assertEqual(controller.queue_decay, 0.25)
            self.assertEqual(controller.max_waiters, 3)
            self.assertEqual(controller.thread_limit, 10)
            self.assertEqual(controller.money_hold_seconds, 1.234)
        finally:
            reset_admission_controller()

    def test_the_shipped_gate_budgets_every_shedable_class(self):
        # A login burst must not hold every ordinary slot: the shipped gate
        # caps each non-protected class and keeps the staff detail to its one
        # slot (PR364-r6).
        reset_admission_controller()
        try:
            limits = get_admission_controller().class_limits
        finally:
            reset_admission_controller()
        self.assertEqual(
            limits,
            {
                "catalogue_search": 1,
                "catalogue_list": 3,
                "cart": 5,
                "auth": 2,
                "admin": 1,
                "default": 3,
                "health_detail": 1,
            },
        )
        self.assertEqual(set(limits), set(CLASSES) - PROTECTED_CLASSES)

    def test_class_limit_overrides_are_validated_not_coerced(self):
        shipped = config_settings.ADMISSION_CLASS_LIMITS

        def parsed(raw, warns=True):
            with mock.patch.dict(
                os.environ, {"ADMISSION_CLASS_LIMITS": json.dumps(raw)}
            ):
                if warns:
                    with self.assertLogs("config.settings", level="WARNING"):
                        return config_settings._admission_class_limits()
                return config_settings._admission_class_limits()

        # A JSON bool is not a budget: True must not become 1.
        self.assertEqual(parsed({"catalogue_list": True})["catalogue_list"], 3)
        # A non-integral number is not truncated into one.
        self.assertEqual(parsed({"catalogue_search": 2.9})["catalogue_search"], 1)
        # A string number is not parsed into one.
        self.assertEqual(parsed({"cart": "3"})["cart"], 5)
        # Unknown keys never enter the controller map.
        self.assertNotIn("nonsense", parsed({"nonsense": 3}))
        # A huge budget is clamped to the adaptive ceiling, not kept verbatim.
        self.assertEqual(
            parsed({"auth": 10**9})["auth"], config_settings.ADMISSION_MAX_SLOTS
        )
        # A valid override still applies.
        self.assertEqual(parsed({"cart": 1}, warns=False)["cart"], 1)
        self.assertEqual(shipped["cart"], 5)

    @override_settings(
        ADMISSION_ENABLED=True,
        GUNICORN_THREADS=10,
        ADMISSION_MIN_SLOTS=2,
        ADMISSION_MAX_SLOTS=3,
        ADMISSION_INITIAL_SLOTS=3,
        ADMISSION_RESERVED_SLOTS=1,
        ADMISSION_MAX_WAITERS=0,
    )
    def test_a_zero_waiter_budget_reaches_the_process_gate(self):
        # PR364-r7 thread: ADMISSION_MAX_WAITERS=0 must mean no parking, not
        # the controller default.
        reset_admission_controller()
        try:
            controller = get_admission_controller()
            self.assertEqual(controller.max_waiters, 0)
            held = []
            while permit := controller.acquire(MONEY):
                held.append(permit)
            started = time.monotonic()
            self.assertFalse(controller.acquire(MONEY))
            self.assertLess(time.monotonic() - started, 0.05)
            for permit in held:
                controller.release(permit)
        finally:
            reset_admission_controller()

    @override_settings(
        ADMISSION_ENABLED=False,
        GUNICORN_THREADS=8,
        ADMISSION_MIN_SLOTS=2,
        ADMISSION_MAX_SLOTS=6,
        ADMISSION_INITIAL_SLOTS=4,
    )
    def test_a_disabled_process_gate_has_no_thread_limit(self):
        reset_admission_controller()
        try:
            self.assertIsNone(get_admission_controller().thread_limit)
        finally:
            reset_admission_controller()

    def test_snapshot_is_the_process_gate(self):
        custom = AdmissionController(global_limit=7, reserved=0)
        reset_admission_controller(custom)
        try:
            self.assertEqual(admission_snapshot()["limit"], 7)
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


class FinalPinTests(SimpleTestCase):
    def test_snapshot_rounds_to_three_places(self):
        controller = AdmissionController(global_limit=2, maximum=8, adjust_every=100)
        permit = controller.acquire(CART)
        controller.release(permit, 0.00123456)
        self.assertEqual(controller.snapshot()["latency_ms"], 1.235)
        self.assertEqual(controller.snapshot()["p99_ms"], 1.235)
        self.assertEqual(AdmissionController(global_limit=2).snapshot()["p99_ms"], 0.0)

    def test_queue_delay_rounds_to_three_places(self):
        controller = AdmissionController(
            global_limit=4, reserved=0, minimum=1, maximum=8
        )
        waiter = admission_module._Waiter(
            ADMIN, CLASS_RANKS[ADMIN], 1, enqueued_at=0.99876544
        )
        controller._waiters = [waiter]
        with mock.patch.object(admission_module.time, "monotonic", return_value=1.0):
            with controller._lock:
                controller._grant_waiters_locked()
        self.assertEqual(controller.snapshot()["queue_delay_ms"], 1.235)

    def test_each_adjustment_is_counted(self):
        controller = AdmissionController(
            global_limit=4, minimum=2, maximum=8, adjust_every=1
        )
        for _ in range(2):
            permit = controller.acquire(CART)
            controller.release(permit, 0.001)
        self.assertEqual(controller.snapshot()["adjustments"], 2)

    def test_a_released_permit_cannot_be_released_twice(self):
        controller = AdmissionController(global_limit=2)
        permit = controller.acquire(CART)
        controller.release(permit)
        with self.assertRaisesRegex(
            AdmissionRejected, r"\Arelease without a permit: cart\Z"
        ):
            controller.release(permit)

    def test_the_middleware_reports_its_request_latency(self):
        controller = AdmissionController(
            global_limit=4, minimum=2, maximum=8, adjust_every=100
        )

        def slow_view(request):
            time.sleep(0.02)
            return HttpResponse("ok")

        middleware = AdmissionControlMiddleware(slow_view, controller=controller)
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/")).status_code, 200
        )
        latency = controller.snapshot()["latency_ms"]
        self.assertGreaterEqual(latency, 10)
        self.assertLess(latency, 500)


class ControllerDefaultsTests(SimpleTestCase):
    def test_constructor_defaults_are_literal(self):
        controller = AdmissionController(global_limit=10)
        self.assertEqual(controller.minimum, 2)
        self.assertEqual(controller.maximum, 40)
        self.assertEqual(controller.reserved, 0)
        self.assertEqual(controller.wait_seconds, 0.05)
        self.assertEqual(controller.protected_wait_seconds, 0.1)
        self.assertEqual(controller.max_waiters, 10)
        self.assertEqual(controller.target_latency_ms, 250.0)
        self.assertEqual(controller.target_queue_ms, 50.0)
        self.assertEqual(controller.decrease_factor, 0.7)
        self.assertEqual(controller.adjust_every, 20)
        self.assertEqual(controller.ewma_alpha, 0.2)
        self.assertEqual(controller.queue_decay, 0.5)
        self.assertEqual(controller._seq, 0)
        self.assertEqual(controller._observations, 0)
        self.assertEqual(controller._window_completed, 0)
        snapshot = controller.snapshot()
        self.assertEqual(snapshot["latency_ms"], 0.0)
        self.assertEqual(snapshot["queue_delay_ms"], 0.0)
        self.assertEqual(snapshot["adjustments"], 0)

    def test_constructor_clamps(self):
        controller = AdmissionController(
            global_limit=10,
            decrease_factor=5,
            ewma_alpha=5,
            money_hold_seconds=None,
        )
        self.assertEqual(controller.decrease_factor, 1.0)
        self.assertEqual(controller.ewma_alpha, 1.0)
        self.assertIsNone(controller.money_hold_seconds)

        low = AdmissionController(
            global_limit=10, decrease_factor=0.01, ewma_alpha=-1, queue_decay=5
        )
        self.assertEqual(low.decrease_factor, 0.1)
        self.assertEqual(low.ewma_alpha, 0.0)
        self.assertEqual(low.queue_decay, 1.0)

    def test_thread_pool_clamps_the_adaptive_ceiling(self):
        controller = AdmissionController(global_limit=3, thread_limit=4)
        self.assertEqual(controller.maximum, 3)

    def test_the_range_message_is_exact(self):
        for kwargs in ({"minimum": 6}, {"maximum": 4}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(
                    ValueError,
                    r"\Arequire minimum <= global_limit <= maximum\Z",
                ):
                    AdmissionController(global_limit=5, **kwargs)


class AdaptiveMathPinsTests(SimpleTestCase):
    LIMIT_KWARGS = {
        "minimum": 2,
        "maximum": 16,
        "target_latency_ms": 250,
        "target_queue_ms": 50,
        "decrease_factor": 0.7,
    }

    def test_next_limit_at_the_exact_targets_still_grows(self):
        kwargs = self.LIMIT_KWARGS
        self.assertEqual(
            next_limit(8, p99_ms=250, queue_ms=10, observed_inflight=8, **kwargs),
            9,
        )
        self.assertEqual(
            next_limit(8, p99_ms=100, queue_ms=50, observed_inflight=8, **kwargs),
            9,
        )

    def test_observe_latency_is_an_exact_ewma(self):
        controller = AdmissionController(
            global_limit=10,
            minimum=2,
            maximum=40,
            adjust_every=1000,
            ewma_alpha=0.2,
        )
        permit = controller.acquire(CART)
        controller.release(permit, 0.1)
        self.assertEqual(controller.snapshot()["latency_ms"], 100.0)
        permit = controller.acquire(CART)
        controller.release(permit, 0.2)
        # 0.2 * 200 + 0.8 * 100
        self.assertEqual(controller.snapshot()["latency_ms"], 120.0)
        self.assertEqual(controller.snapshot()["p99_ms"], 200.0)

    def _two_samples(self, adjust_at, expected):
        clock = iter([0.0, adjust_at])
        with mock.patch.object(
            admission_module,
            "time",
            mock.Mock(monotonic=lambda: next(clock, adjust_at)),
        ):
            controller = AdmissionController(
                global_limit=4,
                minimum=2,
                maximum=8,
                adjust_every=2,
                ewma_alpha=1.0,
                target_latency_ms=5000,
                target_queue_ms=5000,
            )
            for sample in (0.1, 0.2):
                permit = controller.acquire(CART)
                controller.release(permit, sample)
        self.assertEqual(controller.snapshot()["limit"], expected)

    def test_the_little_law_load_counts_window_completions(self):
        # observed = (2 / 0.15) * 0.2 = 2.67 >= limit / 2 -> 5
        self._two_samples(0.15, 5)
        # observed = (2 / 0.25) * 0.2 = 1.6 < limit / 2 -> stays 4
        self._two_samples(0.25, 4)

    def test_the_window_resets_after_an_adjustment(self):
        clock = iter([0.0, 0.15, 0.35])
        with mock.patch.object(
            admission_module,
            "time",
            mock.Mock(monotonic=lambda: next(clock, 10.0)),
        ):
            controller = AdmissionController(
                global_limit=4,
                minimum=2,
                maximum=8,
                adjust_every=2,
                ewma_alpha=1.0,
                target_latency_ms=5000,
                target_queue_ms=5000,
            )
            for sample in (0.1, 0.2, 0.1, 0.2):
                permit = controller.acquire(CART)
                controller.release(permit, sample)
        # First window: 5. Second: (2 / 0.2) * 0.2 = 2 < 2.5, no growth.
        self.assertEqual(controller.snapshot()["limit"], 5)

    def test_snapshot_keys_are_fixed(self):
        controller = AdmissionController(global_limit=2)
        keys = {
            "limit",
            "min_limit",
            "max_limit",
            "reserved",
            "ordinary_limit",
            "inflight",
            "waiters",
            "max_waiters",
            "expired",
            "latency_ms",
            "p99_ms",
            "queue_delay_ms",
            "adjustments",
            "by_class",
            "admitted",
            "rejected",
            "shed",
            "completed",
        }
        self.assertEqual(set(controller.snapshot()), keys)
        reset_admission_controller(controller)
        try:
            self.assertEqual(set(admission_snapshot()), keys | {"cpu_cores"})
        finally:
            reset_admission_controller()

    def test_legacy_release_forwards_the_elapsed_time(self):
        controller = AdmissionController(
            global_limit=8, minimum=2, maximum=16, adjust_every=1
        )
        self.assertTrue(controller.acquire(CART))
        controller.release(CART, 1.0)
        self.assertEqual(controller.snapshot()["limit"], 5)


class QueueEwmaTests(SimpleTestCase):
    def setUp(self):
        self.controller = AdmissionController(
            global_limit=4, reserved=0, minimum=1, maximum=8, ewma_alpha=0.2
        )

    def _grant(self, enqueued_at, now):
        waiter = admission_module._Waiter(
            ADMIN, CLASS_RANKS[ADMIN], 0, enqueued_at=enqueued_at
        )
        self.controller._waiters = [waiter]
        with mock.patch.object(admission_module.time, "monotonic", return_value=now):
            with self.controller._lock:
                self.controller._grant_waiters_locked()
        return self.controller.snapshot()["queue_delay_ms"]

    def test_first_wait_is_the_sample(self):
        self.assertEqual(self._grant(0.5, 1.5), 1000.0)

    def test_later_waits_are_folded_into_the_ewma(self):
        self._grant(0.5, 1.5)
        # 0.2 * 2000 + 0.8 * 1000
        self.assertEqual(self._grant(-0.5, 1.5), 1200.0)

    def test_a_sub_millisecond_wait_is_not_floored(self):
        self._grant(0.5, 1.5)
        self._grant(-0.5, 1.5)
        self.assertAlmostEqual(
            self._grant(1.4998, 1.5), 0.2 * 0.2 + 0.8 * 1200.0, places=3
        )


class MoneyLeaseTests(SimpleTestCase):
    def test_expired_leases_are_counted_and_logged_after_a_live_permit(self):
        controller = AdmissionController(
            global_limit=4, reserved=0, wait_seconds=0, money_hold_seconds=0.05
        )
        ordinary = controller.acquire(CART)
        first = controller.acquire(MONEY)
        second = controller.acquire(MONEY)
        with self.assertLogs("common.admission", level="WARNING") as captured:
            time.sleep(0.08)
            snapshot = controller.snapshot()
        self.assertEqual(snapshot["expired"], 2)
        self.assertEqual(snapshot["by_class"][MONEY], 0)
        self.assertEqual(len(captured.output), 2)
        self.assertEqual(
            captured.output[0],
            "WARNING:common.admission:admission_lease_expired "
            "class=money hold_seconds=0.05",
        )
        for permit in (ordinary, first, second):
            controller.release(permit)
        self.assertEqual(controller.snapshot()["inflight"], 0)


class QueuePolicyTests(SimpleTestCase):
    def _park(self, controller, cls, outcomes, tag):
        thread = threading.Thread(
            target=lambda: outcomes.__setitem__(tag, controller.acquire(cls)),
            daemon=True,
        )
        thread.start()
        return thread

    def _wait_waiters(self, controller, count):
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == count))

    def _drain(self, controller, *outcome_dicts):
        for outcomes in outcome_dicts:
            for permit in outcomes.values():
                if permit:
                    controller.release(permit)

    def test_money_evicts_the_lowest_rank_oldest_waiter(self):
        controller = AdmissionController(
            global_limit=6,
            reserved=1,
            class_limits={ADMIN: 1, CART: 1},
            wait_seconds=2,
            protected_wait_seconds=2,
            max_waiters=2,
        )
        self.assertTrue(controller.acquire(ADMIN))
        self.assertTrue(controller.acquire(CART))
        outcomes = {}
        cart_thread = self._park(controller, CART, outcomes, "cart")
        self._wait_waiters(controller, 1)
        admin_thread = self._park(controller, ADMIN, outcomes, "admin")
        self._wait_waiters(controller, 2)

        money = [controller.acquire(MONEY) for _ in range(4)]
        self.assertTrue(all(money))
        money_outcomes = {}
        money_thread = self._park(controller, MONEY, money_outcomes, "money")
        self._wait_waiters(controller, 2)

        admin_thread.join(5)
        self.assertEqual(outcomes["admin"], False)
        self.assertEqual(controller.snapshot()["shed"][ADMIN], 1)
        self.assertNotIn("cart", outcomes)

        controller.release(money[0])
        money_thread.join(5)
        self.assertTrue(money_outcomes["money"])
        controller.release(money_outcomes["money"])
        money_outcomes.clear()
        money.append(controller.acquire(MONEY))

        admin_thread = self._park(controller, ADMIN, outcomes, "admin2")
        self._wait_waiters(controller, 2)
        money_thread = self._park(controller, MONEY, money_outcomes, "money2")
        self._wait_waiters(controller, 2)
        admin_thread.join(5)
        self.assertEqual(outcomes["admin2"], False)
        self.assertEqual(controller.snapshot()["shed"][ADMIN], 2)

        controller.release(money[1])
        money_thread.join(5)
        self.assertTrue(money_outcomes["money2"])
        controller.release(money_outcomes["money2"])
        controller.release(CART)
        cart_thread.join(5)
        self.assertTrue(outcomes["cart"])
        controller.release(outcomes["cart"])
        controller.release(ADMIN)
        for permit in money[2:]:
            controller.release(permit)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_an_ordinary_arrival_does_not_evict_a_higher_rank_waiter(self):
        controller = AdmissionController(
            global_limit=6,
            reserved=1,
            class_limits={ADMIN: 1, CART: 1},
            wait_seconds=2,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(ADMIN))
        self.assertTrue(controller.acquire(CART))
        outcomes = {}
        cart_thread = self._park(controller, CART, outcomes, "cart")
        self._wait_waiters(controller, 1)

        started = time.monotonic()
        self.assertFalse(controller.acquire(ADMIN))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(controller.acquire(ADMIN))
        self.assertEqual(controller.snapshot()["rejected"][ADMIN], 2)
        self.assertEqual(controller.snapshot()["shed"][CART], 0)

        controller.release(CART)
        cart_thread.join(5)
        self._drain(controller, outcomes)
        controller.release(ADMIN)

    def test_a_same_rank_arrival_evicts_the_older_waiter(self):
        controller = AdmissionController(
            global_limit=8,
            reserved=0,
            class_limits={DEFAULT: 4, CART: 1},
            wait_seconds=2,
            max_waiters=1,
        )
        for _ in range(4):
            self.assertTrue(controller.acquire(DEFAULT))
        self.assertTrue(controller.acquire(CART))
        outcomes = {}
        old = self._park(controller, CART, outcomes, "old")
        self._wait_waiters(controller, 1)

        fresh = self._park(controller, CART, outcomes, "fresh")
        self._wait_waiters(controller, 1)
        old.join(5)
        self.assertEqual(outcomes["old"], False)
        self.assertEqual(controller.snapshot()["shed"][CART], 1)

        controller.release(CART)
        fresh.join(5)
        self.assertTrue(outcomes["fresh"])
        self._drain(controller, outcomes)
        for _ in range(4):
            controller.release(DEFAULT)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_the_thread_bound_counts_parked_waiters(self):
        controller = AdmissionController(
            global_limit=3,
            reserved=1,
            class_limits={ADMIN: 1},
            wait_seconds=5,
            max_waiters=4,
            thread_limit=4,
        )
        held = [controller.acquire(ADMIN)]
        outcomes = {}
        first = self._park(controller, ADMIN, outcomes, "first")
        self._wait_waiters(controller, 1)
        held.append(controller.acquire(CART))

        # Two slots and one waiter fill the three gated threads: the next admin
        # request takes the older waiter's place instead of the last thread.
        second = self._park(controller, ADMIN, outcomes, "second")
        first.join(5)
        self.assertIs(outcomes["first"], False)
        self.assertEqual(controller.snapshot()["waiters"], 1)

        for permit in held:
            controller.release(permit)
        second.join(5)
        self.assertTrue(outcomes["second"])
        self._drain(controller, outcomes)
        self.assertEqual(controller.snapshot()["inflight"], 0)

    def test_an_eviction_past_the_deadline_is_not_an_admission(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            minimum=2,
            maximum=8,
            class_limits={ADMIN: 1},
            wait_seconds=0.01,
            max_waiters=2,
        )
        self.assertTrue(controller.acquire(ADMIN))
        clock = iter([0.0, 0.0, 100.0])

        def fake_monotonic():
            value = next(clock, 100.0)
            if value == 100.0:
                with controller._lock:
                    waiter = controller._waiters[0]
                    controller._waiters.remove(waiter)
                    waiter.evicted = True
            return value

        with mock.patch.object(
            admission_module, "time", mock.Mock(monotonic=fake_monotonic)
        ):
            self.assertFalse(controller.acquire(ADMIN))
        controller.release(ADMIN)

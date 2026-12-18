import json
import random
import threading
import time

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

import config.settings as config_settings
from common.admission import (
    ADMIN,
    AUTH,
    CART,
    CATALOGUE_LIST,
    CATALOGUE_SEARCH,
    CLASSES,
    DEFAULT,
    HEALTH,
    MONEY,
    PROTECTED_CLASSES,
    AdmissionController,
    AdmissionControlMiddleware,
    AdmissionRejected,
    admission_snapshot,
    classify_request,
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
        # health wins over the admin prefix
        ("/health/", "GET", "", HEALTH),
        ("/api/v1/admin/health/", "GET", "", HEALTH),
        ("/api/v1/store/orders/checkout/", "POST", "", MONEY),
        ("/api/v1/store/orders/payment/", "POST", "", MONEY),
        ("/api/v1/store/orders/payment/verify/", "POST", "", MONEY),
        ("/api/v1/webhooks/razorpay/", "POST", "", MONEY),
        ("/api/v1/account/login/", "POST", "", AUTH),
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

    def test_legacy_aliases_map_to_the_same_class(self):
        recorder = RecordingController()
        middleware = AdmissionControlMiddleware(
            lambda request: HttpResponse("ok"), controller=recorder
        )
        middleware(request_for(LEGACY_PRODUCTS, "GET"))
        middleware(request_for(LEGACY_ORDERS_PAYMENT, "POST"))
        middleware(request_for("/api/accounts/login/", "POST"))
        self.assertEqual(recorder.acquired, [CATALOGUE_LIST, MONEY, AUTH])

    def test_health_never_touches_the_gate(self):
        for path in ("/health/", "/api/v1/admin/health/"):
            with self.subTest(path=path):
                recorder = RecordingController()
                middleware = AdmissionControlMiddleware(
                    lambda request: HttpResponse("ok"), controller=recorder
                )
                self.assertEqual(middleware(request_for(path)).status_code, 200)
                self.assertEqual(recorder.acquired, [])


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
        middleware = AdmissionControlMiddleware(
            lambda request: HttpResponse("ok"), controller=self.controller
        )
        return middleware(request_for(path, method))

    @override_settings(ADMISSION_RETRY_AFTER_SECONDS=2)
    def test_saturation_sheds_503_with_retry_after_but_admits_money_and_health(self):
        self._start_holder()
        shed = self._call("/api/v1/store/products/")
        self.assertEqual(shed.status_code, 503)
        self.assertEqual(shed["Retry-After"], "2")
        body = json.loads(shed.content)
        self.assertEqual(body["code"], "overloaded")
        self.assertEqual(body["details"], {"class": CATALOGUE_LIST})
        self.assertIsInstance(body["error"], str)

        # The reserved slot keeps checkout/payment admitted under the same load.
        self.assertEqual(
            self._call("/api/v1/store/orders/payment/", "POST").status_code, 200
        )
        self.assertEqual(self._call("/health/").status_code, 200)

        snapshot = self.controller.snapshot()
        self.assertEqual(snapshot["rejected"][CATALOGUE_LIST], 1)
        self.assertEqual(snapshot["inflight"], 1)
        self.assertEqual(snapshot["by_class"][MONEY], 0)

    def test_auth_is_admitted_under_the_same_load(self):
        self._start_holder()
        self.assertEqual(self._call("/api/v1/account/login/", "POST").status_code, 200)

    def test_class_budget_rejects_before_the_global_cap_is_full(self):
        controller = AdmissionController(
            global_limit=4,
            reserved=1,
            class_limits={CATALOGUE_SEARCH: 1},
            wait_seconds=0,
            max_waiters=4,
        )
        self.assertTrue(controller.acquire(CATALOGUE_SEARCH))
        middleware = AdmissionControlMiddleware(
            lambda request: HttpResponse("ok"), controller=controller
        )
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/?search=x")).status_code,
            503,
        )
        # A different class still fits: the budget is per class, not global.
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/")).status_code, 200
        )
        self.assertEqual(controller.snapshot()["rejected"][CATALOGUE_SEARCH], 1)
        controller.release(CATALOGUE_SEARCH)


class PriorityTests(SimpleTestCase):
    def test_a_freed_slot_goes_to_the_higher_priority_waiter(self):
        controller = AdmissionController(
            global_limit=2,
            reserved=0,
            class_limits={ADMIN: 1, CART: 2},
            wait_seconds=2,
            protected_wait_seconds=2,
            max_waiters=4,
        )
        self.assertTrue(controller.acquire(CART))
        self.assertTrue(controller.acquire(CART))
        order = []
        order_lock = threading.Lock()
        done = threading.Event()

        def waiter(cls):
            if controller.acquire(cls):
                with order_lock:
                    order.append(cls)
                done.wait(5)
                controller.release(cls)

        # Admin is enqueued first; money has the higher rank.
        threads = [
            threading.Thread(target=waiter, args=(cls,)) for cls in (ADMIN, MONEY)
        ]
        for thread in threads:
            thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 2))

        controller.release(CART)
        self.assertTrue(wait_until(lambda: len(order) == 1))
        self.assertEqual(order, [MONEY])

        controller.release(CART)
        self.assertTrue(wait_until(lambda: len(order) == 2))
        done.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(order, [MONEY, ADMIN])

    def test_waiters_are_capped_so_the_queue_is_bounded(self):
        controller = AdmissionController(
            global_limit=1,
            reserved=0,
            wait_seconds=2,
            max_waiters=1,
        )
        self.assertTrue(controller.acquire(CART))
        thread = threading.Thread(
            target=lambda: (
                controller.release(CART) if controller.acquire(CART) else None
            )
        )
        thread.start()
        self.assertTrue(wait_until(lambda: controller.snapshot()["waiters"] == 1))

        started = time.monotonic()
        self.assertFalse(controller.acquire(CART))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(controller.snapshot()["waiters"], 1)
        self.assertEqual(controller.snapshot()["rejected"][CART], 1)

        controller.release(CART)
        thread.join(5)
        self.assertFalse(thread.is_alive())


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
                    AdmissionControlMiddleware(
                        lambda request: HttpResponse("ok"), controller=controller
                    )(request_for(path, "POST")).status_code,
                    200,
                )

    def test_release_without_a_permit_is_loud(self):
        controller = AdmissionController(global_limit=1, reserved=0)
        with self.assertRaises(AdmissionRejected):
            controller.release(CART)


class CounterInvariantTests(SimpleTestCase):
    CLASS_POOL = (ADMIN, CATALOGUE_SEARCH, CATALOGUE_LIST, DEFAULT, CART, AUTH, MONEY)
    LIMITS = {
        ADMIN: 1,
        CATALOGUE_SEARCH: 1,
        CATALOGUE_LIST: 2,
        DEFAULT: 2,
        CART: 2,
    }

    def _assert_invariant(self, controller, global_limit, reserved):
        snapshot = controller.snapshot()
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

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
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
        self.assertEqual(limits["admin"], 1)
        self.assertGreaterEqual(config_settings.ADMISSION_GLOBAL_SLOTS, 1)
        self.assertLess(
            config_settings.ADMISSION_RESERVED_SLOTS,
            config_settings.ADMISSION_GLOBAL_SLOTS,
        )

    def test_snapshot_is_the_process_gate(self):
        custom = AdmissionController(global_limit=7, reserved=0)
        reset_admission_controller(custom)
        try:
            self.assertEqual(admission_snapshot()["global_limit"], 7)
        finally:
            reset_admission_controller()

    @override_settings(ADMISSION_ENABLED=False)
    def test_disabled_gate_passes_through(self):
        middleware = AdmissionControlMiddleware(lambda request: HttpResponse("ok"))
        self.assertIsNone(middleware.controller)
        self.assertEqual(
            middleware(request_for("/api/v1/store/products/")).status_code, 200
        )

    @override_settings(ADMISSION_ENABLED=True)
    def test_enabled_gate_uses_the_process_controller(self):
        reset_admission_controller(AdmissionController(global_limit=1, reserved=0))
        try:
            middleware = AdmissionControlMiddleware(lambda request: HttpResponse("ok"))
            self.assertEqual(
                middleware(request_for("/api/v1/store/products/")).status_code, 200
            )
            self.assertEqual(admission_snapshot()["inflight"], 0)
        finally:
            reset_admission_controller()

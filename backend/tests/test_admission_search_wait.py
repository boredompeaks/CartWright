"""A search waits for a busy gate instead of being shed, without taking the
threads cart, checkout and health need."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest import skipUnless

from django.core.cache import cache
from django.db import connection, transaction
from django.http import HttpResponse
from django.test import (
    Client,
    RequestFactory,
    SimpleTestCase,
    TransactionTestCase,
    override_settings,
)

from common.admission import (
    CART,
    CATALOGUE_SEARCH,
    DEFAULT,
    MONEY,
    AdmissionController,
    AdmissionControlMiddleware,
    get_admission_controller,
    reset_admission_controller,
)
from products.models import Product

SEARCH_PATH = "/api/v1/store/products/?search=oud"
PAYMENT_PATH = "/api/v1/store/orders/payment/"
CART_PATH = "/api/v1/store/cart/"


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return False


def shipped_gate(**overrides):
    """The default 4-thread worker's budgets."""
    kwargs = {
        "global_limit": 3,
        "reserved": 1,
        "minimum": 2,
        "maximum": 3,
        "class_limits": {CATALOGUE_SEARCH: 1},
        "thread_limit": 4,
        "search_wait_seconds": 10,
    }
    kwargs.update(overrides)
    return AdmissionController(**kwargs)


class ParkedSearchTests(SimpleTestCase):
    def setUp(self):
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool.shutdown)

    def _park(self, gate):
        future = self.pool.submit(gate.acquire, CATALOGUE_SEARCH)
        self.assertTrue(wait_until(lambda: gate.snapshot()["waiters"] == 1))
        return future

    def test_cart_checkout_and_health_get_a_thread_while_a_search_waits(self):
        gate = shipped_gate()
        entered, hold = threading.Event(), threading.Event()
        self.addCleanup(hold.set)

        def view(request):
            if request.GET.get("search") == "slow":
                entered.set()
                hold.wait(10)
            return HttpResponse("ok")

        middleware = AdmissionControlMiddleware(view, controller=gate)
        factory = RequestFactory()

        def submit(path, method="get"):
            return self.pool.submit(middleware, getattr(factory, method)(path))

        running = submit("/api/v1/store/products/?search=slow")
        self.assertTrue(entered.wait(5))
        parked = submit(SEARCH_PATH)
        self.assertTrue(wait_until(lambda: gate.snapshot()["waiters"] == 1))
        # Every further search is turned away, so two threads stay free.
        for _ in range(4):
            self.assertEqual(submit(SEARCH_PATH).result(timeout=2).status_code, 503)
        self.assertEqual(
            submit(PAYMENT_PATH, "post").result(timeout=2).status_code, 200
        )
        self.assertEqual(submit("/health/").result(timeout=2).status_code, 200)
        self.assertEqual(submit(CART_PATH).result(timeout=2).status_code, 503)
        self.assertFalse(parked.done())
        hold.set()
        self.assertEqual(running.result(timeout=5).status_code, 200)
        self.assertEqual(parked.result(timeout=5).status_code, 200)
        self.assertEqual(gate.snapshot()["inflight"], 0)

    def test_a_parked_search_yields_its_thread_to_money(self):
        gate = shipped_gate()
        running = gate.acquire(CATALOGUE_SEARCH)
        parked = self._park(gate)
        first = gate.acquire(MONEY)
        self.assertEqual(gate.snapshot()["waiters"], 1)
        # A second payment would leave no thread outside the gate.
        second = gate.acquire(MONEY)
        self.assertTrue(second)
        self.assertFalse(parked.result(timeout=2))
        self.assertEqual(gate.snapshot()["shed"][CATALOGUE_SEARCH], 1)
        for permit in (running, first, second):
            gate.release(permit)

    def test_a_blocked_payment_takes_the_parked_search_queue_place(self):
        gate = shipped_gate(global_limit=2, maximum=2, protected_wait_seconds=5)
        running = gate.acquire(CATALOGUE_SEARCH)
        parked = self._park(gate)
        first = gate.acquire(MONEY)
        self.assertEqual(gate.snapshot()["waiters"], 1)
        payment = self.pool.submit(gate.acquire, MONEY)
        self.assertFalse(parked.result(timeout=2))
        gate.release(first)
        second = payment.result(timeout=2)
        self.assertTrue(second)
        gate.release(second)
        gate.release(running)

    def test_a_handed_over_search_admits_no_successor(self):
        gate = shipped_gate()
        running = gate.acquire(CATALOGUE_SEARCH)
        parked = self._park(gate)
        gate.release(running)
        handed = parked.result(timeout=2)
        self.assertTrue(handed)
        successor = self.pool.submit(gate.acquire, CATALOGUE_SEARCH)
        self.assertFalse(successor.result(timeout=2))
        gate.release(handed)
        cart = gate.acquire(CART)
        self.assertTrue(cart)
        gate.release(cart)

    def test_a_parked_wait_does_not_shrink_the_limit(self):
        gate = shipped_gate(adjust_every=1, target_queue_ms=0)
        running = gate.acquire(CATALOGUE_SEARCH)
        parked = self._park(gate)
        gate.release(running)
        self.assertTrue(parked.result(timeout=2))
        self.assertEqual(gate.snapshot()["queue_delay_ms"], 0)

    def test_the_wait_is_bounded(self):
        gate = shipped_gate(search_wait_seconds=0.05)
        running = gate.acquire(CATALOGUE_SEARCH)
        self.assertFalse(gate.acquire(CATALOGUE_SEARCH))
        self.assertEqual(gate.snapshot()["waiters"], 0)
        gate.release(running)

    def test_other_classes_are_still_shed_at_once(self):
        gate = shipped_gate()
        running = gate.acquire(CATALOGUE_SEARCH)
        parked = self._park(gate)
        for cls in (CART, DEFAULT):
            self.assertFalse(gate.acquire(cls))
        gate.release(running)
        gate.release(parked.result(timeout=2))

    def test_a_two_thread_worker_never_parks_a_search(self):
        gate = shipped_gate(global_limit=1, minimum=1, maximum=1, reserved=0,
                            thread_limit=2)  # fmt: skip
        running = gate.acquire(CATALOGUE_SEARCH)
        self.assertFalse(self.pool.submit(gate.acquire, CATALOGUE_SEARCH).result(2))
        gate.release(running)


@override_settings(
    ADMISSION_ENABLED=True,
    ADMISSION_MIN_SLOTS=2,
    ADMISSION_INITIAL_SLOTS=3,
    ADMISSION_MAX_SLOTS=3,
    ADMISSION_RESERVED_SLOTS=1,
)
@skipUnless(connection.vendor == "postgresql", "needs a real table lock")
class ConcurrentSearchTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        reset_admission_controller()
        self.addCleanup(reset_admission_controller)
        for name in ("Oud Noir", "Rose Water"):
            Product.objects.create(name=name, price=Decimal("10.00"), stock=1, size=50)

    def test_a_second_search_on_a_busy_worker_is_served(self):
        statuses = {}

        def search(term):
            try:
                response = Client().get(f"/api/v1/store/products/?search={term}")
                statuses[term] = response.status_code
            finally:
                connection.close()

        first, second = (
            threading.Thread(target=search, args=(term,)) for term in ("oud", "rose")
        )
        gate = get_admission_controller()
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("LOCK TABLE products_products IN ACCESS EXCLUSIVE MODE")
            first.start()
            self.assertTrue(wait_until(lambda: gate.snapshot()["inflight"] == 1))
            second.start()
            self.assertTrue(
                wait_until(
                    lambda: gate.snapshot()["waiters"] == 1 or "rose" in statuses
                )
            )
        first.join(10)
        second.join(10)
        self.assertEqual(statuses, {"oud": 200, "rose": 200})

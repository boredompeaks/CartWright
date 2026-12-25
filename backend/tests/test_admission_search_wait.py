"""Search is shed first: it never takes the slot the cart needs, waits lowest,
and is the first waiter to lose its thread."""

import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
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

from common import metrics
from common.admission import (
    ADMIN,
    AUTH,
    CART,
    CATALOGUE_LIST,
    CATALOGUE_SEARCH,
    CLASSES,
    MONEY,
    AdmissionController,
    AdmissionControlMiddleware,
    get_admission_controller,
    reset_admission_controller,
)
from products.models import Product
from tests.test_admission_control import isolated_env

SEARCH_PATH = "/api/v1/store/products/?search=oud"
CART_PATH = "/api/v1/store/cart/"

# Shipped budgets per thread count, written out: threads -> (slots, money
# reserve, search limit, searches admitted on an idle gate, cart limit).
SHIPPED = {
    2: (1, 0, 1, 1, 1),
    3: (2, 1, 1, 1, 2),
    4: (3, 1, 1, 1, 3),
    5: (4, 1, 1, 1, 4),
    6: (5, 1, 1, 1, 5),
    8: (7, 1, 3, 3, 7),
}


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.001)
    return False


def shipped_gate(threads, **overrides):
    slots, reserved, search, _, cart = SHIPPED[threads]
    kwargs = {
        "global_limit": slots,
        "reserved": reserved,
        "minimum": slots,
        "maximum": slots,
        "class_limits": {
            CATALOGUE_SEARCH: search,
            CATALOGUE_LIST: max(1, min(slots, threads - 3)),
            CART: cart,
        },
        "thread_limit": threads,
        "wait_seconds": 5,
        "protected_wait_seconds": 5,
        "search_wait_seconds": 5,
    }
    kwargs.update(overrides)
    return AdmissionController(**kwargs)


class GateTestCase(SimpleTestCase):
    def setUp(self):
        self.pool = ThreadPoolExecutor(max_workers=16)
        self.addCleanup(self.pool.shutdown)

    def park(self, gate, cls):
        before = gate.snapshot()["waiters"]
        future = self.pool.submit(gate.acquire, cls)
        self.assertTrue(wait_until(lambda: gate.snapshot()["waiters"] == before + 1))
        return future

    def fill(self, gate, cls):
        """Every permit of ``cls`` an idle gate grants without waiting."""
        held = []
        while gate._can_grant_locked(cls):
            held.append(gate.acquire(cls))
        return held

    def assert_drained(self, gate):
        snapshot = gate.snapshot()
        self.assertEqual((snapshot["inflight"], snapshot["waiters"]), (0, 0))


class OrderingTests(GateTestCase):
    def test_searches_never_fill_the_slot_the_cart_needs(self):
        for threads, (*_, searches, _cart) in SHIPPED.items():
            with self.subTest(threads=threads):
                gate = shipped_gate(threads)
                held = self.fill(gate, CATALOGUE_SEARCH)
                self.assertEqual(len(held), searches)
                cart = gate.acquire(CART)
                self.assertTrue(cart)
                for permit in [*held, cart]:
                    gate.release(permit)
                self.assert_drained(gate)

    def test_a_search_is_not_handed_the_last_cart_slot(self):
        gate = shipped_gate(5)
        carts = self.fill(gate, CART)
        self.assertEqual(len(carts), 2)
        search = self.park(gate, CATALOGUE_SEARCH)
        gate.release(carts.pop())
        # One general slot is free and stays free.
        self.assertEqual(gate.snapshot()["inflight"], 1)
        self.assertFalse(search.done())
        gate.release(carts.pop())
        permit = search.result(timeout=2)
        self.assertTrue(permit)
        gate.release(permit)
        self.assert_drained(gate)

    def test_a_freed_slot_goes_to_cart_then_listing_then_search(self):
        # A larger pool, so all three can wait at once.
        gate = shipped_gate(8, thread_limit=12)
        carts = self.fill(gate, CART)
        order = []

        def take(cls):
            permit = gate.acquire(cls)
            order.append(cls)
            return permit

        waiting = {}
        # Arrival order is the reverse of the priority order.
        for count, cls in enumerate((CATALOGUE_SEARCH, CATALOGUE_LIST), 1):
            waiting[cls] = self.pool.submit(take, cls)
            self.assertTrue(wait_until(lambda n=count: gate.snapshot()["waiters"] == n))
        cart = self.pool.submit(take, CART)
        self.assertTrue(wait_until(lambda: gate.snapshot()["waiters"] == 3))
        for served, future in enumerate((cart, waiting[CATALOGUE_LIST]), 1):
            gate.release(carts.pop())
            self.assertTrue(future.result(timeout=2))
            self.assertEqual(len(order), served)
        self.assertEqual(order, [CART, CATALOGUE_LIST])
        self.assertFalse(waiting[CATALOGUE_SEARCH].done())
        for permit in [*carts, cart.result(), waiting[CATALOGUE_LIST].result()]:
            gate.release(permit)
        permit = waiting[CATALOGUE_SEARCH].result(timeout=2)
        gate.release(permit)
        self.assert_drained(gate)

    def test_a_full_pool_evicts_the_lowest_and_oldest_waiter_first(self):
        gate = shipped_gate(8)
        carts = self.fill(gate, CART)
        listing = self.park(gate, CATALOGUE_LIST)
        # Five slots and two waiters leave no thread after the next search.
        older = self.park(gate, CATALOGUE_SEARCH)
        newer = self.pool.submit(gate.acquire, CATALOGUE_SEARCH)
        self.assertFalse(older.result(timeout=2))
        self.assertFalse(newer.done())
        money = gate.acquire(MONEY)
        self.assertFalse(newer.result(timeout=2))
        self.assertFalse(listing.done())
        for permit in [*carts, money]:
            gate.release(permit)
        gate.release(listing.result(timeout=2))
        self.assert_drained(gate)

    def test_a_cart_never_waits_in_the_last_free_thread(self):
        gate = shipped_gate(6)
        held = self.fill(gate, CATALOGUE_SEARCH) + self.fill(gate, CART)
        held += [gate.acquire(MONEY), gate.acquire(MONEY)]
        self.assertEqual(len(held), 5)
        started = time.monotonic()
        self.assertFalse(gate.acquire(CART))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(gate.snapshot()["rejected"][CART], 1)
        for permit in held:
            gate.release(permit)
        self.assert_drained(gate)

    def test_a_grant_on_the_last_thread_evicts_a_cart_before_a_sign_in(self):
        gate = shipped_gate(6)
        held = self.fill(gate, CATALOGUE_SEARCH) + self.fill(gate, CART)
        self.assertEqual(len(held), 3)
        sign_in = self.park(gate, AUTH)
        cart = self.park(gate, CART)
        money = gate.acquire(MONEY)
        self.assertTrue(money)
        self.assertFalse(cart.result(timeout=2))
        self.assertFalse(sign_in.done())
        for permit in [*held, money]:
            gate.release(permit)
        gate.release(sign_in.result(timeout=2))
        self.assert_drained(gate)

    def test_a_grant_on_the_last_thread_evicts_a_waiting_sign_in(self):
        gate = shipped_gate(6)
        held = self.fill(gate, CATALOGUE_SEARCH) + self.fill(gate, CART)
        held.append(gate.acquire(MONEY))
        self.assertEqual(len(held), 4)
        sign_in = self.park(gate, AUTH)
        money = gate.acquire(MONEY)
        self.assertTrue(money)
        # Five permits: the sixth thread stays free for /health/.
        self.assertFalse(sign_in.result(timeout=2))
        self.assertEqual(metrics.WAITERS._value.get(), 0)
        for permit in [*held, money]:
            gate.release(permit)
        self.assert_drained(gate)

    def test_money_takes_a_waiting_search_thread_at_every_size(self):
        for threads in (4, 5, 6, 8):
            with self.subTest(threads=threads):
                gate = shipped_gate(threads)
                held = self.fill(gate, CATALOGUE_SEARCH)
                held += self.fill(gate, CART)
                waiting = []
                while gate.snapshot()["inflight"] + len(waiting) < threads - 1:
                    waiting.append(self.park(gate, CATALOGUE_SEARCH))
                self.assertTrue(waiting)
                money = gate.acquire(MONEY)
                self.assertTrue(money)
                # The payment's thread came off the oldest search.
                self.assertFalse(waiting[0].result(timeout=2))
                for permit in [*held, money]:
                    gate.release(permit)
                for future in waiting[1:]:
                    permit = future.result(timeout=2)
                    if permit:
                        gate.release(permit)
                self.assertTrue(
                    wait_until(lambda g=gate: g.snapshot()["inflight"] == 0)
                )
                self.assert_drained(gate)

    def test_an_idle_small_pool_serves_one_search_that_holds_nobody_back(self):
        for threads in (2, 3):
            for cls in (CATALOGUE_LIST, CART, AUTH, MONEY):
                with self.subTest(threads=threads, cls=cls):
                    gate = shipped_gate(threads)
                    search = gate.acquire(CATALOGUE_SEARCH)
                    self.assertTrue(search)
                    other = gate.acquire(cls)
                    self.assertTrue(other)
                    gate.release(search)
                    gate.release(other)
                    self.assert_drained(gate)

    def test_money_runs_beside_a_search_and_a_cart_on_three_threads(self):
        gate = shipped_gate(3)
        held = [gate.acquire(cls) for cls in (CATALOGUE_SEARCH, CART, MONEY)]
        self.assertTrue(all(held))
        for permit in held:
            gate.release(permit)
        self.assert_drained(gate)

    def test_a_small_pool_running_a_cart_turns_search_away(self):
        for threads in (2, 3):
            with self.subTest(threads=threads):
                gate = shipped_gate(threads, search_wait_seconds=0.01)
                cart = gate.acquire(CART)
                self.assertFalse(gate.acquire(CATALOGUE_SEARCH))
                gate.release(cart)
                self.assert_drained(gate)

    def test_the_search_wait_is_bounded_and_zero_turns_only_it_off(self):
        for wait in (0.05, 0):
            with self.subTest(wait=wait):
                gate = shipped_gate(4, search_wait_seconds=wait)
                held = gate.acquire(CATALOGUE_SEARCH)
                started = time.monotonic()
                self.assertFalse(gate.acquire(CATALOGUE_SEARCH))
                self.assertGreaterEqual(time.monotonic() - started, wait)
                self.assertLess(time.monotonic() - started, 2)
                other = gate.acquire(CART)
                cart = self.park(gate, CART)
                gate.release(other)
                permit = cart.result(timeout=2)
                self.assertTrue(permit)
                gate.release(held)
                gate.release(permit)
                self.assert_drained(gate)

    def test_a_search_wait_does_not_shrink_the_limit(self):
        gate = shipped_gate(4, adjust_every=1, target_queue_ms=0, minimum=2)
        running = gate.acquire(CATALOGUE_SEARCH)
        parked = self.park(gate, CATALOGUE_SEARCH)
        gate.release(running)
        permit = parked.result(timeout=2)
        self.assertEqual(gate.snapshot()["queue_delay_ms"], 0)
        gate.release(permit)

    def test_a_search_wait_is_not_measured_as_service_time(self):
        gate = shipped_gate(4)
        running = gate.acquire(CATALOGUE_SEARCH)
        middleware = AdmissionControlMiddleware(
            lambda request: HttpResponse("ok"), controller=gate
        )
        served = self.pool.submit(middleware, RequestFactory().get(SEARCH_PATH))
        self.assertTrue(wait_until(lambda: gate.snapshot()["waiters"] == 1))
        time.sleep(0.3)
        gate.release(running)
        self.assertEqual(served.result(timeout=2).status_code, 200)
        self.assertLess(gate.snapshot()["latency_ms"], 150)


class StormTests(SimpleTestCase):
    """Real threads, one per gunicorn thread, under a search flood."""

    def test_no_money_refusal_lost_wakeup_or_leak(self):
        flood = [CATALOGUE_SEARCH] * 6 + [CATALOGUE_LIST, ADMIN, CART, MONEY]
        for threads in (2, 3, 4, 5, 6, 8):
            with self.subTest(threads=threads):
                refused = self.run_storm(threads, flood)
                # A two-thread worker has no thread a payment may wait in.
                if threads > 2:
                    self.assertNotIn(MONEY, refused)

    def test_a_search_flood_never_refuses_a_cart(self):
        for threads in (2, 3, 4, 5, 6, 8):
            with self.subTest(threads=threads):
                flood = [CATALOGUE_SEARCH] * 6 + [CART]
                self.assertEqual(self.run_storm(threads, flood), [])

    def run_storm(self, threads, flood):
        gate = shipped_gate(threads, wait_seconds=0.002, search_wait_seconds=0.002)
        # One shopper at a time per lane, the other threads flood.
        lanes = {CART: threading.Lock(), MONEY: threading.Lock()}
        refused = []

        def request(seed):
            cls = random.Random(seed).choice(flood)
            lane = lanes.get(cls)
            if lane and not lane.acquire(blocking=False):
                cls, lane = CATALOGUE_SEARCH, None
            try:
                permit = gate.acquire(cls)
                if permit:
                    time.sleep(0.0005)
                    gate.release(permit)
                elif lane:
                    refused.append(cls)
            finally:
                if lane:
                    lane.release()

        with ThreadPoolExecutor(max_workers=threads) as pool:
            list(pool.map(request, range(1500), timeout=60))
        snapshot = gate.snapshot()
        self.assertEqual((snapshot["inflight"], snapshot["waiters"]), (0, 0))
        self.assertEqual(set(snapshot["by_class"].values()), {0})
        for cls in CLASSES:
            self.assertEqual(snapshot["admitted"][cls], snapshot["completed"][cls])
        return refused


class SettingsTests(SimpleTestCase):
    def boot(self, **env):
        backend = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import django; django.setup(); "
                "from common.admission import get_admission_controller as get; "
                "g = get(); "
                "print(g.global_limit, g.reserved, "
                "g.class_limits['catalogue_search'], g.class_limits['cart'], "
                "g.minimum, g.search_wait_seconds)",
            ],
            cwd=backend,
            env=isolated_env(
                ADMISSION_ENABLED="true",
                ADMISSION_CPU_CORES="2",
                DJANGO_SETTINGS_MODULE="config.settings",
                **env,
            ),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split()

    def test_budgets_follow_the_thread_count(self):
        for threads, (slots, reserved, search, _, cart) in SHIPPED.items():
            with self.subTest(threads=threads):
                booted = self.boot(GUNICORN_THREADS=str(threads))
                self.assertEqual(
                    [int(value) for value in booted[:4]],
                    [slots, reserved, search, cart],
                )

    def test_a_shrunk_limit_keeps_a_slot_for_payment_staff_cart_and_search(self):
        self.assertEqual(self.boot(GUNICORN_THREADS="8")[4], "4")

    def test_the_search_wait_override(self):
        cases = (({}, "0.25"), ({"ADMISSION_SEARCH_WAIT_MS": "0"}, "0.0"),
                 ({"ADMISSION_SEARCH_WAIT_MS": "900"}, "0.6"),
                 ({"ADMISSION_SEARCH_WAIT_MS": "-1"}, "0.0"))  # fmt: skip
        for env, expected in cases:
            with self.subTest(env=env):
                self.assertEqual(self.boot(**env)[5], expected)


@override_settings(
    ADMISSION_ENABLED=True,
    ADMISSION_MIN_SLOTS=2,
    ADMISSION_INITIAL_SLOTS=3,
    ADMISSION_MAX_SLOTS=3,
    ADMISSION_RESERVED_SLOTS=1,
    ADMISSION_SEARCH_WAIT_MS=600,
)
@skipUnless(connection.vendor == "postgresql", "needs a real table lock")
class ConcurrentSearchTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        reset_admission_controller()
        self.addCleanup(reset_admission_controller)
        for name in ("Oud Noir", "Rose Water"):
            Product.objects.create(name=name, price=Decimal("10.00"), stock=1, size=50)

    def test_a_cart_is_served_and_a_second_search_waits_for_a_held_search(self):
        statuses = {}

        def get(key, path):
            try:
                statuses[key] = Client().get(path).status_code
            finally:
                connection.close()

        first, second, cart = (
            threading.Thread(target=get, args=args)
            for args in (
                ("oud", "/api/v1/store/products/?search=oud"),
                ("rose", "/api/v1/store/products/?search=rose"),
                ("cart", CART_PATH),
            )
        )
        gate = get_admission_controller()
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("LOCK TABLE products_products IN ACCESS EXCLUSIVE MODE")
            first.start()
            self.assertTrue(wait_until(lambda: gate.snapshot()["inflight"] == 1))
            cart.start()
            cart.join(5)
            self.assertEqual(statuses, {"cart": 200})
            second.start()
            self.assertTrue(
                wait_until(
                    lambda: gate.snapshot()["waiters"] == 1 or "rose" in statuses
                )
            )
        first.join(10)
        second.join(10)
        self.assertEqual(statuses, {"cart": 200, "oud": 200, "rose": 200})

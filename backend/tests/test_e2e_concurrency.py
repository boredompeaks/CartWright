import threading
import time
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from common.testing import ApiTestCase
from orders.models import Order, OrderItem
from products.models import StockReservation
from products.models import products as Product


@tag("e2e")
class OversellRaceTests(TransactionTestCase):
    """Two real connections contend for the last unit at reservation time.

    ``TransactionTestCase`` is required: a ``TestCase`` would put both workers
    in the same transaction, so neither could observe the other's committed
    hold. PostgreSQL is the engine with row locks; SQLite is skipped rather
    than pretending its table-lock errors are a reservation outcome.
    """

    def setUp(self):
        cache.clear()
        self.product = Product.objects.create(
            name="Contended Rose",
            description="The last unit two buyers want.",
            price=Decimal("100.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        self.clients = {}
        for name in ("alice", "bob"):
            user = User.objects.create_user(
                username=name,
                email=f"{name}@example.com",
                password="S3cure-Passphrase!",
            )
            cart = Cart.objects.create(user=user)
            CartItem.objects.create(cart=cart, product=self.product, quantity=1)
            client = APIClient()
            client.force_authenticate(user=user)
            self.clients[name] = client

    def _checkout(self, client):
        return client.post(
            "/api/orders/checkout/",
            {
                "full_name": "Race Buyer",
                "phone": "9876543210",
                "address": "12 Rose Lane",
                "city": "Mumbai",
                "state": "Maharashtra",
                "pincode": "400001",
            },
            format="json",
        )

    def test_last_unit_contended_checkouts_have_exactly_one_winner(self):
        if not connection.features.has_select_for_update:
            self.skipTest("requires row-level locking to prove reservation contention")

        barrier = threading.Barrier(2)
        results = {}
        results_lock = threading.Lock()

        def attempt(name, client):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                response = self._checkout(client)
                entry = (response.status_code, dict(response.data))
            except Exception as exc:
                entry = ("error", repr(exc))
            finally:
                close_old_connections()
            with results_lock:
                results[name] = entry

        threads = [
            threading.Thread(target=attempt, args=(name, client))
            for name, client in self.clients.items()
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrent checkout thread hung",
        )

        statuses = {name: entry[0] for name, entry in results.items()}
        self.assertEqual(set(statuses.values()), {201, 409}, results)
        winner = next(name for name, code in statuses.items() if code == 201)
        loser = next(name for name, code in statuses.items() if code == 409)
        self.assertEqual(
            results[loser][1]["error"],
            "An item is no longer available in the requested quantity",
        )
        self.assertNotIn("id", results[loser][1])

        order = Order.objects.get()
        self.assertEqual(order.user.username, winner)
        self.assertFalse(Order.objects.filter(user__username=loser).exists())

        holds = StockReservation.objects.filter(status=StockReservation.Status.ACTIVE)
        self.assertEqual(holds.count(), 1)
        hold = holds.get()
        self.assertEqual(hold.order_id, order.id)
        self.assertEqual(hold.quantity, 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 1)

        # The refused checkout never became an order, so it cannot reach the
        # payment endpoint; the expiry sweep still returns the winner's unit.
        StockReservation.objects.filter(pk=hold.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        call_command("expire_reservations", verbosity=0)
        expired = order.stock_reservations.get()
        self.assertEqual(expired.status, StockReservation.Status.EXPIRED)
        self.product.refresh_from_db()
        self.assertEqual(self.product.available_to_sell(), 1)
        self.assertEqual(self.product.stock, 1)


@tag("e2e")
class CaptureCartLockOrderTests(TransactionTestCase):
    """Capture must take the cart before the product, like checkout does.

    The interleaving is forced, not left to timing: the test holds the cart,
    lets the capture connection reach its lock waits, and then takes the
    product lock without blocking. The old product-then-cart order would
    already hold that product and fail this assertion.
    """

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="capture-cart-lock",
            email="capture-cart-lock@example.com",
            password="S3cure-Passphrase!",
        )
        self.product = Product.objects.create(
            name="Capture Lock Rose",
            description="One unit with a cart waiting behind it.",
            price=Decimal("100.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        self.order = Order.objects.create(
            user=self.user,
            full_name="Capture Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("100.00"),
            razorpay_order_id="order_CARTLOCK",
        )
        OrderItem.objects.create(
            order=self.order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
            subtotal=self.product.price,
        )
        StockReservation.objects.create(
            product=self.product,
            order=self.order,
            owner=self.user,
            quantity=1,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.cart = Cart.objects.create(user=self.user, order=self.order)

    def test_capture_waits_for_the_cart_before_locking_products(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL lock wait introspection")

        result = {}
        started = threading.Event()

        def verify():
            client = APIClient()
            client.force_authenticate(user=self.user)
            try:
                started.set()
                result["response"] = client.post(
                    "/api/orders/payment/verify/",
                    {
                        "order_id": self.order.id,
                        "razorpay_order_id": "order_CARTLOCK",
                        "razorpay_payment_id": "pay_CARTLOCK",
                        "razorpay_signature": "sig",
                    },
                    format="json",
                )
            except Exception as exc:
                result["error"] = exc
            finally:
                connection.close()

        with mock.patch("orders.views.razorpay.Client") as client_class:
            client_class.return_value.utility.verify_payment_signature.return_value = (
                None
            )
            thread = threading.Thread(target=verify)
            try:
                with transaction.atomic():
                    Cart.objects.select_for_update().get(pk=self.cart.pk)
                    thread.start()
                    self.assertTrue(started.wait(timeout=5))
                    time.sleep(1)
                    # Capture must be blocked on the cart it needs before
                    # the product, so the product lock is still available.
                    Product.objects.select_for_update(nowait=True).get(
                        pk=self.product.pk
                    )
            finally:
                if thread.ident is not None:
                    thread.join(timeout=15)

        self.assertFalse(thread.is_alive(), "the capture thread hung")
        self.assertNotIn("error", result)
        self.assertEqual(result["response"].status_code, 200, result["response"].data)


@tag("e2e")
class CouponRaceTests(ApiTestCase):
    def test_single_use_coupon_incremented_exactly_once(self):
        coupon = self.make_coupon(code="ONCE", discount_value="50", usage_limit=1)
        product = self.make_product(price="200.00", stock=5)
        clients = {}
        for name in ("alice", "bob"):
            self.make_user(name)
            clients[name] = self.fresh_client()
            self.api_login(name, client=clients[name])
            self.seed_session_cart([(product, 1)], client=clients[name])

        first = clients["alice"].post(
            "/api/orders/checkout/",
            self.checkout_payload(coupon_code="ONCE"),
            format="json",
        )
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data["total_amount"], "100.00")

        second = clients["bob"].post(
            "/api/orders/checkout/",
            self.checkout_payload(coupon_code="ONCE"),
            format="json",
        )
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(
            second.data["error"], "This coupon has reached its usage limit"
        )
        self.assertNotIn("id", second.data)
        self.assertFalse(Order.objects.filter(user__username="bob").exists())

        client_mock = self.razorpay_mock()
        client_mock.order.create.return_value = {"id": "order_CPN1"}
        intent = clients["alice"].post(
            "/api/orders/payment/", {"order_id": first.data["id"]}, format="json"
        )
        self.assertEqual(intent.status_code, 200, intent.data)

        verified = clients["alice"].post(
            "/api/orders/payment/verify/",
            {
                "order_id": first.data["id"],
                "razorpay_order_id": "order_CPN1",
                "razorpay_payment_id": "pay_CPN1",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 1)
        order = Order.objects.get(id=first.data["id"])
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.discount_amount, Decimal("100.00"))
        self.assertEqual(order.total_amount, Decimal("100.00"))
        product.refresh_from_db()
        self.assertEqual(product.stock, 4)


@tag("e2e")
class PaginationStabilityTests(ApiTestCase):
    def test_pages_partition_the_catalog_stably_across_repeated_requests(self):
        # Enough rows to cross a page boundary; derived from the configured page size so a page-size change cannot quietly stop crossing it.
        page_size = settings.PRODUCTS_PAGE_SIZE
        names = [f"Cartwright {i}" for i in range(1, 2 * page_size + 1)]
        for name in names:
            self.make_product(name=name)
        Product.objects.update(
            created_at=timezone.make_aware(timezone.datetime(2026, 1, 1, 12, 0, 0))
        )

        all_ids = []
        page = 1
        pages_walked = 0
        while True:
            res = self.client.get("/api/products/", {"page": page})
            self.assertEqual(res.status_code, 200, res.data)
            self.assertTrue(res.data["results"], f"page {page} came back empty")
            all_ids.extend(row["id"] for row in res.data["results"])
            pages_walked += 1
            if not res.data["next_page"]:
                break
            page += 1

        # The walk really did cross a page boundary, or the rest of this test
        # is asserting that one page is returned intact.
        self.assertGreater(pages_walked, 1, "the catalogue fit on a single page")

        # Measured against the rows this test created, not a literal id range: a sequence is not transactional, so PostgreSQL does not start at pk 1.
        self.assertEqual(
            sorted(all_ids),
            sorted(Product.objects.values_list("id", flat=True)),
        )

        repeat = []
        page = 1
        while True:
            res = self.client.get("/api/products/", {"page": page})
            repeat.extend(row["id"] for row in res.data["results"])
            if not res.data["next_page"]:
                break
            page += 1
        self.assertEqual(repeat, all_ids)

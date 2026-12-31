import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import razorpay
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from common.money import to_minor_units
from common.testing import ApiTestCase
from orders.models import Order, OrderItem
from products.models import Product, ProductVariant, StockMovement, StockReservation


def _captured_payment_fetch(payment_id, timeout=None):
    """A captured provider payment bound to the order its id names.

    Fixtures name payments ``pay_<suffix>``/``pay_order_<suffix>`` for gateway
    orders ``order_<suffix>``; both spellings resolve here.
    """
    suffix = payment_id.removeprefix("pay_")
    gateway_order_id = suffix if suffix.startswith("order_") else f"order_{suffix}"
    order = Order.objects.get(razorpay_order_id=gateway_order_id)
    return {
        "id": payment_id,
        "order_id": gateway_order_id,
        "amount": to_minor_units(order.total_amount, order.currency),
        "currency": order.currency,
        "status": "captured",
    }


@tag("e2e")
class OversellRaceTests(ApiTestCase):
    """The oversell outcome, pinned in request order.

    Both verifies run on one connection, one after the other, so this is the
    ordered backstop: it cannot show that a row lock, rather than the order of
    the calls, produced the outcome. ``CaptureRaceTests`` below starts the same
    two verifies at once on two connections and asserts the same committed
    rows; that class is the contention proof.

    Reservation-time ATS now refuses soft overbooking at checkout, so the
    capture-time oversell is recreated by lapsing bob's hold and dropping
    on-hand stock to alice's unit before either verify runs.
    """

    def test_oversell_allows_exactly_one_successful_verify(self):
        product = self.make_product(price="100.00", stock=2)
        clients = {}
        for name in ("alice", "bob"):
            self.make_user(name)
            clients[name] = self.fresh_client()
            self.api_login(name, client=clients[name])
            self.seed_session_cart([(product, 1)], client=clients[name])

        order_ids = {}
        for name, client in clients.items():
            res = client.post(
                "/api/v1/store/orders/checkout/",
                self.checkout_payload(),
                format="json",
                HTTP_IDEMPOTENCY_KEY=f"oversell-race-{name}",
            )
            self.assertEqual(res.status_code, 201, res.data)
            order_ids[name] = res.data["id"]
        self.assertEqual(Order.objects.count(), 2)

        StockReservation.objects.filter(order_id=order_ids["bob"]).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)

        client_mock = self.razorpay_mock()
        client_mock.order.create.side_effect = [
            {"id": "order_RACE1"},
            {"id": "order_RACE2"},
        ]
        for name, client in clients.items():
            res = client.post(
                "/api/v1/store/orders/payment/",
                {"order_id": order_ids[name]},
                format="json",
            )
            self.assertEqual(res.status_code, 200, res.data)

        first = clients["alice"].post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order_ids["alice"],
                "razorpay_order_id": "order_RACE1",
                "razorpay_payment_id": "pay_RACE1",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(first.status_code, 200, first.data)

        second = clients["bob"].post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order_ids["bob"],
                "razorpay_order_id": "order_RACE2",
                "razorpay_payment_id": "pay_RACE2",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(second.status_code, 409, second.data)
        self.assertEqual(
            second.data["error"],
            "An item is no longer available in the requested quantity",
        )

        statuses = {
            row["id"]: row["status"] for row in Order.objects.values("id", "status")
        }
        self.assertEqual(statuses[order_ids["alice"]], "confirmed")
        self.assertEqual(statuses[order_ids["bob"]], "pending")
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 0)
        self.assertEqual(product.stock, 1)

        alice_hold = Order.objects.get(id=order_ids["alice"]).stock_reservations.get()
        bob_hold = Order.objects.get(id=order_ids["bob"]).stock_reservations.get()
        self.assertEqual(alice_hold.status, StockReservation.Status.CONVERTED)
        self.assertEqual(alice_hold.quantity, 1)
        self.assertEqual(bob_hold.status, StockReservation.Status.RELEASED)
        self.assertEqual(bob_hold.quantity, 1)
        self.assertEqual(
            StockReservation.objects.filter(
                status=StockReservation.Status.ACTIVE
            ).count(),
            0,
        )


@tag("e2e")
class ReservationRaceTests(TransactionTestCase):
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
        self.product.variants.create(name="Default", price=Decimal("100.00"), stock=1)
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
            "/api/v1/store/orders/checkout/",
            {
                "full_name": "Race Buyer",
                "phone": "9876543210",
                "address": "12 Rose Lane",
                "city": "Mumbai",
                "state": "Maharashtra",
                "pincode": "400001",
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="reservation-race-checkout",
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
        self.assertEqual(self.product.sellable_stock(), 1)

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
        self.assertEqual(self.product.sellable_stock(), 1)


@tag("e2e")
class CaptureCartLockOrderTests(TransactionTestCase):
    """Kept lock order: checkout Cart -> products id ASC -> coupon; capture
    Order -> products id ASC -> coupon, with no cart row lock on capture.

    Feat removed the capture cart lock because checkout holds the cart row
    and then waits for the coupon, so a capture taking the cart after the
    coupon is the ABBA cycle. The capture instead empties the linked cart
    by a plain scoped delete past its gates, so it can finish while a
    checkout still holds the cart row.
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

    def test_capture_completes_without_waiting_for_the_cart_lock(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL row-lock contention")

        result = {}
        started = threading.Event()

        def verify():
            client = APIClient()
            client.force_authenticate(user=self.user)
            try:
                started.set()
                result["response"] = client.post(
                    "/api/v1/store/orders/payment/verify/",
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

        # task: GH-105 — Client construction moved to the provider adapter;
        # the SDK module is the one mock target both spellings patched before.
        with mock.patch.object(razorpay, "Client") as client_class:
            client_class.return_value.utility.verify_payment_signature.return_value = (
                None
            )
            client_class.return_value.payment.fetch.side_effect = (
                _captured_payment_fetch
            )
            thread = threading.Thread(target=verify)
            finished_while_cart_held = False
            try:
                with transaction.atomic():
                    Cart.objects.select_for_update().get(pk=self.cart.pk)
                    thread.start()
                    self.assertTrue(started.wait(timeout=5))
                    thread.join(timeout=15)
                    finished_while_cart_held = not thread.is_alive()
            finally:
                if thread.ident is not None:
                    thread.join(timeout=15)

        self.assertTrue(
            finished_while_cart_held,
            "capture waited for the cart lock checkout holds; the kept "
            "capture path takes no cart row lock",
        )
        self.assertFalse(thread.is_alive(), "the capture thread hung")
        self.assertNotIn("error", result)
        self.assertEqual(result["response"].status_code, 200, result["response"].data)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 0)
        self.assertEqual(
            self.order.stock_reservations.get().status,
            StockReservation.Status.CONVERTED,
        )

    def test_capture_refused_when_other_live_hold_exhausts_ats(self):
        other_user = User.objects.create_user(
            username="capture-ats-other",
            email="capture-ats-other@example.com",
            password="S3cure-Passphrase!",
        )
        other_order = Order.objects.create(
            user=other_user,
            full_name="Other Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("100.00"),
            razorpay_order_id="order_ATS_OTHER",
        )
        other_hold = StockReservation.objects.create(
            product=self.product,
            order=other_order,
            owner=other_user,
            quantity=1,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timedelta(minutes=5),
        )

        with mock.patch.object(razorpay, "Client") as client_class:
            client_class.return_value.utility.verify_payment_signature.return_value = (
                None
            )
            client_class.return_value.payment.fetch.side_effect = (
                _captured_payment_fetch
            )
            client = APIClient()
            client.force_authenticate(user=self.user)
            res = client.post(
                "/api/v1/store/orders/payment/verify/",
                {
                    "order_id": self.order.id,
                    "razorpay_order_id": "order_CARTLOCK",
                    "razorpay_payment_id": "pay_CARTLOCK",
                    "razorpay_signature": "sig",
                },
                format="json",
            )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["error"],
            "An item is no longer available in the requested quantity",
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 1)
        self.assertEqual(
            self.order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        other_hold.refresh_from_db()
        self.assertEqual(other_hold.status, StockReservation.Status.ACTIVE)


@tag("e2e")
class CaptureRaceTests(TransactionTestCase):
    """Two verify requests, two connections, one last unit: one capture.

    ``OversellRaceTests`` above issues the same two verifies sequentially, so
    its committed rows are the ordered backstop. Here both requests are in
    flight at once on separate connections, behind a barrier, and the
    assertions are on committed rows, so only the row lock both orders contend
    for (the product row re-checked inside ``commit_order_sale``, also read
    under lock by ``verify_payment``) can produce one capture and one refusal.

    ``TransactionTestCase`` is required: a ``TestCase`` wraps every thread in
    one transaction, so neither connection would see the other's commit.
    PostgreSQL is the engine that implements the row lock, so on SQLite the
    two requests run in sequence and the test degrades to the ordered
    backstop (the same shape ``orders.tests.CouponUsageReservationRaceTests``
    documents).
    """

    @staticmethod
    def _checkout_payload():
        return {
            "full_name": "Race Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
        }

    def _buyer(self, username, product):
        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="S3cure-Passphrase!",
        )
        client = APIClient()
        client.force_authenticate(user=user)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=product, quantity=1)
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self._checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"capture-race-{username}",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return client, res.data["id"]

    @staticmethod
    def _verify(client, order_id, gateway_id):
        return client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order_id,
                "razorpay_order_id": gateway_id,
                "razorpay_payment_id": f"pay_{gateway_id}",
                "razorpay_signature": "sig",
            },
            format="json",
        )

    def _race(self, buyers, gateway_ids):
        """Issue every verify at once; return (status_code, body) per buyer."""
        attempts = [
            (client, order_id, gateway_id)
            for (client, order_id), gateway_id in zip(buyers, gateway_ids, strict=True)
        ]
        if connection.vendor != "postgresql":
            return [
                (response.status_code, dict(response.data))
                for response in (self._verify(*attempt) for attempt in attempts)
            ]

        barrier = threading.Barrier(len(attempts))
        results = {}
        results_lock = threading.Lock()

        def attempt(index, client, order_id, gateway_id):
            try:
                close_old_connections()
                barrier.wait(timeout=10)
                response = self._verify(client, order_id, gateway_id)
                entry = (response.status_code, dict(response.data))
            except Exception as exc:  # recorded, then asserted as a failure
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with results_lock:
                results[index] = entry

        threads = [
            threading.Thread(target=attempt, args=(index, *payload))
            for index, payload in enumerate(attempts)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrent verify thread hung",
        )
        return [results[index] for index in range(len(attempts))]

    def test_two_concurrent_verifies_capture_the_last_unit_exactly_once(self):
        product = Product.objects.create(
            name="Race Rose",
            description="A fragrance raced by two payments.",
            price=Decimal("500.00"),
            size=50,
            stock=2,
            category="Floral",
        )
        product.variants.create(name="Default", price=Decimal("500.00"), stock=2)
        buyers = [
            self._buyer("capture-race-a", product),
            self._buyer("capture-race-b", product),
        ]
        gateway_ids = ["order_CAPTURE_A", "order_CAPTURE_B"]
        # Reservation-time ATS refuses soft overbooking at checkout, so the
        # capture race is recreated by lapsing bob's hold and dropping
        # on-hand stock to alice's unit; the locked ATS re-check in the
        # sale writer is the backstop that lets exactly one verify win.
        self.assertEqual(Order.objects.count(), 2)
        StockReservation.objects.filter(order_id=buyers[1][1]).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        ProductVariant.objects.filter(product=product).update(stock=1)

        with mock.patch.object(razorpay, "Client") as client_cls:
            gateway = client_cls.return_value
            gateway.order.create.side_effect = [
                {"id": gateway_id} for gateway_id in gateway_ids
            ]
            gateway.utility.verify_payment_signature.return_value = None
            gateway.payment.fetch.side_effect = _captured_payment_fetch

            for (client, order_id), gateway_id in zip(buyers, gateway_ids, strict=True):
                intent = client.post(
                    "/api/v1/store/orders/payment/",
                    {"order_id": order_id},
                    format="json",
                )
                self.assertEqual(intent.status_code, 200, intent.data)
                self.assertEqual(intent.data["razorpay_order_id"], gateway_id)

            results = self._race(buyers, gateway_ids)

        self.assertEqual(
            sorted(result[0] for result in results),
            [200, 409],
            f"two concurrent verifies did not produce one capture and one "
            f"refusal: {results}",
        )
        refusal = next(result[1] for result in results if result[0] == 409)
        self.assertEqual(
            refusal["error"],
            "An item is no longer available in the requested quantity",
        )

        winner_index = next(
            index for index, result in enumerate(results) if result[0] == 200
        )
        loser_index = 1 - winner_index
        winner = Order.objects.get(id=buyers[winner_index][1])
        loser = Order.objects.get(id=buyers[loser_index][1])
        self.assertEqual(winner.status, "confirmed")
        self.assertEqual(winner.payment_status, "captured")
        self.assertEqual(loser.status, "pending")
        # #86: the loser's confirmed capture binds held-for-refund instead
        # of the pre-#86 pending/unbound shape; still no sale for the loser.
        self.assertEqual(loser.payment_status, "captured")
        self.assertEqual(loser.razorpay_payment_id, f"pay_{gateway_ids[loser_index]}")
        self.assertIsNotNone(loser.paid_at)
        self.assertEqual(
            winner.stock_reservations.get().status,
            StockReservation.Status.CONVERTED,
        )
        self.assertEqual(
            loser.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        self.assertEqual(
            StockReservation.objects.filter(
                status=StockReservation.Status.ACTIVE
            ).count(),
            0,
        )

        self.assertEqual(product.variants.get().stock, 0)
        sale_movements = StockMovement.objects.filter(reason=StockMovement.Reason.SALE)
        self.assertEqual(
            sale_movements.count(),
            1,
            "one capture wrote more than one SALE stock movement",
        )
        self.assertEqual(sale_movements.get().stock_after, 0)


@tag("e2e")
class CouponRaceTests(ApiTestCase):
    """The single-use coupon outcome, pinned in request order.

    The contention proof for the coupon usage slot is
    ``orders.tests.CouponUsageReservationRaceTests`` (two connections, a
    barrier); this test keeps the ordered refusal and its committed rows.
    """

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
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="ONCE"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-race-alice",
        )
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data["total_amount"], "100.00")

        second = clients["bob"].post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="ONCE"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="coupon-race-bob",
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
            "/api/v1/store/orders/payment/",
            {"order_id": first.data["id"]},
            format="json",
        )
        self.assertEqual(intent.status_code, 200, intent.data)

        verified = clients["alice"].post(
            "/api/v1/store/orders/payment/verify/",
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
        self.assertEqual(product.variants.get().stock, 4)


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
            res = self.client.get("/api/v1/store/products/", {"page": page})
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
            res = self.client.get("/api/v1/store/products/", {"page": page})
            repeat.extend(row["id"] for row in res.data["results"])
            if not res.data["next_page"]:
                break
            page += 1
        self.assertEqual(repeat, all_ids)

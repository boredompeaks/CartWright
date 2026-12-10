import threading
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from common.testing import ApiTestCase
from orders.models import Order
from products.models import StockMovement, StockReservation
from products.models import products as Product


@tag("e2e")
class OversellRaceTests(ApiTestCase):
    """The oversell outcome, pinned in request order.

    Both verifies run on one connection, one after the other, so this is the
    ordered backstop: it cannot show that a row lock, rather than the order of
    the calls, produced the outcome. ``CaptureRaceTests`` below starts the same
    two verifies at once on two connections and asserts the same committed
    rows; that class is the contention proof.
    """

    def test_oversell_allows_exactly_one_successful_verify(self):
        product = self.make_product(price="100.00", stock=1)
        clients = {}
        for name in ("alice", "bob"):
            self.make_user(name)
            clients[name] = self.fresh_client()
            self.api_login(name, client=clients[name])
            self.seed_session_cart([(product, 1)], client=clients[name])

        # The checkout dedup guard collapses only same-user identical resubmissions; the oversell decision deliberately stays at verify_payment, where one row-locked verify wins.
        order_ids = {}
        for name, client in clients.items():
            res = client.post(
                "/api/orders/checkout/", self.checkout_payload(), format="json"
            )
            self.assertEqual(res.status_code, 201, res.data)
            order_ids[name] = res.data["id"]
        self.assertEqual(Order.objects.count(), 2)

        client_mock = self.razorpay_mock()
        client_mock.order.create.side_effect = [
            {"id": "order_RACE1"},
            {"id": "order_RACE2"},
        ]
        for name, client in clients.items():
            res = client.post(
                "/api/orders/payment/", {"order_id": order_ids[name]}, format="json"
            )
            self.assertEqual(res.status_code, 200, res.data)

        first = clients["alice"].post(
            "/api/orders/payment/verify/",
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
            "/api/orders/payment/verify/",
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
        self.assertEqual(product.stock, 0)

        # The same race through the reservation lens: both checkouts hold the last unit (soft overbooking by design); the loser's hold is released by the 409 backstop.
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
            "/api/orders/checkout/", self._checkout_payload(), format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        return client, res.data["id"]

    @staticmethod
    def _verify(client, order_id, gateway_id):
        return client.post(
            "/api/orders/payment/verify/",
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
            for (client, order_id), gateway_id in zip(buyers, gateway_ids)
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
            stock=1,
            category="Floral",
        )
        buyers = [
            self._buyer("capture-race-a", product),
            self._buyer("capture-race-b", product),
        ]
        gateway_ids = ["order_CAPTURE_A", "order_CAPTURE_B"]
        # Both checkouts hold the last unit: soft overbooking by design, the
        # capture's locked stock re-check is the backstop.
        self.assertEqual(Order.objects.count(), 2)

        with mock.patch("orders.views.payment.razorpay.Client") as client_cls:
            gateway = client_cls.return_value
            gateway.order.create.side_effect = [
                {"id": gateway_id} for gateway_id in gateway_ids
            ]
            gateway.utility.verify_payment_signature.return_value = None

            for (client, order_id), gateway_id in zip(buyers, gateway_ids):
                intent = client.post(
                    "/api/orders/payment/", {"order_id": order_id}, format="json"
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
        self.assertEqual(loser.payment_status, "pending")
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

        product.refresh_from_db()
        self.assertEqual(product.stock, 0)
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

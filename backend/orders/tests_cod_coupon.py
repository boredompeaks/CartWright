"""wt38 (#236): a COD coupon hold is durable for the order's lifecycle.

Invariant: committed uses + live reservations <= usage_limit at all times.
A ``cod_pending`` order holds its slot until it collects (committed), is
cancelled, or is refused (``cod_refused``) -- the 900s stock-reservation TTL
must not free a COD slot whose cash lands days later. Prepaid holds keep
their TTL semantics byte-identically (pinned below against the COD rule).
"""

import threading
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from common.roles import ROLE_SUPPORT
from common.testing import ApiTestCase
from orders.inventory import (
    coupon_capture_available,
    coupon_committed_uses,
    valid_coupon_hold_count,
)
from orders.models import Coupon, Order, OrderItem
from products.models import Product
from shipping.lifecycle import append_carrier_scan
from shipping.models import Shipment
from shipping.provider import CarrierScan

LIMIT_ERROR = "This coupon has reached its usage limit"


def _age_past_ttl(order):
    Order.objects.filter(pk=order.pk).update(
        created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
    )


@override_settings(COD_ENABLED=True)
@tag("orders")
class CodCouponDurableHoldTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.seed_session_cart([(self.product, 1)])

    def _staff_client(self):
        staff = User.objects.create_user(
            "cod-coupon-supp",
            "cod-coupon-supp@example.com",
            "S3cure-Passphrase!",
            is_staff=True,
        )
        staff.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(staff)
        return client

    def _separate_buyer(self, username):
        user = self.make_user(username)
        client = self.fresh_client()
        self.api_login(username, client=client)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=self.product, quantity=1)
        return user, client

    def test_second_cod_checkout_after_hold_lapse_is_refused(self):
        coupon = self.make_coupon(code="CODONCE", usage_limit=1)
        first = self.checkout(payment_method="cod", coupon_code="CODONCE")
        self.assertEqual(first.status_code, 201, first.data)
        order = Order.objects.get(id=first.data["id"])
        self.assertEqual(order.payment_status, "cod_pending")
        coupon.refresh_from_db()
        # Admission is a durable hold, not a committed use yet.
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(valid_coupon_hold_count(coupon), 1)

        _age_past_ttl(order)
        # The TLA trace step: the TTL lapsed, the order did not.
        self.assertEqual(valid_coupon_hold_count(coupon), 1)

        self.seed_session_cart([(self.product, 1)])
        second = self.checkout(payment_method="cod", coupon_code="CODONCE")
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(second.data["error"], LIMIT_ERROR)
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 1)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)

    def test_durable_cod_hold_blocks_a_prepaid_checkout(self):
        coupon = self.make_coupon(code="CODBLOCK", usage_limit=1)
        first = self.checkout(payment_method="cod", coupon_code="CODBLOCK")
        self.assertEqual(first.status_code, 201, first.data)
        _age_past_ttl(Order.objects.get(id=first.data["id"]))

        _buyer, client = self._separate_buyer("prepaid-blocked")
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="CODBLOCK"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="cod-block-prepaid-checkout",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], LIMIT_ERROR)
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 1)

    def test_cancel_releases_the_durable_cod_hold(self):
        coupon = self.make_coupon(code="CODCANC", usage_limit=1)
        first = self.checkout(payment_method="cod", coupon_code="CODCANC")
        self.assertEqual(first.status_code, 201, first.data)
        _age_past_ttl(Order.objects.get(id=first.data["id"]))

        cancel = self._staff_client().post(
            f"/api/v1/admin/orders/{first.data['id']}/cancel/"
        )
        self.assertEqual(cancel.status_code, 200, cancel.data)
        self.assertEqual(valid_coupon_hold_count(coupon), 0)

        self.seed_session_cart([(self.product, 1)])
        second = self.checkout(payment_method="cod", coupon_code="CODCANC")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertNotEqual(second.data["id"], first.data["id"])
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(valid_coupon_hold_count(coupon), 1)

    def test_rto_refusal_releases_the_durable_cod_hold(self):
        coupon = self.make_coupon(code="CODRTO", usage_limit=1)
        first = self.checkout(payment_method="cod", coupon_code="CODRTO")
        self.assertEqual(first.status_code, 201, first.data)
        order = Order.objects.get(id=first.data["id"])
        shipment = Shipment.objects.create(
            order=order,
            tracking_number="COD-COUPON-RTO",
            carrier="Fake",
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(valid_coupon_hold_count(coupon), 0)

        _age_past_ttl(order)
        self.seed_session_cart([(self.product, 1)])
        second = self.checkout(payment_method="cod", coupon_code="CODRTO")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertNotEqual(second.data["id"], first.data["id"])

    def test_limit_two_interleaved_collections_keep_the_invariant(self):
        coupon = self.make_coupon(code="CODTWO2", usage_limit=2)
        order_ids = []
        for username in ("cod-two-a", "cod-two-b"):
            _user, client = self._separate_buyer(username)
            res = client.post(
                "/api/v1/store/orders/checkout/",
                self.checkout_payload(coupon_code="CODTWO2", payment_method="cod"),
                format="json",
                HTTP_IDEMPOTENCY_KEY=f"cod-two-{username}-checkout",
            )
            self.assertEqual(res.status_code, 201, res.data)
            order_ids.append(res.data["id"])
        for order_id in order_ids:
            _age_past_ttl(Order.objects.get(id=order_id))
        self.assertEqual(valid_coupon_hold_count(coupon), 2)

        _buyer, third_client = self._separate_buyer("cod-two-c")
        refused = third_client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="CODTWO2", payment_method="cod"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="cod-two-third-checkout",
        )
        self.assertEqual(refused.status_code, 400, refused.data)

        def deliver(order_id, tracking):
            order = Order.objects.get(id=order_id)
            shipment = Shipment.objects.create(
                order=order,
                tracking_number=tracking,
                carrier="Fake",
                status=Shipment.Status.IN_TRANSIT,
                cod_amount=order.total_amount,
            )
            append_carrier_scan(shipment, CarrierScan(status="delivered"))

        deliver(order_ids[0], "COD-TWO-1")
        coupon.refresh_from_db()
        # First collection commits one use; the second hold still occupies
        # the other slot (the collected order is not also a hold).
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(valid_coupon_hold_count(coupon), 1)
        refused = third_client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="CODTWO2", payment_method="cod"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="cod-two-third-checkout",
        )
        self.assertEqual(refused.status_code, 400, refused.data)

        deliver(order_ids[1], "COD-TWO-2")
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 2)
        self.assertEqual(valid_coupon_hold_count(coupon), 0)
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 2)

    def test_cart_and_preview_refuse_coupon_held_by_aged_cod_order(self):
        """Devin delta2: while an aged COD hold takes the last slot, the
        cart-apply and preview surfaces give the same uniform refusal
        checkout would -- not a successful apply that later 400s."""
        self.make_coupon(code="CODCART1", usage_limit=1)
        first = self.checkout(payment_method="cod", coupon_code="CODCART1")
        self.assertEqual(first.status_code, 201, first.data)
        _age_past_ttl(Order.objects.get(id=first.data["id"]))

        _buyer, client = self._separate_buyer("cart-blocked")
        apply_res = client.post(
            "/api/v1/store/cart/coupon/", {"code": "CODCART1"}, format="json"
        )
        self.assertEqual(apply_res.status_code, 400, apply_res.data)
        self.assertEqual(apply_res.data["error"], "Invalid coupon code")
        preview_res = client.post(
            "/api/v1/store/orders/apply-coupon/", {"code": "CODCART1"}, format="json"
        )
        self.assertEqual(preview_res.status_code, 400, preview_res.data)
        self.assertEqual(preview_res.data["error"], "Invalid coupon code")
        self.assertIsNone(Cart.objects.get(user=_buyer).coupon_id)

    def test_prepaid_abandoned_hold_still_lapses_after_the_ttl(self):
        """Prepaid regression pin: only COD holds are durable. An aged
        prepaid pending order frees its slot exactly as before."""
        coupon = self.make_coupon(code="PRELAPSE", usage_limit=1)
        first = self.checkout(coupon_code="PRELAPSE")
        self.assertEqual(first.status_code, 201, first.data)
        _age_past_ttl(Order.objects.get(id=first.data["id"]))
        self.assertEqual(valid_coupon_hold_count(coupon), 0)

        _buyer, client = self._separate_buyer("prepaid-after-ttl")
        res = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="PRELAPSE"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="prepaid-after-ttl-checkout",
        )
        self.assertEqual(res.status_code, 201, res.data)


@tag("orders")
class CodCouponHoldRankingTests(ApiTestCase):
    """Capture-slot ranking with a durable COD hold (wt38 probes)."""

    def setUp(self):
        self.buyer = self.make_user("rank-buyer")

    def _pending(self, number, coupon, *, method, payment_status, created_at):
        order = Order.objects.create(
            user=self.buyer,
            order_number=number,
            full_name="Rank Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            payment_method=method,
            payment_status=payment_status,
            coupon=coupon,
            total_amount=Decimal("500.00"),
        )
        Order.objects.filter(pk=order.pk).update(created_at=created_at)
        order.refresh_from_db()
        return order

    def test_lapsed_prepaid_cannot_capture_past_a_durable_cod_hold(self):
        coupon = self.make_coupon(code="RANKLAPSE", usage_limit=1)
        now = timezone.now()
        prepaid = self._pending(
            "ORD-2026-RNK001",
            coupon,
            method="prepaid",
            payment_status="pending",
            created_at=now - timedelta(seconds=settings.RESERVATION_TTL + 100),
        )
        self._pending(
            "ORD-2026-RNK002",
            coupon,
            method="cod",
            payment_status="cod_pending",
            created_at=now - timedelta(seconds=settings.RESERVATION_TTL + 1),
        )
        self.assertFalse(coupon_capture_available(coupon, prepaid))

    def test_aged_cod_ranks_ahead_of_a_later_live_prepaid_hold(self):
        coupon = self.make_coupon(code="RANKCOD1", usage_limit=1)
        now = timezone.now()
        cod = self._pending(
            "ORD-2026-RNK003",
            coupon,
            method="cod",
            payment_status="cod_pending",
            created_at=now - timedelta(seconds=settings.RESERVATION_TTL + 1),
        )
        prepaid = self._pending(
            "ORD-2026-RNK004",
            coupon,
            method="prepaid",
            payment_status="pending",
            created_at=now - timedelta(seconds=10),
        )
        # The durable COD order is live and earlier: it wins the slot even
        # though its checkout age is past the prepaid TTL, and the later
        # live prepaid hold does not count ahead of it.
        self.assertTrue(coupon_capture_available(coupon, cod))
        self.assertFalse(coupon_capture_available(coupon, prepaid))


@override_settings(COD_ENABLED=True)
@tag("orders")
class CodCouponCollectionCapTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("cod-buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.variant = self.product.variants.get()

    def _cod_order(self, number, coupon):
        order = Order.objects.create(
            user=self.buyer,
            order_number=number,
            full_name="Cod Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="shipped",
            payment_status="cod_pending",
            payment_method="cod",
            coupon=coupon,
            total_amount=Decimal("1000.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=self.variant,
            product_name=self.product.name,
            price=self.product.price,
            quantity=2,
            subtotal=self.product.price * 2,
        )
        return order

    def _separate_buyer(self, username):
        user = self.make_user(username)
        client = self.fresh_client()
        self.api_login(username, client=client)
        cart = Cart.objects.create(user=user)
        CartItem.objects.create(cart=cart, product=self.product, quantity=1)
        return user, client

    def _deliver(self, order, tracking):
        shipment = Shipment.objects.create(
            order=order,
            tracking_number=tracking,
            carrier="Fake",
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )
        return append_carrier_scan(shipment, CarrierScan(status="delivered"))

    def test_collection_never_exceeds_limit_for_legacy_over_admission(self):
        """Already-overused state (two orders admitted before the fix):
        the delivered money stands, the counter does not pass the limit,
        and the breach is ERROR-logged with coupon code + order pk."""
        coupon = self.make_coupon(code="LEGACY1", usage_limit=1)
        first = self._cod_order("ORD-2026-LEG001", coupon)
        self._deliver(first, "COD-LEG-1")
        first.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(first.payment_status, "cod_collected")
        self.assertEqual(coupon.used_count, 1)

        second = self._cod_order("ORD-2026-LEG002", coupon)
        with self.assertLogs("shipping.lifecycle", level="ERROR") as logs:
            self._deliver(second, "COD-LEG-2")
        second.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(second.payment_status, "cod_collected")
        self.assertEqual(coupon.used_count, 1)
        joined = "\n".join(logs.output)
        self.assertIn("LEGACY1", joined)
        self.assertIn(str(second.pk), joined)

    def test_limit_raise_after_capped_collection_does_not_reissue_the_slot(self):
        """Devin delta1 (#236): a redemption collected at the cap is
        recorded on its order row, so raising the limit afterwards does
        not hand that slot to a fresh discount a second time."""
        coupon = self.make_coupon(code="LEGRAISE", usage_limit=1)
        first = self._cod_order("ORD-2026-RAI001", coupon)
        self._deliver(first, "COD-RAI-1")
        second = self._cod_order("ORD-2026-RAI002", coupon)
        with self.assertLogs("shipping.lifecycle", level="ERROR"):
            self._deliver(second, "COD-RAI-2")
        first.refresh_from_db()
        second.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(first.payment_status, "cod_collected")
        self.assertIsNone(first.coupon_capped_at)
        self.assertEqual(second.payment_status, "cod_collected")
        self.assertIsNotNone(second.coupon_capped_at)
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(coupon_committed_uses(coupon), 2)

        # Staff raise the limit to two, expecting it to cover the two
        # sales already made: no fresh slot exists.
        Coupon.objects.filter(pk=coupon.pk).update(usage_limit=2)
        coupon.refresh_from_db()
        _buyer, client = self._separate_buyer("raise-blocked")
        refused = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="LEGRAISE", payment_method="cod"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="cod-raise-checkout",
        )
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertEqual(refused.data["error"], LIMIT_ERROR)

        # Raising to three admits exactly one more; its collection enters
        # the counter while the capped row stays counted alongside it.
        Coupon.objects.filter(pk=coupon.pk).update(usage_limit=3)
        admitted = client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(coupon_code="LEGRAISE", payment_method="cod"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="cod-raise-checkout",
        )
        self.assertEqual(admitted.status_code, 201, admitted.data)
        third = Order.objects.get(id=admitted.data["id"])
        self._deliver(third, "COD-RAI-3")
        third.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(third.payment_status, "cod_collected")
        self.assertIsNone(third.coupon_capped_at)
        self.assertEqual(coupon.used_count, 2)
        self.assertEqual(coupon_committed_uses(coupon), 3)
        self.assertEqual(
            Order.objects.filter(coupon=coupon, coupon_capped_at__isnull=False).count(),
            1,
        )

        # Prepaid capture sees the same effective usage (3 of 3 taken).
        prepaid = Order.objects.create(
            user=self.buyer,
            order_number="ORD-2026-RAI009",
            full_name="Cod Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            payment_method="prepaid",
            payment_status="pending",
            coupon=coupon,
            total_amount=Decimal("500.00"),
        )
        self.assertFalse(coupon_capture_available(coupon, prepaid))

    def test_collection_counts_once_after_window_passes_but_slot_owned(self):
        """The coupon was valid at admission; shipping outlived the window.
        The collected discount still counts exactly once (audit truth)."""
        coupon = self.make_coupon(code="WINDOW1", usage_limit=1)
        order = self._cod_order("ORD-2026-WIN001", coupon)
        Coupon.objects.filter(pk=coupon.pk).update(
            valid_until=timezone.now() - timedelta(days=1)
        )
        self._deliver(order, "COD-WIN-1")
        order.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(coupon.used_count, 1)

    def test_unlimited_coupon_counts_every_cod_collection(self):
        coupon = self.make_coupon(code="UNLIM1", usage_limit=None)
        for index in (1, 2):
            self._deliver(
                self._cod_order(f"ORD-2026-UNL00{index}", coupon),
                f"COD-UNL-{index}",
            )
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 2)


@override_settings(COD_ENABLED=True)
@tag("orders")
class CodCouponRaceTests(TransactionTestCase):
    """PG pin: two concurrent COD checkouts race for the last slot; the
    Coupon row lock must leave exactly one admitted order."""

    def test_concurrent_cod_checkouts_leave_one_admitted(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "wt38 COD race pin is a two-connection Coupon-lock race; "
                "only PostgreSQL row locks make it real"
            )
        product = Product.objects.create(
            name="Race Rose",
            description="A fragrance raced by two COD buyers.",
            price=Decimal("500.00"),
            size=50,
            stock=1000,
            category="Floral",
        )
        product.variants.create(name="Default", price=Decimal("500.00"), stock=1000)
        coupon = Coupon.objects.create(
            code="CODRACE1",
            discount_type="percentage",
            discount_value=Decimal("10"),
            minimum_order_amount=Decimal("0"),
            active=True,
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
            usage_limit=1,
            used_count=0,
        )
        buyers = []
        for index in (0, 1):
            user = User.objects.create(username=f"cod-race-{index}")
            client = APIClient()
            client.force_authenticate(user=user)
            cart = Cart.objects.create(user=user)
            CartItem.objects.create(cart=cart, product=product, quantity=1)
            buyers.append(client)

        payload = {
            "full_name": "Race Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
            "coupon_code": "CODRACE1",
            "payment_method": "cod",
        }
        barrier = threading.Barrier(len(buyers))
        results = []
        lock = threading.Lock()

        def attempt(client):
            try:
                barrier.wait(timeout=10)
                response = client.post(
                    "/api/v1/store/orders/checkout/",
                    payload,
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="cod-race-checkout",
                )
                entry = (response.status_code, dict(response.data))
            except Exception as exc:  # noqa: BLE001 - asserted below
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with lock:
                results.append(entry)

        threads = [threading.Thread(target=attempt, args=(c,)) for c in buyers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(
            [t for t in threads if t.is_alive()], "a COD checkout thread hung"
        )
        self.assertEqual(sorted(result[0] for result in results), [201, 400], results)
        refusal = next(result[1] for result in results if result[0] == 400)
        self.assertEqual(refusal["error"], LIMIT_ERROR)
        self.assertEqual(Order.objects.filter(coupon=coupon).count(), 1)
        winner = Order.objects.get(coupon=coupon)
        self.assertEqual(winner.payment_method, "cod")
        self.assertEqual(winner.payment_status, "cod_pending")
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(valid_coupon_hold_count(coupon), 1)

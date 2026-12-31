"""F3: COD payment states - honest money dimension from checkout to door.

Literal oracles throughout: FSM edges, derived captured sets, checkout
responses, shipment-scan outcomes and stock-movement rows.
"""

from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import RequestFactory, override_settings, tag

from common import notifications
from common.roles import ROLE_SUPPORT
from common.testing import ApiTestCase
from orders import state as order_state
from orders.models import Order, OrderItem
from orders.refunds import RefundRefused, issue_refund, reserve_refund
from orders.views import payment as payment_views
from products.models import ProductVariant, StockMovement
from shipping import lifecycle as shipping_lifecycle
from shipping.fake import FakeShippingAdapter
from shipping.lifecycle import (
    _restock_cod_rto_intact,
    append_carrier_scan,
    book_intent_shipment,
    book_shipment,
    booking_client_ref,
    create_booking_intent,
    sync_shipment_tracking,
)
from shipping.models import Shipment, ShippingProvider
from shipping.provider import CarrierScan, CodAmountMismatch

COD_CAP_ERROR = "Cash on delivery is not available for orders above 10000.00"
COD_METHOD_ERROR = "payment_method must be 'prepaid' or 'cod'"
COD_REFUND_REFUSAL = (
    "Cash on delivery orders cannot be refunded through the payment gateway"
)
QC_MARKER = "QC hold (COD exception, no auto-restock)"
RTO_TERMINAL_MARKER = "RTO terminal (returned undelivered)"
MULTI_PARCEL_MARKER = "COD multi-parcel needs_attention"


def cod_ship_failure(status):
    return [f"cod payment must be cod_pending to ship (is '{status}')"]


@tag("orders")
class CodFsmVocabularyTests(ApiTestCase):
    def test_choices_add_exactly_the_three_cod_values(self):
        self.assertEqual(
            [v for v, _ in order_state.PAYMENT_STATUS_CHOICES],
            [
                "pending",
                "captured",
                "failed",
                "partially_refunded",
                "refunded",
                "cod_pending",
                "cod_collected",
                "cod_refused",
            ],
        )

    def test_cod_edges_are_exactly_collect_and_refuse_from_pending(self):
        self.assertEqual(
            order_state.PAYMENT_ALLOWED_TRANSITIONS["cod_pending"],
            {"cod_collected", "cod_refused"},
        )
        self.assertEqual(
            order_state.PAYMENT_ALLOWED_TRANSITIONS["cod_collected"], set()
        )
        self.assertEqual(order_state.PAYMENT_ALLOWED_TRANSITIONS["cod_refused"], set())
        self.assertEqual(
            set(order_state.PAYMENT_ALLOWED_TRANSITIONS),
            {v for v, _ in order_state.PAYMENT_STATUS_CHOICES},
        )
        for old, new in [
            ("cod_pending", "captured"),
            ("cod_pending", "pending"),
            ("cod_pending", "failed"),
            ("cod_collected", "cod_refused"),
            ("cod_collected", "refunded"),
            ("cod_refused", "cod_collected"),
            ("pending", "cod_pending"),
        ]:
            with self.subTest(old=old, new=new):
                self.assertFalse(order_state.payment_transition_allowed(old, new))

    def test_captured_closures_exclude_every_cod_value(self):
        self.assertEqual(
            set(order_state.CAPTURED_MONEY_PAYMENT_STATUSES),
            {"captured", "partially_refunded"},
        )
        self.assertEqual(
            set(order_state.CAPTURED_SALE_PAYMENT_STATUSES),
            {"captured", "partially_refunded", "refunded"},
        )
        for value in ("cod_pending", "cod_collected", "cod_refused"):
            self.assertNotIn(value, order_state.CAPTURED_MONEY_PAYMENT_STATUSES)
            self.assertNotIn(value, order_state.CAPTURED_SALE_PAYMENT_STATUSES)

    def test_dims_derivation_for_cod_never_reads_captured(self):
        cod = order_state.PAYMENT_METHOD_COD
        self.assertEqual(order_state.payment_for_status("pending", cod), "cod_pending")
        self.assertEqual(
            order_state.payment_for_status("confirmed", cod), "cod_pending"
        )
        self.assertEqual(order_state.payment_for_status("shipped", cod), "cod_pending")
        self.assertEqual(
            order_state.payment_for_status("delivered", cod), "cod_collected"
        )
        self.assertEqual(
            order_state.payment_for_status("cancelled", cod), "cod_pending"
        )

    def test_dims_derivation_for_prepaid_is_unchanged(self):
        expected = {
            "pending": "pending",
            "confirmed": "captured",
            "shipped": "captured",
            "delivered": "captured",
            "cancelled": "pending",
        }
        for status, payment in expected.items():
            with self.subTest(status=status):
                self.assertEqual(order_state.payment_for_status(status), payment)


class CodOrderFactory(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("cod-buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.variant = ProductVariant.objects.get(product=self.product)

    def _order(
        self,
        number,
        *,
        status="confirmed",
        payment_status="cod_pending",
        payment_method="cod",
        quantity=2,
        total="1000.00",
        payment_id=None,
    ):
        order = Order.objects.create(
            user=self.buyer,
            order_number=number,
            full_name="Cod Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            total_amount=Decimal(total),
            razorpay_payment_id=payment_id,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=self.variant,
            product_name=self.product.name,
            price=self.product.price,
            quantity=quantity,
            subtotal=self.product.price * quantity,
        )
        return order

    def _shipment(self, order, tracking, status=Shipment.Status.IN_TRANSIT):
        return Shipment.objects.create(
            order=order,
            tracking_number=tracking,
            carrier="Fake",
            status=status,
            cod_amount=order.total_amount if order.payment_method == "cod" else None,
        )

    def _decremented(self, order, quantity=2):
        """Ledger shape of units already deducted at dispatch (a SALE row)."""
        self.variant.stock = 10 - quantity
        self.variant.save(update_fields=["stock"])
        StockMovement.objects.create(
            product=self.product,
            variant=self.variant,
            order=order,
            delta=-quantity,
            reason=StockMovement.Reason.SALE,
            stock_after=10 - quantity,
            note=f"Order #{order.pk}",
        )


@tag("orders")
class CodShipPreconditionTests(CodOrderFactory):
    def test_cod_pending_ships(self):
        order = self._order("ORD-2026-COD001")
        self.assertEqual(order_state.precondition_failures(order, "shipped"), [])

    def test_cod_pending_payment_status_is_refused(self):
        # Regression vs the old blanket COD waiver: method alone no longer ships.
        order = self._order("ORD-2026-COD002", payment_status="pending")
        self.assertEqual(
            order_state.precondition_failures(order, "shipped"),
            cod_ship_failure("pending"),
        )

    def test_cod_collected_and_refused_are_refused(self):
        for index, status in enumerate(("cod_collected", "cod_refused")):
            with self.subTest(status=status):
                order = self._order(f"ORD-2026-COD01{index}", payment_status=status)
                self.assertEqual(
                    order_state.precondition_failures(order, "shipped"),
                    cod_ship_failure(status),
                )

    def test_prepaid_matrix_unchanged(self):
        captured = self._order(
            "ORD-2026-COD020", payment_status="captured", payment_method="prepaid"
        )
        self.assertEqual(order_state.precondition_failures(captured, "shipped"), [])
        pending = self._order(
            "ORD-2026-COD021", payment_status="pending", payment_method="prepaid"
        )
        self.assertEqual(
            order_state.precondition_failures(pending, "shipped"),
            ["payment must be captured (is 'pending')"],
        )


@override_settings(COD_ENABLED=True)
@tag("orders")
class CodCheckoutTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.cart_data = self.seed_session_cart([(self.product, 2)])

    def test_auth_cod_checkout_mints_cod_pending_without_intent(self):
        res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["payment_method"], "cod")
        self.assertEqual(res.data["payment_status"], "cod_pending")
        order = Order.objects.get(id=res.data["id"])
        self.assertIsNone(order.razorpay_order_id)
        self.assertIsNone(order.razorpay_payment_id)

    def test_default_checkout_stays_prepaid_pending(self):
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["payment_method"], "prepaid")
        self.assertEqual(res.data["payment_status"], "pending")

    def test_invalid_payment_method_is_400_literal(self):
        res = self.checkout(payment_method="card")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], COD_METHOD_ERROR)
        self.assertEqual(Order.objects.count(), 0)

    def test_cod_at_cap_is_allowed_over_cap_is_400(self):
        from django.test import override_settings

        # The setUp cart already holds 2 x 500.00, so 2 x 4500.00 lands the
        # priced total exactly on the 10000.00 cap.
        big = self.make_product(name="Big Attar", price="4500.00", stock=10)
        self.seed_session_cart([(big, 2)])
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("10000.00")):
            at_cap = self.checkout(payment_method="cod")
            self.assertEqual(at_cap.status_code, 201, at_cap.data)
            self.assertEqual(at_cap.data["payment_status"], "cod_pending")

        pricier = self.make_product(name="Dear Attar", price="4500.01", stock=10)
        # The placed order took its lines: rebuild the cart one cent a unit over.
        self.seed_session_cart([(self.product, 2), (pricier, 2)])
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("10000.00")):
            over = self.checkout(payment_method="cod")
            self.assertEqual(over.status_code, 400, over.data)
            self.assertEqual(over.data["error"], COD_CAP_ERROR)
        # Only the at-cap order was ever created; the over-cap one left none.
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Order.objects.get().total_amount, Decimal("10000.00"))

    def test_guest_cod_checkout_under_cap_mints_cod_pending(self):
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        res = self.checkout(
            client=guest, guest_email="guest@example.com", payment_method="cod"
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["payment_method"], "cod")
        self.assertEqual(res.data["payment_status"], "cod_pending")
        self.assertIsNone(res.data["user"])

    def test_guest_cod_placement_mails_the_order_number_once_and_no_token(self):
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        args = {"guest_email": "guest@example.com", "payment_method": "cod"}
        with self.captureOnCommitCallbacks(execute=True):
            res = self.checkout(client=guest, idempotency_key="cod-mail", **args)
            self.checkout(client=guest, idempotency_key="cod-mail", **args)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["guest@example.com"])
        self.assertIn(res.data["order_number"], mail.outbox[0].body)
        self.assertNotIn(res.data["guest_token"], mail.outbox[0].body)
        self.assertIn(
            "Cash on delivery: please pay 500.00 in cash when your order arrives.",
            mail.outbox[0].body,
        )

    def test_the_paid_order_mail_says_nothing_about_cash(self):
        guest = self.fresh_client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        res = self.checkout(client=guest, guest_email="guest@example.com")
        order = Order.objects.get(pk=res.data["id"])
        with self.captureOnCommitCallbacks(execute=True):
            notifications.enqueue_durable("order.paid", {"order": order})
        notifications.drain_notifications()
        body = mail.outbox[0].body
        self.assertIn("Total: 500.00\n\nTrack your order", body)
        self.assertNotIn("cash", body.lower())

    def test_account_cod_placement_sends_no_new_mail(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.checkout(payment_method="cod").status_code, 201)
        notifications.drain_notifications()
        self.assertEqual(mail.outbox, [])

    def test_identical_cod_replay_collapses_onto_the_first_order(self):
        first = self.checkout(
            idempotency_key="cod-identical-replay", payment_method="cod"
        )
        self.assertEqual(first.status_code, 201, first.data)
        replay = self.checkout(
            idempotency_key="cod-identical-replay", payment_method="cod"
        )
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 1)

    def test_method_value_is_trimmed_and_case_folded(self):
        res = self.checkout(payment_method=" COD ")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["payment_method"], "cod")
        self.assertEqual(res.data["payment_status"], "cod_pending")

    def test_method_change_is_a_new_purchase_not_a_replay(self):
        cod = self.checkout(payment_method="cod")
        self.assertEqual(cod.status_code, 201, cod.data)
        self.seed_session_cart([(self.product, 2)])
        prepaid = self.checkout(payment_method="prepaid")
        self.assertEqual(prepaid.status_code, 201, prepaid.data)
        self.assertNotEqual(prepaid.data["id"], cod.data["id"])
        self.assertEqual(prepaid.data["payment_status"], "pending")
        self.assertEqual(Order.objects.count(), 2)

    def test_collection_counts_coupon_once_and_empties_the_cart(self):
        from cart.models import Cart

        coupon = self.make_coupon(code="CODSAVE", usage_limit=5)
        res = self.checkout(payment_method="cod", coupon_code=coupon.code)
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        cart = Cart.objects.get(user=self.buyer)
        self.assertEqual(cart.items.count(), 0)

        shipment = Shipment.objects.create(
            order=order,
            tracking_number="COD-COLL-1",
            carrier="Fake",
            status=Shipment.Status.DISPATCHED,
        )
        append_carrier_scan(shipment, CarrierScan(status="picked_up"))
        with self.captureOnCommitCallbacks(execute=True):
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(cart.items.count(), 0)

        # Replay: the parcel is terminal, and recounting is impossible.
        self.assertIsNone(
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        )
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

    def test_verify_payment_refuses_cod_before_provider_work(self):
        res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 201, res.data)
        with mock.patch.object(payment_views, "get_provider_adapter") as adapter_for:
            verify = self.client.post(
                "/api/v1/store/orders/payment/verify/",
                {
                    "order_id": res.data["id"],
                    "razorpay_order_id": "order_CODVERIFY",
                    "razorpay_payment_id": "pay_CODVERIFY",
                    "razorpay_signature": "sig",
                },
                format="json",
            )
        self.assertEqual(verify.status_code, 400, verify.data)
        self.assertEqual(
            verify.data["error"],
            "This order is cash on delivery and needs no online payment",
        )
        adapter_for.assert_not_called()
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.payment_status, "cod_pending")

    def test_create_payment_refuses_cod_without_provider_call(self):
        res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 201, res.data)
        with mock.patch.object(payment_views, "get_provider_adapter") as adapter_for:
            pay = self.client.post(
                "/api/v1/store/orders/payment/",
                {"order_id": res.data["id"]},
                format="json",
            )
        self.assertEqual(pay.status_code, 400, pay.data)
        adapter_for.assert_not_called()


@tag("orders")
class CodScanOutcomeTests(CodOrderFactory):
    def test_delivered_scan_collects_cod_once_replay_is_noop(self):
        order = self._order(
            "ORD-2026-COD101", status="shipped", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-DEL-1")
        event = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertEqual(order.payment_status, "cod_collected")

        replay = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(replay)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(shipment.events.count(), 1)
        # Collection decremented the sold units exactly once (gate fix):
        # variant 10 -> 8 for the 2-line order, one SALE row, replay-proof.
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 8)
        sale = StockMovement.objects.filter(
            order=order,
            reason=StockMovement.Reason.SALE,
            note="cod-sale:COD-DEL-1",
        )
        self.assertEqual(sale.count(), 1)
        self.assertEqual(sale.get().delta, -2)
        self.assertEqual(sale.get().variant_id, self.variant.pk)
        self.assertEqual(sale.get().stock_after, 8)

    def test_poll_sync_delivered_scan_collects_cod(self):
        order = self._order("ORD-2026-COD102", payment_status="cod_pending")
        shipment = self._shipment(order, "COD-DEL-2", Shipment.Status.LABEL_CREATED)
        fake = FakeShippingAdapter(
            scans=[CarrierScan(status="picked_up"), CarrierScan(status="delivered")]
        )
        events = sync_shipment_tracking(shipment, fake)
        # Poll stepwise mirror: picked_up, synthetic in-transit, delivered.
        self.assertEqual(len(events), 3)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertEqual(order.payment_status, "cod_collected")

    def test_collection_stock_failure_is_logged_never_raised(self):
        order = self._order(
            "ORD-2026-COD120", status="shipped", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-DEL-FAIL")
        with (
            mock.patch.object(
                type(self.product),
                "adjust_stock",
                side_effect=ValueError("boom"),
            ),
            self.assertLogs("shipping.lifecycle", level="ERROR") as logs,
        ):
            event = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(order.status, "delivered")
        self.assertTrue(any("stock decrement failed" in line for line in logs.output))
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-DEL-FAIL"
            ).count(),
            0,
        )

    def test_limit_one_coupon_collection_never_exceeds_and_flags_second(self):
        # wt38 (#236): the delivered money stands, but used_count never
        # passes the limit; the second redemption is ERROR-flagged instead.
        coupon = self.make_coupon(code="ONCEONLY", usage_limit=1)
        first = self._order(
            "ORD-2026-COD121", status="shipped", payment_status="cod_pending"
        )
        first.coupon = coupon
        first.save(update_fields=["coupon"])
        first_shipment = self._shipment(first, "COD-LIM-1")
        append_carrier_scan(first_shipment, CarrierScan(status="delivered"))
        first.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(first.payment_status, "cod_collected")
        self.assertEqual(coupon.used_count, 1)

        second = self._order(
            "ORD-2026-COD122", status="shipped", payment_status="cod_pending"
        )
        second.coupon = coupon
        second.save(update_fields=["coupon"])
        second_shipment = self._shipment(second, "COD-LIM-2")
        with self.assertLogs("shipping.lifecycle", level="ERROR") as logs:
            append_carrier_scan(second_shipment, CarrierScan(status="delivered"))
        second.refresh_from_db()
        coupon.refresh_from_db()
        self.assertEqual(second.payment_status, "cod_collected")
        self.assertEqual(coupon.used_count, 1)
        self.assertTrue(
            any("ONCEONLY" in line and str(second.pk) in line for line in logs.output),
            logs.output,
        )

    def test_collection_stock_failure_is_per_group_and_retries_on_replay(self):
        from products.models import Product as products_model
        from shipping.lifecycle import _decrement_cod_sale_stock

        order = self._order(
            "ORD-2026-COD124", status="shipped", payment_status="cod_pending"
        )
        other_product = self.make_product(
            name="Second Attar", price="100.00", stock=5, category="Floral"
        )
        other_variant = ProductVariant.objects.get(product=other_product)
        OrderItem.objects.create(
            order=order,
            product=other_product,
            variant=other_variant,
            product_name=other_product.name,
            price=other_product.price,
            quantity=1,
            subtotal=other_product.price,
        )
        shipment = self._shipment(order, "COD-DEL-PARTIAL")
        real_adjust = products_model.adjust_stock

        def flaky(instance, *args, **kwargs):
            if instance.pk == self.product.pk:
                raise ValueError("boom")
            return real_adjust(instance, *args, **kwargs)

        with (
            mock.patch.object(products_model, "adjust_stock", flaky),
            self.assertLogs("shipping.lifecycle", level="ERROR"),
        ):
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        other_variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(other_variant.stock, 4)
        # Replay retries only the failed group, exactly once.
        _decrement_cod_sale_stock(order, shipment)
        self.variant.refresh_from_db()
        other_variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(other_variant.stock, 4)
        sale_rows = StockMovement.objects.filter(
            order=order,
            reason=StockMovement.Reason.SALE,
            note="cod-sale:COD-DEL-PARTIAL",
        )
        self.assertEqual(sale_rows.count(), 2)

    def test_split_order_settles_only_on_the_cod_parcel(self):
        order = self._order(
            "ORD-2026-COD125", status="shipped", payment_status="cod_pending"
        )
        plain = self._shipment(order, "COD-SPLIT-A")
        plain.cod_amount = None
        plain.save(update_fields=["cod_amount"])
        cod_parcel = self._shipment(order, "COD-SPLIT-B")
        append_carrier_scan(plain, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        append_carrier_scan(cod_parcel, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")

    def test_poll_delivery_first_steps_through_shipped_and_collects(self):
        order = self._order("ORD-2026-COD126", payment_status="cod_pending")
        shipment = self._shipment(order, "COD-POLL-1", Shipment.Status.LABEL_CREATED)
        fake = FakeShippingAdapter(scans=[CarrierScan(status="delivered")])
        events = sync_shipment_tracking(shipment, fake)
        self.assertEqual(len(events), 2)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertEqual(order.payment_status, "cod_collected")

    def test_collection_consumes_only_ordered_cart_lines(self):
        from cart.models import Cart, CartItem

        order = self._order(
            "ORD-2026-COD127", status="shipped", payment_status="cod_pending"
        )
        tester = self.make_product(
            name="Tester", price="50.00", stock=5, category="Floral"
        )
        cart = Cart.objects.create(user=self.buyer, order=order)
        for product, variant, quantity in (
            (self.product, self.variant, 2),
            (tester, None, 1),
        ):
            CartItem.objects.create(
                cart=cart,
                product=product,
                variant=variant,
                quantity=quantity,
                created_at=order.created_at,
            )
        shipment = self._shipment(order, "COD-CART-1")
        with self.captureOnCommitCallbacks(execute=True):
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        remaining = list(cart.items.values_list("product_id", "quantity"))
        self.assertEqual(remaining, [(tester.pk, 1)])

    def test_cancelled_cod_order_never_settles_on_delivered_scan(self):
        order = self._order(
            "ORD-2026-COD128", status="cancelled", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-CANC-1")
        append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-CANC-1"
            ).count(),
            0,
        )

    def test_delivered_scan_with_deleted_product_line_still_collects(self):
        from products.models import Product as products_model

        bare = products_model.objects.create(
            name="Gone Attar",
            description="desc",
            price=Decimal("100.00"),
            size=50,
            stock=4,
        )
        order = self._order(
            "ORD-2026-COD129", status="shipped", payment_status="cod_pending"
        )
        OrderItem.objects.create(
            order=order,
            product=bare,
            product_name=bare.name,
            price=bare.price,
            quantity=1,
            subtotal=bare.price,
        )
        bare.delete()
        shipment = self._shipment(order, "COD-DEL-DELPROD")
        with self.assertLogs("shipping.lifecycle", level="WARNING"):
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(order.status, "delivered")
        self.assertEqual(self.variant.stock, 8)

    def test_prepaid_delivered_scan_leaves_payment_captured(self):
        order = self._order(
            "ORD-2026-COD103",
            status="shipped",
            payment_status="captured",
            payment_method="prepaid",
            payment_id="pay_COD103",
        )
        shipment = self._shipment(order, "PRE-DEL-1")
        append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    # Evidence-guard proof (fabricated SALE rows): in the reachable flow an
    # RTO arrives before collection, so no SALE evidence exists and nothing
    # restocks (test_rto_without_sale_evidence_restocks_nothing); this pin
    # proves the guard credits real ledger evidence when present.
    def test_rto_scan_restocks_sale_evidenced_units_evidence_guard_proof(self):
        order = self._order(
            "ORD-2026-COD104", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-RTO-1")
        event = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(self.variant.stock, 10)
        moved = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.RETURNED
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().delta, 2)
        self.assertEqual(moved.get().note, "cod-rto:COD-RTO-1")
        self.assertEqual(moved.get().stock_after, 10)
        self.assertEqual(moved.get().order_id, order.pk)
        self.assertEqual(moved.get().product_id, self.product.pk)
        self.assertEqual(moved.get().variant_id, self.variant.pk)
        self.assertIsNone(moved.get().created_by_id)

        replay = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNone(replay)
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )

    def test_rto_without_sale_evidence_restocks_nothing(self):
        order = self._order(
            "ORD-2026-COD105", status="shipped", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-RTO-2")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )

    def test_exception_scan_flags_qc_without_refusing_or_restocking(self):
        # F1 ranks exception recoverable (a failed attempt can redeliver),
        # so money stays cod_pending; the QC flag is what an exception owes.
        order = self._order(
            "ORD-2026-COD106", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-EXC-1")
        append_carrier_scan(shipment, CarrierScan(status="exception"))
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )
        self.assertIn(QC_MARKER, shipment.internal_note)

    def test_exception_then_delivered_collects(self):
        order = self._order(
            "ORD-2026-COD106B", status="shipped", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-EXC-1B")
        append_carrier_scan(shipment, CarrierScan(status="exception"))
        append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")

    def test_exception_then_rto_refuses_without_restocking_qc_parcel(self):
        order = self._order(
            "ORD-2026-COD106C", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-EXC-1C")
        append_carrier_scan(shipment, CarrierScan(status="exception"))
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )
        self.assertIn(QC_MARKER, shipment.internal_note)

    def test_delivered_scan_collects_even_when_fulfilment_already_delivered(self):
        order = self._order(
            "ORD-2026-COD106D", status="delivered", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-DEL-9")
        append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")

    def test_rto_scan_applies_when_parcel_already_manual_exception(self):
        order = self._order(
            "ORD-2026-COD106E", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-RTO-13", status=Shipment.Status.EXCEPTION)
        event = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNone(event)
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 10)

    def test_collected_cod_is_terminal_against_later_exception(self):
        order = self._order(
            "ORD-2026-COD108", status="delivered", payment_status="cod_collected"
        )
        shipment = self._shipment(order, "COD-EXC-2")
        append_carrier_scan(shipment, CarrierScan(status="exception"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")

    def test_refused_cod_never_collects_on_late_delivered_scan(self):
        # task #237 (TLA shard D): RTO is terminal for the parcel, not just
        # for money. A later DELIVERED scan (rank 4 > RTO rank 3) must not
        # move the shipment or the order to delivered, must not collect,
        # and must not restock a second time.
        order = self._order(
            "ORD-2026-COD109", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-RTO-3")
        event = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertIn(RTO_TERMINAL_MARKER, shipment.internal_note)
        self.assertEqual(self.variant.stock, 10)

        with self.assertLogs("shipping.lifecycle", level="WARNING") as logs:
            late = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(late)
        self.assertTrue(
            any(
                "after RTO terminal ignored" in line and "COD-RTO-3" in line
                for line in logs.output
            ),
            logs.output,
        )
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-RTO-3"
            ).count(),
            0,
        )
        self.assertEqual(
            shipment.events.filter(to_status=Shipment.Status.DELIVERED).count(), 0
        )

        # Replays of both scans stay no-ops: no second restock, no delivery.
        self.assertIsNone(
            append_carrier_scan(shipment, CarrierScan(status="delivered"))
        )
        self.assertIsNone(append_carrier_scan(shipment, CarrierScan(status="rto")))
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )
        # Any other scan after the terminal is likewise ignored: an
        # exception scan must not QC-flag a parcel already returned.
        self.assertIsNone(
            append_carrier_scan(shipment, CarrierScan(status="exception"))
        )
        self.assertIsNone(
            append_carrier_scan(shipment, CarrierScan(status="in_transit"))
        )
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertNotIn(QC_MARKER, shipment.internal_note)

    def test_exception_then_rto_is_terminal_for_late_delivered_qc_parcel(self):
        # The QC path reaches RTO by the same-status door (exception flagged
        # QC, then rto refuses without restocking); that terminal must also
        # swallow a later delivered scan.
        order = self._order(
            "ORD-2026-COD109B", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-RTO-3B")
        append_carrier_scan(shipment, CarrierScan(status="exception"))
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertIn(QC_MARKER, shipment.internal_note)
        self.assertIn(RTO_TERMINAL_MARKER, shipment.internal_note)
        self.assertEqual(self.variant.stock, 8)

        late = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(late)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-RTO-3B"
            ).count(),
            0,
        )

    def test_poll_delivered_after_rto_in_one_history_is_ignored(self):
        order = self._order(
            "ORD-2026-COD109C", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-RTO-3C")
        fake = FakeShippingAdapter(
            scans=[CarrierScan(status="rto"), CarrierScan(status="delivered")]
        )
        events = sync_shipment_tracking(shipment, fake)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].to_status, Shipment.Status.EXCEPTION)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertIn(RTO_TERMINAL_MARKER, shipment.internal_note)
        self.assertEqual(self.variant.stock, 10)
        # A later poll carrying only the stale delivered scan appends nothing.
        self.assertEqual(sync_shipment_tracking(shipment, fake), [])
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )

    def test_prepaid_rto_terminal_swallows_late_delivered(self):
        # The return is terminal for prepaid parcels too: no COD money is
        # involved, but a returned parcel must never read delivered.
        order = self._order(
            "ORD-2026-COD109D",
            status="shipped",
            payment_status="captured",
            payment_method="prepaid",
            payment_id="pay_COD109D",
        )
        shipment = self._shipment(order, "PRE-RTO-TERM-1")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertIn(RTO_TERMINAL_MARKER, shipment.internal_note)

        late = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(late)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.payment_status, "captured")

    def test_legacy_cod_refused_collectable_parcel_is_rto_terminal(self):
        # Parcels refused before the terminal marker existed carry no note;
        # the cod_refused payment state is their terminal evidence.
        order = self._order(
            "ORD-2026-COD109E", status="shipped", payment_status="cod_refused"
        )
        shipment = self._shipment(
            order, "COD-RTO-LEGACY-1", status=Shipment.Status.EXCEPTION
        )
        late = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(late)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, Shipment.Status.EXCEPTION)
        self.assertEqual(order.status, "shipped")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-RTO-LEGACY-1"
            ).count(),
            0,
        )

    def test_inflight_return_progress_then_delivered_still_collects(self):
        # Boundary of the terminal guard (task #237): adapters map
        # in-flight return progress (RTO initiated/in transit) to the
        # non-settling core `in_transit`, never `rto` -- only a completed
        # return is terminal, so a corrected delivered update still
        # collects and delivers.
        order = self._order(
            "ORD-2026-COD109F", status="shipped", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "COD-RTOPROG-1")
        self.assertIsNone(
            append_carrier_scan(shipment, CarrierScan(status="in_transit"))
        )
        event = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(order.status, "delivered")
        self.assertEqual(shipment.status, Shipment.Status.DELIVERED)
        self.assertNotIn(RTO_TERMINAL_MARKER, shipment.internal_note)

    def test_rto_restock_credits_the_sold_variant_not_a_sibling(self):
        other = self.make_variant(
            product=self.product, name="Other", sku="OTHER-1", stock=4
        )
        order = self._order(
            "ORD-2026-COD110", status="shipped", payment_status="cod_pending"
        )
        # The order's single line names the Default variant in _order; bind
        # this sale to the second variant instead, as a variant checkout
        # would, so a variant-blind restock cannot pass by resolving the
        # product's sole variant.
        item = order.items.get()
        item.variant = other
        item.save(update_fields=["variant"])
        other.stock = 2
        other.save(update_fields=["stock"])
        StockMovement.objects.create(
            product=self.product,
            variant=other,
            order=order,
            delta=-2,
            reason=StockMovement.Reason.SALE,
            stock_after=2,
            note=f"Order #{order.pk}",
        )
        shipment = self._shipment(order, "COD-RTO-4")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        other.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(other.stock, 4)
        self.assertEqual(self.variant.stock, 10)
        moved = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.RETURNED
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().variant_id, other.pk)
        self.assertEqual(moved.get().delta, 2)

    def test_restock_guard_itself_replays_to_one_movement(self):
        # The scan writers skip replays upstream; this pins the guard the
        # restock relies on when a replay does reach it (poll + webhook).
        order = self._order(
            "ORD-2026-COD111", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "COD-RTO-5")
        _restock_cod_rto_intact(shipment, order)
        _restock_cod_rto_intact(shipment, order)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )

    def test_restock_accumulates_split_sale_movements(self):
        order = self._order(
            "ORD-2026-COD112", status="shipped", payment_status="cod_pending"
        )
        self.variant.stock = 8
        self.variant.save(update_fields=["stock"])
        for stock_after in (9, 8):
            StockMovement.objects.create(
                product=self.product,
                variant=self.variant,
                order=order,
                delta=-1,
                reason=StockMovement.Reason.SALE,
                stock_after=stock_after,
                note=f"Order #{order.pk}",
            )
        shipment = self._shipment(order, "COD-RTO-6")
        _restock_cod_rto_intact(shipment, order)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)
        moved = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.RETURNED
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().delta, 2)

    def test_restock_walks_products_in_id_order(self):
        order = self._order(
            "ORD-2026-COD113", status="shipped", payment_status="cod_pending"
        )
        other_product = self.make_product(
            name="Second Attar", price="100.00", stock=5, category="Floral"
        )
        other_variant = ProductVariant.objects.get(product=other_product)
        # Ledger insertion is higher-product first; the restock's sort, not
        # insertion order, decides the RETURNED row order.
        for product, variant in (
            (other_product, other_variant),
            (self.product, self.variant),
        ):
            StockMovement.objects.create(
                product=product,
                variant=variant,
                order=order,
                delta=-1,
                reason=StockMovement.Reason.SALE,
                stock_after=0,
                note=f"Order #{order.pk}",
            )
        shipment = self._shipment(order, "COD-RTO-7")
        _restock_cod_rto_intact(shipment, order)
        moved = list(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).order_by("id")
        )
        self.assertEqual(
            [row.product_id for row in moved],
            [self.product.pk, other_product.pk],
        )

    def test_rto_restock_skips_nonpositive_group_and_credits_later_groups(self):
        # Round-3 pin (mutmut_38: continue->break in the restock loop): the
        # first-sorted group nets 0, so a break would strand the later
        # group's credit; only `continue` reaches it.
        order = self._order(
            "ORD-2026-COD123", status="shipped", payment_status="cod_pending"
        )
        # First group (self.product sorts lowest): SALE evidence nets to 0
        # via -3/+3 SALE rows on the same variant.
        self.variant.stock = 7
        self.variant.save(update_fields=["stock"])
        for delta, stock_after in ((-3, 7), (3, 10)):
            StockMovement.objects.create(
                product=self.product,
                variant=self.variant,
                order=order,
                delta=delta,
                reason=StockMovement.Reason.SALE,
                stock_after=stock_after,
                note=f"Order #{order.pk}",
            )
        # Later group: 2 units of SALE evidence to credit.
        other_product = self.make_product(
            name="Later Attar", price="100.00", stock=5, category="Floral"
        )
        other_variant = ProductVariant.objects.get(product=other_product)
        StockMovement.objects.create(
            product=other_product,
            variant=other_variant,
            order=order,
            delta=-2,
            reason=StockMovement.Reason.SALE,
            stock_after=3,
            note=f"Order #{order.pk}",
        )
        shipment = self._shipment(order, "COD-RTO-14")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        other_variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        # Net-zero group untouched by the restock...
        self.assertEqual(self.variant.stock, 7)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order,
                product=self.product,
                reason=StockMovement.Reason.RETURNED,
            ).count(),
            0,
        )
        # ...and the later group credited exactly +2.
        self.assertEqual(other_variant.stock, 7)
        moved = StockMovement.objects.filter(
            order=order,
            product=other_product,
            reason=StockMovement.Reason.RETURNED,
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().delta, 2)
        self.assertEqual(moved.get().stock_after, 7)
        self.assertEqual(moved.get().note, "cod-rto:COD-RTO-14")

    def test_rto_restock_on_variant_less_product_uses_legacy_column(self):
        from products.models import Product as product_model

        legacy = product_model.objects.create(
            name="Legacy Attar",
            description="desc",
            price=Decimal("100.00"),
            size=50,
            stock=3,
        )
        order = self._order(
            "ORD-2026-COD114", status="shipped", payment_status="cod_pending"
        )
        item = order.items.get()
        item.product = legacy
        item.variant = None
        item.save(update_fields=["product", "variant"])
        StockMovement.objects.create(
            product=legacy,
            order=order,
            delta=-2,
            reason=StockMovement.Reason.SALE,
            stock_after=3,
            note=f"Order #{order.pk}",
        )
        shipment = self._shipment(order, "COD-RTO-8")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        legacy.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(legacy.stock, 5)
        moved = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.RETURNED
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().product_id, legacy.pk)
        self.assertEqual(moved.get().order_id, order.pk)
        self.assertEqual(moved.get().stock_after, 5)
        self.assertIsNone(moved.get().variant_id)

    def test_adjust_stock_default_note_is_empty(self):
        self.product.adjust_stock(None, 1, StockMovement.Reason.RESTOCK)
        moved = StockMovement.objects.filter(
            product=self.product, reason=StockMovement.Reason.RESTOCK
        ).order_by("-id")
        self.assertEqual(moved.first().note, "")
        self.assertEqual(moved.first().delta, 1)

    def test_restock_guard_is_per_shipment_note_not_per_order(self):
        order = self._order(
            "ORD-2026-COD115", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        # A RETURNED row from another shipment's RTO must not block this one.
        StockMovement.objects.create(
            product=self.product,
            variant=self.variant,
            order=order,
            delta=1,
            reason=StockMovement.Reason.RETURNED,
            stock_after=9,
            note="cod-rto:OTHER-AWB",
        )
        shipment = self._shipment(order, "COD-RTO-9")
        _restock_cod_rto_intact(shipment, order)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)
        moved = StockMovement.objects.filter(
            order=order,
            reason=StockMovement.Reason.RETURNED,
            note="cod-rto:COD-RTO-9",
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().delta, 2)

    def test_restock_reads_sale_rows_only_not_prior_returned(self):
        order = self._order(
            "ORD-2026-COD116", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        StockMovement.objects.create(
            product=self.product,
            variant=self.variant,
            order=order,
            delta=2,
            reason=StockMovement.Reason.RETURNED,
            stock_after=10,
            note="cod-rto:OTHER-AWB",
        )
        shipment = self._shipment(order, "COD-RTO-10")
        _restock_cod_rto_intact(shipment, order)
        moved = StockMovement.objects.filter(
            order=order,
            reason=StockMovement.Reason.RETURNED,
            note="cod-rto:COD-RTO-10",
        )
        self.assertEqual(moved.count(), 1)
        # Only the SALE quantity comes back; the prior RETURNED row is not
        # netted against it.
        self.assertEqual(moved.get().delta, 2)

    def test_restock_never_credits_another_orders_sale(self):
        order = self._order(
            "ORD-2026-COD117", status="shipped", payment_status="cod_pending"
        )
        other = self._order(
            "ORD-2026-COD118", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        StockMovement.objects.create(
            product=self.product,
            variant=self.variant,
            order=other,
            delta=-3,
            reason=StockMovement.Reason.SALE,
            stock_after=5,
            note=f"Order #{other.pk}",
        )
        shipment = self._shipment(order, "COD-RTO-11")
        _restock_cod_rto_intact(shipment, order)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)
        moved = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.RETURNED
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().delta, 2)

    def test_restock_sorts_legacy_and_variant_groups_of_one_product(self):
        order = self._order(
            "ORD-2026-COD119", status="shipped", payment_status="cod_pending"
        )
        self.variant.stock = 8
        self.variant.save(update_fields=["stock"])
        StockMovement.objects.create(
            product=self.product,
            variant=self.variant,
            order=order,
            delta=-1,
            reason=StockMovement.Reason.SALE,
            stock_after=9,
            note=f"Order #{order.pk}",
        )
        StockMovement.objects.create(
            product=self.product,
            variant=None,
            order=order,
            delta=-1,
            reason=StockMovement.Reason.SALE,
            stock_after=8,
            note=f"Order #{order.pk}",
        )
        shipment = self._shipment(order, "COD-RTO-12")
        _restock_cod_rto_intact(shipment, order)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)
        moved = list(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).order_by("id")
        )
        self.assertEqual([row.delta for row in moved], [1, 1])

    def test_prepaid_rto_scan_neither_refuses_nor_restocks(self):
        order = self._order(
            "ORD-2026-COD107",
            status="shipped",
            payment_status="captured",
            payment_method="prepaid",
            payment_id="pay_COD107",
        )
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "PRE-RTO-1")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )


@tag("orders")
class CodRefundGuardTests(CodOrderFactory):
    def _request(self):
        request = RequestFactory().post("/api/v1/admin/orders/1/refund/")
        request.user = self.buyer
        return request

    def test_issue_refund_refuses_cod_pending(self):
        order = self._order("ORD-2026-COD201")
        with self.assertRaises(RefundRefused) as caught:
            issue_refund(
                self._request(),
                order_id=order.pk,
                reason="customer asked",
                idempotency_key="cod-refund-pending",
            )
        self.assertEqual(caught.exception.message, COD_REFUND_REFUSAL)

    def test_issue_refund_refuses_cod_collected(self):
        order = self._order(
            "ORD-2026-COD202", status="delivered", payment_status="cod_collected"
        )
        with self.assertRaises(RefundRefused) as caught:
            issue_refund(
                self._request(),
                order_id=order.pk,
                reason="customer asked",
                idempotency_key="cod-refund-collected",
            )
        self.assertEqual(caught.exception.message, COD_REFUND_REFUSAL)

    def test_reserve_refund_admits_captured_prepaid_unchanged(self):
        order = self._order(
            "ORD-2026-COD203",
            status="delivered",
            payment_status="captured",
            payment_method="prepaid",
            payment_id="pay_COD203",
        )
        reservation = reserve_refund(
            self._request(),
            order_id=order.pk,
            amount=Decimal("10.00"),
            reason="test reservation",
            idempotency_key="prepaid-reserve",
        )
        self.assertFalse(reservation.replayed)
        self.assertEqual(reservation.refund.status, "pending")


@override_settings(COD_ENABLED=True)
@tag("orders")
class CodCancelTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.seed_session_cart([(self.product, 1)])
        self.staff = User.objects.create_user(
            "cod-supp", "cod-supp@example.com", "S3cure-Passphrase!", is_staff=True
        )
        self.staff.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])

    def _staff_client(self):
        client = self.fresh_client()
        client.force_authenticate(self.staff)
        return client

    def test_pre_dispatch_cod_cancel_retains_cod_pending(self):
        res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 201, res.data)
        cancel = self._staff_client().post(
            f"/api/v1/admin/orders/{res.data['id']}/cancel/"
        )
        self.assertEqual(cancel.status_code, 200, cancel.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.status, "cancelled")
        # Cancelled before dispatch = never shipped, payment void: the money
        # state stays cod_pending (never collected), not the gateway's pending.
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertIsNotNone(order.cancelled_at)

    def test_confirmed_unpaid_cod_cancel_succeeds_prepaid_still_refused(self):
        from products.models import StockReservation

        buyer = self.make_user("cod-buyer3")
        cod = Order.objects.create(
            user=buyer,
            order_number="ORD-2026-COD302",
            full_name="Cod Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="cod_pending",
            payment_method="cod",
            total_amount=Decimal("500.00"),
        )
        OrderItem.objects.create(
            order=cod,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
            subtotal=self.product.price,
        )
        hold = StockReservation.objects.create(
            product=self.product,
            order=cod,
            quantity=1,
            expires_at=StockReservation.expiry_from_now(),
        )
        booked = Shipment.objects.create(
            order=cod,
            tracking_number="COD-CANC-BOOKED",
            carrier="Shiprocket",
            status=Shipment.Status.LABEL_CREATED,
            cod_amount=cod.total_amount,
        )
        with mock.patch.object(
            shipping_lifecycle, "cancel_shipment_booking"
        ) as cancel_booking:
            with self.captureOnCommitCallbacks() as after_commit:
                res = self._staff_client().post(
                    f"/api/v1/admin/orders/{cod.id}/cancel/",
                    HTTP_IDEMPOTENCY_KEY="cancel-cod",
                )
            # The carrier is not called while the cancel still holds its locks.
            cancel_booking.assert_not_called()
            for callback in after_commit:
                callback()
        cancel_booking.assert_called_once_with(booked)
        self.assertEqual(res.status_code, 200, res.data)
        cod.refresh_from_db()
        hold.refresh_from_db()
        self.assertEqual(cod.status, "cancelled")
        self.assertEqual(cod.payment_status, "cod_pending")
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)

        prepaid = Order.objects.create(
            user=buyer,
            order_number="ORD-2026-COD303",
            full_name="Prepaid Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            payment_method="prepaid",
            total_amount=Decimal("500.00"),
            razorpay_payment_id="pay_COD303",
        )
        refused = self._staff_client().post(
            f"/api/v1/admin/orders/{prepaid.id}/cancel/"
        )
        self.assertEqual(refused.status_code, 409, refused.data)
        prepaid.refresh_from_db()
        self.assertEqual(prepaid.status, "confirmed")

    def test_post_dispatch_cod_cancel_is_refused_unchanged(self):
        buyer = self.make_user("cod-buyer2")
        order = Order.objects.create(
            user=buyer,
            order_number="ORD-2026-COD301",
            full_name="Cod Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="shipped",
            payment_status="cod_pending",
            payment_method="cod",
            total_amount=Decimal("500.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
            subtotal=self.product.price,
        )
        cancel = self._staff_client().post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(cancel.status_code, 409, cancel.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertIsNone(order.cancelled_at)


@tag("orders")
class CodMultiParcelGuardTests(CodOrderFactory):
    """task: PR216-delta1 -- a COD order has at most one collectable parcel."""

    def setUp(self):
        super().setUp()
        self.provider = ShippingProvider.objects.create(
            code="fake", name="Fake", tracking_url_template=""
        )

    def test_second_cod_booking_via_book_shipment_refused_no_awb(self):
        order = self._order("ORD-2026-COD401")
        self._shipment(order, "COD-FIRST-1", Shipment.Status.LABEL_CREATED)
        fake = FakeShippingAdapter()
        with (
            self.assertLogs("shipping.lifecycle", level="ERROR") as logs,
            self.assertRaises(CodAmountMismatch),
        ):
            book_shipment(order, fake)
        self.assertEqual(fake.bookings, {})
        self.assertEqual(
            list(
                Shipment.objects.filter(order=order).values_list(
                    "tracking_number", flat=True
                )
            ),
            ["COD-FIRST-1"],
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "cod_pending")
        joined = "\n".join(logs.output)
        self.assertIn(str(order.pk), joined)
        self.assertIn("COD-FIRST-1", joined)

    def test_create_booking_intent_refuses_second_cod_parcel(self):
        order = self._order("ORD-2026-COD402")
        first = self._shipment(order, "COD-FIRST-2", Shipment.Status.LABEL_CREATED)
        fake = FakeShippingAdapter()
        with self.assertLogs("shipping.lifecycle", level="ERROR") as logs:
            intent, created = create_booking_intent(order, fake, self.provider)
        self.assertFalse(created)
        self.assertEqual(intent.pk, first.pk)
        self.assertEqual(Shipment.objects.filter(order=order).count(), 1)
        joined = "\n".join(logs.output)
        self.assertIn(str(order.pk), joined)
        self.assertIn("COD-FIRST-2", joined)

    def test_book_intent_parks_second_cod_intent_needs_attention(self):
        order = self._order("ORD-2026-COD403")
        self._shipment(order, "COD-FIRST-3", Shipment.Status.LABEL_CREATED)
        fake = FakeShippingAdapter()
        ref = booking_client_ref(fake, order)
        intent = Shipment.objects.create(
            order=order,
            tracking_number=ref,
            carrier="Fake",
            provider=self.provider,
            status=Shipment.Status.LABEL_CREATED,
            provider_order_id=ref,
            cod_amount=order.total_amount,
            internal_note="booking queued",
        )
        with (
            self.assertLogs("shipping.lifecycle", level="ERROR") as logs,
            self.assertRaises(CodAmountMismatch),
        ):
            book_intent_shipment(intent, fake)
        self.assertEqual(fake.bookings, {})
        intent.refresh_from_db()
        self.assertIn("booking needs_attention:", intent.internal_note)
        self.assertIn("COD-FIRST-3", intent.internal_note)
        self.assertEqual(intent.tracking_number, ref)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        joined = "\n".join(logs.output)
        self.assertIn(str(order.pk), joined)
        self.assertIn("COD-FIRST-3", joined)

    def test_single_cod_booking_still_books(self):
        order = self._order("ORD-2026-COD404")
        fake = FakeShippingAdapter()
        shipment = book_shipment(order, fake)
        self.assertEqual(shipment.tracking_number, f"FAKE{order.pk:08d}")
        self.assertEqual(shipment.cod_amount, Decimal("1000.00"))
        self.assertEqual(Shipment.objects.filter(order=order).count(), 1)

    def test_multi_cod_rto_parks_money_untouched_no_restock(self):
        order = self._order(
            "ORD-2026-COD405", status="shipped", payment_status="cod_pending"
        )
        self._decremented(order, quantity=2)
        first = self._shipment(order, "COD-MULTI-A")
        second = self._shipment(order, "COD-MULTI-B")
        with self.assertLogs("shipping.lifecycle", level="ERROR") as logs:
            append_carrier_scan(second, CarrierScan(status="rto"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )
        self.assertEqual(second.status, Shipment.Status.EXCEPTION)
        # Only the scanned parcel is written; its note names both AWBs.
        self.assertEqual(first.internal_note.count(MULTI_PARCEL_MARKER), 0)
        self.assertIn("COD-MULTI-A", second.internal_note)
        self.assertEqual(second.internal_note.count(MULTI_PARCEL_MARKER), 1)
        joined = "\n".join(logs.output)
        self.assertIn(str(order.pk), joined)
        self.assertIn("COD-MULTI-A", joined)
        self.assertIn("COD-MULTI-B", joined)

        # A later delivered scan on the sibling parks too: still no collect.
        with self.assertLogs("shipping.lifecycle", level="ERROR"):
            append_carrier_scan(first, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-MULTI-A"
            ).count(),
            0,
        )
        self.assertEqual(first.internal_note.count(MULTI_PARCEL_MARKER), 1)
        self.assertEqual(second.internal_note.count(MULTI_PARCEL_MARKER), 1)

    def test_multi_cod_delivered_first_parks_no_collect(self):
        order = self._order(
            "ORD-2026-COD406", status="shipped", payment_status="cod_pending"
        )
        first = self._shipment(order, "COD-MULTI-C")
        second = self._shipment(order, "COD-MULTI-D")
        with self.assertLogs("shipping.lifecycle", level="ERROR") as logs:
            append_carrier_scan(first, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.variant.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, note="cod-sale:COD-MULTI-C"
            ).count(),
            0,
        )
        self.assertEqual(first.internal_note.count(MULTI_PARCEL_MARKER), 1)
        self.assertEqual(second.internal_note.count(MULTI_PARCEL_MARKER), 0)
        joined = "\n".join(logs.output)
        self.assertIn("COD-MULTI-C", joined)
        self.assertIn("COD-MULTI-D", joined)

"""#66 slice: fulfilment/held gates read relational evidence only.

A SALE movement proves a sale through its order FK (note is display text),
and a held capture proves through ``held_for_refund_at`` (audit settlement
detail is display only). The bind->settle lifecycle pins the retained stamp:
a fully refunded hold still cannot be confirmed (#193), can be cancelled.
"""

from decimal import Decimal

from django.db import transaction
from django.test import tag
from django.utils import timezone

from common.models import AuditEvent
from common.testing import ApiTestCase
from orders import state as order_state
from orders.inventory import bind_held_capture
from orders.models import Order, OrderItem, _sale_committed
from products.models import StockMovement, StockReservation

HELD_SHIP = "payment is held for refund and cannot ship"
HELD_CONFIRM = "payment is held for refund and cannot be fulfilled"
HELD_EVIDENCE = (
    "payment is held for refund: captured but no sale committed for this order"
)


@tag("orders")
class RelationalEvidenceTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("stringly-buyer")
        self.product = self.make_product(
            name="Relational Rose", price="900.00", stock=10, category="Floral"
        )

    def _order(
        self,
        *,
        status="confirmed",
        payment_status="captured",
        payment_id="pay_STR1",
        held_at=None,
    ):
        order = Order.objects.create(
            user=self.buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status=status,
            payment_status=payment_status,
            total_amount=Decimal("900.00"),
            razorpay_payment_id=payment_id,
            paid_at=timezone.now(),
            held_for_refund_at=held_at,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
            subtotal=self.product.price,
        )
        return order

    def _movement(self, *, order_fk, note, reason=StockMovement.Reason.SALE):
        return StockMovement.objects.create(
            product=self.product,
            order=order_fk,
            delta=-1,
            reason=reason,
            stock_after=9,
            note=note,
        )

    def test_tampered_note_with_fk_is_sale_evidence(self):
        order = self._order()
        self._movement(order_fk=order, note="Order #999999 tampered")

        self.assertTrue(_sale_committed(order))
        self.assertEqual(order_state.precondition_failures(order, "shipped"), [])

    def test_matching_note_without_fk_is_blind(self):
        order = self._order()
        self._movement(order_fk=None, note=f"Order #{order.pk}")

        self.assertFalse(_sale_committed(order))
        self.assertEqual(
            order_state.precondition_failures(order, "shipped"), [HELD_EVIDENCE]
        )

    def test_matching_note_with_other_orders_fk_is_blind(self):
        order = self._order()
        other = self._order(payment_id="pay_STR2")
        self._movement(order_fk=other, note=f"Order #{order.pk}")

        self.assertFalse(_sale_committed(order))
        self.assertTrue(_sale_committed(other))

    def test_non_sale_movement_with_fk_is_blind(self):
        order = self._order()
        self._movement(
            order_fk=order,
            note=f"Order #{order.pk}",
            reason=StockMovement.Reason.RESTOCK,
        )

        self.assertFalse(_sale_committed(order))

    def test_held_stamp_without_audit_refuses_confirm_and_ship(self):
        order = self._order(held_at=timezone.now())
        self.assertEqual(AuditEvent.objects.filter(order=order).count(), 0)

        self.assertEqual(
            order_state.precondition_failures(order, "confirmed"), [HELD_CONFIRM]
        )
        self.assertEqual(
            order_state.precondition_failures(order, "shipped"), [HELD_SHIP]
        )

    def test_audit_marker_without_stamp_is_blind_when_sold(self):
        order = self._order()
        self._movement(order_fk=order, note="tampered")
        AuditEvent.record(
            "payment.stock_conflict",
            order=order,
            detail={"settlement": "held_for_refund"},
        )

        self.assertEqual(order_state.precondition_failures(order, "confirmed"), [])
        self.assertEqual(order_state.precondition_failures(order, "shipped"), [])

    def test_audit_marker_without_stamp_is_blind_at_confirm(self):
        # No stamp and no sale: confirm ignores the JSON marker entirely;
        # ship still refuses via the relational captured-but-unsold leg.
        order = self._order()
        AuditEvent.record(
            "payment.stock_conflict",
            order=order,
            detail={"settlement": "held_for_refund"},
        )

        self.assertEqual(order_state.precondition_failures(order, "confirmed"), [])
        self.assertEqual(
            order_state.precondition_failures(order, "shipped"), [HELD_EVIDENCE]
        )

    def test_bind_stamps_once_and_settled_hold_still_cannot_confirm(self):
        order = self._order(
            status="pending", payment_status="pending", payment_id=None, held_at=None
        )
        # The pending fixture already carries the bound payment id shape from
        # _order defaults; bind overwrites it with the held gateway id.
        hold = StockReservation.objects.create(
            product=self.product,
            order=order,
            quantity=1,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timezone.timedelta(hours=1),
        )
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            bind_held_capture(
                locked,
                gateway_payment_id="pay_STRHELD1",
                amount_minor=90000,
                source="verify_stock",
            )
        order.refresh_from_db()
        stamped_at = order.held_for_refund_at
        self.assertIsNotNone(stamped_at)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        self.assertEqual(
            order_state.precondition_failures(order, "confirmed"), [HELD_CONFIRM]
        )
        self.assertEqual(
            order_state.precondition_failures(order, "shipped"), [HELD_SHIP]
        )
        self.assertEqual(order_state.precondition_failures(order, "cancelled"), [])

        order.payment_status = "refunded"
        order.save(update_fields=["payment_status"])
        order.refresh_from_db()
        self.assertEqual(order.held_for_refund_at, stamped_at)
        self.assertEqual(
            order_state.precondition_failures(order, "confirmed"), [HELD_CONFIRM]
        )
        self.assertEqual(order_state.precondition_failures(order, "cancelled"), [])
        self.assertEqual(
            order_state.precondition_failures(order, "shipped"),
            ["payment must be captured (is 'refunded')"],
        )

    def test_stale_full_save_cannot_erase_held_stamp(self):
        # Devin round on #200: a copy loaded before the bind must not write
        # its stale NULL stamp when it full-saves after the bind commits.
        order = self._order(
            status="pending", payment_status="pending", payment_id=None, held_at=None
        )
        stale = Order.objects.get(pk=order.pk)
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            bind_held_capture(
                locked,
                gateway_payment_id="pay_STRHELD3",
                amount_minor=90000,
                source="webhook_stock",
            )
        order.refresh_from_db()
        self.assertIsNotNone(order.held_for_refund_at)

        stale.city = "StaleCity"
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            stale.save()
        updates = [
            q["sql"] for q in captured.captured_queries if q["sql"].startswith("UPDATE")
        ]
        self.assertTrue(updates)
        for sql in updates:
            self.assertNotIn('"held_for_refund_at"', sql)
        order.refresh_from_db()
        self.assertEqual(order.city, "StaleCity")
        self.assertIsNotNone(order.held_for_refund_at)

        # A deliberate in-memory stamp edit is refused on full save, like paid_at.
        stale.held_for_refund_at = timezone.now()
        with self.assertRaises(ValueError) as raised:
            stale.save()
        self.assertIn("held_for_refund_at", str(raised.exception))

    def test_bind_preserves_an_existing_held_stamp(self):
        existing = timezone.now()
        order = self._order(
            status="pending",
            payment_status="pending",
            payment_id=None,
            held_at=existing,
        )

        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            bind_held_capture(
                locked,
                gateway_payment_id="pay_STRHELD2",
                amount_minor=90000,
                source="verify_coupon",
            )
        order.refresh_from_db()

        self.assertEqual(order.held_for_refund_at, existing)

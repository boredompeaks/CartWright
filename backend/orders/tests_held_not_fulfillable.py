"""Held captures must not be fulfillable (#158).

A webhook-held capture binds the gateway payment (captured dimension, bound
``razorpay_payment_id``, ``paid_at``) while refusing the sale: holds are
RELEASED, never CONVERTED, and no SALE stock movement is ledgered. Such an
order's money must be refunded, so the shipped precondition refuses it with a
named reason, while a genuinely sold order (SALE movement and/or CONVERTED
holds) ships unchanged and a held order stays refundable. Rows are
constructed directly in the shapes the base writers leave (webhook-held on
``5cf5ff0``; the verify-held writer in #162 converges on identical fields).
"""

import itertools
import uuid
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import tag
from django.utils import timezone

from common.roles import ROLE_FINANCE, ROLE_SUPPORT
from common.testing import ApiTestCase
from orders import state as order_state
from orders.models import Order, OrderItem, Refund
from products.models import StockMovement, StockReservation

HELD_REASON = (
    "payment is held for refund: captured but no sale committed for this order"
)


@tag("orders")
class HeldCaptureShipPreconditionTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="900.00", stock=10, category="Floral"
        )

    def _order(
        self,
        *,
        status="confirmed",
        payment_status="captured",
        payment_method="prepaid",
        payment_id="pay_HELD1",
        paid=True,
        total="900.00",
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
            payment_method=payment_method,
            total_amount=Decimal(total),
            razorpay_payment_id=payment_id,
            paid_at=timezone.now() if paid else None,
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

    def _hold(self, order, status):
        return StockReservation.objects.create(
            product=self.product,
            order=order,
            quantity=1,
            status=status,
            expires_at=timezone.now() + timezone.timedelta(hours=1),
        )

    def _movement(self, order, *, reason=StockMovement.Reason.SALE, note=None):
        return StockMovement.objects.create(
            product=self.product,
            order=order,
            delta=-1,
            reason=reason,
            stock_after=9,
            note=f"Order #{order.pk}" if note is None else note,
        )

    def _ship_reasons(self, order):
        return order_state.precondition_failures(order, "shipped")

    def test_webhook_held_shape_fails_ship_precondition_with_named_reason(self):
        # Captured+bound+paid_at, holds released, no SALE: webhook-held row.
        # PR172-merge: pending hits the #162 marker gate first at ship;
        # confirmed marker-less isolates the #172 evidence gate.
        order = self._order(status="pending")
        self._hold(order, StockReservation.Status.RELEASED)

        self.assertEqual(
            self._ship_reasons(order),
            ["payment is held for refund and cannot ship"],
        )
        confirmed = self._order(payment_id="pay_HELDCONF")
        self._hold(confirmed, StockReservation.Status.RELEASED)

        self.assertEqual(self._ship_reasons(confirmed), [HELD_REASON])

    def test_stale_held_stamp_with_sale_is_refused_by_held_gate_only(self):
        # PR172-merge probe: SALE+CONVERTED passes the evidence gate, so
        # only the stale #162 held stamp can refuse this ship.
        from orders.models import _sale_committed

        order = self._order(payment_id="pay_STALEMARKER")
        self._hold(order, StockReservation.Status.CONVERTED)
        self._movement(order)
        Order.objects.filter(pk=order.pk).update(held_for_refund_at=timezone.now())
        order.refresh_from_db()

        self.assertTrue(_sale_committed(order))
        self.assertEqual(
            self._ship_reasons(order),
            ["payment is held for refund and cannot ship"],
        )

    def test_held_capture_without_any_hold_rows_fails(self):
        # Directly constructed held shape: no sale evidence exists at all.
        order = self._order()

        self.assertEqual(self._ship_reasons(order), [HELD_REASON])

    def test_partially_refunded_held_capture_fails(self):
        order = self._order(payment_status="partially_refunded")
        self._hold(order, StockReservation.Status.RELEASED)

        self.assertEqual(self._ship_reasons(order), [HELD_REASON])

    def test_sold_order_with_sale_movement_and_converted_holds_passes(self):
        order = self._order()
        self._hold(order, StockReservation.Status.CONVERTED)
        self._movement(order)

        self.assertEqual(self._ship_reasons(order), [])

    def test_partially_refunded_sold_order_passes(self):
        order = self._order(payment_status="partially_refunded")
        self._hold(order, StockReservation.Status.CONVERTED)
        self._movement(order)

        self.assertEqual(self._ship_reasons(order), [])

    def test_sale_movement_alone_is_sale_evidence(self):
        # A released hold beside a SALE ledger row is a sold order whose
        # hold paperwork was rewritten; the ledger row is the sale.
        order = self._order()
        self._hold(order, StockReservation.Status.RELEASED)
        self._movement(order)

        self.assertEqual(self._ship_reasons(order), [])

    def test_converted_hold_alone_is_sale_evidence(self):
        order = self._order()
        self._hold(order, StockReservation.Status.CONVERTED)

        self.assertEqual(self._ship_reasons(order), [])

    def test_another_orders_sale_movement_is_not_this_orders_sale(self):
        other = self._order(payment_id="pay_OTHER1")
        self._movement(other)
        order = self._order(payment_id="pay_HELD2")
        self._hold(order, StockReservation.Status.RELEASED)

        self.assertEqual(self._ship_reasons(order), [HELD_REASON])

    def test_a_non_sale_movement_for_this_order_is_not_sale_evidence(self):
        order = self._order()
        self._hold(order, StockReservation.Status.RELEASED)
        self._movement(order, reason=StockMovement.Reason.RESTOCK)

        self.assertEqual(self._ship_reasons(order), [HELD_REASON])

    def test_captured_and_bound_without_paid_at_is_not_held(self):
        # Legacy captured rows predate the paid_at stamp; with no capture
        # stamp they are not the held shape and keep shipping as before.
        order = self._order(paid=False)

        self.assertEqual(self._ship_reasons(order), [])

    def test_captured_and_paid_without_a_bound_payment_id_is_not_held(self):
        order = self._order(payment_id="")

        self.assertEqual(self._ship_reasons(order), [])

    def test_pending_unpaid_still_fails_with_the_existing_reason(self):
        order = self._order(payment_status="pending", payment_id="", paid=False)

        self.assertEqual(
            self._ship_reasons(order),
            ["payment must be captured (is 'pending')"],
        )

    def test_cod_waives_the_capture_and_held_checks(self):
        # F3: the waiver now keys on the honest cod_pending money state, not
        # the method label alone (COD + captured/pending rows refuse in
        # orders.tests_cod_states).
        order = self._order(
            payment_method="cod",
            payment_status="cod_pending",
            payment_id=None,
            paid=False,
        )
        self._hold(order, StockReservation.Status.RELEASED)

        self.assertEqual(self._ship_reasons(order), [])

    def _support_client(self, username="supp-held"):
        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        from django.contrib.auth.models import Group

        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(user)
        return client

    def test_held_order_cannot_be_fulfilled_through_the_fulfil_seam(self):
        order = self._order(status="pending")
        self._hold(order, StockReservation.Status.RELEASED)
        client = self._support_client()

        # PR172-merge: #162 refuses pending->confirmed first (409, stays
        # pending); confirmed marker-less then isolates the #172 gate.
        res = client.post(f"/api/v1/admin/orders/{order.id}/fulfill/", {})
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["details"]["preconditions"],
            ["payment is held for refund and cannot be fulfilled"],
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.fulfilment_status, "unfulfilled")

        confirmed = self._order(payment_id="pay_HELDSEAM")
        self._hold(confirmed, StockReservation.Status.RELEASED)
        res = client.post(f"/api/v1/admin/orders/{confirmed.id}/fulfill/", {})
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["details"]["preconditions"],
            [HELD_REASON],
        )
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, "confirmed")
        self.assertEqual(confirmed.fulfilment_status, "unfulfilled")

    def test_sold_order_ships_through_the_fulfil_seam(self):
        order = self._order()
        self._hold(order, StockReservation.Status.CONVERTED)
        self._movement(order)
        client = self._support_client("supp-sold")

        res = client.post(f"/api/v1/admin/orders/{order.id}/fulfill/", {})

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")

    def test_a_held_order_stays_refundable_through_the_refund_seam(self):
        # The ship gate must not strand the money: the same held row refunds
        # end-to-end against the bound payment id.
        finance = User.objects.create_user(
            "finheld", "finheld@example.com", "S3cure-Passphrase!", is_staff=True
        )
        from django.contrib.auth.models import Group

        finance.groups.add(Group.objects.get_or_create(name=ROLE_FINANCE)[0])
        client = self.fresh_client()
        client.force_authenticate(finance)
        gateway = self.razorpay_mock()
        counter = itertools.count(1)
        gateway.refund.create.side_effect = lambda *_args, **_kwargs: {
            "id": f"rfnd_HELD{next(counter)}",
            "status": "processed",
        }

        order = self._order(status="pending", payment_id="pay_HELDREFUND")
        self._hold(order, StockReservation.Status.RELEASED)

        res = client.post(
            f"/api/v1/admin/orders/{order.id}/refund/",
            {"reason": "Held capture: no sale committed"},
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"held-refund-{uuid.uuid4().hex}",
        )

        self.assertEqual(res.status_code, 201, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.status, "pending")
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_HELD1")
        gateway.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_HELDREFUND",
                "amount": 90000,
                "notes": {
                    "refund_attempt": f"refund-{refund.pk}-order-{refund.order_id}"
                },
            },
            headers={
                "X-Refund-Idempotency": f"refund-{refund.pk}-order-{refund.order_id}"
            },
            timeout=10,
        )

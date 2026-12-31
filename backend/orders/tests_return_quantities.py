"""#106 residual: per-line return quantities and delivered/received stamps.

Pins (all fail on base, where ReturnRequestLine and the two stamp columns do
not exist): a return records quantities per order line, over-return is
refused, partial/full/legacy returns keep the refund seam consistent with
the recorded quantities, and ``delivered_at`` (the order delivery the window
anchors on, snapshotted at filing) is never conflated with ``received_at``
(stamped only by the ->received transition), both immutable once set.
"""

import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Q, Sum
from django.test import RequestFactory, TransactionTestCase
from django.utils import timezone

from common.testing import ApiTestCase
from orders.models import Order, OrderItem, Refund, ReturnRequest, ReturnRequestLine
from orders.refunds import RefundRefused
from orders.returns import (
    ReturnTransitionRefused,
    refund_amount_for_return,
    refund_due_for_return,
    transition_return,
)
from orders.serializers import ReturnRequestLineSerializer, ReturnRequestSerializer
from orders.state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    fulfilment_for_status,
    payment_for_status,
)

CREATE_URL = "/api/v1/store/orders/returns/"
REASON = ReturnRequest.ReasonCode.DAMAGED


class ReturnQuantityTestCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.gateway = self.razorpay_mock()
        self.gateway.refund.create.return_value = {
            "id": "rfnd_QTY_DEFAULT",
            "status": "processed",
        }
        self.buyer = self.make_user("qty-buyer")
        self.staff = User.objects.create_superuser(
            username="qty-staff",
            email="qty-staff@example.com",
            password="S3cure-Passphrase!",
        )
        self.factory = RequestFactory()
        self.order = self._order("QTY-2026-000001", status="delivered")
        self.item_a = OrderItem.objects.create(
            order=self.order,
            product_name="Rose A",
            price=Decimal("500.00"),
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        self.item_b = OrderItem.objects.create(
            order=self.order,
            product_name="Oud B",
            price=Decimal("300.00"),
            quantity=1,
            subtotal=Decimal("300.00"),
        )
        self.other_order = self._order("QTY-2026-000002", status="delivered")
        self.other_item = OrderItem.objects.create(
            order=self.other_order,
            product_name="Other",
            price=Decimal("100.00"),
            quantity=1,
            subtotal=Decimal("100.00"),
        )
        res, token = self.api_login(self.buyer.username)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(token, res.data)

    def _order(self, order_number, status="delivered"):
        order = Order.objects.create(
            user=self.buyer,
            order_number=order_number,
            full_name="Qty Buyer",
            phone="9876500099",
            address="1 Qty Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status=status,
            total_amount=Decimal("1300.00"),
            payment_status=payment_for_status(status),
            fulfilment_status=fulfilment_for_status(status),
        )
        updates = {}
        if order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES:
            updates["razorpay_payment_id"] = f"pay_{order_number}"
        if status == "delivered":
            updates["delivered_at"] = timezone.now()
        if updates:
            Order.objects.filter(pk=order.pk).update(**updates)
            order.refresh_from_db()
        return order

    def ask(self, order, lines=None):
        payload = {
            "order_number": order.order_number,
            "reason_code": REASON,
            "reason_note": "seal broken",
        }
        if lines is not None:
            payload["lines"] = lines
        return self.client.post(CREATE_URL, payload, format="json")

    def staff_request(self):
        request = self.factory.post("/admin/orders/returnrequest/")
        request.user = self.staff
        return request

    def walk(self, row, *targets):
        current = row
        for target in targets:
            current = transition_return(
                self.staff_request(),
                current,
                from_status=current.status,
                to_status=target,
            )
        return current


class LineRecordingTests(ReturnQuantityTestCase):
    def test_a_partial_return_records_only_the_named_line_quantity(self):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(res.data["lines"]), 1)
        line = res.data["lines"][0]
        self.assertEqual(line["order_item"], self.item_a.pk)
        self.assertEqual(line["quantity_returned"], 1)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(
            [(line.order_item_id, line.quantity_returned) for line in row.lines.all()],
            [(self.item_a.pk, 1)],
        )

    def test_a_full_return_records_every_ordered_quantity(self):
        res = self.ask(
            self.order,
            lines=[
                {"order_item": self.item_a.pk, "quantity_returned": 2},
                {"order_item": self.item_b.pk, "quantity_returned": 1},
            ],
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            {
                line["order_item"]: line["quantity_returned"]
                for line in res.data["lines"]
            },
            {self.item_a.pk: 2, self.item_b.pk: 1},
        )

    def test_a_legacy_return_without_lines_reads_back_as_an_empty_list(self):
        res = self.ask(self.order)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["lines"], [])
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(row.lines.count(), 0)


class OverReturnRefusedTests(ReturnQuantityTestCase):
    def test_quantity_above_the_ordered_quantity_is_refused_and_writes_nothing(self):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 3}]
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(ReturnRequest.objects.filter(order=self.order).exists())

    def test_an_item_from_another_order_is_refused_and_writes_nothing(self):
        res = self.ask(
            self.order,
            lines=[{"order_item": self.other_item.pk, "quantity_returned": 1}],
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(ReturnRequest.objects.filter(order=self.order).exists())

    def test_a_duplicated_line_is_refused(self):
        res = self.ask(
            self.order,
            lines=[
                {"order_item": self.item_a.pk, "quantity_returned": 1},
                {"order_item": self.item_a.pk, "quantity_returned": 1},
            ],
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(ReturnRequest.objects.filter(order=self.order).exists())

    def test_malformed_quantities_are_refused(self):
        for bad in (0, -1, True, "1", 1.5, None):
            with self.subTest(bad=bad):
                res = self.ask(
                    self.order,
                    lines=[{"order_item": self.item_a.pk, "quantity_returned": bad}],
                )
                self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(ReturnRequest.objects.filter(order=self.order).exists())

    def test_cumulative_returns_cannot_exceed_the_ordered_quantity(self):
        first = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 2}]
        )
        self.assertEqual(first.status_code, 201, first.data)
        row = ReturnRequest.objects.get(pk=first.data["id"])
        # A rejected request returned nothing: its quantities do not count.
        self.walk(row, ReturnRequest.Status.REJECTED)

        second = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 2}]
        )
        self.assertEqual(second.status_code, 201, second.data)
        row2 = ReturnRequest.objects.get(pk=second.data["id"])
        self.walk(
            row2,
            ReturnRequest.Status.APPROVED,
            ReturnRequest.Status.RECEIVED,
            ReturnRequest.Status.INSPECTED,
            ReturnRequest.Status.CLOSED,
        )

        third = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )
        self.assertEqual(third.status_code, 400, third.data)

    def test_direct_orm_lines_are_validated_too(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        with self.assertRaises(ValueError):
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.item_a, quantity_returned=3
            )
        with self.assertRaises(ValueError):
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.other_item, quantity_returned=1
            )
        with self.assertRaises(ValueError):
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.item_a, quantity_returned=0
            )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReturnRequestLine.objects.bulk_create(
                    [
                        ReturnRequestLine(
                            return_request=row,
                            order_item=self.item_b,
                            quantity_returned=0,
                        )
                    ]
                )


class TimestampTests(ReturnQuantityTestCase):
    def test_delivered_at_snapshots_the_order_delivery_and_received_at_starts_null(
        self,
    ):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNotNone(res.data["delivered_at"])
        self.assertIsNone(res.data["received_at"])
        self.order.refresh_from_db()
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(row.delivered_at, self.order.delivered_at)

    def test_an_undelivered_order_snapshots_no_delivery(self):
        pending = self._order("QTY-2026-000003", status="confirmed")
        OrderItem.objects.create(
            order=pending,
            product_name="X",
            price=Decimal("10.00"),
            quantity=1,
            subtotal=Decimal("10.00"),
        )
        res = self.ask(pending, lines=[])

        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data["delivered_at"])

    def test_received_at_is_stamped_only_by_the_received_transition(self):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )
        row = ReturnRequest.objects.get(pk=res.data["id"])
        delivered_stamp = row.delivered_at
        self.assertIsNotNone(delivered_stamp)

        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertIsNone(approved.received_at)
        self.assertEqual(approved.delivered_at, delivered_stamp)

        received = self.walk(approved, ReturnRequest.Status.RECEIVED)
        self.assertIsNotNone(received.received_at)
        self.assertEqual(received.delivered_at, delivered_stamp)
        self.assertNotEqual(received.received_at, received.delivered_at)

        inspected = self.walk(received, ReturnRequest.Status.INSPECTED)
        self.assertEqual(inspected.received_at, received.received_at)

    def test_stamps_are_immutable_once_set(self):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )
        row = ReturnRequest.objects.get(pk=res.data["id"])
        row.received_at = timezone.now()
        row.save(update_fields=["received_at"])
        mutated = timezone.now()
        row.received_at = mutated
        with self.assertRaises(ValueError):
            row.save(update_fields=["received_at"])

        row.refresh_from_db()
        row.delivered_at = mutated
        with self.assertRaises(ValueError):
            row.save(update_fields=["delivered_at"])

        with self.assertRaises(ValueError):
            ReturnRequest.objects.filter(pk=row.pk).update(received_at=mutated)
        with self.assertRaises(ValueError):
            ReturnRequest.objects.filter(pk=row.pk).update(delivered_at=mutated)

    def test_stamps_cannot_be_forged_on_create(self):
        # PR182-delta1: an unsaved row carrying a stamp is a forgery.
        forged = timezone.now()
        with self.assertRaises(ValueError):
            ReturnRequest.objects.create(
                order=self.order, reason_code=REASON, delivered_at=forged
            )
        with self.assertRaises(ValueError):
            ReturnRequest.objects.create(
                order=self.order, reason_code=REASON, received_at=forged
            )
        self.assertFalse(ReturnRequest.objects.filter(order=self.order).exists())


class RefundAmountFromLinesTests(ReturnQuantityTestCase):
    def test_a_partial_return_refunds_returned_quantity_times_price(self):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        approved = self.walk(row, ReturnRequest.Status.APPROVED)

        self.assertIsNotNone(approved.refund_id)
        self.assertEqual(approved.refund.amount, Decimal("500.00"))
        self.assertEqual(approved.refund.kind, "partial")
        self.order.refresh_from_db()
        self.assertEqual(self.order.refundable_remaining, Decimal("800.00"))

    def test_a_full_return_refunds_the_whole_remaining_balance(self):
        res = self.ask(
            self.order,
            lines=[
                {"order_item": self.item_a.pk, "quantity_returned": 2},
                {"order_item": self.item_b.pk, "quantity_returned": 1},
            ],
        )
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        approved = self.walk(row, ReturnRequest.Status.APPROVED)

        self.assertEqual(approved.refund.amount, Decimal("1300.00"))

    def test_a_legacy_return_without_lines_refunds_the_remaining_balance(self):
        res = self.ask(self.order)
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        approved = self.walk(row, ReturnRequest.Status.APPROVED)

        self.assertEqual(approved.refund.amount, Decimal("1300.00"))


class GuardAndSchemaPinTests(ReturnQuantityTestCase):
    """Boundary pins for the guards the behaviour tests above exercise only
    in passing: exact refusal wording, the cumulative boundary, bulk-update
    refusal, schema shape, and the stale-writer receipt race."""

    def test_bulk_paths_refuse_the_stamps_with_the_operator_message(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        row.received_at = timezone.now()
        expected = (
            "ReturnRequest.received_at is immutable once set and is "
            "stamped only by the return lifecycle; a bulk update "
            "cannot write it."
        )
        with self.assertRaises(ValueError) as caught:
            ReturnRequest.objects.filter(pk=row.pk).update(received_at=row.received_at)
        self.assertEqual(str(caught.exception), expected)
        with self.assertRaises(ValueError) as caught:
            ReturnRequest.objects.bulk_update([row], ["received_at"])
        self.assertEqual(str(caught.exception), expected)
        with self.assertRaises(ValueError) as caught:
            ReturnRequest.objects.bulk_update([row], ["delivered_at"])
        self.assertEqual(
            str(caught.exception),
            expected.replace("received_at", "delivered_at"),
        )

    def test_the_transition_refusal_message_is_exact(self):
        row = ReturnRequest.objects.create(
            order=self.order, reason_code=REASON, status=ReturnRequest.Status.REJECTED
        )
        row.status = ReturnRequest.Status.APPROVED
        with self.assertRaises(ValueError) as caught:
            row.save()
        self.assertEqual(
            str(caught.exception),
            f"ReturnRequest #{row.pk} cannot move from 'rejected' to "
            f"'approved'. Allowed from 'rejected': nothing.",
        )

    def test_a_negative_quantity_is_refused_by_the_line_guard(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        with self.assertRaises(ValueError) as caught:
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.item_a, quantity_returned=-1
            )
        self.assertEqual(str(caught.exception), "quantity_returned must be at least 1")

    def test_the_immutability_refusal_names_the_committed_instant(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        committed = timezone.now()
        row.received_at = committed
        row.save(update_fields=["received_at"])
        row.received_at = timezone.now()
        with self.assertRaises(ValueError) as caught:
            row.save(update_fields=["received_at"])
        self.assertEqual(
            str(caught.exception),
            f"ReturnRequest.received_at is immutable once set "
            f"({committed!r}); refusing to rewrite it.",
        )

    def test_line_guard_messages_are_exact(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        with self.assertRaises(ValueError) as caught:
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.item_a, quantity_returned=0
            )
        self.assertEqual(str(caught.exception), "quantity_returned must be at least 1")
        with self.assertRaises(ValueError) as caught:
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.other_item, quantity_returned=1
            )
        self.assertEqual(
            str(caught.exception),
            "order_item does not belong to the return request's order",
        )
        with self.assertRaises(ValueError) as caught:
            ReturnRequestLine.objects.create(
                return_request=row, order_item=self.item_a, quantity_returned=3
            )
        self.assertEqual(
            str(caught.exception),
            "quantity_returned (3) exceeds the ordered quantity (2) for this line",
        )

    def test_the_cumulative_refusal_message_and_boundary(self):
        closed = ReturnRequest.objects.create(
            order=self.order, reason_code=REASON, status=ReturnRequest.Status.CLOSED
        )
        ReturnRequestLine.objects.create(
            return_request=closed, order_item=self.item_a, quantity_returned=1
        )
        # Exactly the ordered quantity across returns is allowed...
        second = ReturnRequest.objects.create(
            order=self.order, reason_code=REASON, status=ReturnRequest.Status.CLOSED
        )
        ReturnRequestLine.objects.create(
            return_request=second, order_item=self.item_a, quantity_returned=1
        )
        # ...one more is the cumulative refusal, worded exactly.
        third = ReturnRequest.objects.create(
            order=self.order, reason_code=REASON, status=ReturnRequest.Status.CLOSED
        )
        with self.assertRaises(ValueError) as caught:
            ReturnRequestLine.objects.create(
                return_request=third, order_item=self.item_a, quantity_returned=1
            )
        self.assertEqual(
            str(caught.exception),
            "cumulative quantity_returned (3) exceeds the "
            "ordered quantity (2) for this line",
        )

    def test_updating_a_line_does_not_count_itself_towards_the_cumulative(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        line = ReturnRequestLine.objects.create(
            return_request=row, order_item=self.item_a, quantity_returned=1
        )
        line.quantity_returned = 2
        line.save()
        self.assertEqual(line.quantity_returned, 2)

    def test_clean_validates_a_line_for_forms(self):
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        bad = ReturnRequestLine(
            return_request=row, order_item=self.item_a, quantity_returned=3
        )
        with self.assertRaises(ValidationError):
            bad.full_clean()

    def test_the_delivered_snapshot_is_taken_only_at_filing(self):
        pending = self._order("QTY-2026-000003", status="confirmed")
        item = OrderItem.objects.create(
            order=pending,
            product_name="X",
            price=Decimal("10.00"),
            quantity=1,
            subtotal=Decimal("10.00"),
        )
        res = self.ask(pending, lines=[{"order_item": item.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data["delivered_at"])

        Order.objects.filter(pk=pending.pk).update(delivered_at=timezone.now())
        row = ReturnRequest.objects.get(pk=res.data["id"])
        row.reason_note = "updated after the order was delivered"
        row.save(update_fields=["reason_note"])
        self.assertIsNone(row.delivered_at)

    def test_a_receipt_committed_by_another_writer_wins_over_a_stale_stamp(self):
        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )
        row = ReturnRequest.objects.get(pk=res.data["id"])
        approved = self.walk(row, ReturnRequest.Status.APPROVED)

        committed = timezone.now()
        other = ReturnRequest.objects.get(pk=row.pk)
        other.received_at = committed
        other.save(update_fields=["received_at"])

        stale = ReturnRequest.objects.get(pk=row.pk)
        stale.received_at = None
        transition_return(
            self.staff_request(),
            stale,
            from_status=ReturnRequest.Status.APPROVED,
            to_status=ReturnRequest.Status.RECEIVED,
        )
        row.refresh_from_db()
        self.assertEqual(row.received_at, committed)
        self.assertEqual(approved.status, ReturnRequest.Status.APPROVED)

    def test_a_full_return_amount_is_the_remaining_balance_not_the_subtotal(self):
        # total (1500) deliberately differs from the merchandise subtotal
        # (1300): a full return must refund the balance (shipping included
        # in the seam's None rule), a partial the lines at frozen prices.
        order = Order.objects.create(
            user=self.buyer,
            order_number="QTY-2026-000004",
            full_name="Qty Buyer",
            phone="9876500099",
            address="1 Qty Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal("1500.00"),
            payment_status="captured",
            fulfilment_status="fulfilled",
        )
        Order.objects.filter(pk=order.pk).update(
            razorpay_payment_id="pay_QTY-2026-000004", delivered_at=timezone.now()
        )
        item_a = OrderItem.objects.create(
            order=order,
            product_name="Rose A",
            price=Decimal("500.00"),
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        item_b = OrderItem.objects.create(
            order=order,
            product_name="Oud B",
            price=Decimal("300.00"),
            quantity=1,
            subtotal=Decimal("300.00"),
        )
        full = self.ask(
            order,
            lines=[
                {"order_item": item_a.pk, "quantity_returned": 2},
                {"order_item": item_b.pk, "quantity_returned": 1},
            ],
        )
        self.assertEqual(full.status_code, 201, full.data)
        self.assertIsNone(
            refund_amount_for_return(ReturnRequest.objects.get(pk=full.data["id"]))
        )

        partial_order = Order.objects.create(
            user=self.buyer,
            order_number="QTY-2026-000005",
            full_name="Qty Buyer",
            phone="9876500099",
            address="1 Qty Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal("1500.00"),
            payment_status="captured",
            fulfilment_status="fulfilled",
        )
        Order.objects.filter(pk=partial_order.pk).update(
            razorpay_payment_id="pay_QTY-2026-000005", delivered_at=timezone.now()
        )
        item = OrderItem.objects.create(
            order=partial_order,
            product_name="Rose A",
            price=Decimal("500.00"),
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        partial = self.ask(
            partial_order, lines=[{"order_item": item.pk, "quantity_returned": 1}]
        )
        self.assertEqual(partial.status_code, 201, partial.data)
        self.assertEqual(
            refund_amount_for_return(ReturnRequest.objects.get(pk=partial.data["id"])),
            Decimal("500.00"),
        )

    def test_the_line_and_stamp_schema_shape_is_pinned(self):
        for field_name in ("delivered_at", "received_at"):
            field = ReturnRequest._meta.get_field(field_name)
            self.assertTrue(field.null, field_name)
            self.assertTrue(field.blank, field_name)
        meta = ReturnRequestLine._meta
        self.assertEqual(meta.ordering, ("id",))
        self.assertEqual(meta.verbose_name, "return request line")
        self.assertEqual(meta.verbose_name_plural, "return request lines")
        self.assertEqual(
            meta.get_field("return_request").remote_field.related_name, "lines"
        )
        self.assertEqual(
            meta.get_field("order_item").remote_field.related_name, "return_lines"
        )
        names = {constraint.name for constraint in meta.constraints}
        self.assertEqual(
            names, {"orders_returnline_req_item_uidx", "orders_returnline_qty_ck"}
        )
        check = next(
            c for c in meta.constraints if c.name == "orders_returnline_qty_ck"
        )
        self.assertEqual(check.condition, Q(quantity_returned__gte=1))
        row = ReturnRequest.objects.create(order=self.order, reason_code=REASON)
        line = ReturnRequestLine.objects.create(
            return_request=row, order_item=self.item_a, quantity_returned=1
        )
        self.assertEqual(
            str(line), f"Return line #{line.pk}: 1 of order item #{self.item_a.pk}"
        )

    def test_the_line_projection_is_read_only(self):
        for name, field in ReturnRequestLineSerializer().fields.items():
            self.assertTrue(field.read_only, name)
        self.assertTrue(ReturnRequestSerializer().fields["lines"].read_only)


class DevinRegressionTests(ReturnQuantityTestCase):
    """The three PR #182 review findings, pinned behaviourally."""

    def _custom_order(self, order_number, total, discount="0.00"):
        order = Order.objects.create(
            user=self.buyer,
            order_number=order_number,
            full_name="Qty Buyer",
            phone="9876500099",
            address="1 Qty Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal(total),
            discount_amount=Decimal(discount),
            payment_status="captured",
            fulfilment_status="fulfilled",
        )
        Order.objects.filter(pk=order.pk).update(
            razorpay_payment_id=f"pay_{order_number}", delivered_at=timezone.now()
        )
        order.refresh_from_db()
        return order

    def _item(self, order, name, price, quantity):
        return OrderItem.objects.create(
            order=order,
            product_name=name,
            price=Decimal(price),
            quantity=quantity,
            subtotal=Decimal(price) * quantity,
        )

    def test_a_discounted_partial_return_allocates_the_discount_pro_rata(self):
        # Gross lines are 800+200 with a 300 coupon: the customer paid 700.
        # Returning the 800 line alone must ask for its net share (560),
        # not the gross 800 the seam would refuse against the balance.
        order = self._custom_order("QTY-2026-000010", "700.00", discount="300.00")
        big = self._item(order, "Big", "800.00", 1)
        self._item(order, "Small", "200.00", 1)

        res = self.ask(order, lines=[{"order_item": big.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("560.00"))

        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("560.00"))
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("140.00"))

    def test_the_discount_allocation_boundaries(self):
        # A half-unit discount still allocates (799.60, not the gross 800).
        order = self._custom_order("QTY-2026-000012", "999.50", discount="0.50")
        big = self._item(order, "Big", "800.00", 1)
        self._item(order, "Small", "200.00", 1)
        res = self.ask(order, lines=[{"order_item": big.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("799.60"))

        # Merchandise of exactly one unit still allocates (0.25, not 0.50).
        tiny = self._custom_order("QTY-2026-000013", "0.50", discount="0.50")
        one = self._item(tiny, "One", "0.50", 1)
        self._item(tiny, "Two", "0.50", 1)
        res = self.ask(tiny, lines=[{"order_item": one.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("0.25"))

        # Zero merchandise never divides, whatever the discount row says.
        free_order = self._custom_order("QTY-2026-000014", "0.00", discount="5.00")
        sample = self._item(free_order, "Sample", "0.00", 1)
        self._item(free_order, "Sample two", "0.00", 1)
        res = self.ask(
            free_order, lines=[{"order_item": sample.pk, "quantity_returned": 1}]
        )
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("0.00"))

    def test_split_returns_sweep_the_rounding_remainder_on_completion(self):
        # Three 10.00 lines, 10.00 discount, paid 20.00. Each single-line
        # return allocates 10 x 20/30 = 6.67 (rounded); the completing
        # return must sweep the remaining 6.66 instead of asking 6.67
        # against a 6.66 balance and dead-ending at the seam.
        self.gateway.refund.create.side_effect = [
            {"id": "rfnd_SPLIT_A", "status": "processed"},
            {"id": "rfnd_SPLIT_B", "status": "processed"},
            {"id": "rfnd_SPLIT_C", "status": "processed"},
        ]
        order = self._custom_order("QTY-2026-000015", "20.00", discount="10.00")
        items = [self._item(order, f"Part {n}", "10.00", 1) for n in "ABC"]

        amounts = []
        for item in items:
            res = self.ask(
                order, lines=[{"order_item": item.pk, "quantity_returned": 1}]
            )
            self.assertEqual(res.status_code, 201, res.data)
            row = ReturnRequest.objects.get(pk=res.data["id"])
            approved = self.walk(
                row,
                ReturnRequest.Status.APPROVED,
                ReturnRequest.Status.RECEIVED,
                ReturnRequest.Status.INSPECTED,
                ReturnRequest.Status.CLOSED,
            )
            amounts.append(approved.refund.amount)

        self.assertEqual(amounts, [Decimal("6.67"), Decimal("6.67"), Decimal("6.66")])
        self.assertEqual(sum(amounts, Decimal("0.00")), Decimal("20.00"))
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_a_non_completing_partial_is_capped_at_the_remaining_balance(self):
        # Merchandise 4.76, discount 0.58, paid 4.18. Five prior single-line
        # returns allocate 0.52+0.40+0.60+1.61+0.54=3.67, leaving 0.51; the
        # next line allocates 0.52, but a 0.01 line stays unreturned, so this
        # partial cannot sweep and must ask for exactly the 0.51 remaining.
        self.gateway.refund.create.side_effect = [
            {"id": f"rfnd_CAP_{n}", "status": "processed"} for n in range(6)
        ]
        order = self._custom_order("QTY-2026-000021", "4.18", discount="0.58")
        prices = ["0.59", "0.45", "0.68", "1.83", "0.61", "0.59", "0.01"]
        items = [
            self._item(order, f"Part {n}", price, 1) for n, price in enumerate(prices)
        ]

        amounts = []
        for item in items[:5]:
            res = self.ask(
                order, lines=[{"order_item": item.pk, "quantity_returned": 1}]
            )
            self.assertEqual(res.status_code, 201, res.data)
            approved = self.walk(
                ReturnRequest.objects.get(pk=res.data["id"]),
                ReturnRequest.Status.APPROVED,
                ReturnRequest.Status.RECEIVED,
                ReturnRequest.Status.INSPECTED,
                ReturnRequest.Status.CLOSED,
            )
            amounts.append(approved.refund.amount)
        self.assertEqual(
            amounts,
            [Decimal(x) for x in ("0.52", "0.40", "0.60", "1.61", "0.54")],
        )

        res = self.ask(
            order, lines=[{"order_item": items[5].pk, "quantity_returned": 1}]
        )
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("0.51"))
        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("0.51"))
        amounts.append(approved.refund.amount)
        self.assertEqual(sum(amounts, Decimal("0.00")), Decimal("4.18"))
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_a_completing_return_waits_for_an_unrelated_pending_reservation(self):
        from orders.models import Refund
        from orders.returns import ReturnTransitionRefused

        self.gateway.refund.create.side_effect = [
            {"id": "rfnd_PEND_FIRST", "status": "processed"},
            {"id": "rfnd_PEND_FINAL", "status": "processed"},
        ]
        order = self._custom_order("QTY-2026-000016", "100.00")
        first_item = self._item(order, "First", "50.00", 1)
        final_item = self._item(order, "Final", "50.00", 1)

        first = self.ask(
            order, lines=[{"order_item": first_item.pk, "quantity_returned": 1}]
        )
        self.assertEqual(first.status_code, 201, first.data)
        self.walk(
            ReturnRequest.objects.get(pk=first.data["id"]),
            ReturnRequest.Status.APPROVED,
            ReturnRequest.Status.RECEIVED,
            ReturnRequest.Status.INSPECTED,
            ReturnRequest.Status.CLOSED,
        )

        # An unrelated in-flight refund holds 30.00 of the balance.
        hold = Refund.objects.create(
            order=order,
            amount=Decimal("30.00"),
            reason="Separate refund in flight",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=10),
        )

        final = self.ask(
            order, lines=[{"order_item": final_item.pk, "quantity_returned": 1}]
        )
        self.assertEqual(final.status_code, 201, final.data)
        row = ReturnRequest.objects.get(pk=final.data["id"])
        with self.assertRaises(ReturnTransitionRefused) as caught:
            self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(
            str(caught.exception),
            f"Return request #{row.pk} was not approved: Return request "
            f"#{row.pk} cannot be approved yet: another refund reservation "
            "is still in flight (30.00 held); approve again once it "
            "settles or expires so this return is not shortchanged..",
        )
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)

        # Once the hold lapses unpaid (FAILED, reservation released), the
        # same approval sweeps the full outstanding 50.00.
        Refund.objects.filter(pk=hold.pk).update(
            status=Refund.Status.FAILED, reserved_until=None
        )
        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("50.00"))

    def test_a_pending_hold_on_another_order_or_a_lapsed_hold_does_not_block(self):
        from orders.models import Refund

        order = self._custom_order("QTY-2026-000017", "100.00")
        item = self._item(order, "Only", "100.00", 1)
        other = self._custom_order("QTY-2026-000018", "100.00")
        Refund.objects.create(
            order=other,
            amount=Decimal("40.00"),
            reason="Other order in flight",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        # A lapsed (expired but still PENDING) hold on this order blocks
        # nothing: it no longer reserves the balance.
        Refund.objects.create(
            order=order,
            amount=Decimal("25.00"),
            reason="Lapsed hold",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() - timedelta(minutes=1),
        )

        res = self.ask(order, lines=[{"order_item": item.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("100.00"))

    def test_this_returns_own_keyed_pending_refund_replays_through_the_seam(self):
        from orders.models import Refund
        from orders.returns import ReturnTransitionRefused

        order = self._custom_order("QTY-2026-000019", "100.00")
        item = self._item(order, "Only", "100.00", 1)
        res = self.ask(order, lines=[{"order_item": item.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Keyed attempt in flight",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=10),
            idempotency_key=f"return-request-{row.pk}",
        )

        with self.assertRaises(ReturnTransitionRefused) as caught:
            self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertIn("already in progress", str(caught.exception))
        self.assertNotIn("another refund reservation", str(caught.exception))

    def test_even_a_half_unit_unrelated_hold_blocks_the_sweep(self):
        from orders.models import Refund
        from orders.refunds import RefundRefused
        from orders.returns import ReturnTransitionRefused, issue_refund_for_return

        order = self._custom_order("QTY-2026-000020", "100.00")
        item = self._item(order, "Only", "100.00", 1)
        Refund.objects.create(
            order=order,
            amount=Decimal("0.50"),
            reason="Tiny hold in flight",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        res = self.ask(order, lines=[{"order_item": item.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        with self.assertRaises(RefundRefused) as caught:
            issue_refund_for_return(row, request=self.staff_request())
        self.assertEqual(caught.exception.code, "conflict")
        self.assertIn("(0.50 held)", caught.exception.message)

        with self.assertRaises(ReturnTransitionRefused):
            self.walk(row, ReturnRequest.Status.APPROVED)

    def test_unrelated_pending_hold_blocks_capped_partial_until_it_lapses(self):
        from orders.models import Refund
        from orders.returns import ReturnTransitionRefused

        order = self._custom_order("QTY-2026-000022", "100.00")
        item_a = self._item(order, "A", "50.00", 1)
        self._item(order, "B", "50.00", 1)
        hold = Refund.objects.create(
            order=order,
            amount=Decimal("80.00"),
            reason="Unrelated hold in flight",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            idempotency_key="unrelated-hold-delta3",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        res = self.ask(order, lines=[{"order_item": item_a.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        with self.assertRaises(ReturnTransitionRefused):
            self.walk(row, ReturnRequest.Status.APPROVED)
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(row.refund_id)
        self.gateway.refund.create.assert_not_called()

        Refund.objects.filter(pk=hold.pk).update(
            reserved_until=timezone.now() - timedelta(minutes=1)
        )
        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("50.00"))

    def test_unrelated_hold_at_full_balance_blocks_capped_partial(self):
        from orders.models import Refund
        from orders.returns import ReturnTransitionRefused

        order = self._custom_order("QTY-2026-000023", "100.00")
        item_a = self._item(order, "A", "50.00", 1)
        self._item(order, "B", "50.00", 1)
        hold = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Unrelated hold at full balance",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            idempotency_key="unrelated-hold-full-delta3",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        res = self.ask(order, lines=[{"order_item": item_a.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        with self.assertRaises(ReturnTransitionRefused):
            self.walk(row, ReturnRequest.Status.APPROVED)
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(row.refund_id)

        Refund.objects.filter(pk=hold.pk).update(
            reserved_until=timezone.now() - timedelta(minutes=1)
        )
        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("50.00"))

    def test_own_keyed_pending_full_balance_partial_refuses_in_progress(self):
        from orders.models import Refund
        from orders.returns import ReturnTransitionRefused

        order = self._custom_order("QTY-2026-000024", "100.00", discount="20.00")
        item_a = self._item(order, "A", "120.00", 1)
        self._item(order, "B", "0.01", 1)
        res = self.ask(order, lines=[{"order_item": item_a.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Own attempt in flight",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            idempotency_key=f"return-request-{row.pk}",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        with self.assertRaises(ReturnTransitionRefused) as caught:
            self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertIn("already in progress", str(caught.exception))
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(row.refund_id)

    def test_own_keyed_processed_full_balance_partial_replays_and_links(self):
        from orders.models import Refund

        order = self._custom_order("QTY-2026-000025", "100.00", discount="20.00")
        item_a = self._item(order, "A", "120.00", 1)
        self._item(order, "B", "0.01", 1)
        res = self.ask(order, lines=[{"order_item": item_a.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        settled = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Own attempt settled",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            idempotency_key=f"return-request-{row.pk}",
        )
        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund_id, settled.pk)
        self.assertEqual(approved.refund.amount, Decimal("100.00"))
        self.gateway.refund.create.assert_not_called()

    def test_failed_retry_reuses_stored_amount_when_the_cap_changed(self):
        from orders.models import Refund
        from orders.returns import ReturnTransitionRefused

        order = self._custom_order("QTY-2026-000026", "100.00")
        item_a = self._item(order, "A", "50.00", 1)
        self._item(order, "B", "50.00", 1)
        hold = Refund.objects.create(
            order=order,
            amount=Decimal("80.00"),
            reason="Unrelated hold since lapsed",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            idempotency_key="unrelated-hold-lapsed-delta3",
            reserved_until=timezone.now() - timedelta(minutes=1),
        )
        self.assertIsNotNone(hold)
        res = self.ask(order, lines=[{"order_item": item_a.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        failed = Refund.objects.create(
            order=order,
            amount=Decimal("20.00"),
            reason="First attempt failed",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.FAILED,
            idempotency_key=f"return-request-{row.pk}",
            failure_code="gateway_refusal",
        )
        try:
            approved = self.walk(row, ReturnRequest.Status.APPROVED)
        except ReturnTransitionRefused as exc:
            self.fail(f"FAILED retry refused instead of reusing stored amount: {exc}")
        self.assertEqual(approved.refund_id, failed.pk)
        self.assertEqual(approved.refund.amount, Decimal("20.00"))
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("80.00"))

    def test_a_return_of_only_free_items_approves_without_a_refund(self):
        order = self._custom_order("QTY-2026-000011", "500.00")
        self._item(order, "Paid", "500.00", 1)
        free = self._item(order, "Free sample", "0.00", 1)

        res = self.ask(order, lines=[{"order_item": free.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("0.00"))

        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.status, ReturnRequest.Status.APPROVED)
        self.assertIsNone(approved.refund_id)
        self.gateway.refund.create.assert_not_called()

    def test_support_staff_see_the_filed_lines_on_the_admin_change_form(self):
        from django.contrib.auth.models import Group

        res = self.ask(
            self.order, lines=[{"order_item": self.item_a.pk, "quantity_returned": 1}]
        )
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        support = User.objects.create_user(
            username="qty-support",
            email="qty-support@example.com",
            password="S3cure-Passphrase!",
            is_staff=True,
        )
        support.groups.add(Group.objects.get_or_create(name="support")[0])
        self.client.force_login(support)

        page = self.client.get(f"/admin/orders/returnrequest/{row.pk}/change/")
        self.assertEqual(page.status_code, 200, page.content[:500])
        self.assertIn("Rose A", page.content.decode())

        # The rendered form still drives a status move as that operator:
        # the read-only inline submits nothing, so the one-field POST works.
        posted = self.client.post(
            f"/admin/orders/returnrequest/{row.pk}/change/",
            {"status": ReturnRequest.Status.REJECTED, "_save": "Save"},
        )
        self.assertEqual(posted.status_code, 302, posted.content[:500])
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REJECTED)

    def test_a_kwd_return_gross_inexact_in_storage_is_refused(self):
        # #114 slice 2: a 2.01 line of 4.00 merchandise with a 2.00 discount
        # allocates 1.005 - a whole number of fils, but not representable
        # in (10, 2) storage. Refused at the gross, before money moves.
        order = self._custom_order("QTY-2026-000027", "2.00", discount="2.00")
        Order.objects.filter(pk=order.pk).update(
            currency="KWD", razorpay_order_minor_units=2000
        )
        order.refresh_from_db()
        line = self._item(order, "Returned", "2.01", 1)
        self._item(order, "Kept", "1.99", 1)

        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        with self.assertRaises(RefundRefused) as caught:
            refund_amount_for_return(row)
        self.assertEqual(caught.exception.code, "invalid")
        self.assertEqual(
            caught.exception.message,
            "Return refund of 1.005 KWD is not exactly representable "
            "in the store's 2-decimal money columns",
        )

        with self.assertRaises(ReturnTransitionRefused):
            self.walk(row, ReturnRequest.Status.APPROVED)
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertEqual(Refund.objects.count(), 0)
        self.gateway.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("2.00"))

    def test_a_jpy_fractional_return_gross_is_refused_explicitly(self):
        # #114 slice 2: 500.60 JPY is not a whole number of yen; refusal is
        # explicit at the gross (direct call raises), not only downstream.
        order = self._custom_order("QTY-2026-000028", "1000.00")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        line = self._item(order, "Returned", "500.60", 1)
        self._item(order, "Kept", "499.40", 1)

        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        with self.assertRaises(RefundRefused) as caught:
            refund_amount_for_return(row)
        self.assertEqual(caught.exception.code, "invalid")
        self.assertIn(
            "not an exact number of JPY minor units", caught.exception.message
        )

        with self.assertRaises(ReturnTransitionRefused):
            self.walk(row, ReturnRequest.Status.APPROVED)
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertEqual(Refund.objects.count(), 0)
        self.gateway.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("1000.00"))

    def test_a_jpy_whole_return_gross_refunds_in_yen(self):
        order = self._custom_order("QTY-2026-000029", "1000.00")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        line = self._item(order, "Returned", "500.00", 1)
        self._item(order, "Kept", "500.00", 1)

        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(refund_amount_for_return(row), Decimal("500.00"))

        approved = self.walk(row, ReturnRequest.Status.APPROVED)
        self.assertEqual(approved.refund.amount, Decimal("500.00"))
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("500.00"))

    def test_a_zero_gross_return_owes_no_refund(self):
        # The zero-lines amount is a no-refund answer: the seam refuses a
        # zero amount, so approval must not try to issue one.
        order = self._custom_order("QTY-2026-000033", "500.00")
        self._item(order, "Paid", "500.00", 1)
        free = self._item(order, "Free sample", "0.00", 1)

        res = self.ask(order, lines=[{"order_item": free.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        self.assertFalse(refund_due_for_return(row))

    def test_a_rejected_return_does_not_check_refund_capability(self):
        # The capability check belongs to the approval edge only: a
        # rejected decision on an order with money due must not be
        # refused for a refund it never issues.
        order = self._custom_order("QTY-2026-000034", "500.00")
        line = self._item(order, "Returned", "500.00", 1)
        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertTrue(refund_due_for_return(row))

        from orders.admin import return_request as return_request_admin

        self.client.force_login(self.staff)
        with mock.patch.object(
            return_request_admin, "ensure_refund_capability"
        ) as capability:
            posted = self.client.post(
                f"/admin/orders/returnrequest/{row.pk}/change/",
                {"status": ReturnRequest.Status.REJECTED, "_save": "Save"},
            )

        self.assertEqual(posted.status_code, 302, posted.status_code)
        capability.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REJECTED)
        self.gateway.refund.create.assert_not_called()

    def test_admin_approval_checks_refund_capability_on_the_edge(self):
        # The positive half of the same pin: the approval EDGE must run the
        # early capability check (the seam re-checks it later).
        order = self._custom_order("QTY-2026-000036", "500.00")
        line = self._item(order, "Returned", "500.00", 1)
        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        row = ReturnRequest.objects.get(pk=res.data["id"])
        from orders.admin import return_request as return_request_admin

        with mock.patch.object(
            return_request_admin, "ensure_refund_capability"
        ) as capability:
            posted = self._admin_approve(row)

        self.assertEqual(posted.status_code, 302, posted.status_code)
        capability.assert_called_once()
        self.assertEqual(capability.call_args.args[0], self.staff)

    def test_a_self_save_of_approved_does_not_check_capability_early(self):
        # The early capability check belongs to the approval EDGE: a
        # re-save of an already-approved return re-drives its refund
        # through the seam, which checks capability itself.
        order = self._custom_order("QTY-2026-000035", "500.00")
        row = ReturnRequest.objects.create(
            order=order,
            reason_code=REASON,
            status=ReturnRequest.Status.APPROVED,
        )
        self.assertTrue(refund_due_for_return(row))
        from orders.admin import return_request as return_request_admin

        self.client.force_login(self.staff)
        with mock.patch.object(
            return_request_admin, "ensure_refund_capability"
        ) as capability:
            posted = self.client.post(
                f"/admin/orders/returnrequest/{row.pk}/change/",
                {"status": ReturnRequest.Status.APPROVED, "_save": "Save"},
            )

        self.assertEqual(posted.status_code, 302, posted.status_code)
        capability.assert_not_called()

    def _admin_approve(self, row):
        self.client.force_login(self.staff)
        return self.client.post(
            f"/admin/orders/returnrequest/{row.pk}/change/",
            {"status": ReturnRequest.Status.APPROVED, "_save": "Save"},
        )

    def test_admin_approval_of_an_inexact_gross_is_a_graceful_refusal(self):
        # Gate pin (Devin#2): admin save_model's due check must surface the
        # exactness refusal as an operator message (302), never a 500.
        order = self._custom_order("QTY-2026-000030", "1000.00")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        line = self._item(order, "Returned", "500.60", 1)
        self._item(order, "Kept", "499.40", 1)

        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        approved = self._admin_approve(row)

        self.assertEqual(approved.status_code, 302, approved.status_code)
        messages = [str(message) for message in get_messages(approved.wsgi_request)]
        self.assertTrue(
            any("not an exact number of JPY minor units" in m for m in messages),
            messages,
        )
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertEqual(Refund.objects.count(), 0)
        self.gateway.refund.create.assert_not_called()

    def test_admin_approval_of_a_fractional_return_with_no_money_due_approves(self):
        # Gate pin (Devin#2): settled==0 (fully refunded elsewhere) means no
        # refund is due, so the fractional gross is never exactness-checked
        # and approval takes the no-refund path.
        order = self._custom_order("QTY-2026-000031", "1000.00")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        line = self._item(order, "Returned", "500.60", 1)
        self._item(order, "Kept", "499.40", 1)
        Refund.objects.create(
            order=order,
            amount=Decimal("1000.00"),
            reason="staff full refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_FULL_OTHER",
            idempotency_key="staff-full-other",
        )

        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertFalse(refund_due_for_return(row))

        approved = self._admin_approve(row)

        self.assertEqual(approved.status_code, 302, approved.status_code)
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.APPROVED)
        self.assertIsNone(row.refund_id)
        self.assertEqual(Refund.objects.count(), 1)
        self.gateway.refund.create.assert_not_called()

    def test_no_refund_is_due_for_a_fractional_return_on_an_uncaptured_order(self):
        # Same gate pin, eligibility arm: a COD/uncaptured order owes no
        # gateway refund, so an inexact gross must not block approval.
        # Minted cod_pending at create (queryset update() refuses the
        # lifecycle column), mirroring _custom_order with a COD payment.
        order = Order.objects.create(
            user=self.buyer,
            order_number="QTY-2026-000032",
            full_name="Qty Buyer",
            phone="9876500099",
            address="1 Qty Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal("1000.00"),
            payment_status="cod_pending",
            payment_method="cod",
            fulfilment_status="fulfilled",
        )
        Order.objects.filter(pk=order.pk).update(
            currency="JPY",
            razorpay_order_minor_units=1000,
            delivered_at=timezone.now(),
        )
        order.refresh_from_db()
        line = self._item(order, "Returned", "500.60", 1)
        self._item(order, "Kept", "499.40", 1)

        res = self.ask(order, lines=[{"order_item": line.pk, "quantity_returned": 1}])
        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])

        self.assertFalse(refund_due_for_return(row))


class DirectOrmLineRaceTests(TransactionTestCase):
    """PR182-delta1: direct writers race the last unit; PG locks, sqlite runs in sequence."""

    def setUp(self):
        self.buyer = User.objects.create_user(
            username="qty-race-buyer",
            email="qty-race-buyer@example.com",
            password="S3cure-Passphrase!",
        )
        self.order = Order.objects.create(
            user=self.buyer,
            order_number="QTY-2026-000009",
            full_name="Race Buyer",
            phone="9876500099",
            address="1 Qty Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal("100.00"),
            payment_status=payment_for_status("delivered"),
            fulfilment_status=fulfilment_for_status("delivered"),
        )
        Order.objects.filter(pk=self.order.pk).update(delivered_at=timezone.now())
        self.item = OrderItem.objects.create(
            order=self.order,
            product_name="Race Rose",
            price=Decimal("100.00"),
            quantity=1,
            subtotal=Decimal("100.00"),
        )
        self.closed = ReturnRequest.objects.create(
            order=self.order, reason_code=REASON, status=ReturnRequest.Status.CLOSED
        )
        self.open_row = ReturnRequest.objects.create(
            order=self.order, reason_code=REASON
        )

    def _attempt(self, return_id):
        with transaction.atomic():
            ReturnRequestLine.objects.create(
                return_request_id=return_id,
                order_item_id=self.item.pk,
                quantity_returned=1,
            )

    def test_two_direct_writers_cannot_both_return_the_last_unit(self):
        return_ids = [self.closed.pk, self.open_row.pk]
        results = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def attempt(return_id):
            try:
                barrier.wait(timeout=10)
                self._attempt(return_id)
                entry = "created"
            except ValueError:
                entry = "refused"
            except Exception as exc:
                entry = f"error:{exc!r}"
            finally:
                connection.close()
            with results_lock:
                results.append(entry)

        if connection.vendor != "postgresql":
            for return_id in return_ids:
                try:
                    self._attempt(return_id)
                    results.append("created")
                except ValueError:
                    results.append("refused")
        else:
            threads = [
                threading.Thread(target=attempt, args=(return_id,))
                for return_id in return_ids
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
            self.assertFalse(
                [thread for thread in threads if thread.is_alive()],
                "a direct-ORM writer thread hung",
            )
        self.assertEqual(sorted(results), ["created", "refused"])
        total = ReturnRequestLine.objects.filter(order_item=self.item).aggregate(
            total=Sum("quantity_returned")
        )["total"]
        self.assertEqual(total, 1)

"""#106 residual: per-line return quantities and delivered/received stamps.

Pins (all fail on base, where ReturnRequestLine and the two stamp columns do
not exist): a return records quantities per order line, over-return is
refused, partial/full/legacy returns keep the refund seam consistent with
the recorded quantities, and ``delivered_at`` (the order delivery the window
anchors on, snapshotted at filing) is never conflated with ``received_at``
(stamped only by the ->received transition), both immutable once set.
"""

from decimal import Decimal

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.utils import timezone

from common.testing import ApiTestCase
from orders.models import Order, OrderItem, ReturnRequest, ReturnRequestLine
from orders.returns import transition_return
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
        self.gateway.refund.create.return_value = {"id": "rfnd_QTY_DEFAULT"}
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
            {line["order_item"]: line["quantity_returned"] for line in res.data["lines"]},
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

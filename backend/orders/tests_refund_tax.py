"""The tax portion a refund returns, and revenue net of it. Literal oracles."""

import random
import threading
import unittest
from decimal import Decimal
from unittest import mock

from django.db import connection, connections, transaction
from django.test import RequestFactory, TransactionTestCase, tag
from django.utils import timezone

from common.testing import refund_answer
from ops.services import get_sales_series, get_stats
from orders.models import (
    Order,
    OrderItem,
    OrderTaxLine,
    Refund,
    RefundRequest,
    ReturnRequest,
    ReturnRequestLine,
    ReturnStatus,
)
from orders.recorded_refunds import _upsert_refund
from orders.refunds import gateway as refund_gateway
from orders.refunds import issue_refund, transition_refund
from orders.returns import _refund_key
from orders.tax import REQUEST_KEY_PREFIX, refund_tax_portion
from orders.tests_refunds import RefundTestBase


class TaxedOrderMixin:
    def taxed_order(self, total="1180.00", tax="180.00", **extra):
        order = self.captured_order(total=total, **extra)
        Order.objects.filter(pk=order.pk).update(
            tax_amount=Decimal(tax), tax_inclusive=False
        )
        order.refresh_from_db()
        return order


def add_item(order, product, *, subtotal, tax, quantity=1):
    item = OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        price=Decimal(subtotal) / quantity,
        quantity=quantity,
        subtotal=Decimal(subtotal),
        tax_amount=Decimal(tax),
    )
    if item.tax_amount:
        OrderTaxLine.objects.create(
            order=order,
            order_item=item,
            tax_kind="igst",
            rate=(item.tax_amount * 100 / item.subtotal).quantize(Decimal("0.001")),
            taxable_base=item.subtotal,
            tax_amount=item.tax_amount,
            currency="INR",
            inclusive=False,
            tax_code="standard",
            policy_code="p",
            policy_version="1",
        )
    return item


def taxes(order):
    rows = order.refunds.filter(status=Refund.Status.PROCESSED).order_by("id")
    return [str(tax) for tax in rows.values_list("tax_amount", flat=True)]


@tag("orders")
class RefundTaxPortionTests(TaxedOrderMixin, RefundTestBase):
    def test_amount_refunds_return_pro_rata_tax_that_sums_to_the_order_tax(self):
        order = self.taxed_order(total="100.00", tax="10.00")
        self.gateway()

        for amount in ("33.33", "33.33", "33.34"):
            res = self.refund(order, amount=amount)
            self.assertEqual(res.status_code, 201, res.data)

        self.assertEqual(taxes(order), ["3.33", "3.34", "3.33"])

    def test_a_full_refund_returns_all_the_tax(self):
        order = self.taxed_order()
        self.gateway()

        self.assertEqual(self.refund(order).status_code, 201)

        self.assertEqual(taxes(order), ["180.00"])

    def test_an_untaxed_order_returns_no_tax(self):
        order = self.captured_order()
        self.gateway()

        self.assertEqual(self.refund(order, amount="450.00").status_code, 201)

        self.assertEqual(taxes(order), ["0.00"])

    def test_random_splits_always_conserve_the_tax(self):
        rng = random.Random(353)
        self.gateway()
        for run in range(25):
            total = rng.randint(100, 100_000)
            tax = rng.randint(1, total // 3)
            cuts = sorted(rng.sample(range(1, total), rng.randint(1, 6)))
            parts = [b - a for a, b in zip([0, *cuts], [*cuts, total], strict=True)]
            order = self.taxed_order(
                total=str(Decimal(total) / 100),
                tax=str(Decimal(tax) / 100),
                payment_id=f"pay_split{run}",
            )
            for part in parts:
                res = self.refund(order, amount=str(Decimal(part) / 100))
                self.assertEqual(res.status_code, 201, res.data)
            returned = [Decimal(value) for value in taxes(order)]
            self.assertEqual(sum(returned), Decimal(tax) / 100, parts)
            self.assertGreaterEqual(min(returned), 0)

    def test_a_request_naming_items_returns_their_frozen_tax(self):
        order = self.taxed_order(total="1090.00", tax="90.00")
        product = self.make_product(name="Rose Aurum", price="500.00")
        taxed = add_item(order, product, subtotal="500.00", tax="90.00")
        add_item(order, product, subtotal="500.00", tax="0.00")
        request = RefundRequest.objects.create(
            order=order, reason="Damaged", items=[taxed.pk]
        )
        self.gateway()

        issue_refund(
            self.request_by(self.finance),
            order_id=order.pk,
            amount=Decimal("590.00"),
            reason="Damaged",
            source="test",
            idempotency_key=f"{REQUEST_KEY_PREFIX}{request.pk}",
        )

        self.assertEqual(taxes(order), ["90.00"])

    def test_returns_of_one_line_take_rounded_cumulative_shares(self):
        order = self.taxed_order(total="1000.00", tax="0.02")
        product = self.make_product(name="Rose Aurum", price="100.00")
        item = add_item(order, product, subtotal="300.00", tax="0.02", quantity=3)
        add_item(order, product, subtotal="700.00", tax="0.00")
        portions = []
        for status in (ReturnStatus.CLOSED, ReturnStatus.CLOSED, "requested"):
            request = ReturnRequest.objects.create(
                order=order, reason_code="changed_mind", status=status
            )
            ReturnRequestLine.objects.create(
                return_request=request, order_item=item, quantity_returned=1
            )
            refund = Refund(
                order=order,
                amount=Decimal("100.00"),
                reason="return",
                kind=Refund.Kind.PARTIAL,
                idempotency_key=_refund_key(request),
            )
            transition_refund(refund, Refund.Status.PROCESSED, expected_from=None)
            portions.append(str(refund.tax_amount))

        self.assertEqual(portions, ["0.01", "0.00", "0.01"])

    def test_a_rejected_earlier_return_is_not_counted_as_returned(self):
        order = self.taxed_order(total="1000.00", tax="90.00")
        product = self.make_product(name="Rose Aurum", price="100.00")
        item = add_item(order, product, subtotal="300.00", tax="90.00", quantity=3)
        add_item(order, product, subtotal="700.00", tax="0.00")
        requests = []
        for status in (ReturnStatus.REJECTED, ReturnStatus.REQUESTED):
            request = ReturnRequest.objects.create(
                order=order, reason_code="changed_mind", status=status
            )
            ReturnRequestLine.objects.create(
                return_request=request, order_item=item, quantity_returned=1
            )
            requests.append(request)
        refund = Refund(
            order=order,
            amount=Decimal("130.00"),
            idempotency_key=_refund_key(requests[1]),
        )

        self.assertEqual(refund_tax_portion(order, refund), Decimal("30.00"))

    def test_a_provider_recorded_refund_returns_its_tax(self):
        order = self.taxed_order()

        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            _upsert_refund(
                order=locked,
                gateway_refund_id="rfnd_OUTOFBAND",
                amount=Decimal("590.00"),
                event_id="evt_1",
            )

        self.assertEqual(taxes(order), ["90.00"])

    def test_an_adopted_reservation_returns_its_tax_and_loses_it_on_restore(self):
        order = self.taxed_order()
        pending = Refund.objects.create(
            order=order,
            amount=Decimal("590.00"),
            reason="in flight",
            kind=Refund.Kind.PARTIAL,
        )

        with transaction.atomic():
            _upsert_refund(
                order=order,
                gateway_refund_id="rfnd_ECHO",
                amount=Decimal("590.00"),
                event_id="evt_2",
            )
        pending.refresh_from_db()
        self.assertEqual(pending.tax_amount, Decimal("90.00"))

        transition_refund(
            pending,
            Refund.Status.PENDING,
            expected_from=Refund.Status.PROCESSED,
            attestation="coalesce_restore",
        )
        pending.refresh_from_db()
        self.assertEqual(pending.tax_amount, Decimal("0.00"))

    def test_a_resettle_of_a_processed_refund_keeps_its_tax(self):
        order = self.taxed_order()
        refund = Refund(order=order, amount=Decimal("590.00"), reason="r")
        transition_refund(refund, Refund.Status.PROCESSED, expected_from=None)

        transition_refund(
            refund,
            Refund.Status.PROCESSED,
            expected_from=Refund.Status.PROCESSED,
            attestation="force_settle",
            gateway_refund_id="rfnd_REBOUND",
        )

        self.assertEqual(taxes(order), ["90.00"])


@tag("orders")
class RevenueNetOfRefundedTaxTests(TaxedOrderMixin, RefundTestBase):
    def test_refunded_tax_is_deducted_once(self):
        order = self.taxed_order()
        self.gateway()
        self.assertEqual(self.refund(order, amount="590.00").status_code, 201)

        stats = get_stats()
        today = get_sales_series(1)[-1]

        # 1180 paid incl. 180 tax; 590 back incl. 90 tax.
        self.assertEqual(stats["revenue"], "500.00")
        self.assertEqual(stats["gmv"], "1180.00")
        self.assertEqual(today["revenue"], Decimal("500.00"))
        self.assertEqual(today["gmv"], Decimal("1180.00"))

    def test_a_fully_refunded_taxed_order_earns_nothing_without_a_warning(self):
        order = self.taxed_order()
        self.gateway()
        self.assertEqual(self.refund(order).status_code, 201)

        with self.assertNoLogs("ops.services", level="WARNING"):
            self.assertEqual(get_stats()["revenue"], "0.00")


@tag("orders")
@unittest.skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL")
class ConcurrentPartialRefundTaxTests(TransactionTestCase):
    def test_concurrent_halves_return_exactly_the_order_tax(self):
        from django.contrib.auth.models import User

        finance = User.objects.create_superuser("fin", "fin@example.com", "pw-123456!")
        order = Order.objects.create(
            user=finance,
            full_name="Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("100.01"),
            tax_amount=Decimal("10.01"),
            tax_inclusive=False,
            paid_at=timezone.now(),
            razorpay_order_id="order_RACE",
            razorpay_payment_id="pay_RACE",
        )
        barrier = threading.Barrier(2)
        errors = []

        def fake_refund_payment(*, idempotency_key, **_kwargs):
            barrier.wait(timeout=30)
            return refund_answer(f"rfnd_{idempotency_key}")

        def worker(key, amount):
            request = RequestFactory().post("/")
            request.user = finance
            try:
                issue_refund(
                    request,
                    order_id=order.pk,
                    amount=Decimal(amount),
                    reason="race",
                    source="test",
                    idempotency_key=key,
                )
            except Exception as exc:  # surfaced by the assertion below
                errors.append(exc)
            finally:
                connections.close_all()

        with mock.patch.object(
            refund_gateway, "refund_payment", side_effect=fake_refund_payment
        ):
            threads = [
                threading.Thread(target=worker, args=args)
                for args in (("race-a", "50.00"), ("race-b", "50.01"))
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(errors, [])
        self.assertEqual(sum(Decimal(v) for v in taxes(order)), Decimal("10.01"))

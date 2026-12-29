"""Property: whatever mix of refunds, each line's tax follows its invoiced rate."""

import random
from decimal import Decimal

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from cart.models import Cart
from ops.models import InvoiceSettings
from orders.credit_notes import issue_credit_notes
from orders.invoices import issue_invoice
from orders.models import CreditNote, Refund, RefundRequest, RefundRequestStatus
from orders.tax import refund_tax_portion

from .tests_tax import TAX_ON, TaxTestCase, _rule

_ORDERS = 60
_ROUNDING = Decimal("0.02")


@TAX_ON
class CreditSplitPropertyTests(TaxTestCase):
    def setUp(self):
        super().setUp()
        InvoiceSettings.objects.create(
            name="Sample Traders", address="1 Road", gstin="29ABCDE1234F1Z5"
        )

    def mixed_rate_order(self, rnd, run):
        goods = {"applies": ("merchandise",)}
        rules = [
            _rule(kind, rate, **extra)
            for rate, extra in (
                ("9", {}),
                ("2.5", {"tax_code": "low", **goods}),
                ("0", {"tax_code": "zero", **goods}),
            )
            for kind in ("cgst", "sgst")
        ]
        self.make_policy(rules=rules, inclusive=rnd.random() < 0.6)
        items = []
        for position in range(rnd.randint(2, 3)):
            product = self.make_product(
                name=f"P{run}-{position}",
                price=str(Decimal(rnd.randint(100, 200000)) / 100),
                stock=50,
                category=f"c{run}-{position}",
            )
            product.tax_code = rnd.choice(["standard", "low", "zero"])
            product.save(update_fields=["tax_code"])
            items.append((product, rnd.randint(1, 3)))
        self.seed_session_cart(items)
        order = self.order()
        order.status, order.payment_status = "confirmed", "captured"
        order.save(update_fields=["status", "payment_status"])
        order.status = "shipped"
        order.save(update_fields=["status"])
        return order

    def process(self, order, amount, ref, key):
        refund = Refund.objects.create(
            order=order,
            amount=amount,
            reason="x",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            idempotency_key=key,
        )
        Refund.objects.filter(pk=refund.pk).update(
            tax_amount=refund_tax_portion(order, refund),
            status=Refund.Status.PROCESSED,
            gateway_refund_id=ref,
            updated_at=timezone.now(),
        )

    def refund_everything(self, order, rnd, run):
        """Named items and arbitrary partials until nothing is left."""
        left, items = order.total_amount, list(order.items.all())
        for step in range(8):
            key = None
            amount = left
            if items and rnd.random() < 0.5:
                item = items.pop(rnd.randrange(len(items)))
                request = RefundRequest.objects.create(
                    order=order,
                    items=[item.pk],
                    reason="x",
                    status=RefundRequestStatus.APPROVED,
                    decided_at=timezone.now(),
                )
                key = f"refund-request-{request.pk}"
                gross = item.subtotal
                if not order.tax_inclusive:
                    gross += item.tax_amount
                amount = min(left, gross)
            elif step < 7 and rnd.random() < 0.7:
                amount = Decimal(rnd.randint(1, int(left * 100))) / 100
            self.process(order, amount, f"r{run}-{step}", key)
            yield amount
            left -= amount
            if not left:
                return
        self.process(order, left, f"r{run}-last", None)
        yield left

    def test_line_tax_follows_the_rate_and_notes_add_back(self):
        for run in range(_ORDERS):
            rnd = random.Random(run)
            cache.clear()
            with self.subTest(seed=run), transaction.atomic():
                savepoint = transaction.savepoint()
                Cart.objects.all().delete()
                order = self.mixed_rate_order(rnd, run)
                invoice = issue_invoice(order)
                amounts = []
                for amount in self.refund_everything(order, rnd, run):
                    amounts.append(amount)
                    issue_credit_notes(order)
                self.assert_split(invoice, amounts)
                transaction.savepoint_rollback(savepoint)

    def assert_split(self, invoice, amounts):
        notes = [n.data for n in CreditNote.objects.order_by("sequence")]
        self.assertEqual([Decimal(n["total"]) for n in notes], amounts)
        lines = invoice.data["lines"]
        credited = [[Decimal(0) for _ in line["taxes"]] for line in lines]
        for note in notes:
            for row in note["lines"]:
                for position, tax in enumerate(row["taxes"]):
                    value = Decimal(tax["amount"])
                    rate = Decimal(tax["rate"].rstrip("%"))
                    expected = Decimal(row["taxable"]) * rate / 100
                    self.assertLessEqual(abs(value - expected), _ROUNDING * 2)
                    credited[row["line"]][position] += value
            self.assertEqual(
                sum(Decimal(t["amount"]) for r in note["lines"] for t in r["taxes"]),
                Decimal(note["tax_total"]),
            )
        for line, totals in zip(lines, credited, strict=True):
            for tax, total in zip(line["taxes"], totals, strict=True):
                self.assertLessEqual(total, Decimal(tax["amount"]))
        for field in ("total", "tax_total"):
            self.assertEqual(
                sum(Decimal(n[field]) for n in notes), Decimal(invoice.data[field])
            )

"""Dashboard revenue must be net of refunds (issue #57).

Attribution choice (documented in the PR): a PROCESSED refund is attributed
to its ORDER's ``created_at`` day -- the same bucket as the order's captured
``total_amount`` in ``get_sales_series`` -- not to the refund's own date.
So a fully-refunded order contributes 0.00 on its order day even when the
refund settled in a later period, and the series never shows a negative day
for a refund whose order sits outside the window. ``Refund`` has no
``processed_at``; its money field is ``amount`` (Decimal, 2dp) and only
``status == PROCESSED`` rows moved money (see ``Refund.refunded_total``).
PENDING (reservation) and FAILED rows deduct nothing. A per-order net is
clamped at 0.00: refunds exceeding the captured total (data anomaly) cannot
make that order -- or the day -- negative, and the clamp is logged.
"""

from datetime import timedelta
from decimal import Decimal

from django.test import tag
from django.utils import timezone

from common.testing import ApiTestCase
from ops.services import get_sales_series, get_stats


@tag("ops")
class DashboardRevenueRefundTests(ApiTestCase):
    def _make_order(self, username, status="confirmed", amount="100.00", **kw):
        from orders.models import Order

        buyer = self.make_user(username)
        return Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status=status,
            total_amount=Decimal(amount),
            **kw,
        )

    @staticmethod
    def _refund(order, amount, status="processed", kind="partial", days_ago=0):
        from orders.models import Refund

        refund = Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="test",
            kind=kind,
            status=status,
        )
        if days_ago:
            stamp = timezone.now() - timedelta(days=days_ago)
            Refund.objects.filter(pk=refund.pk).update(
                created_at=stamp, updated_at=stamp
            )
        return refund

    @staticmethod
    def _backdate_order(order, days_ago):
        from orders.models import Order

        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )

    def test_captured_only_revenue_unchanged(self):
        self._make_order("caponly", amount="100.00")
        self.assertEqual(get_stats()["revenue"], "100.00")
        by_date = {e["date"]: e for e in get_sales_series(days=1)}
        self.assertEqual(by_date[timezone.localdate()]["revenue"], Decimal("100.00"))

    def test_partial_refund_reduces_revenue_by_refunded_amount(self):
        order = self._make_order("partial", amount="100.00")
        self._refund(order, "30.00")
        self.assertEqual(get_stats()["revenue"], "70.00")
        by_date = {e["date"]: e for e in get_sales_series(days=1)}
        self.assertEqual(by_date[timezone.localdate()]["revenue"], Decimal("70.00"))

    def test_full_refund_contributes_zero(self):
        order = self._make_order("fullrefund", amount="100.00")
        self._refund(order, "100.00", kind="full")
        stats = get_stats()
        self.assertEqual(stats["revenue"], "0.00")
        # Order count semantics preserved: still a paid-status order.
        self.assertEqual(stats["orders_by_status"]["confirmed"], 1)
        by_date = {e["date"]: e for e in get_sales_series(days=1)}
        today = by_date[timezone.localdate()]
        self.assertEqual(today["revenue"], Decimal("0.00"))
        self.assertEqual(today["orders"], 1)

    def test_refund_in_later_period_attributed_to_order_day(self):
        # Order 5 days ago, refund today: order day is restated net,
        # refund day is NOT made negative / does not carry the deduction.
        order = self._make_order("laterrefund", amount="100.00")
        self._backdate_order(order, 5)
        self._refund(order, "40.00", days_ago=0)
        by_date = {e["date"]: e for e in get_sales_series(days=7)}
        today = timezone.localdate()
        self.assertEqual(
            by_date[today - timedelta(days=5)]["revenue"], Decimal("60.00")
        )
        self.assertEqual(by_date[today]["revenue"], Decimal("0.00"))
        self.assertEqual(by_date[today]["orders"], 0)
        self.assertEqual(get_stats()["revenue"], "60.00")

    def test_failed_and_unpaid_orders_excluded_even_with_refund_rows(self):
        pending = self._make_order("unpaidp", status="pending", amount="999.00")
        self._refund(pending, "999.00", kind="full")
        cancelled = self._make_order("unpaidc", status="cancelled", amount="500.00")
        self._refund(cancelled, "500.00", kind="full")
        self.assertEqual(get_stats()["revenue"], "0")
        by_date = {e["date"]: e for e in get_sales_series(days=1)}
        self.assertEqual(by_date[timezone.localdate()]["revenue"], Decimal("0.00"))
        self.assertEqual(by_date[timezone.localdate()]["orders"], 0)

    # --- blind probes -------------------------------------------------

    def test_probe_multiple_refunds_on_one_order_sum(self):
        order = self._make_order("multirefund", amount="100.00")
        self._refund(order, "10.00")
        self._refund(order, "25.50")
        self._refund(order, "4.50")
        self.assertEqual(get_stats()["revenue"], "60.00")

    def test_probe_pending_and_failed_refunds_do_not_deduct(self):
        order = self._make_order("nonprocessed", amount="100.00")
        self._refund(order, "80.00", status="pending")
        self._refund(order, "90.00", status="failed")
        self.assertEqual(get_stats()["revenue"], "100.00")

    def test_probe_refund_exceeding_captured_clamps_per_order_not_silently(self):
        # Data anomaly: PROCESSED refunds (150.00) exceed captured 100.00.
        # Chosen behaviour: that order nets to 0.00 (never negative), other
        # orders on the same day are unaffected, and a warning is logged.
        bad = self._make_order("overrefunded", amount="100.00")
        self._refund(bad, "150.00")
        self._make_order("goodorder", amount="50.00")
        with self.assertLogs("ops.services", level="WARNING") as logs:
            stats = get_stats()
        self.assertEqual(stats["revenue"], "50.00")
        joined = "\n".join(logs.output)
        self.assertIn(
            f"exceed captured total_amount for 1 paid order(s) [{bad.id}]", joined
        )
        with self.assertLogs("ops.services", level="WARNING"):
            by_date = {e["date"]: e for e in get_sales_series(days=1)}
        self.assertEqual(by_date[timezone.localdate()]["revenue"], Decimal("50.00"))

    def test_probe_money_stays_decimal_major_units_2dp(self):
        order = self._make_order("paisa", amount="100.10")
        self._refund(order, "0.10")
        stats = get_stats()
        self.assertEqual(stats["revenue"], "100.00")
        self.assertEqual(stats["average_order_value"], "100.00")
        by_date = {e["date"]: e for e in get_sales_series(days=1)}
        revenue = by_date[timezone.localdate()]["revenue"]
        self.assertIsInstance(revenue, Decimal)
        self.assertEqual(revenue.as_tuple().exponent, -2)

    def test_probe_average_order_value_is_net(self):
        order = self._make_order("aovorder", amount="100.00")
        self._refund(order, "25.00")
        stats = get_stats()
        self.assertEqual(stats["revenue"], "75.00")
        self.assertEqual(stats["average_order_value"], "75.00")

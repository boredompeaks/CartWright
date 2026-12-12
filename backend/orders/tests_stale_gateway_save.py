"""Stale full-row saves must not erase committed gateway state.
task: PR178-delta1

The in-lock mint (create_payment) commits razorpay_order_id while an admin
change-form instance loaded before the mint is still in flight; its full-row
save() then wrote the stale NULLs back over the committed intent. The gateway
fields are gateway-owned: every legit writer stores them via explicit
update_fields on a fresh/locked instance, so a full save restores the
committed values instead of regressing them (same precedent as guest_token
and the event timestamps in Order.save).
"""

from decimal import Decimal

from django.utils import timezone

from orders.models import Order
from orders.tests import OrderTestBase


class StaleGatewaySaveTests(OrderTestBase):
    def _order(self):
        return Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="1 Old Street",
            city="OldCity",
            state="S",
            pincode="1",
            total_amount=Decimal("1000.00"),
        )

    def test_stale_full_save_preserves_minted_intent_and_keeps_edit(self):
        order = self._order()
        stale = Order.objects.get(pk=order.pk)
        # The mint writer, mirroring create_payment's locked store.
        mint = Order.objects.get(pk=order.pk)
        mint.razorpay_order_id = "order_STALE1"
        mint.razorpay_order_minor_units = 100000
        mint.save(update_fields=["razorpay_order_id", "razorpay_order_minor_units"])
        # The blocked admin save: stale instance, full-row save.
        stale.address = "221B New Street"
        stale.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_STALE1")
        self.assertEqual(fresh.razorpay_order_minor_units, 100000)
        self.assertEqual(fresh.address, "221B New Street")

    def test_stale_full_save_preserves_payment_binding(self):
        order = self._order()
        stale = Order.objects.get(pk=order.pk)
        binder = Order.objects.get(pk=order.pk)
        binder.razorpay_payment_id = "pay_BIND1"
        binder.payment_status = "captured"
        binder.paid_at = timezone.now()
        binder.save(
            update_fields=[
                "razorpay_payment_id",
                "payment_status",
                "paid_at",
            ]
        )
        stale.city = "NewCity"
        stale.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_payment_id, "pay_BIND1")
        self.assertEqual(fresh.payment_status, "captured")
        self.assertIsNotNone(fresh.paid_at)
        self.assertEqual(fresh.city, "NewCity")

    def test_update_fields_writer_still_replaces_intent(self):
        order = self._order()
        first = Order.objects.get(pk=order.pk)
        first.razorpay_order_id = "order_FIRST"
        first.razorpay_order_minor_units = 100000
        first.save(update_fields=["razorpay_order_id", "razorpay_order_minor_units"])
        # Amount-change replacement on a fresh instance (the live mint path).
        second = Order.objects.get(pk=order.pk)
        second.razorpay_order_id = "order_SECOND"
        second.razorpay_order_minor_units = 90000
        second.save(update_fields=["razorpay_order_id", "razorpay_order_minor_units"])
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_SECOND")
        self.assertEqual(fresh.razorpay_order_minor_units, 90000)

    def test_full_save_set_on_unbound_order_still_persists(self):
        order = self._order()
        order.razorpay_order_id = "order_MANUAL"
        order.razorpay_order_minor_units = 100000
        order.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_MANUAL")
        self.assertEqual(fresh.razorpay_order_minor_units, 100000)

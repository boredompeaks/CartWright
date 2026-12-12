"""Stale full-row saves must not erase committed gateway state.
task: PR178-delta1, PR178-delta2

The in-lock mint (create_payment) commits razorpay_order_id while an admin
change-form instance loaded before the mint is still in flight; its full-row
save() then wrote the stale NULLs back over the committed intent. The gateway
fields are gateway-owned: every legit writer stores them via explicit
update_fields on a fresh/locked instance or at create, so a full save of an
existing row never writes them at all (delta2: race-free even while the mint
is uncommitted; see tests_stale_gateway_save_e2e for the threaded pin).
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

    def test_create_path_writes_gateway_values(self):
        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="1 Old Street",
            city="OldCity",
            state="S",
            pincode="1",
            total_amount=Decimal("1000.00"),
            razorpay_order_id="order_CREATE1",
            razorpay_order_minor_units=100000,
            razorpay_payment_id="pay_CREATE1",
            payment_status="captured",
        )
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_CREATE1")
        self.assertEqual(fresh.razorpay_order_minor_units, 100000)
        self.assertEqual(fresh.razorpay_payment_id, "pay_CREATE1")
        self.assertEqual(fresh.payment_status, "captured")

    def test_full_save_never_writes_gateway_columns_on_existing_row(self):
        # Latent delta2 semantics: legit writers use update_fields/create, so
        # a full save that sets gateway fields on an existing row no-ops for
        # those columns while its other edits persist.
        order = self._order()
        order.razorpay_order_id = "order_MANUAL"
        order.razorpay_order_minor_units = 100000
        order.payment_status = "captured"
        order.city = "NewCity"
        order.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertIsNone(fresh.razorpay_order_minor_units)
        self.assertEqual(fresh.payment_status, "pending")
        self.assertEqual(fresh.city, "NewCity")

    def test_update_fields_writer_still_clears_gateway_values(self):
        order = self._order()
        seeded = Order.objects.get(pk=order.pk)
        seeded.razorpay_order_id = "order_CLEAR1"
        seeded.razorpay_payment_id = "pay_CLEAR1"
        seeded.payment_status = "captured"
        seeded.save(
            update_fields=[
                "razorpay_order_id",
                "razorpay_payment_id",
                "payment_status",
            ]
        )
        clearer = Order.objects.get(pk=order.pk)
        clearer.razorpay_order_id = None
        clearer.razorpay_payment_id = ""
        clearer.payment_status = "pending"
        clearer.save(
            update_fields=[
                "razorpay_order_id",
                "razorpay_payment_id",
                "payment_status",
            ]
        )
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertEqual(fresh.razorpay_payment_id, "")
        self.assertEqual(fresh.payment_status, "pending")

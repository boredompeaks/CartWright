"""Stale full-row saves must not erase committed gateway state.
task: PR178-delta1, PR178-delta2, PR178-delta4

The in-lock mint (create_payment) commits razorpay_order_id while an admin
change-form instance loaded before the mint is still in flight; its full-row
save() then wrote the stale NULLs back over the committed intent. The gateway
fields are gateway-owned: every legit writer stores them via explicit
update_fields on a fresh/locked instance or at create, so a full save of an
existing row never writes them at all (delta2: race-free even while the mint
is uncommitted; see tests_stale_gateway_save_e2e for the threaded pin).
Delta4 hardening: a full save whose instance was deliberately mutated versus
its loaded baseline raises ValueError instead of silently discarding the
edit; merely stale (unmutated) copies are still stripped as before.
"""

from decimal import Decimal

from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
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
        # task: PR178-delta4 -- mutated gateway fields raise instead of the
        # delta2 silent no-op; nothing in the row is written.
        order = self._order()
        order.razorpay_order_id = "order_MANUAL"
        order.razorpay_order_minor_units = 100000
        order.payment_status = "captured"
        order.city = "NewCity"
        with self.assertRaises(ValueError) as raised:
            order.save()
        self.assertIn("razorpay_order_id", str(raised.exception))
        self.assertIn("payment_status", str(raised.exception))
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertIsNone(fresh.razorpay_order_minor_units)
        self.assertEqual(fresh.payment_status, "pending")
        self.assertEqual(fresh.city, "OldCity")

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
        # captured -> partially_refunded is the edge-legal gateway move the
        # explicit-update_fields writer may still make (captured -> pending
        # is not an edge and the save guard now refuses it).
        clearer.payment_status = "partially_refunded"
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
        self.assertEqual(fresh.payment_status, "partially_refunded")


class MutatedGatewayFullSaveTests(OrderTestBase):
    """task: PR178-delta4 -- mutated vs loaded baseline on full saves."""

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

    def test_mutated_gateway_fields_raise_and_row_unchanged(self):
        order = self._order()
        loaded = Order.objects.get(pk=order.pk)
        loaded.razorpay_order_id = "order_MUT1"
        loaded.razorpay_order_minor_units = 100000
        loaded.city = "NewCity"
        with self.assertRaises(ValueError) as raised:
            loaded.save()
        message = str(raised.exception)
        self.assertIn("razorpay_order_id", message)
        self.assertIn("razorpay_order_minor_units", message)
        self.assertIn("update_fields", message)
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertIsNone(fresh.razorpay_order_minor_units)
        self.assertEqual(fresh.city, "OldCity")

    def test_mutated_sentinel_fields_raise(self):
        order = self._order()
        loaded = Order.objects.get(pk=order.pk)
        loaded.payment_mint_token = "owner-token-9"
        loaded.payment_mint_receipt = "order_9_100000"
        loaded.payment_mint_started_at = timezone.now()
        loaded.city = "NewCity"
        with self.assertRaises(ValueError) as raised:
            loaded.save()
        message = str(raised.exception)
        self.assertIn("payment_mint_token", message)
        self.assertIn("payment_mint_receipt", message)
        self.assertIn("payment_mint_started_at", message)
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.payment_mint_token)
        self.assertEqual(fresh.city, "OldCity")

    def test_mutated_paid_at_set_raises(self):
        order = self._order()
        loaded = Order.objects.get(pk=order.pk)
        loaded.paid_at = timezone.now()
        with self.assertRaises(ValueError) as raised:
            loaded.save()
        self.assertIn("paid_at", str(raised.exception))
        self.assertIsNone(Order.objects.get(pk=order.pk).paid_at)

    def test_mutated_paid_at_clear_raises(self):
        order = self._order()
        paid_at = timezone.now()
        binder = Order.objects.get(pk=order.pk)
        binder.paid_at = paid_at
        binder.save(update_fields=["paid_at"])
        loaded = Order.objects.get(pk=order.pk)
        loaded.paid_at = None
        with self.assertRaises(ValueError) as raised:
            loaded.save()
        self.assertIn("paid_at", str(raised.exception))
        self.assertEqual(Order.objects.get(pk=order.pk).paid_at, paid_at)

    def test_preserved_paid_at_rebaselines_for_second_full_save(self):
        order = self._order()
        stale = Order.objects.get(pk=order.pk)
        paid_at = timezone.now()
        binder = Order.objects.get(pk=order.pk)
        binder.paid_at = paid_at
        binder.save(update_fields=["paid_at"])
        stale.city = "FirstCity"
        stale.save()
        stale.city = "SecondCity"
        stale.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.paid_at, paid_at)
        self.assertEqual(fresh.city, "SecondCity")

    def test_mutated_expression_field_raises(self):
        order = self._order()
        loaded = Order.objects.get(pk=order.pk)
        loaded.razorpay_order_id = F("razorpay_order_id")
        with self.assertRaises(ValueError) as raised:
            loaded.save()
        self.assertIn("razorpay_order_id", str(raised.exception))

    def test_deferred_untouched_full_save_strips_without_raising(self):
        order = self._order()
        paid_at = timezone.now()
        binder = Order.objects.get(pk=order.pk)
        binder.razorpay_order_id = "order_DEFER1"
        binder.payment_status = "captured"
        binder.paid_at = paid_at
        binder.save(update_fields=["razorpay_order_id", "payment_status", "paid_at"])
        deferred = Order.objects.only("address", "city", "status").get(pk=order.pk)
        deferred.city = "DeferredCity"
        with CaptureQueriesContext(connection) as captured:
            deferred.save()
        # Bound is the pre-delta4 count (deferred fields materialise during
        # UPDATE prep) plus one: the #66 edge guard reads the stored
        # status/payment row on a full save (snapshot reuse was deleted as
        # unreachable — auditor round 2), plus one more for the #66-slice
        # held_for_refund_at column materialising deferred, plus one more
        # for the wt38 coupon_capped_at stamp column, so +3 is honest.
        self.assertLessEqual(len(captured.captured_queries), 32)
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.city, "DeferredCity")
        self.assertEqual(fresh.razorpay_order_id, "order_DEFER1")
        self.assertEqual(fresh.payment_status, "captured")
        self.assertEqual(fresh.paid_at, paid_at)

    def test_deferred_assigned_excluded_field_raises(self):
        order = self._order()
        deferred = Order.objects.only("address", "city", "status").get(pk=order.pk)
        deferred.razorpay_order_id = "order_DEFER2"
        deferred.city = "DeferredCity"
        with self.assertRaises(ValueError) as raised:
            deferred.save()
        self.assertIn("razorpay_order_id", str(raised.exception))
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertEqual(fresh.city, "OldCity")

    def test_refresh_from_db_rebaselines_refreshed_field(self):
        order = self._order()
        stale = Order.objects.get(pk=order.pk)
        binder = Order.objects.get(pk=order.pk)
        binder.razorpay_order_id = "order_REFRESH1"
        binder.save(update_fields=["razorpay_order_id"])
        stale.refresh_from_db(fields=["razorpay_order_id"])
        stale.city = "RefreshedCity"
        stale.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_REFRESH1")
        self.assertEqual(fresh.city, "RefreshedCity")

    def test_partial_refresh_does_not_rebaseline_other_fields(self):
        order = self._order()
        stale = Order.objects.get(pk=order.pk)
        stale.razorpay_order_id = "order_MUT2"
        stale.refresh_from_db(fields=["city"])
        with self.assertRaises(ValueError) as raised:
            stale.save()
        self.assertIn("razorpay_order_id", str(raised.exception))

    def test_explicit_update_fields_still_sets_and_clears_sentinel(self):
        order = self._order()
        loaded = Order.objects.get(pk=order.pk)
        loaded.payment_mint_token = "owner-token-1"
        loaded.payment_mint_receipt = "order_1_100000"
        loaded.payment_mint_started_at = timezone.now()
        loaded.paid_at = timezone.now()
        loaded.save(
            update_fields=[
                "payment_mint_token",
                "payment_mint_receipt",
                "payment_mint_started_at",
                "paid_at",
            ]
        )
        # paid_at set above is not cleared here: _preserve_committed_timestamps
        # (pre-delta4) restores a committed stamp over an explicit NULL clear.
        clearer = Order.objects.get(pk=order.pk)
        clearer.payment_mint_token = None
        clearer.payment_mint_receipt = None
        clearer.payment_mint_started_at = None
        clearer.save(
            update_fields=[
                "payment_mint_token",
                "payment_mint_receipt",
                "payment_mint_started_at",
            ]
        )
        fresh = Order.objects.get(pk=order.pk)
        self.assertIsNone(fresh.payment_mint_token)
        self.assertIsNone(fresh.payment_mint_receipt)
        self.assertIsNone(fresh.payment_mint_started_at)
        self.assertIsNotNone(fresh.paid_at)

    def test_raise_then_explicit_update_fields_persists_mutation(self):
        order = self._order()
        loaded = Order.objects.get(pk=order.pk)
        loaded.razorpay_order_id = "order_REMEDY1"
        loaded.city = "RemedyCity"
        with self.assertRaises(ValueError):
            loaded.save()
        loaded.save(update_fields=["razorpay_order_id", "city"])
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_REMEDY1")
        self.assertEqual(fresh.city, "RemedyCity")
        # The explicit write re-baselines: a later full save must not raise.
        loaded.address = "9 Remedy Lane"
        loaded.save()

    def test_create_writes_sentinel_and_paid_at(self):
        paid_at = timezone.now()
        started_at = timezone.now()
        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="1 Old Street",
            city="OldCity",
            state="S",
            pincode="1",
            total_amount=Decimal("1000.00"),
            razorpay_order_id="order_CREATE2",
            payment_status="captured",
            payment_mint_token="owner-token-2",
            payment_mint_receipt="order_2_100000",
            payment_mint_started_at=started_at,
            paid_at=paid_at,
        )
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_CREATE2")
        self.assertEqual(fresh.payment_status, "captured")
        self.assertEqual(fresh.payment_mint_token, "owner-token-2")
        self.assertEqual(fresh.payment_mint_started_at, started_at)
        self.assertEqual(fresh.paid_at, paid_at)

    def test_unsaved_instance_then_full_saves_do_not_raise(self):
        order = Order(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="1 Old Street",
            city="OldCity",
            state="S",
            pincode="1",
            total_amount=Decimal("1000.00"),
            razorpay_order_id="order_PRE1",
            payment_status="pending",
        )
        order.save()
        order.city = "SecondCity"
        order.save()
        fresh = Order.objects.get(pk=order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_PRE1")
        self.assertEqual(fresh.city, "SecondCity")

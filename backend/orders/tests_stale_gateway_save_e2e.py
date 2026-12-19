"""E2E pin for PR178-delta2: a stale full-row save racing an in-flight mint.

The delta1 tests only covered mint-committed-before-save. Here the admin
thread loads its Order instance before the mint, full-saves while the mint
holds the row lock uncommitted (adapter blocked), and the stored intent +
marker must survive with the admin edit kept -- in autocommit and in-tx.
"""

import threading
import time
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings, tag

from orders.models import Order

EXPECTED_MINOR = 1000  # total 10.00 INR


class BlockingAdapter:
    entered = None
    release = None

    @classmethod
    def reset(cls):
        cls.entered = threading.Event()
        cls.release = threading.Event()

    def create_order_intent(self, amount_minor, currency, receipt):
        type(self).entered.set()
        type(self).release.wait(timeout=15)
        return "order_E2E1"

    def verify_payment_signature(self, payload):
        raise AssertionError

    def fetch_payment_record(self, payment_id):
        raise AssertionError

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        raise AssertionError

    def verify_webhook_signature(self, raw_body, signature):
        raise AssertionError


@tag("orders")
class StaleSaveDuringMintE2E(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        cache.clear()
        self.buyer = get_user_model().objects.create_user(
            username="e2e_buyer", password="S3cure-Passphrase!"
        )
        self.order = Order.objects.create(
            user=self.buyer,
            full_name="E2E Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="pending",
            total_amount=Decimal("10.00"),
            currency="INR",
        )

    def _run(self, *, in_tx, during):
        from rest_framework.test import APIClient

        BlockingAdapter.reset()
        cache.clear()
        stale = Order.objects.get(pk=self.order.pk)  # loaded BEFORE the mint
        stale.address = "99 Corrected Street"
        result = {}
        go_after_commit = threading.Event()

        def create():
            try:
                client = APIClient()
                client.force_authenticate(user=self.buyer)
                result["res"] = client.post(
                    "/api/v1/store/orders/payment/",
                    {"order_id": self.order.id},
                    format="json",
                )
            finally:
                connection.close()

        def admin_save():
            try:
                if during:
                    BlockingAdapter.entered.wait(timeout=5)
                else:
                    go_after_commit.wait(timeout=15)
                if in_tx:
                    with transaction.atomic():
                        stale.save()
                else:
                    stale.save()
                result["admin_saved"] = True
            finally:
                connection.close()

        with override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.BlockingAdapter"):
            creator = threading.Thread(target=create)
            admin = threading.Thread(target=admin_save)
            creator.start()
            admin.start()
            self.assertTrue(BlockingAdapter.entered.wait(timeout=5))
            if during:
                time.sleep(0.6)  # admin save is now in flight, inside the lock
                BlockingAdapter.release.set()
            else:
                BlockingAdapter.release.set()
                creator.join(timeout=20)
                go_after_commit.set()
            creator.join(timeout=20)
            admin.join(timeout=20)
        self.assertFalse(creator.is_alive())
        self.assertFalse(admin.is_alive())
        res = result.get("res")
        self.assertIsNotNone(res, result)
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertTrue(result.get("admin_saved"), result)
        fresh = Order.objects.get(pk=self.order.pk)
        return res, fresh

    def _assert_preserved(self, res, fresh):
        self.assertEqual(res.data.get("razorpay_order_id"), "order_E2E1")
        self.assertEqual(fresh.razorpay_order_id, "order_E2E1")
        self.assertEqual(fresh.razorpay_order_minor_units, EXPECTED_MINOR)
        self.assertEqual(fresh.address, "99 Corrected Street")

    def test_during_mint_autocommit_save_preserves_intent(self):
        res, fresh = self._run(in_tx=False, during=True)
        self._assert_preserved(res, fresh)

    def test_during_mint_in_tx_save_preserves_intent(self):
        res, fresh = self._run(in_tx=True, during=True)
        self._assert_preserved(res, fresh)

    def test_after_commit_save_still_preserves_intent(self):
        # characterization: already green on delta1; guards the fix path
        res, fresh = self._run(in_tx=False, during=False)
        self._assert_preserved(res, fresh)

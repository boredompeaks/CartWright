"""Two-phase mint sentinel pins (task: PR178-delta3).

The provider call runs unlocked behind a claimed sentinel: duplicate
callers poll briefly for the holder's id, a stuck sentinel recovers by
receipt fetch before any re-mint, and a cancel landing in the unlocked
window voids (but audits) the minted id. Threaded pins are PG proofs.
"""

import threading
import time
import unittest
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import razorpay
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from common.models import AuditEvent
from orders.models import Coupon, Order
from orders.provider import ProviderUnavailable, RazorpayAdapter
from orders.views import payment as payment_views

EXPECTED_MINOR = 1000  # total 10.00 INR


class SentinelAdapter:
    """Fake provider: records mints server-side by receipt before blocking."""

    calls = []
    fetch_calls = []
    provider_orders = {}
    entered = None
    release = None
    block_first = False
    fetch_mode = "lookup"  # lookup | unavailable
    _lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.fetch_calls = []
        cls.provider_orders = {}
        cls.entered = threading.Event()
        cls.release = threading.Event()
        cls.block_first = False
        cls.fetch_mode = "lookup"
        cls._lock = threading.Lock()

    def create_order_intent(self, amount_minor, currency, receipt):
        with type(self)._lock:
            type(self).calls.append((amount_minor, currency, receipt))
            gateway_id = f"order_MINT_{len(type(self).calls)}"
            type(self).provider_orders[receipt] = (gateway_id, amount_minor, currency)
            first = len(type(self).calls) == 1
        type(self).entered.set()
        if first and type(self).block_first:
            type(self).release.wait(timeout=15)
        return gateway_id

    def fetch_order_intent_by_receipt(self, receipt, amount_minor, currency):
        type(self).fetch_calls.append((receipt, amount_minor, currency))
        if type(self).fetch_mode == "unavailable":
            raise ProviderUnavailable("provider down")
        record = type(self).provider_orders.get(receipt)
        if (
            record
            and record[1] == amount_minor
            and record[2].upper() == currency.upper()
        ):
            return record[0]
        return None

    def verify_payment_signature(self, payload):
        raise AssertionError("create_payment must not verify signatures")

    def fetch_payment_record(self, payment_id):
        raise AssertionError("create_payment must not fetch payments")

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        raise AssertionError("create_payment must not create refunds")

    def verify_webhook_signature(self, raw_body, signature):
        raise AssertionError("create_payment must not verify webhooks")


class InvisibleInflightAdapter:
    """task: PR178-delta5 -- first create becomes provider-visible only on completion."""

    calls = []
    fetch_calls = []
    provider_orders = {}
    entered = None
    release = None
    block_first = False
    reveal_on_fetch = 0
    fetch_hook = None
    _lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.fetch_calls = []
        cls.provider_orders = {}
        cls.entered = threading.Event()
        cls.release = threading.Event()
        cls.block_first = False
        cls.reveal_on_fetch = 0
        cls.fetch_hook = None
        cls._lock = threading.Lock()

    def create_order_intent(self, amount_minor, currency, receipt):
        with type(self)._lock:
            type(self).calls.append((amount_minor, currency, receipt))
            gateway_id = f"order_MINT_{len(type(self).calls)}"
            first = len(type(self).calls) == 1
        type(self).entered.set()
        if first and type(self).block_first:
            type(self).release.wait(timeout=15)
        with type(self)._lock:
            type(self).provider_orders.setdefault(receipt, []).append(
                (gateway_id, amount_minor, currency)
            )
        return gateway_id

    def fetch_order_intent_by_receipt(self, receipt, amount_minor, currency):
        type(self).fetch_calls.append((receipt, amount_minor, currency))
        if type(self).fetch_hook is not None:
            type(self).fetch_hook(len(type(self).fetch_calls))
        if (
            type(self).reveal_on_fetch
            and len(type(self).fetch_calls) < type(self).reveal_on_fetch
        ):
            return None
        for gid, amt, cur in type(self).provider_orders.get(receipt, []):
            if amt == amount_minor and cur.upper() == currency.upper():
                return gid
        return None

    def verify_payment_signature(self, payload):
        raise AssertionError("create_payment must not verify signatures")

    def fetch_payment_record(self, payment_id):
        raise AssertionError("create_payment must not fetch payments")

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        raise AssertionError("create_payment must not create refunds")

    def verify_webhook_signature(self, raw_body, signature):
        raise AssertionError("create_payment must not verify webhooks")


@tag("orders")
class MintSentinelTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        cache.clear()
        SentinelAdapter.reset()
        self.buyer = get_user_model().objects.create_user(
            username="sentinel_buyer", password="S3cure-Passphrase!"
        )
        self.order = Order.objects.create(
            user=self.buyer,
            full_name="Sentinel Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="pending",
            total_amount=Decimal("10.00"),
            currency="INR",
        )
        self.receipt = f"order_{self.order.pk}_{EXPECTED_MINOR}"

    def _post_thread(self, results, key, barrier=None):
        def run():
            client = APIClient()
            client.force_authenticate(user=self.buyer)
            try:
                if barrier is not None:
                    barrier.wait(timeout=10)
                res = client.post(
                    "/api/orders/payment/", {"order_id": self.order.id}, format="json"
                )
                results[key] = (res.status_code, getattr(res, "data", None))
            except Exception as exc:  # noqa: BLE001 -- asserted below with repr
                results[key] = ("error", repr(exc))
            finally:
                connection.close()

        return threading.Thread(target=run, daemon=True)

    def _adapter_ctx(self):
        return override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.SentinelAdapter")

    def _seed_stale_sentinel(self, *, age_seconds=31, token="stale-token-123"):
        Order.objects.filter(pk=self.order.pk).update(
            payment_mint_token=token,
            payment_mint_receipt=self.receipt,
            payment_mint_started_at=timezone.now() - timedelta(seconds=age_seconds),
        )

    def _sync_post(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        return client.post(
            "/api/orders/payment/", {"order_id": self.order.id}, format="json"
        )

    # PG-only proof (task: PR178-delta3): sqlite has no row locks and locks
    # the whole table under an 8-thread claim race, so this cannot run there.
    @unittest.skipUnless(connection.vendor == "postgresql", "row-lock proof")
    def test_eight_thread_storm_mints_once_and_shares_id(self):
        SentinelAdapter.block_first = True
        cache.clear()
        results = {}
        barrier = threading.Barrier(8)
        threads = [self._post_thread(results, i, barrier) for i in range(8)]
        with self._adapter_ctx():
            for thread in threads:
                thread.start()
            self.assertTrue(SentinelAdapter.entered.wait(timeout=5))
            SentinelAdapter.release.set()
            for thread in threads:
                thread.join(timeout=20)
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 8, results)
        self.assertEqual({code for code, _ in results.values()}, {200}, results)
        ids = {data["razorpay_order_id"] for _, data in results.values()}
        self.assertEqual(len(ids), 1, results)
        self.assertEqual(SentinelAdapter.calls, [(EXPECTED_MINOR, "INR", self.receipt)])
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.razorpay_order_id, ids.pop())
        self.assertEqual(fresh.razorpay_order_minor_units, EXPECTED_MINOR)
        self.assertIsNone(fresh.payment_mint_token)
        self.assertEqual(
            AuditEvent.objects.filter(
                order=fresh, event_type=AuditEvent.EventType.PAYMENT_INITIATED
            ).count(),
            1,
        )

    def test_duplicate_during_mint_polls_to_same_id_not_409(self):
        SentinelAdapter.block_first = True
        results = {}
        with self._adapter_ctx():
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(SentinelAdapter.entered.wait(timeout=5))
            duplicate = self._post_thread(results, "duplicate")
            duplicate.start()
            time.sleep(0.3)  # duplicate is polling while the mint is held open
            SentinelAdapter.release.set()
            holder.join(timeout=20)
            duplicate.join(timeout=20)
        self.assertEqual(results["holder"][0], 200, results)
        self.assertEqual(results["duplicate"][0], 200, results)
        self.assertEqual(
            results["duplicate"][1]["razorpay_order_id"],
            results["holder"][1]["razorpay_order_id"],
        )
        self.assertEqual(len(SentinelAdapter.calls), 1)

    def test_sentinel_stuck_past_poll_window_returns_409_with_retry_after(self):
        SentinelAdapter.block_first = True
        results = {}
        with self._adapter_ctx():
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(SentinelAdapter.entered.wait(timeout=5))
            started = time.monotonic()
            res = self._sync_post()
            elapsed = time.monotonic() - started
            self.assertEqual(res.status_code, 409, getattr(res, "data", None))
            self.assertGreaterEqual(elapsed, 1.4)
            self.assertLess(elapsed, 10)
            retry_after = res.headers.get("Retry-After") or res.get("Retry-After")
            self.assertEqual(retry_after, "1")
            SentinelAdapter.release.set()
            holder.join(timeout=20)
        self.assertEqual(results["holder"][0], 200, results)
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertIsNone(fresh.payment_mint_token)
        self.assertEqual(len(SentinelAdapter.calls), 1)

    def test_row_lock_free_during_provider_call(self):
        SentinelAdapter.block_first = True
        results = {}
        with self._adapter_ctx():
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(SentinelAdapter.entered.wait(timeout=5))
            started = time.monotonic()
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=self.order.pk)
                self.assertEqual(locked.status, "pending")
                # Sentinel was claimed and committed before the unlocked call.
                self.assertEqual(locked.payment_mint_receipt, self.receipt)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0)
            SentinelAdapter.release.set()
            holder.join(timeout=20)
        self.assertEqual(results["holder"][0], 200, results)

    def test_cancel_during_unlocked_window_voids_mint_but_audits_it(self):
        SentinelAdapter.block_first = True
        results = {}
        with self._adapter_ctx():
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(SentinelAdapter.entered.wait(timeout=5))
            canceller = Order.objects.get(pk=self.order.pk)
            canceller.status = "cancelled"
            canceller.cancelled_at = timezone.now()
            canceller.save(update_fields=["status", "cancelled_at"])
            SentinelAdapter.release.set()
            holder.join(timeout=20)
        self.assertEqual(results["holder"][0], 409, results)
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.status, "cancelled")
        self.assertEqual(fresh.payment_status, "pending")
        self.assertEqual(fresh.razorpay_order_id, "order_MINT_1")
        self.assertEqual(fresh.razorpay_order_minor_units, EXPECTED_MINOR)
        self.assertIsNone(fresh.payment_mint_token)
        self.assertIsNone(fresh.payment_mint_receipt)
        audit = AuditEvent.objects.filter(
            order=fresh, event_type=AuditEvent.EventType.PAYMENT_INITIATED
        ).get()
        self.assertTrue(audit.detail.get("voided"))
        self.assertEqual(audit.detail.get("reason"), "order_cancelled")
        self.assertEqual(len(SentinelAdapter.calls), 1)

    def test_stale_sentinel_recovers_existing_provider_order_without_remint(self):
        self._seed_stale_sentinel()
        SentinelAdapter.provider_orders[self.receipt] = (
            "order_EXISTS1",
            EXPECTED_MINOR,
            "INR",
        )
        with self._adapter_ctx():
            res = self._sync_post()
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(res.data["razorpay_order_id"], "order_EXISTS1")
        self.assertEqual(SentinelAdapter.calls, [])
        self.assertEqual(
            SentinelAdapter.fetch_calls, [(self.receipt, EXPECTED_MINOR, "INR")]
        )
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_EXISTS1")
        self.assertIsNone(fresh.payment_mint_token)
        audit = AuditEvent.objects.filter(
            order=fresh, event_type=AuditEvent.EventType.PAYMENT_INITIATED
        ).get()
        self.assertTrue(audit.detail.get("recovered"))

    def test_stale_sentinel_with_no_provider_order_remints_once(self):
        self._seed_stale_sentinel()
        with self._adapter_ctx():
            res = self._sync_post()
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(res.data["razorpay_order_id"], "order_MINT_1")
        # task: PR178-delta5 -- takeover needs two empty fetches, sentinel unchanged.
        self.assertEqual(
            SentinelAdapter.fetch_calls,
            [(self.receipt, EXPECTED_MINOR, "INR")] * 2,
        )
        self.assertEqual(SentinelAdapter.calls, [(EXPECTED_MINOR, "INR", self.receipt)])
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertIsNone(fresh.payment_mint_token)

    def test_stale_sentinel_provider_unreachable_fails_closed_without_remint(self):
        self._seed_stale_sentinel()
        SentinelAdapter.fetch_mode = "unavailable"
        with self._adapter_ctx():
            res = self._sync_post()
        self.assertEqual(res.status_code, 503, getattr(res, "data", None))
        self.assertEqual(SentinelAdapter.calls, [])
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertEqual(fresh.payment_mint_token, "stale-token-123")
        self.assertTrue(
            any(
                event.detail.get("reason") == "mint_recovery_unavailable"
                for event in AuditEvent.objects.filter(
                    order=fresh,
                    event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                )
            )
        )

    def test_crash_after_mint_before_finalize_recovers_by_receipt(self):
        # Holder thread mints provider-side, then its response is "lost"
        # (still blocked in the call when the sentinel expires): the crash
        # shape between provider mint and phase B. Recovery must adopt the
        # provider id, never mint a second one.
        SentinelAdapter.block_first = True
        results = {}
        with self._adapter_ctx():
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(SentinelAdapter.entered.wait(timeout=5))
            self.assertIn(self.receipt, SentinelAdapter.provider_orders)
            Order.objects.filter(pk=self.order.pk).update(
                payment_mint_started_at=timezone.now() - timedelta(seconds=31)
            )
            res = self._sync_post()
            self.assertEqual(res.status_code, 200, getattr(res, "data", None))
            self.assertEqual(res.data["razorpay_order_id"], "order_MINT_1")
            SentinelAdapter.release.set()
            holder.join(timeout=20)
        self.assertEqual(results["holder"][0], 200, results)
        self.assertEqual(results["holder"][1]["razorpay_order_id"], "order_MINT_1")
        self.assertEqual(len(SentinelAdapter.calls), 1)
        self.assertEqual(len(SentinelAdapter.fetch_calls), 1)

    def test_stale_full_save_preserves_sentinel_and_paid_at(self):
        stale = Order.objects.get(pk=self.order.pk)
        paid_at = timezone.now()
        started = timezone.now()
        binder = Order.objects.get(pk=self.order.pk)
        binder.payment_mint_token = "owner-token-1"
        binder.payment_mint_receipt = self.receipt
        binder.payment_mint_started_at = started
        binder.paid_at = paid_at
        binder.save(
            update_fields=[
                "payment_mint_token",
                "payment_mint_receipt",
                "payment_mint_started_at",
                "paid_at",
            ]
        )
        stale.address = "77 Admin Corrected Street"
        stale.save()
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.payment_mint_token, "owner-token-1")
        self.assertEqual(fresh.payment_mint_receipt, self.receipt)
        self.assertEqual(fresh.payment_mint_started_at, started)
        self.assertEqual(fresh.paid_at, paid_at)
        self.assertEqual(fresh.address, "77 Admin Corrected Street")

    # PG-only proof (task: PR178-delta3): the race needs a row lock held
    # across another transaction's commit, which sqlite cannot express.
    @unittest.skipUnless(connection.vendor == "postgresql", "row-lock proof")
    def test_stale_full_save_during_capture_preserves_paid_at(self):
        stale = Order.objects.get(pk=self.order.pk)
        stale.address = "88 Racing Street"
        paid_at = timezone.now()
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def capture():
            try:
                with transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=self.order.pk)
                    locked.paid_at = paid_at
                    locked.payment_status = "captured"
                    locked.razorpay_payment_id = "pay_CAP1"
                    locked.save(
                        update_fields=[
                            "paid_at",
                            "payment_status",
                            "razorpay_payment_id",
                        ]
                    )
                    entered.set()
                    release.wait(timeout=15)
            except Exception as exc:  # noqa: BLE001 -- asserted below
                errors.append(repr(exc))
            finally:
                connection.close()

        def stale_save():
            try:
                entered.wait(timeout=5)
                stale.save()
            except Exception as exc:  # noqa: BLE001 -- asserted below
                errors.append(repr(exc))
            finally:
                connection.close()

        capture_thread = threading.Thread(target=capture, daemon=True)
        stale_thread = threading.Thread(target=stale_save, daemon=True)
        capture_thread.start()
        self.assertTrue(entered.wait(timeout=5))
        stale_thread.start()
        if connection.vendor == "postgresql":
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' "
                        "AND pid <> pg_backend_pid()"
                    )
                    if cursor.fetchone()[0] >= 1:
                        break
                time.sleep(0.05)
        else:
            time.sleep(0.6)
        release.set()
        capture_thread.join(timeout=20)
        stale_thread.join(timeout=20)
        self.assertFalse(capture_thread.is_alive())
        self.assertFalse(stale_thread.is_alive())
        self.assertEqual(errors, [])
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.paid_at, paid_at)
        self.assertEqual(fresh.payment_status, "captured")
        self.assertEqual(fresh.razorpay_payment_id, "pay_CAP1")
        self.assertEqual(fresh.address, "88 Racing Street")

    def _invisible_ctx(self):
        return override_settings(
            PAYMENT_PROVIDER_ADAPTER=f"{__name__}.InvisibleInflightAdapter"
        )

    def test_late_holder_returns_winner_never_stores_own_id(self):
        # task: PR178-delta5 -- heartbeat stalled (3600s) so takeover wins; the
        # late holder must surface the winner id, never store its own mint.
        InvisibleInflightAdapter.reset()
        InvisibleInflightAdapter.block_first = True
        results = {}
        with (
            self._invisible_ctx(),
            mock.patch.object(
                payment_views, "PAYMENT_MINT_HEARTBEAT_SECONDS", 3600, create=True
            ),
        ):
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(InvisibleInflightAdapter.entered.wait(timeout=5))
            Order.objects.filter(pk=self.order.pk).update(
                payment_mint_started_at=timezone.now() - timedelta(seconds=31)
            )
            res = self._sync_post()
            self.assertEqual(res.status_code, 200, getattr(res, "data", None))
            self.assertEqual(res.data["razorpay_order_id"], "order_MINT_2")
            InvisibleInflightAdapter.release.set()
            holder.join(timeout=20)
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_MINT_2")
        self.assertEqual(results["holder"][0], 200, results)
        self.assertEqual(results["holder"][1]["razorpay_order_id"], "order_MINT_2")

    def test_live_holder_heartbeat_blocks_stale_takeover_remint(self):
        # task: PR178-delta5 -- backdating cannot make a live holder stale:
        # its heartbeat renews started_at, so retry polls then 409s, one mint.
        InvisibleInflightAdapter.reset()
        InvisibleInflightAdapter.block_first = True
        results = {}
        with (
            self._invisible_ctx(),
            mock.patch.object(
                payment_views, "PAYMENT_MINT_HEARTBEAT_SECONDS", 0.2, create=True
            ),
        ):
            holder = self._post_thread(results, "holder")
            holder.start()
            self.assertTrue(InvisibleInflightAdapter.entered.wait(timeout=5))
            Order.objects.filter(pk=self.order.pk).update(
                payment_mint_started_at=timezone.now() - timedelta(seconds=31)
            )
            time.sleep(0.7)  # >=2 heartbeat beats renew the claim
            res = self._sync_post()
            self.assertEqual(res.status_code, 409, getattr(res, "data", None))
            self.assertEqual(len(InvisibleInflightAdapter.calls), 1)
            self.assertEqual(InvisibleInflightAdapter.fetch_calls, [])
            InvisibleInflightAdapter.release.set()
            holder.join(timeout=20)
        self.assertEqual(results["holder"][0], 200, results)
        self.assertEqual(results["holder"][1]["razorpay_order_id"], "order_MINT_1")
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_MINT_1")
        self.assertEqual(
            [gid for gid, *_ in InvisibleInflightAdapter.provider_orders[self.receipt]],
            ["order_MINT_1"],
        )

    def test_takeover_adopts_order_visible_only_on_second_fetch(self):
        # task: PR178-delta5 -- first fetch misses (list lag), second adopts:
        # no re-mint for an order the first holder already created.
        InvisibleInflightAdapter.reset()
        self._seed_stale_sentinel()
        InvisibleInflightAdapter.provider_orders[self.receipt] = [
            ("order_LATE1", EXPECTED_MINOR, "INR")
        ]
        InvisibleInflightAdapter.reveal_on_fetch = 2
        with self._invisible_ctx():
            res = self._sync_post()
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertEqual(res.data["razorpay_order_id"], "order_LATE1")
        self.assertEqual(InvisibleInflightAdapter.calls, [])
        self.assertEqual(len(InvisibleInflightAdapter.fetch_calls), 2)
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_LATE1")

    @unittest.skipUnless(connection.vendor == "postgresql", "row-lock proof")
    def test_two_concurrent_takeovers_mint_once(self):
        # task: PR178-delta5 -- both retries race the same stale sentinel;
        # lock + token CAS admits exactly one takeover mint.
        InvisibleInflightAdapter.reset()
        self._seed_stale_sentinel()
        InvisibleInflightAdapter.block_first = True
        results = {}
        barrier = threading.Barrier(2)
        threads = [self._post_thread(results, i, barrier) for i in range(2)]
        with self._invisible_ctx():
            for thread in threads:
                thread.start()
            self.assertTrue(InvisibleInflightAdapter.entered.wait(timeout=5))
            time.sleep(0.5)
            InvisibleInflightAdapter.release.set()
            for thread in threads:
                thread.join(timeout=20)
        self.assertEqual(
            [gid for gid, *_ in InvisibleInflightAdapter.provider_orders[self.receipt]],
            ["order_MINT_1"],
        )
        self.assertEqual(len(InvisibleInflightAdapter.calls), 1)
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.razorpay_order_id, "order_MINT_1")
        ok = [v for v in results.values() if v[0] == 200]
        self.assertTrue(
            ok and all(v[1]["razorpay_order_id"] == "order_MINT_1" for v in ok)
        )

    def _assert_renewal_during_fetch_blocks_takeover(self, at_fetch):
        # task: PR178-delta6 -- a live holder heartbeat-renewing started_at
        # during a takeover fetch must abort the takeover: no mint, 409 poll.
        InvisibleInflightAdapter.reset()
        self._seed_stale_sentinel()

        def renew(idx):
            if idx == at_fetch:
                Order.objects.filter(pk=self.order.pk).update(
                    payment_mint_started_at=timezone.now()
                )

        InvisibleInflightAdapter.fetch_hook = renew
        with self._invisible_ctx():
            res = self._sync_post()
        self.assertEqual(res.status_code, 409, getattr(res, "data", None))
        self.assertEqual(InvisibleInflightAdapter.calls, [])
        self.assertEqual(
            InvisibleInflightAdapter.fetch_calls,
            [(self.receipt, EXPECTED_MINOR, "INR")] * 2,
        )
        fresh = Order.objects.get(pk=self.order.pk)
        self.assertEqual(fresh.payment_mint_token, "stale-token-123")
        self.assertIsNone(fresh.razorpay_order_id)
        self.assertGreater(
            fresh.payment_mint_started_at,
            timezone.now()
            - timedelta(seconds=payment_views.PAYMENT_MINT_STALE_SECONDS),
        )

    def test_takeover_aborts_when_holder_renews_during_first_fetch(self):
        # task: PR178-delta6 -- baseline is pre-fetch1; a renewal there is
        # never absorbed into the baseline (delta5 minted here).
        self._assert_renewal_during_fetch_blocks_takeover(1)

    def test_takeover_aborts_when_holder_renews_during_second_fetch_cas(self):
        # task: PR178-delta6 -- kills the started_at CAS: dropping its
        # condition mints instead of the 409 asserted here.
        self._assert_renewal_during_fetch_blocks_takeover(2)

    # -- #86 G7: the locked mint re-asks the unlocked pre-check's gates ----

    def _attach_coupon(self, **overrides):
        fields = {
            "code": f"MINT{self.order.pk}",
            "discount_type": "percentage",
            "discount_value": Decimal("10"),
            "minimum_order_amount": Decimal("0"),
            "active": True,
            "valid_from": timezone.now() - timedelta(days=1),
            "valid_until": timezone.now() + timedelta(days=1),
            "usage_limit": 1,
            "used_count": 0,
        }
        fields.update(overrides)
        coupon = Coupon.objects.create(**fields)
        Order.objects.filter(pk=self.order.pk).update(coupon=coupon)
        return coupon

    def _phase_a(self):
        return payment_views._mint_phase_a(
            order_pk=self.order.pk,
            amount=EXPECTED_MINOR,
            receipt=self.receipt,
            token="phase-a-token",
        )

    def _reset_payable_row(self, coupon):
        Coupon.objects.filter(pk=coupon.pk).update(
            active=True,
            used_count=0,
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        Order.objects.filter(pk=self.order.pk).update(
            payment_method="prepaid",
            currency="INR",
            total_amount=Decimal("10.00"),
            payment_mint_token=None,
            payment_mint_receipt=None,
            payment_mint_started_at=None,
        )

    def test_mint_phase_a_refuses_every_unpayable_shape(self):
        coupon = self._attach_coupon()
        cases = (
            (
                "inactive coupon",
                {"coupon": {"active": False}, "order": {}},
                status.HTTP_409_CONFLICT,
                "The coupon is no longer valid",
            ),
            (
                "lapsed coupon",
                {
                    "coupon": {"valid_until": timezone.now() - timedelta(minutes=1)},
                    "order": {},
                },
                status.HTTP_409_CONFLICT,
                "The coupon is no longer valid",
            ),
            (
                "exhausted coupon",
                {"coupon": {"used_count": 1}, "order": {}},
                status.HTTP_409_CONFLICT,
                "The coupon is no longer valid",
            ),
            (
                "COD order",
                {"coupon": {}, "order": {"payment_method": "cod"}},
                status.HTTP_400_BAD_REQUEST,
                "This order is cash on delivery and needs no online payment",
            ),
            (
                "fractional total",
                {
                    "coupon": {},
                    "order": {"currency": "JPY", "total_amount": Decimal("10.50")},
                },
                status.HTTP_400_BAD_REQUEST,
                "Order total is not a whole number of minor units; "
                "reprice it before payment",
            ),
        )
        for label, changes, expected_status, expected_error in cases:
            with self.subTest(label):
                if changes["coupon"]:
                    Coupon.objects.filter(pk=coupon.pk).update(**changes["coupon"])
                if changes["order"]:
                    Order.objects.filter(pk=self.order.pk).update(**changes["order"])
                action, value = self._phase_a()
                self.assertEqual(action, "refuse", label)
                self.assertEqual(value.status_code, expected_status, label)
                self.assertEqual(value.data["error"], expected_error, label)
                self.assertIsNone(
                    Order.objects.get(pk=self.order.pk).payment_mint_token, label
                )
                self._reset_payable_row(coupon)

        action, value = self._phase_a()
        self.assertEqual(action, "holder")
        self.assertEqual(value, "phase-a-token")
        Order.objects.filter(pk=self.order.pk).update(
            payment_mint_token=None,
            payment_mint_receipt=None,
            payment_mint_started_at=None,
        )

    def test_mint_phase_a_refuses_a_cancelled_order(self):
        # Lifecycle columns move through a locked instance save, not a bulk
        # write; a cancel between the pre-check and the claim is refused.
        order = Order.objects.select_for_update().get(pk=self.order.pk)
        order.status = "cancelled"
        order.cancelled_at = timezone.now()
        order.save(update_fields=["status", "cancelled_at"])
        action, value = self._phase_a()
        self.assertEqual(action, "refuse")
        self.assertEqual(value.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(value.data["error"], "This order cannot be paid")
        self.assertIsNone(Order.objects.get(pk=self.order.pk).payment_mint_token)

    def _wait_for_lock_waiter(self, table, timeout=5):
        # PG row locks are tuple locks: an ungranted one for ``table`` proves
        # the mint is blocked on it, without a sleep-based guess.
        deadline = time.monotonic() + timeout
        query = (
            "SELECT count(*) FROM pg_locks locks "
            "JOIN pg_class tables ON tables.oid = locks.relation "
            "WHERE NOT locks.granted AND tables.relname = %s"
        )
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(query, [table])
                if cursor.fetchone()[0]:
                    return True
            time.sleep(0.05)
        return False

    @unittest.skipUnless(connection.vendor == "postgresql", "row-lock proof")
    def test_coupon_exhausted_while_the_mint_waits_is_refused(self):
        # A capture commits the coupon's last slot between the unlocked
        # pre-check and the locked claim: the mint must wait for the coupon
        # row and then refuse, never hand out a payable intent.
        coupon = self._attach_coupon()
        held, release = threading.Event(), threading.Event()

        def hold_coupon():
            try:
                with transaction.atomic():
                    locked = Coupon.objects.select_for_update().get(pk=coupon.pk)
                    Coupon.objects.filter(pk=coupon.pk).update(
                        used_count=locked.usage_limit
                    )
                    held.set()
                    release.wait(timeout=20)
            finally:
                connection.close()

        holder = threading.Thread(target=hold_coupon, daemon=True)
        holder.start()
        self.assertTrue(held.wait(timeout=5))
        results = {}
        with self._adapter_ctx():
            poster = self._post_thread(results, "buyer")
            poster.start()
            waited = self._wait_for_lock_waiter(Coupon._meta.db_table)
            release.set()
            poster.join(timeout=20)
        holder.join(timeout=20)
        self.assertTrue(waited, "the mint never waited for the coupon row lock")
        self.assertEqual(results["buyer"][0], 409, results)
        self.assertEqual(results["buyer"][1]["error"], "The coupon is no longer valid")
        self.assertEqual(SentinelAdapter.calls, [])
        self.assertIsNone(Order.objects.get(pk=self.order.pk).payment_mint_token)


@tag("orders")
class RazorpayReceiptFetchTests(SimpleTestCase):
    def setUp(self):
        patcher = mock.patch.object(razorpay, "Client")
        self.client_cls = patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.client_cls.return_value
        self.adapter = RazorpayAdapter()

    def test_exact_receipt_amount_currency_match_only(self):
        self.client.order.all.return_value = {
            "items": [
                {
                    "id": "order_SUBSTRING",
                    "receipt": "prefix_order_9_500",
                    "amount": 500,
                    "currency": "INR",
                },
                {
                    "id": "order_WRONGAMT",
                    "receipt": "order_9_500",
                    "amount": 501,
                    "currency": "INR",
                },
                {
                    "id": "order_EXACT",
                    "receipt": "order_9_500",
                    "amount": 500,
                    "currency": "inr",
                },
            ]
        }
        result = self.adapter.fetch_order_intent_by_receipt("order_9_500", 500, "INR")
        self.assertEqual(result, "order_EXACT")
        self.client.order.all.assert_called_once_with(
            {"receipt": "order_9_500", "count": 100},
            timeout=settings.RAZORPAY_TIMEOUT,
        )

    def test_no_match_returns_none_and_garbage_is_unavailable(self):
        self.client.order.all.return_value = {"items": []}
        self.assertIsNone(
            self.adapter.fetch_order_intent_by_receipt("order_9", 1, "INR")
        )
        self.client.order.all.return_value = {"items": "nope"}
        with self.assertRaises(ProviderUnavailable):
            self.adapter.fetch_order_intent_by_receipt("order_9", 1, "INR")
        self.client.order.all.side_effect = RuntimeError("down")
        with self.assertRaises(ProviderUnavailable):
            self.adapter.fetch_order_intent_by_receipt("order_9", 1, "INR")

"""Guest claim-code recovery (#82): a lost guest token is recoverable from
the order's inbox via a one-time code, and claiming rotates the token.

The disclosure invariant (B04 as amended): the guest token appears in the
minting checkout 201 and, after rotation, once in the claim response -
never in a URL, an email body, a log line or a default serializer read.
The recovery email carries the CODE, never a token.
"""

import hashlib
import json
import logging
import re
import threading
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.settings import api_settings
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from common import notifications
from orders.access import GUEST_TOKEN_HEADER, guest_token
from orders.models import GuestClaimCode, Order
from orders.tests_guest import GUEST_EMAIL, TOKEN_HEADER, GuestOrderRowTestBase
from orders.views.guest_claim import (
    _GuestClaimThrottle,
    _GuestRecoveryThrottle,
    guest_claim,
    guest_claim_recovery,
)
from products.models import StockReservation

RECOVERY_URL = "/api/v1/store/orders/guest/recovery/"
CLAIM_URL = "/api/v1/store/orders/guest/claim/"
GUEST_DETAIL_URL = "/api/v1/store/orders/guest/"


def _code_from_mail(message):
    match = re.search(r"\n\n([A-Za-z0-9_-]{20,})\n", message.body)
    assert match, message.body
    return match.group(1)


@tag("orders")
class GuestClaimRecoveryTests(GuestOrderRowTestBase):
    def request_code(self, order, email=GUEST_EMAIL):
        """POST recovery for a matching pair; return (response, code, row)."""
        res = self.guest.post(
            RECOVERY_URL,
            {"email": email, "order_number": order.order_number},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        # F6b: recovery queues durably; the drain delivers the mail.
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1, mail.outbox)
        code = _code_from_mail(mail.outbox[0])
        row = GuestClaimCode.objects.filter(order=order).order_by("-id").first()
        return res, code, row

    def claim(self, order_number, code):
        return self.guest.post(
            CLAIM_URL,
            {"order_number": order_number, "code": code},
            format="json",
        )

    def test_recovery_mails_a_hashed_code_only_to_the_orders_inbox(self):
        order = self.make_guest_order()
        before = timezone.now()
        res, code, row = self.request_code(order)
        after = timezone.now()

        self.assertEqual(
            res.data,
            {
                "message": "If that order exists for this email, a claim code has been sent."
            },
        )
        self.assertEqual(len(code), 43)
        message = mail.outbox[0]
        self.assertEqual(message.to, [GUEST_EMAIL])
        self.assertEqual(
            message.subject,
            f"Your Cartwright order {order.order_number}: claim code",
        )
        self.assertIn(order.order_number, message.body)
        self.assertIn("30 minutes", message.body)
        self.assertIn(code, message.body)
        # The email carries the code, never a token (old or new).
        self.assertNotIn(order.guest_token, message.body)
        self.assertNotIn("guest_token", res.data)
        self.assertNotIn(code, res.content.decode())
        # Hashed at rest: the digest is stored, the plaintext is nowhere.
        self.assertEqual(
            row.code_hash, hashlib.sha256(code.encode("utf-8")).hexdigest()
        )
        self.assertNotEqual(row.code_hash, code)
        self.assertNotIn(code, repr(vars(row)))
        # 30-minute expiry, bracketed by the request instant.
        self.assertGreaterEqual(
            row.expires_at, before + GuestClaimCode.TTL - timedelta(seconds=5)
        )
        self.assertLessEqual(
            row.expires_at, after + GuestClaimCode.TTL + timedelta(seconds=5)
        )
        self.assertIsNone(row.consumed_at)
        self.assertEqual(row.attempts, 0)
        # The label carries no digest or code (it lands in admin grids/logs).
        self.assertEqual(str(row), f"Guest claim code #{row.pk} for order {order.pk}")
        self.assertEqual(GuestClaimCode.TTL, timedelta(minutes=30))
        self.assertEqual(GuestClaimCode.MAX_FAILED_ATTEMPTS, 5)

    def test_recovery_answers_identically_for_hit_miss_and_wrong_email(self):
        order = self.make_guest_order()
        hit = self.guest.post(
            RECOVERY_URL,
            {"email": GUEST_EMAIL, "order_number": order.order_number},
            format="json",
        )
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)

        for payload in (
            {"email": GUEST_EMAIL, "order_number": "ORD-1999-999999"},
            {"email": "other@example.com", "order_number": order.order_number},
            {"email": "", "order_number": order.order_number},
            {"order_number": order.order_number},
            {},
            {"email": 42, "order_number": [order.order_number]},
            ["not", "an", "object"],
        ):
            with self.subTest(payload=payload):
                res = self.guest.post(RECOVERY_URL, payload, format="json")
                self.assertEqual(res.status_code, 200, res.data)
                self.assertEqual(res.content, hit.content)
                self.assertEqual(len(mail.outbox), 1)

    def test_recovery_for_an_account_order_sends_nothing(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.seed_session_cart([(self.product, 1)])
        res = self.client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="recovery-account-checkout",
        )
        self.assertEqual(res.status_code, 201, res.data)
        account_order = Order.objects.get(id=res.data["id"])

        probe = self.guest.post(
            RECOVERY_URL,
            {"email": "buyer@example.com", "order_number": account_order.order_number},
            format="json",
        )

        self.assertEqual(probe.status_code, 200, probe.data)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(GuestClaimCode.objects.count(), 0)

    def test_a_second_recovery_supersedes_the_first_code(self):
        order = self.make_guest_order()
        _, first_code, first_row = self.request_code(order)
        mail.outbox.clear()
        _, second_code, second_row = self.request_code(order)

        first_row.refresh_from_db()
        self.assertIsNotNone(first_row.consumed_at)
        self.assertIsNone(second_row.consumed_at)

        stale = self.claim(order.order_number, first_code)
        self.assertEqual(stale.status_code, 400, stale.data)
        fresh = self.claim(order.order_number, second_code)
        self.assertEqual(fresh.status_code, 200, fresh.data)

    def test_claim_rotates_the_token_and_kills_the_old_one(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        _, code, row = self.request_code(order)

        res = self.claim(order.order_number, code)

        self.assertEqual(res.status_code, 200, res.data)
        new_token = res.data["guest_token"]
        self.assertEqual(len(new_token), 43)
        self.assertNotEqual(new_token, old_token)
        # Disclosed exactly once in the claim response body.
        self.assertEqual(res.content.decode().count(new_token), 1)
        order.refresh_from_db()
        self.assertEqual(order.guest_token, new_token)
        row.refresh_from_db()
        self.assertIsNotNone(row.consumed_at)

        dead = self.guest.get(GUEST_DETAIL_URL, **{TOKEN_HEADER: old_token})
        self.assertEqual(dead.status_code, 404, dead.data)
        alive = self.guest.get(
            f"{GUEST_DETAIL_URL}{order.order_number}/",
            **{TOKEN_HEADER: new_token},
        )
        self.assertEqual(alive.status_code, 200, alive.data)
        self.assertNotIn("guest_token", alive.data)

    def test_the_rotated_token_pays_and_the_old_one_does_not(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        self.razorpay_mock(order_id="order_CLAIMROT")
        _, code, _row = self.request_code(order)
        claimed = self.claim(order.order_number, code)
        self.assertEqual(claimed.status_code, 200, claimed.data)
        new_token = claimed.data["guest_token"]

        payload = {"order_id": order.id}
        stale = self.guest.post(
            "/api/v1/store/orders/payment/",
            payload,
            format="json",
            **{TOKEN_HEADER: old_token},
        )
        self.assertEqual(stale.status_code, 404, stale.data)
        fresh = self.guest.post(
            "/api/v1/store/orders/payment/",
            payload,
            format="json",
            **{TOKEN_HEADER: new_token},
        )
        self.assertEqual(fresh.status_code, 200, fresh.data)

    def test_a_code_is_single_use_and_replay_discloses_nothing(self):
        order = self.make_guest_order()
        _, code, _row = self.request_code(order)
        first = self.claim(order.order_number, code)
        self.assertEqual(first.status_code, 200, first.data)
        rotated = first.data["guest_token"]

        replay = self.claim(order.order_number, code)

        self.assertEqual(replay.status_code, 400, replay.data)
        self.assertNotIn(rotated, replay.content.decode())
        self.assertNotIn(order.guest_token, replay.content.decode())
        order.refresh_from_db()
        self.assertEqual(order.guest_token, rotated)

    def test_an_expired_code_fails_and_the_token_is_unchanged(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        _, code, row = self.request_code(order)
        GuestClaimCode.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        res = self.claim(order.order_number, code)

        self.assertEqual(res.status_code, 400, res.data)
        order.refresh_from_db()
        self.assertEqual(order.guest_token, old_token)

    def test_every_claim_failure_answers_the_same_body(self):
        order = self.make_guest_order()
        account_user = self.make_user("buyer")
        account_order = Order.objects.create(
            user=account_user,
            guest_email="",
            order_number="ORD-2026-ACC001",
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
        )
        _, code, row = self.request_code(order)

        shapes = [
            self.claim("ORD-1999-999999", code),  # unknown order
            self.claim(account_order.order_number, code),  # account order
            self.claim(order.order_number, "not-the-code"),  # wrong code
            self.guest.post(CLAIM_URL, {}, format="json"),  # missing fields
            self.guest.post(
                CLAIM_URL,
                {"order_number": 7, "code": ["x"]},
                format="json",
            ),  # non-string fields
            self.guest.post(CLAIM_URL, ["junk"], format="json"),  # non-object
        ]
        # Expired shape: age the live row, then present the correct code.
        GuestClaimCode.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        shapes.append(self.claim(order.order_number, code))
        # Consumed shape needs a fresh live code, spent once.
        GuestClaimCode.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() + timedelta(minutes=5), consumed_at=None
        )
        spent = self.claim(order.order_number, code)
        self.assertEqual(spent.status_code, 200, spent.data)
        shapes.append(self.claim(order.order_number, code))

        first = shapes[0]
        self.assertEqual(first.data["error"], "Invalid or expired claim code")
        for res in shapes:
            self.assertEqual(res.status_code, 400, res.data)
            self.assertEqual(res.content, first.content)

    def test_a_missing_or_non_string_code_spends_no_attempt(self):
        order = self.make_guest_order()
        _, code, row = self.request_code(order)

        for payload in (
            {"order_number": order.order_number},
            {"order_number": order.order_number, "code": 12345},
            {"order_number": order.order_number, "code": None},
            {"code": code},
        ):
            with self.subTest(payload=payload):
                res = self.guest.post(CLAIM_URL, payload, format="json")
                self.assertEqual(res.status_code, 400, res.data)
                row.refresh_from_db()
                self.assertEqual(row.attempts, 0)
                self.assertIsNone(row.consumed_at)

    def test_five_wrong_codes_lock_out_even_the_correct_code(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        _, code, row = self.request_code(order)

        for attempt in range(1, 6):
            res = self.claim(order.order_number, f"wrong-code-{attempt}")
            self.assertEqual(res.status_code, 400, res.data)
            row.refresh_from_db()
            self.assertEqual(row.attempts, attempt)

        locked = self.claim(order.order_number, code)
        self.assertEqual(locked.status_code, 400, locked.data)
        order.refresh_from_db()
        self.assertEqual(order.guest_token, old_token)
        row.refresh_from_db()
        self.assertIsNone(row.consumed_at)

        # Recovery is the way back: a fresh code supersedes the locked one.
        mail.outbox.clear()
        _, fresh_code, fresh_row = self.request_code(order)
        res = self.claim(order.order_number, fresh_code)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(fresh_row.attempts, 0)

    def test_four_wrong_codes_do_not_lock_out_the_correct_code(self):
        order = self.make_guest_order()
        _, code, row = self.request_code(order)
        for attempt in range(4):
            res = self.claim(order.order_number, f"wrong-{attempt}")
            self.assertEqual(res.status_code, 400, res.data)

        res = self.claim(order.order_number, code)
        self.assertEqual(res.status_code, 200, res.data)
        row.refresh_from_db()
        self.assertEqual(row.attempts, 4)
        self.assertIsNotNone(row.consumed_at)

    def test_the_code_and_token_never_reach_the_logs(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("orders.views.guest_claim")
        handler = _Capture()
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        _res, code, _row = self.request_code(order)
        claimed = self.claim(order.order_number, code)
        self.assertEqual(claimed.status_code, 200, claimed.data)

        joined = "\n".join(records)
        # Exact phrase (the XX-wrapped mutant fails this), pk is the only var.
        self.assertIn(f"guest order {order.pk} token rotated via claim code", records)
        self.assertNotIn(code, joined)
        self.assertNotIn(old_token, joined)
        self.assertNotIn(claimed.data["guest_token"], joined)

    def test_a_mail_persist_failure_still_answers_the_uniform_200(self):
        from common.models import NotificationIntent
        from ops.tasks import send_notification_persist_failure_alert

        order = self.make_guest_order()
        with (
            mock.patch.object(
                NotificationIntent.objects,
                "get_or_create",
                side_effect=RuntimeError("db write refused"),
            ),
            mock.patch.object(
                send_notification_persist_failure_alert, "delay"
            ) as delay,
            mock.patch.object(notifications, "send_email") as send,
            self.assertLogs("orders.views.guest_claim", "ERROR") as logs,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.guest.post(
                    RECOVERY_URL,
                    {"email": GUEST_EMAIL, "order_number": order.order_number},
                    format="json",
                )
                # No inline dispatch: the alert is queued, never SMTP in-request.
                delay.assert_not_called()
        # Exact phrase (the XX-wrapped mutant fails this), pk is the only var.
        self.assertIn(
            "ERROR:orders.views.guest_claim:"
            f"guest claim email could not be queued for order {order.pk}",
            logs.output,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(mail.outbox), 0)
        send.assert_not_called()
        delay.assert_called_once_with(
            "guest.claim_code", "RuntimeError: db write refused"
        )
        # The hashed row stands; the owner simply requests a fresh code.
        self.assertEqual(GuestClaimCode.objects.filter(order=order).count(), 1)

    def test_a_recovery_miss_never_dispatches_the_persist_alert(self):
        from ops.tasks import send_notification_persist_failure_alert

        with (
            mock.patch.object(
                send_notification_persist_failure_alert, "delay"
            ) as delay,
            mock.patch.object(notifications, "send_email") as send,
        ):
            res = self.guest.post(
                RECOVERY_URL,
                {"email": GUEST_EMAIL, "order_number": "ORD-NO-SUCH-ORDER"},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        delay.assert_not_called()
        send.assert_not_called()

    def test_recovery_matches_a_staff_edited_mixed_case_guest_email(self):
        order = self.make_guest_order()
        Order.objects.filter(pk=order.pk).update(guest_email="Guest@Example.COM")
        res = self.guest.post(
            RECOVERY_URL,
            {"email": GUEST_EMAIL, "order_number": order.order_number},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1, mail.outbox)
        # Mailed to the stored spelling; the code claims normally.
        self.assertEqual(mail.outbox[0].to, ["Guest@Example.COM"])
        code = _code_from_mail(mail.outbox[0])
        claimed = self.claim(order.order_number, code)
        self.assertEqual(claimed.status_code, 200, claimed.data)

    def test_unicode_spellings_share_the_match_and_the_throttle_budget(self):
        order = self.make_guest_order()
        # Fullwidth spelling folds (NFKC) to the stored canonical email.
        res = self.guest.post(
            RECOVERY_URL,
            {
                "email": "ＧＵＥＳＴ@example.com",
                "order_number": order.order_number,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1, mail.outbox)
        self.assertEqual(mail.outbox[0].to, [GUEST_EMAIL])

    def test_recovery_to_a_corrected_inbox_supersedes_the_old_code(self):
        order = self.make_guest_order()
        _, old_code, _row = self.request_code(order)
        # Staff correct the guest email; recovery to the corrected inbox
        # supersedes the code mailed to the old address.
        Order.objects.filter(pk=order.pk).update(guest_email="corrected@example.com")
        mail.outbox.clear()
        res = self.guest.post(
            RECOVERY_URL,
            {"email": "corrected@example.com", "order_number": order.order_number},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        notifications.drain_notifications()
        self.assertEqual(mail.outbox[0].to, ["corrected@example.com"])
        new_code = _code_from_mail(mail.outbox[0])

        stale = self.claim(order.order_number, old_code)
        self.assertEqual(stale.status_code, 400, stale.data)
        fresh = self.claim(order.order_number, new_code)
        self.assertEqual(fresh.status_code, 200, fresh.data)

    def test_a_stale_full_save_cannot_resurrect_a_rotated_token(self):
        order = self.make_guest_order()
        stale = Order.objects.get(pk=order.pk)
        _, code, _row = self.request_code(order)
        claimed = self.claim(order.order_number, code)
        self.assertEqual(claimed.status_code, 200, claimed.data)
        rotated = claimed.data["guest_token"]

        # The stale instance still carries the pre-rotation token; a full
        # save (the admin form's shape) must not write it back.
        stale.full_name = "Edited Name"
        stale.save()

        order.refresh_from_db()
        self.assertEqual(order.guest_token, rotated)
        self.assertEqual(order.full_name, "Edited Name")

    def test_the_claim_code_columns_are_the_declared_shape(self):
        code_hash = GuestClaimCode._meta.get_field("code_hash")
        self.assertEqual(code_hash.max_length, 64)  # SHA-256 hex width
        consumed_at = GuestClaimCode._meta.get_field("consumed_at")
        self.assertTrue(consumed_at.null)
        self.assertTrue(consumed_at.blank)
        order = GuestClaimCode._meta.get_field("order")
        self.assertEqual(order.remote_field.related_name, "guest_claim_codes")
        self.assertEqual(GuestClaimCode._meta.ordering, ("-created_at", "-id"))
        self.assertEqual(GuestClaimCode._meta.verbose_name, "guest claim code")
        self.assertEqual(GuestClaimCode._meta.verbose_name_plural, "guest claim codes")

    def test_recovery_and_claim_carry_throttle_scopes(self):
        self.assertEqual(
            guest_claim_recovery.view_class.throttle_scope, "guest_recovery"
        )
        self.assertIn(
            _GuestRecoveryThrottle, guest_claim_recovery.view_class.throttle_classes
        )
        self.assertIn("guest_recovery", api_settings.DEFAULT_THROTTLE_RATES)
        self.assertEqual(guest_claim.view_class.throttle_scope, "guest_claim")
        self.assertIn(_GuestClaimThrottle, guest_claim.view_class.throttle_classes)
        self.assertIn("guest_claim", api_settings.DEFAULT_THROTTLE_RATES)


@tag("orders")
class GuestClaimThrottleTests(GuestOrderRowTestBase):
    def _rates(self, **overrides):
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates.update(overrides)
        return rates

    def test_recovery_is_throttled_per_email_and_ip(self):
        order = self.make_guest_order()
        rates = self._rates(guest_recovery="1/min")
        payload = {"email": GUEST_EMAIL, "order_number": order.order_number}
        other = {"email": "other@example.com", "order_number": order.order_number}
        # A fullwidth spelling of the same address folds to the same budget.
        variant = {
            "email": "ＧＵＥＳＴ@example.com",
            "order_number": order.order_number,
        }
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.guest.post(RECOVERY_URL, payload, format="json")
            blocked = self.guest.post(RECOVERY_URL, payload, format="json")
            folded = self.guest.post(RECOVERY_URL, variant, format="json")
            # A different submitted email is a different budget.
            different = self.guest.post(RECOVERY_URL, other, format="json")
            cache.clear()
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertEqual(folded.status_code, 429, folded.data)
        self.assertEqual(different.status_code, 200, different.data)
        # Mails: the first hit sent one; the throttled retry sent none; the
        # other-email miss sent none.
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)

    def test_claim_is_throttled_per_ip_and_order(self):
        order = self.make_guest_order()
        rates = self._rates(guest_claim="1/min")
        payload = {"order_number": order.order_number, "code": "whatever"}
        other = {"order_number": "ORD-2026-OTHER1", "code": "whatever"}
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            cache.clear()
            first = self.guest.post(CLAIM_URL, payload, format="json")
            blocked = self.guest.post(CLAIM_URL, payload, format="json")
            different = self.guest.post(CLAIM_URL, other, format="json")
            cache.clear()
        self.assertEqual(first.status_code, 400, first.data)
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertEqual(different.status_code, 400, different.data)


@tag("orders")
class GuestLookupHardeningTests(GuestOrderRowTestBase):
    """#82 S1: NUL/control bytes in a guest lookup value never reach the ORM.

    PostgreSQL refuses NUL in text, so on base each probe below is a DataError
    500; the guard must keep the endpoint's one uniform answer instead.
    """

    def _requires_postgres(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL: NUL in a text lookup is a PG DataError")

    def _recovery(self, payload):
        return self.guest.post(RECOVERY_URL, payload, format="json")

    def test_recovery_with_a_control_byte_order_number_keeps_the_uniform_200(self):
        self._requires_postgres()
        order = self.make_guest_order()
        token = order.guest_token
        mail.outbox.clear()
        for bad in ("\x00", "ORD-2026-1\x01", "ORD\x1f2026"):
            with self.subTest(order_number=bad):
                res = self._recovery({"email": GUEST_EMAIL, "order_number": bad})
                self.assertEqual(res.status_code, 200, res.data)
                self.assertEqual(
                    res.data,
                    {
                        "message": "If that order exists for this email, "
                        "a claim code has been sent."
                    },
                )
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 0, mail.outbox)
        self.assertEqual(GuestClaimCode.objects.count(), 0)
        order.refresh_from_db()
        self.assertEqual(order.guest_token, token)

    def test_claim_with_a_control_byte_order_number_keeps_the_uniform_400(self):
        self._requires_postgres()
        order = self.make_guest_order()
        token = order.guest_token
        row = GuestClaimCode.objects.create(
            order=order,
            code_hash=GuestClaimCode.hash_code("right-code"),
            expires_at=GuestClaimCode.expiry_from_now(),
        )
        miss = self.guest.post(
            CLAIM_URL,
            {"order_number": "ORD-1999-999999", "code": "right-code"},
            format="json",
        )
        self.assertEqual(miss.status_code, 400, miss.data)
        for bad in ("\x00", "ORD-2026-1\x01"):
            with self.subTest(order_number=bad):
                res = self.guest.post(
                    CLAIM_URL,
                    {"order_number": bad, "code": "right-code"},
                    format="json",
                )
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.content, miss.content)
        row.refresh_from_db()
        self.assertEqual(row.attempts, 0)
        self.assertIsNone(row.consumed_at)
        order.refresh_from_db()
        self.assertEqual(order.guest_token, token)

    def test_guest_read_with_a_control_byte_order_number_keeps_the_uniform_404(self):
        self._requires_postgres()
        order = self.make_guest_order()
        miss = self.guest.get(
            f"{GUEST_DETAIL_URL}ORD-1999-999999/",
            **{TOKEN_HEADER: order.guest_token},
        )
        self.assertEqual(miss.status_code, 404, miss.data)
        for bad in ("\x00", "ORD-2026-1\x01"):
            with self.subTest(order_number=bad):
                res = self.guest.get(
                    f"{GUEST_DETAIL_URL}{bad}/",
                    **{TOKEN_HEADER: order.guest_token},
                )
                self.assertEqual(res.status_code, 404, res.data)
                self.assertEqual(res.content, miss.content)

    def test_a_valid_round_trip_still_works(self):
        order = self.make_guest_order()
        token = order.guest_token
        read = self.guest.get(
            f"{GUEST_DETAIL_URL}{order.order_number}/",
            **{TOKEN_HEADER: token},
        )
        self.assertEqual(read.status_code, 200, read.data)
        self.assertEqual(read.data["id"], order.id)

        mail.outbox.clear()
        recovered = self._recovery(
            {"email": GUEST_EMAIL, "order_number": order.order_number}
        )
        self.assertEqual(recovered.status_code, 200, recovered.data)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1, mail.outbox)
        code = _code_from_mail(mail.outbox[0])

        claimed = self.guest.post(
            CLAIM_URL,
            {"order_number": order.order_number, "code": code},
            format="json",
        )
        self.assertEqual(claimed.status_code, 200, claimed.data)
        rotated = claimed.data["guest_token"]
        self.assertNotEqual(rotated, token)
        alive = self.guest.get(
            f"{GUEST_DETAIL_URL}{order.order_number}/",
            **{TOKEN_HEADER: rotated},
        )
        self.assertEqual(alive.status_code, 200, alive.data)

    def test_a_control_byte_probe_cannot_cross_guest_boundaries(self):
        self._requires_postgres()
        mine = self.make_guest_order(email="mine@example.com")
        theirs = self.make_guest_order(email="theirs@example.com")
        plain_miss = self.guest.get(
            f"{GUEST_DETAIL_URL}{theirs.order_number}/",
            **{TOKEN_HEADER: mine.guest_token},
        )
        self.assertEqual(plain_miss.status_code, 404, plain_miss.data)
        control_miss = self.guest.get(
            f"{GUEST_DETAIL_URL}{theirs.order_number}\x00/",
            **{TOKEN_HEADER: mine.guest_token},
        )
        self.assertEqual(control_miss.status_code, 404, control_miss.data)
        self.assertEqual(control_miss.content, plain_miss.content)
        own = self.guest.get(
            f"{GUEST_DETAIL_URL}{theirs.order_number}/",
            **{TOKEN_HEADER: theirs.guest_token},
        )
        self.assertEqual(own.status_code, 200, own.data)
        self.assertEqual(own.data["id"], theirs.id)

    def test_the_token_helper_rejects_control_bytes(self):
        for value in ("tok\x00en", "tok\x01en", "tok\nen", "café", "x" * 65):
            with self.subTest(value=value):
                request = SimpleNamespace(headers={GUEST_TOKEN_HEADER: value})
                self.assertEqual(guest_token(request), "")
        request = SimpleNamespace(headers={GUEST_TOKEN_HEADER: "valid-token_1"})
        self.assertEqual(guest_token(request), "valid-token_1")


@tag("orders")
class GuestCheckoutRaceTests(TransactionTestCase):
    """Two cross-session guest checkouts, same email + Idempotency-Key, fired
    at the same barrier on two connections (#82): exactly one order commits,
    the loser replays without the token or conflicts - never a 500, and no
    duplicate stock holds."""

    def setUp(self):
        cache.clear()
        from products.models import Product, ProductVariant

        self.product = Product.objects.create(
            name="Race Rose",
            description="Contended guest checkout.",
            price=Decimal("500.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        ProductVariant.objects.create(
            product=self.product,
            name="Default",
            sku="RACE-001",
            price=self.product.price,
            stock=10,
        )
        self.clients = [APIClient(), APIClient()]
        for client in self.clients:
            res = client.get("/api/v1/store/cart/")
            self.assertEqual(res.status_code, 200, res.data)
            res = client.post(
                "/api/v1/store/cart/",
                {"product_id": self.product.id, "quantity": 2},
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)

    def _payload(self):
        return {
            "guest_email": "race-guest@example.com",
            "full_name": "Race Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
        }

    def test_concurrent_same_key_guest_checkouts_commit_exactly_one_order(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")

        barrier = threading.Barrier(2)
        results = {}
        results_lock = threading.Lock()

        def attempt(index, client):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                response = client.post(
                    "/api/v1/store/orders/checkout/",
                    self._payload(),
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="shared-submission",
                )
                entry = (response.status_code, dict(response.data))
            except Exception as exc:  # recorded, then asserted as a failure
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with results_lock:
                results[index] = entry

        threads = [
            threading.Thread(target=attempt, args=(index, client))
            for index, client in enumerate(self.clients)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "a checkout thread hung")

        outcomes = [results[index] for index in range(2)]
        statuses = sorted(str(status) for status, _body in outcomes)
        self.assertEqual(len(statuses), 2, outcomes)
        self.assertNotIn("500", statuses, outcomes)
        # Exactly one mint; the loser replays (200) or conflicts (409).
        self.assertEqual(statuses.count("201"), 1, outcomes)
        loser_status, loser_body = next(
            outcome for outcome in outcomes if outcome[0] != 201
        )
        self.assertIn(loser_status, (200, 409), outcomes)
        # The loser never re-discloses the credential.
        self.assertNotIn("guest_token", loser_body)

        orders = Order.objects.filter(guest_email="race-guest@example.com")
        self.assertEqual(orders.count(), 1)
        order = orders.get()
        self.assertEqual(order.idempotency_key, "shared-submission")
        # Exactly the winner's holds exist - no duplicates from the loser.
        holds = StockReservation.objects.filter(product=self.product)
        self.assertEqual(holds.count(), 1)
        self.assertEqual(holds.get().order_id, order.id)
        self.assertEqual(holds.get().quantity, 2)

    def _run_pair(self, attempts):
        """Fire two callables released at one barrier, each on its own
        connection (the pattern above); return their entries in order."""
        barrier = threading.Barrier(2)
        results = {}
        results_lock = threading.Lock()

        def attempt(index, fn):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                entry = fn()
            except Exception as exc:  # recorded, then asserted as a failure
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with results_lock:
                results[index] = entry

        threads = [
            threading.Thread(target=attempt, args=(index, fn))
            for index, fn in enumerate(attempts)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "a race thread hung")
        return [results[index] for index in range(2)]

    def test_concurrent_keyless_guest_checkouts_are_refused_and_commit_nothing(
        self,
    ):
        # F6a cell 1 (#82 residual), superseded at the HTTP entry by the
        # owner ruling in #122 C3: a keyless checkout is refused 400 before
        # any order work, so racing keyless submissions can mint nothing --
        # no winner, no token, no holds. (The internal advisory guard for
        # direct None callers stays in _create_order_atomically.)
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")

        def make(client):
            def attempt():
                response = client.post(
                    "/api/v1/store/orders/checkout/", self._payload(), format="json"
                )
                return (response.status_code, dict(response.data))

            return attempt

        outcomes = self._run_pair([make(client) for client in self.clients])

        statuses = sorted(str(status) for status, _body in outcomes)
        self.assertEqual(statuses, ["400", "400"], outcomes)
        for _status, body in outcomes:
            self.assertEqual(
                body,
                {
                    "error": "Idempotency-Key header is required",
                    "code": "idempotency_key_required",
                    "details": {},
                },
            )
            self.assertNotIn("guest_token", body)

        self.assertEqual(
            Order.objects.filter(guest_email="race-guest@example.com").count(), 0
        )
        self.assertEqual(
            StockReservation.objects.filter(product=self.product).count(), 0
        )

    def test_concurrent_keyed_differing_payloads_conflict_exactly_once(self):
        # F6a cell 2 (#82 residual): same Idempotency-Key, different shipping
        # payloads racing. Exactly one mints; the loser conflicts on the
        # _same_purchase mismatch and receives no usable token.
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")

        def make(client, city):
            def attempt():
                payload = self._payload()
                payload["city"] = city
                response = client.post(
                    "/api/v1/store/orders/checkout/",
                    payload,
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="shared-submission-differs",
                )
                return (response.status_code, dict(response.data))

            return attempt

        outcomes = self._run_pair(
            [make(self.clients[0], "Mumbai"), make(self.clients[1], "Pune")]
        )

        statuses = sorted(str(status) for status, _body in outcomes)
        self.assertEqual(statuses, ["201", "409"], outcomes)
        winner_body = next(body for status, body in outcomes if status == 201)
        loser_body = next(body for status, body in outcomes if status == 409)
        self.assertEqual(
            loser_body,
            {
                "error": "idempotency_key_conflict",
                "code": "idempotency_key_reused",
                "details": {},
            },
        )
        self.assertNotIn("guest_token", loser_body)

        orders = Order.objects.filter(guest_email="race-guest@example.com")
        self.assertEqual(orders.count(), 1)
        order = orders.get()
        self.assertEqual(order.idempotency_key, "shared-submission-differs")
        self.assertIn(order.city, ("Mumbai", "Pune"))
        self.assertEqual(winner_body["id"], order.id)
        self.assertEqual(winner_body["guest_token"], order.guest_token)
        holds = StockReservation.objects.filter(product=self.product)
        self.assertEqual(holds.count(), 1)
        self.assertEqual(holds.get().order_id, order.id)
        self.assertEqual(holds.get().quantity, 2)


@tag("orders")
class GuestClaimRaceTests(TransactionTestCase):
    """Concurrent claim-spend and recovery races on PG (#82 residual, F6a
    cells 3-4): real threads hitting the real views, barrier-synced."""

    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        self.order = Order.objects.create(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="race-old-token",
            order_number="ORD-2026-RACE01",
            full_name="Race Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
        )

    def _seed_live_code(self, code):
        return GuestClaimCode.objects.create(
            order=self.order,
            code_hash=GuestClaimCode.hash_code(code),
            expires_at=GuestClaimCode.expiry_from_now(),
        )

    @staticmethod
    def _run_pair(attempts):
        barrier = threading.Barrier(2)
        results = {}
        results_lock = threading.Lock()

        def attempt(index, fn):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                entry = fn()
            except Exception as exc:  # recorded, then asserted as a failure
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with results_lock:
                results[index] = entry

        threads = [
            threading.Thread(target=attempt, args=(index, fn))
            for index, fn in enumerate(attempts)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not [t for t in threads if t.is_alive()], "a race thread hung"
        return [results[index] for index in range(2)]

    def test_concurrent_claim_spend_rotates_the_token_exactly_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        row = self._seed_live_code("race-claim-code-0001")
        payload = {
            "order_number": self.order.order_number,
            "code": "race-claim-code-0001",
        }

        def attempt():
            response = APIClient().post(CLAIM_URL, payload, format="json")
            return (response.status_code, response.content)

        outcomes = self._run_pair([attempt, attempt])

        statuses = sorted(str(status) for status, _body in outcomes)
        self.assertEqual(statuses, ["200", "400"], outcomes)
        winner_body = next(body for status, body in outcomes if status == 200)
        loser_body = next(body for status, body in outcomes if status == 400)
        new_token = json.loads(winner_body)["guest_token"]
        self.assertEqual(len(new_token), 43)
        self.assertNotEqual(new_token, "race-old-token")
        # Disclosed exactly once (winner body), never to the loser.
        self.assertEqual(winner_body.decode().count(new_token), 1)
        self.assertEqual(
            loser_body,
            b'{"error":"Invalid or expired claim code",'
            b'"code":"validation_error","details":{}}',
        )
        self.assertNotIn(new_token.encode(), loser_body)
        self.assertNotIn(b"race-old-token", loser_body)

        self.order.refresh_from_db()
        self.assertEqual(self.order.guest_token, new_token)
        row.refresh_from_db()
        self.assertIsNotNone(row.consumed_at)
        self.assertEqual(row.attempts, 0)
        # Exactly one live token afterwards: the old one is dead, the new
        # one is the sole credential that reads the order.
        dead = APIClient().get(GUEST_DETAIL_URL, **{TOKEN_HEADER: "race-old-token"})
        self.assertEqual(dead.status_code, 404, dead.data)
        alive = APIClient().get(
            f"{GUEST_DETAIL_URL}{self.order.order_number}/",
            **{TOKEN_HEADER: new_token},
        )
        self.assertEqual(alive.status_code, 200, alive.data)
        self.assertNotIn("guest_token", alive.data)

    def test_concurrent_recovery_leaves_exactly_one_live_code(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        seeded = self._seed_live_code("race-recovery-seed-code")
        payload = {
            "email": GUEST_EMAIL,
            "order_number": self.order.order_number,
        }

        def attempt():
            response = APIClient().post(RECOVERY_URL, payload, format="json")
            return (response.status_code, response.content)

        outcomes = self._run_pair([attempt, attempt])

        # Uniform answer: status and body bytes identical, no oracle leak.
        uniform = (
            200,
            b'{"message":"If that order exists for this email, '
            b'a claim code has been sent."}',
        )
        self.assertEqual(outcomes, [uniform, uniform])

        # Both recoveries mailed a code to the order's inbox...
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 2)
        mailed = {_code_from_mail(message) for message in mail.outbox}
        self.assertEqual(len(mailed), 2)

        # ...but exactly one code is live afterwards: the seeded code and
        # the losing recovery's code are both superseded (consumed), and
        # the surviving live row is one of the two mailed codes.
        live = GuestClaimCode.objects.filter(order=self.order, consumed_at__isnull=True)
        self.assertEqual(live.count(), 1)
        live_hashes = {row.code_hash for row in live}
        mailed_hashes = {GuestClaimCode.hash_code(code) for code in mailed}
        self.assertEqual(len(live_hashes & mailed_hashes), 1)
        seeded.refresh_from_db()
        self.assertIsNotNone(seeded.consumed_at)
        self.assertEqual(GuestClaimCode.objects.filter(order=self.order).count(), 3)
        self.assertEqual(
            GuestClaimCode.objects.filter(
                order=self.order, consumed_at__isnull=False
            ).count(),
            2,
        )

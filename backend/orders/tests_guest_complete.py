"""F6b guest completion: is_guest confirmation copy, durable claim-code
mail, and conversion of a guest order into the caller's account.

Literal oracles throughout: exact mail bodies, exact outbox/intent rows,
exact 404 bytes, exact audit row. On base (pre-F6b) the conversion route
404s as unmatched, no guest.claim_code intent exists, and the confirmation
mail carries the account tracking line to guests too.
"""

import hashlib
import json
import re
import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from orders.access import guest_email_fingerprint
from orders.models import GuestClaimCode, Order
from orders.tests_guest import GUEST_EMAIL, TOKEN_HEADER, GuestOrderRowTestBase

RECOVERY_URL = "/api/v1/store/orders/guest/recovery/"
CONVERT_URL = "/api/v1/store/orders/guest/claim-account/"
GUEST_DETAIL_URL = "/api/v1/store/orders/guest/"
ACCOUNT_ORDERS_URL = "/api/v1/store/orders/"
NOT_FOUND_BODY = b'{"error":"Order not found","code":"not_found","details":{}}'
GUEST_TRACK_LINE = (
    f"Track your order at {settings.FRONTEND_URL}/track-order using your order "
    "number and the guest token shown when you placed the order. If you lose "
    "that token, request a one-time claim code for this email to recover access."
)
ACCOUNT_TRACK_LINE = f"Track your orders at {settings.FRONTEND_URL}/orders/"


def _code_from_mail(message):
    match = re.search(r"\n\n([A-Za-z0-9_-]{20,})\n", message.body)
    assert match, message.body
    return match.group(1)


@tag("orders")
class OrderConfirmationGuestCopyTests(GuestOrderRowTestBase):
    def _pay_and_drain(self, order):
        notifications.enqueue_durable("order.paid", {"order": order})
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1, mail.outbox)
        return mail.outbox[0]

    def test_guest_confirmation_carries_the_guest_branch_never_the_token(self):
        order = self.make_guest_order()
        message = self._pay_and_drain(order)
        self.assertEqual(message.to, [GUEST_EMAIL])
        self.assertEqual(
            message.subject,
            f"Your Cartwright order {order.order_number} is confirmed",
        )
        self.assertEqual(
            message.body,
            "Thank you for your order!\n\n"
            f"Order number: {order.order_number}\n"
            "Total: 1000.00\n\n"
            f"{GUEST_TRACK_LINE}\n",
        )
        self.assertNotIn(ACCOUNT_TRACK_LINE, message.body)
        self.assertNotIn(order.guest_token, message.body)
        self.assertNotIn(order.guest_token, message.subject)

    def test_account_confirmation_body_is_byte_identical_to_before(self):
        user = self.make_user("buyer")
        account_order = Order.objects.create(
            user=user,
            guest_email="",
            guest_token=None,
            order_number="ORD-2026-ACC100",
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("1000.00"),
        )
        message = self._pay_and_drain(account_order)
        self.assertEqual(message.to, ["buyer@example.com"])
        self.assertEqual(
            message.body,
            "Thank you for your order!\n\n"
            f"Order number: {account_order.order_number}\n"
            "Total: 1000.00\n\n"
            f"{ACCOUNT_TRACK_LINE}\n",
        )
        self.assertNotIn(GUEST_TRACK_LINE, message.body)
        self.assertNotIn("/track-order", message.body)
        self.assertNotIn("claim code", message.body)


@tag("orders")
class GuestClaimCodeRegistrationTests(GuestOrderRowTestBase):
    def test_register_declares_event_channels_category_and_template(self):
        from orders.notifications import register as register_guest_notifications

        register_guest_notifications()
        registration = notifications.get_handler_registration("guest.claim_code")
        self.assertIsNotNone(registration)
        self.assertEqual(registration.event, "guest.claim_code")
        self.assertEqual(registration.channels, ("email",))
        self.assertEqual(registration.category, "order")
        self.assertEqual(registration.template_name, "guest_claim_code")


@tag("orders")
class DurableClaimCodeMailTests(GuestOrderRowTestBase):
    def _recover(self, order):
        res = self.guest.post(
            RECOVERY_URL,
            {"email": GUEST_EMAIL, "order_number": order.order_number},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res

    def test_recovery_queues_a_durable_intent_per_code_then_drains_exactly(self):
        order = self.make_guest_order()
        self._recover(order)
        # Uniform 200 stands before any delivery; nothing is mailed inline.
        self.assertEqual(len(mail.outbox), 0)
        code_row = GuestClaimCode.objects.get(order=order)
        code_hash = code_row.code_hash

        intent = NotificationIntent.objects.get()
        self.assertEqual(intent.event_type, "guest.claim_code")
        self.assertEqual(intent.channel, "email")
        self.assertEqual(intent.occurrence, str(code_row.pk))
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        # PR225-delta1: the DONE intent keeps only the claim_code reference.
        self.assertEqual(
            intent.payload,
            {"claim_code": {"label": "orders.guestclaimcode", "pk": code_row.pk}},
        )
        outbox_row = NotificationOutbox.objects.get()
        self.assertEqual(outbox_row.event_type, "guest.claim_code")
        self.assertEqual(outbox_row.channel, "email")
        self.assertIn(str(code_row.pk), outbox_row.dedup_key)
        # The plaintext code rides the outbox payload by design (only its
        # digest is stored on the row); the guest token never does.
        code = outbox_row.payload["code"]
        self.assertEqual(outbox_row.payload, {**intent.payload, "code": code})
        self.assertEqual(code_hash, GuestClaimCode.hash_code(code))
        self.assertNotIn(order.guest_token, json.dumps(outbox_row.payload))

        registration = notifications.get_handler_registration("guest.claim_code")
        self.assertEqual(registration.channels, ("email",))
        self.assertEqual(registration.category, "order")
        self.assertEqual(registration.template_name, "guest_claim_code")

        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [GUEST_EMAIL])
        self.assertEqual(
            message.subject,
            f"Your Cartwright order {order.order_number}: claim code",
        )
        self.assertEqual(
            message.body,
            f"Use this one-time code to recover access to your order "
            f"{order.order_number}:\n\n{code}\n\n"
            "It expires in 30 minutes and can be used once. Claiming with "
            "this code replaces your order access token; the old one stops "
            "working. If this code has expired, request a new one from the "
            "storefront.\n\n"
            "If you did not request this, ignore this email \u2014 your order "
            "stays as it is.\n",
        )
        self.assertNotIn(order.guest_token, message.body)
        self.assertNotIn(order.guest_token, message.subject)
        # The drained code is the live claimable one.
        claim = self.guest.post(
            "/api/v1/store/orders/guest/claim/",
            {"order_number": order.order_number, "code": _code_from_mail(message)},
            format="json",
        )
        self.assertEqual(claim.status_code, 200, claim.data)

    def test_done_intent_is_scrubbed_after_drain_and_replay_sends_nothing(self):
        # PR225-delta1: mail carries the code; the DONE intent must not.
        order = self.make_guest_order()
        self._recover(order)
        code_row = GuestClaimCode.objects.get(order=order)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertIn(
            "If this code has expired, request a new one from the storefront.",
            message.body,
        )
        code = _code_from_mail(message)
        intent = NotificationIntent.objects.get()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        self.assertEqual(
            intent.payload,
            {"claim_code": {"label": "orders.guestclaimcode", "pk": code_row.pk}},
        )
        self.assertNotIn(code, json.dumps(intent.payload))
        replay = notifications.replay_pending_notification_intents()
        self.assertEqual(replay.examined, 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_dead_intent_is_scrubbed_of_the_plaintext_code(self):
        # PR225-delta1: DEAD is terminal too, so no replay can read it back.
        order = self.make_guest_order()
        code_row = GuestClaimCode.objects.create(
            order=order,
            code_hash=GuestClaimCode.hash_code("dead-code-value-123456"),
            expires_at=GuestClaimCode.expiry_from_now(),
        )
        payload = notifications.serialize_context(
            {"claim_code": code_row, "code": "dead-code-value-123456"}
        )
        intent = NotificationIntent.objects.create(
            event_type="guest.claim_code",
            dedup_key=notifications._dedup_key(
                "guest.claim_code", payload, "dead-scrub-test"
            ),
            payload=payload,
            occurrence=str(code_row.pk),
            attempts=4,
        )
        with mock.patch.object(
            notifications, "enqueue", side_effect=RuntimeError("outbox down")
        ):
            with self.assertLogs("common.notifications", level="WARNING"):
                result = notifications.replay_pending_notification_intents()
        self.assertEqual(result.dead, 1)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(
            intent.payload,
            {"claim_code": {"label": "orders.guestclaimcode", "pk": code_row.pk}},
        )
        self.assertNotIn("dead-code-value-123456", json.dumps(intent.payload))

    def test_purge_removes_aged_terminal_intents_keeps_pending_and_fresh(self):
        # PR225-delta2: payload is scrubbed at terminal, but dedup_key still
        # embeds the code; the scheduled purge bounds that copy to the TTL.
        order = self.make_guest_order()
        self._recover(order)
        code_row = GuestClaimCode.objects.get(order=order)
        code = NotificationOutbox.objects.get().payload["code"]
        done_intent = NotificationIntent.objects.get()
        self.assertEqual(done_intent.status, NotificationIntent.Status.DONE)
        self.assertIn(code, done_intent.dedup_key)
        scrubbed = {"claim_code": {"label": "orders.guestclaimcode", "pk": code_row.pk}}
        payload = notifications.serialize_context(
            {"claim_code": code_row, "code": code}
        )
        dead_intent = NotificationIntent.objects.create(
            event_type="guest.claim_code",
            dedup_key=notifications._dedup_key(
                "guest.claim_code", payload, "purge-dead-test"
            ),
            payload=scrubbed,
            occurrence="purge-dead-test",
            status=NotificationIntent.Status.DEAD,
        )
        pending_intent = NotificationIntent.objects.create(
            event_type="guest.claim_code",
            dedup_key=notifications._dedup_key(
                "guest.claim_code", payload, "purge-pending-test"
            ),
            payload=payload,
            occurrence="purge-pending-test",
            status=NotificationIntent.Status.PENDING,
        )
        fresh_intent = NotificationIntent.objects.create(
            event_type="guest.claim_code",
            dedup_key=notifications._dedup_key(
                "guest.claim_code", payload, "purge-fresh-test"
            ),
            payload=scrubbed,
            occurrence="purge-fresh-test",
            status=NotificationIntent.Status.DONE,
        )
        aged = timezone.now() - timedelta(days=4)
        NotificationIntent.objects.filter(
            pk__in=[done_intent.pk, dead_intent.pk, pending_intent.pk]
        ).update(created_at=aged)
        with override_settings(NOTIFICATION_OUTBOX_TTL_SECONDS=3 * 24 * 60 * 60):
            out = StringIO()
            call_command("purge_notification_outbox", dry_run=True, stdout=out)
            self.assertIn("2 terminal notification intent", out.getvalue())
            self.assertTrue(
                NotificationIntent.objects.filter(pk=done_intent.pk).exists()
            )
            call_command("purge_notification_outbox", verbosity=0)
        self.assertFalse(NotificationIntent.objects.filter(pk=done_intent.pk).exists())
        self.assertFalse(NotificationIntent.objects.filter(pk=dead_intent.pk).exists())
        self.assertTrue(
            NotificationIntent.objects.filter(pk=pending_intent.pk).exists()
        )
        self.assertTrue(NotificationIntent.objects.filter(pk=fresh_intent.pk).exists())

    def test_late_duplicate_matches_until_purge_then_queues_a_fresh_intent(self):
        # PR225-delta2: idempotence ends with retention, like outbox dedup.
        order = self.make_guest_order()
        self._recover(order)
        code_row = GuestClaimCode.objects.get(order=order)
        code = NotificationOutbox.objects.get().payload["code"]
        first = NotificationIntent.objects.get()
        context = {"claim_code": code_row, "code": code}
        again = notifications.enqueue_durable(
            "guest.claim_code", context, occurrence=str(code_row.pk)
        )
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(NotificationIntent.objects.count(), 1)
        NotificationIntent.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(days=4)
        )
        with override_settings(NOTIFICATION_OUTBOX_TTL_SECONDS=3 * 24 * 60 * 60):
            call_command("purge_notification_outbox", verbosity=0)
        self.assertFalse(NotificationIntent.objects.filter(pk=first.pk).exists())
        fresh = notifications.enqueue_durable(
            "guest.claim_code", context, occurrence=str(code_row.pk)
        )
        self.assertNotEqual(fresh.pk, first.pk)
        self.assertEqual(NotificationIntent.objects.count(), 1)
        fresh.refresh_from_db()
        self.assertEqual(fresh.status, NotificationIntent.Status.DONE)

    def test_superseded_codes_queue_distinct_intents_and_mails(self):
        order = self.make_guest_order()
        self._recover(order)
        first = GuestClaimCode.objects.get(order=order)
        self._recover(order)
        second = GuestClaimCode.objects.filter(order=order).exclude(pk=first.pk).get()

        intents = NotificationIntent.objects.order_by("pk")
        self.assertEqual(intents.count(), 2)
        self.assertEqual(
            {intent.occurrence for intent in intents},
            {str(first.pk), str(second.pk)},
        )
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="guest.claim_code").count(),
            2,
        )
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 2)
        mailed = {_code_from_mail(message) for message in mail.outbox}
        self.assertEqual(len(mailed), 2)

    def test_smtp_failure_at_drain_retries_the_row_never_loses_it(self):
        order = self.make_guest_order()
        self._recover(order)
        row = NotificationOutbox.objects.get(event_type="guest.claim_code")
        with mock.patch.object(
            notifications,
            "send_email",
            side_effect=RuntimeError("smtp down"),
        ):
            result = notifications.drain_notifications()
        self.assertEqual(result.failed, 1, result)
        self.assertEqual(len(mail.outbox), 0)
        row.refresh_from_db()
        self.assertEqual(row.status, NotificationOutbox.Status.FAILED)
        self.assertEqual(row.attempts, 1)
        self.assertIn("RuntimeError: smtp down", row.last_error)

        later = timezone.now() + timedelta(seconds=31)
        result = notifications.drain_notifications(now=later)
        self.assertEqual(result.sent, 1, result)
        self.assertEqual(len(mail.outbox), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, NotificationOutbox.Status.SENT)

    def test_a_queued_context_without_the_code_fails_loudly_not_silently(self):
        order = self.make_guest_order()
        code_row = GuestClaimCode.objects.create(
            order=order,
            code_hash=GuestClaimCode.hash_code("some-code-that-is-not-queued"),
            expires_at=GuestClaimCode.expiry_from_now(),
        )
        notifications.enqueue_durable(
            "guest.claim_code",
            {"claim_code": code_row},
            occurrence=f"nocode-{code_row.pk}",
        )
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 0, result)
        self.assertEqual(len(mail.outbox), 0)
        row = NotificationOutbox.objects.get(event_type="guest.claim_code")
        self.assertEqual(row.status, NotificationOutbox.Status.FAILED)
        self.assertEqual(row.attempts, 1)


@tag("orders")
class GuestConversionTests(GuestOrderRowTestBase):
    def _convert(self, client, token):
        return client.post(CONVERT_URL, {}, format="json", **{TOKEN_HEADER: token})

    def test_convert_moves_the_order_into_the_callers_account(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        user = self.make_user("buyer")
        self.api_login("buyer")

        res = self._convert(self.client, old_token)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], order.id)
        self.assertEqual(res.data["order_number"], order.order_number)
        self.assertEqual(res.data["status"], "pending")
        self.assertNotIn("guest_token", res.data)
        self.assertNotIn(old_token, res.content.decode())
        order.refresh_from_db()
        self.assertEqual(order.user_id, user.id)
        self.assertEqual(order.guest_email, "")
        self.assertIsNone(order.guest_token)

        events = AuditEvent.objects.filter(event_type="order.guest_converted")
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.category, "order")
        self.assertEqual(event.source, "api")
        self.assertEqual(event.actor_id, user.id)
        self.assertEqual(event.order_id, order.id)
        fingerprint = guest_email_fingerprint(order.id, GUEST_EMAIL)
        self.assertEqual(
            event.detail,
            {
                "order_id": order.id,
                "guest_email_fingerprint": fingerprint,
            },
        )
        self.assertNotIn(GUEST_EMAIL, json.dumps(event.detail))
        # Keyed and order-scoped: not the confirmable bare digest of the
        # address, and not shared with another order for the same mailbox.
        self.assertNotEqual(
            fingerprint, hashlib.sha256(GUEST_EMAIL.encode("utf-8")).hexdigest()
        )
        self.assertNotEqual(
            fingerprint, guest_email_fingerprint(order.id + 1, GUEST_EMAIL)
        )

        listing = self.client.get(ACCOUNT_ORDERS_URL)
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertIn(order.id, [row["id"] for row in listing.data["results"]])

        # The spent token no longer reads the order as a guest.
        dead = self.guest.get(GUEST_DETAIL_URL, **{TOKEN_HEADER: old_token})
        self.assertEqual(dead.status_code, 404, dead.data)
        self.assertEqual(dead.content, NOT_FOUND_BODY)

    def test_every_miss_is_the_uniform_guest_read_404(self):
        order = self.make_guest_order()
        user = self.make_user("buyer")
        caller_id = user.id
        self.api_login("buyer")
        guest_miss = self.guest.get(GUEST_DETAIL_URL, **{TOKEN_HEADER: "nope"})
        self.assertEqual(guest_miss.content, NOT_FOUND_BODY)

        for token in (None, "", "not-the-token", "x" * 65, "t\u00f6ken"):
            with self.subTest(token=token):
                headers = {} if token is None else {TOKEN_HEADER: token}
                res = self.client.post(CONVERT_URL, {}, format="json", **headers)
                self.assertEqual(res.status_code, 404, res.data)
                self.assertEqual(res.content, guest_miss.content)
        order.refresh_from_db()
        self.assertIsNone(order.user_id)
        self.assertEqual(
            AuditEvent.objects.filter(event_type="order.guest_converted").count(), 0
        )
        # PR225-delta1: the caller row is untouched by every miss above.
        user.refresh_from_db()
        self.assertEqual(user.id, caller_id)

    def test_reconversion_and_foreign_conversion_are_the_same_404(self):
        order = self.make_guest_order()
        old_token = order.guest_token
        winner = self.make_user("winner")
        loser = self.make_user("loser")
        self.api_login("winner")
        first = self._convert(self.client, old_token)
        self.assertEqual(first.status_code, 200, first.data)

        again = self._convert(self.client, old_token)
        self.assertEqual(again.status_code, 404, again.data)
        self.assertEqual(again.content, NOT_FOUND_BODY)

        other_client = self.fresh_client()
        self.api_login("loser", client=other_client)
        foreign = self._convert(other_client, old_token)
        self.assertEqual(foreign.status_code, 404, foreign.data)
        self.assertEqual(foreign.content, NOT_FOUND_BODY)

        order.refresh_from_db()
        self.assertEqual(order.user_id, winner.id)
        self.assertNotEqual(order.user_id, loser.id)
        self.assertEqual(
            AuditEvent.objects.filter(event_type="order.guest_converted").count(), 1
        )

    def test_an_anonymous_caller_is_refused_before_any_lookup(self):
        order = self.make_guest_order()
        res = self._convert(self.fresh_client(), order.guest_token)
        self.assertEqual(res.status_code, 401, res.data)
        order.refresh_from_db()
        self.assertIsNone(order.user_id)
        self.assertEqual(order.guest_token, "legacy-guest-token-0001")

    def test_two_guest_orders_sharing_a_key_convert_into_one_account(self):
        # Devin #225-1: keys are scoped per owner namespace; conversion must
        # not carry the guest key into the account namespace, where a second
        # conversion would collide with the first import (500 every retry).
        first = self.guest_post(idempotency_key="purchase-1", guest_email=GUEST_EMAIL)
        self.assertEqual(first.status_code, 201, first.data)
        other_guest = self.fresh_client()
        self.seed_session_cart([(self.product, 2)], client=other_guest)
        second = self.guest_post(
            client=other_guest,
            idempotency_key="purchase-1",
            guest_email="other@example.com",
        )
        self.assertEqual(second.status_code, 201, second.data)

        user = self.make_user("buyer")
        self.api_login("buyer")
        for placed in (first, second):
            res = self._convert(self.client, placed.data["guest_token"])
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["id"], placed.data["id"])
        converted = Order.objects.filter(user=user).order_by("pk")
        self.assertEqual(
            list(converted.values_list("id", flat=True)),
            [first.data["id"], second.data["id"]],
        )
        self.assertEqual(
            list(converted.values_list("idempotency_key", flat=True)), [None, None]
        )
        self.assertEqual(
            AuditEvent.objects.filter(event_type="order.guest_converted").count(), 2
        )

    def test_guest_checkout_replay_after_conversion_does_not_resurrect(self):
        # A real guest checkout mints the order; converting it spends the
        # token, and repeating the identical keyed guest submission from the
        # placing session answers the uniform miss rather than handing the
        # converted order back (or minting a duplicate) as a guest order.
        placed = self.guest_post(
            idempotency_key="convert-replay-key", guest_email=GUEST_EMAIL
        )
        self.assertEqual(placed.status_code, 201, placed.data)
        token = placed.data["guest_token"]
        order_id = placed.data["id"]
        self.make_user("buyer")
        self.api_login("buyer")
        converted = self._convert(self.client, token)
        self.assertEqual(converted.status_code, 200, converted.data)

        # The placing session's cart still holds the original items.
        replay = self.guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL),
            format="json",
            HTTP_IDEMPOTENCY_KEY="convert-replay-key",
            **{TOKEN_HEADER: token},
        )
        self.assertEqual(replay.status_code, 404, replay.data)
        self.assertEqual(replay.content, NOT_FOUND_BODY)
        self.assertEqual(Order.objects.filter(guest_email=GUEST_EMAIL).count(), 0)
        order = Order.objects.get(pk=order_id)
        self.assertIsNotNone(order.user_id)
        self.assertIsNone(order.guest_token)

        # A different purchase reusing the key is a new submission, not a
        # replay of the converted one: it mints its own order.
        differing = self.guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL, city="Pune"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="convert-replay-key",
        )
        self.assertEqual(differing.status_code, 201, differing.data)
        self.assertNotEqual(differing.data["id"], order_id)

    def test_replay_in_a_different_guest_namespace_mints_its_own_order(self):
        # Devin #225-2: the converted-order guard is scoped to the guest
        # email the order was minted under; the same key + identical purchase
        # under another guest email is that namespace's own submission.
        placed = self.guest_post(idempotency_key="purchase-9", guest_email=GUEST_EMAIL)
        self.assertEqual(placed.status_code, 201, placed.data)
        self.make_user("buyer")
        self.api_login("buyer")
        converted = self._convert(self.client, placed.data["guest_token"])
        self.assertEqual(converted.status_code, 200, converted.data)

        replay = self.guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email="gifts@example.com"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="purchase-9",
        )
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertNotEqual(replay.data["id"], placed.data["id"])
        self.assertEqual(replay.data["guest_email"], "gifts@example.com")

    def test_replay_from_a_legacy_placing_session_without_email_metadata(self):
        # Devin #225-4: a session that recorded only the order id (placed
        # before email recording) still matches via the conversion audit
        # fingerprint, in the original guest namespace only.
        from orders.checkout.replay import GUEST_ORDER_EMAILS_SESSION_KEY

        placed = self.guest_post(
            idempotency_key="purchase-legacy", guest_email=GUEST_EMAIL
        )
        self.assertEqual(placed.status_code, 201, placed.data)
        self.make_user("buyer")
        self.api_login("buyer")
        converted = self._convert(self.client, placed.data["guest_token"])
        self.assertEqual(converted.status_code, 200, converted.data)

        session = self.guest.session
        session[GUEST_ORDER_EMAILS_SESSION_KEY] = {}
        session.save()

        replay = self.guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=GUEST_EMAIL),
            format="json",
            HTTP_IDEMPOTENCY_KEY="purchase-legacy",
            **{TOKEN_HEADER: placed.data["guest_token"]},
        )
        self.assertEqual(replay.status_code, 404, replay.data)
        self.assertEqual(replay.content, NOT_FOUND_BODY)

        other_namespace = self.guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email="gifts@example.com"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="purchase-legacy",
        )
        self.assertEqual(other_namespace.status_code, 201, other_namespace.data)
        self.assertNotEqual(other_namespace.data["id"], placed.data["id"])

    def test_an_account_purchase_never_adopts_a_converted_order(self):
        # Devin #225-5: a fresh identical account checkout mints its own
        # order; it must not bind its key to the converted import.
        placed = self.guest_post(idempotency_key="guest-1", guest_email=GUEST_EMAIL)
        self.assertEqual(placed.status_code, 201, placed.data)
        self.make_user("buyer")
        self.api_login("buyer")
        converted = self._convert(self.client, placed.data["guest_token"])
        self.assertEqual(converted.status_code, 200, converted.data)

        self.seed_session_cart([(self.product, 2)])
        purchase = self.client.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY="account-1",
        )
        self.assertEqual(purchase.status_code, 201, purchase.data)
        self.assertNotEqual(purchase.data["id"], placed.data["id"])
        imported = Order.objects.get(pk=placed.data["id"])
        self.assertIsNone(imported.idempotency_key)
        fresh = Order.objects.get(pk=purchase.data["id"])
        self.assertEqual(fresh.idempotency_key, "account-1")
        self.assertEqual(fresh.user.username, "buyer")


@tag("orders")
class GuestConversionRaceTests(TransactionTestCase):
    """Two account holders racing one token on PG: exactly one wins."""

    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        self.order = Order.objects.create(
            user=None,
            guest_email=GUEST_EMAIL,
            guest_token="race-convert-token",
            order_number="ORD-2026-RACE02",
            full_name="Race Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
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

    def test_concurrent_conversion_wins_exactly_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        from django.contrib.auth.models import User

        users = [
            User.objects.create_user(name, f"{name}@example.com", "S3cure-Passphrase!")
            for name in ("racer-a", "racer-b")
        ]
        clients = []
        for user in users:
            client = APIClient()
            client.force_authenticate(user)
            clients.append(client)

        def make(client):
            def attempt():
                response = client.post(
                    CONVERT_URL,
                    {},
                    format="json",
                    **{TOKEN_HEADER: "race-convert-token"},
                )
                return (response.status_code, response.content)

            return attempt

        outcomes = self._run_pair([make(client) for client in clients])

        statuses = sorted(str(status) for status, _body in outcomes)
        self.assertEqual(statuses, ["200", "404"], outcomes)
        winner_index = next(
            index for index, (status, _body) in enumerate(outcomes) if status == 200
        )
        loser_body = outcomes[1 - winner_index][1]
        self.assertEqual(loser_body, NOT_FOUND_BODY)
        self.assertEqual(
            json.loads(outcomes[winner_index][1])["order_number"],
            "ORD-2026-RACE02",
        )

        self.order.refresh_from_db()
        self.assertEqual(self.order.user_id, users[winner_index].id)
        self.assertEqual(self.order.guest_email, "")
        self.assertIsNone(self.order.guest_token)
        events = AuditEvent.objects.filter(event_type="order.guest_converted")
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.get().actor_id, users[winner_index].id)
        self.assertEqual(events.get().order_id, self.order.pk)

    def test_a_conversion_committing_mid_claim_answers_the_uniform_400(self):
        # Devin #225-3: the claim reads the guest order, then conversion
        # commits before the token rotation. The rotation must match zero
        # rows, roll the code spend back, and answer the uniform invalid
        # body — never a 500 from the XOR constraint.
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        from django.contrib.auth.models import User

        user = User.objects.create_user(
            "claimer", "claimer@example.com", "S3cure-Passphrase!"
        )
        code_row = GuestClaimCode.objects.create(
            order=self.order,
            code_hash=GuestClaimCode.hash_code("race-claim-vs-convert"),
            expires_at=GuestClaimCode.expiry_from_now(),
        )
        original_consume = GuestClaimCode.consume
        conversion_outcome = {}

        def convert_first(row, code_hash, now):
            def convert():
                close_old_connections()
                try:
                    client = APIClient()
                    client.force_authenticate(user)
                    response = client.post(
                        CONVERT_URL,
                        {},
                        format="json",
                        **{TOKEN_HEADER: "race-convert-token"},
                    )
                    conversion_outcome["entry"] = (
                        response.status_code,
                        response.content,
                    )
                finally:
                    connection.close()

            thread = threading.Thread(target=convert)
            thread.start()
            thread.join(timeout=30)
            assert not thread.is_alive(), "conversion thread hung"
            return original_consume(row, code_hash, now)

        with mock.patch.object(GuestClaimCode, "consume", convert_first):
            claim = APIClient().post(
                "/api/v1/store/orders/guest/claim/",
                {
                    "order_number": self.order.order_number,
                    "code": "race-claim-vs-convert",
                },
                format="json",
            )

        self.assertEqual(conversion_outcome["entry"][0], 200, conversion_outcome)
        self.assertEqual(claim.status_code, 400, claim.data)
        self.assertEqual(
            claim.content,
            b'{"error":"Invalid or expired claim code",'
            b'"code":"validation_error","details":{}}',
        )
        code_row.refresh_from_db()
        self.assertIsNone(code_row.consumed_at)
        self.order.refresh_from_db()
        self.assertEqual(self.order.user_id, user.id)
        self.assertIsNone(self.order.guest_token)

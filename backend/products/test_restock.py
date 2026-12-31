import re
import threading
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.settings import api_settings
from rest_framework.throttling import ScopedRateThrottle

from common import notifications
from common.models import NotificationIntent, NotificationOutbox
from common.testing import ApiTestCase
from products.models import Product, ProductVariant, RestockNotification


@tag("restock")
class RestockOptInEndpointTests(ApiTestCase):
    def setUp(self):
        self.user = self.make_user("optin")
        self.product = self.make_product(name="Oud Royale", stock=0)

    def _url(self, product=None):
        return f"/api/v1/store/products/{(product or self.product).slug}/restock-notifications/"

    def test_opt_in_creates_active_preference(self):
        _, token = self.api_login(username=self.user.username)
        res = self.client.post(self._url(), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data["active"])
        preference = RestockNotification.objects.get(
            user=self.user, product=self.product
        )
        self.assertTrue(preference.active)
        self.assertIsNone(preference.notified_at)

    def test_opt_in_requires_authentication(self):
        res = self.client.post(self._url(), format="json")
        self.assertEqual(res.status_code, 401, res.data)
        self.assertEqual(RestockNotification.objects.count(), 0)

    def test_opt_out_requires_authentication(self):
        res = self.client.delete(self._url(), format="json")
        self.assertEqual(res.status_code, 401, res.data)

    def test_opt_in_refused_while_in_stock(self):
        self.product.adjust_stock(None, 5, "restock")
        _, token = self.api_login(username=self.user.username)
        res = self.client.post(self._url(), format="json")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(RestockNotification.objects.count(), 0)

    def test_opt_in_is_idempotent_and_rearms(self):
        _, token = self.api_login(username=self.user.username)
        self.assertEqual(self.client.post(self._url(), format="json").status_code, 201)
        RestockNotification.objects.filter(user=self.user).update(
            notified_at="2026-01-01T00:00:00Z"
        )
        res = self.client.post(self._url(), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(RestockNotification.objects.count(), 1)
        preference = RestockNotification.objects.get(user=self.user)
        self.assertTrue(preference.active)
        self.assertIsNone(preference.notified_at)

    def test_opt_out_deactivates_and_uniform_response(self):
        _, token = self.api_login(username=self.user.username)
        self.client.post(self._url(), format="json")
        res = self.client.delete(self._url(), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(res.data["active"])
        preference = RestockNotification.objects.get(user=self.user)
        self.assertFalse(preference.active)
        res = self.client.delete(self._url(), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(res.data["active"])

    def test_unknown_product_is_uniform_404(self):
        _, token = self.api_login(username=self.user.username)
        res = self.client.post(
            "/api/v1/store/products/no-such-fragrance/restock-notifications/",
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)

    def test_opt_in_to_delisted_product_is_uniform_with_unknown_slug(self):
        """A delisted product is not an offer, so on this surface it must be indistinguishable from a nonexistent one, or opt-in becomes an existence oracle."""
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        _, token = self.api_login(username=self.user.username)
        delisted = self.client.post(self._url(), format="json")
        unknown = self.client.post(
            "/api/v1/store/products/no-such-fragrance/restock-notifications/",
            format="json",
        )
        self.assertEqual(delisted.status_code, 404, delisted.data)
        self.assertEqual(delisted.content, unknown.content)
        self.assertEqual(RestockNotification.objects.count(), 0)

    def test_ownership_is_scoped_to_the_caller(self):
        other = self.make_user("otherbuyer")
        _, token = self.api_login(username=self.user.username)
        self.client.post(self._url(), format="json")
        other_client = self.fresh_client()
        self.api_login(username=other.username, client=other_client)
        res = other_client.post(self._url(), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            RestockNotification.objects.filter(product=self.product).count(), 2
        )

    def test_duplicate_opt_in_race_lands_on_one_row(self):
        """Concurrent opt-ins race to the unique constraint and one row survives: the DB is the authority, not check-then-act."""
        _, token = self.api_login(username=self.user.username)
        RestockNotification.objects.create(user=self.user, product=self.product)
        res = self.client.post(self._url(), format="json")
        self.assertIn(res.status_code, (200, 201))
        self.assertEqual(RestockNotification.objects.count(), 1)

    def test_inactive_row_never_mails(self):
        _, token = self.api_login(username=self.user.username)
        self.client.post(self._url(), format="json")
        self.client.delete(self._url(), format="json")
        self.product.adjust_stock(None, 3, "restock")
        result = notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(result.examined, 0)
        self.assertEqual(NotificationOutbox.objects.count(), 0)


@tag("restock")
class RestockTriggerTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum", stock=0)
        self.buyer = self.make_user("buyer")
        self.other = self.make_user("other")

    def _opt_in(self, user, client=None):
        target = client or self.client
        self.api_login(username=user.username, client=target)
        res = target.post(
            f"/api/v1/store/products/{self.product.slug}/restock-notifications/",
            format="json",
        )
        self.assertIn(res.status_code, (200, 201), res.data)

    def test_restock_emails_armed_optins_once(self):
        self._opt_in(self.buyer)
        self._opt_in(self.other, client=self.fresh_client())
        self.product.adjust_stock(None, 5, "restock")
        # Durable enqueue only: no mail leaves in the stock-write path.
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 2)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 2)
        self.assertEqual(len(mail.outbox), 2)
        recipients = sorted(m.to[0] for m in mail.outbox)
        self.assertEqual(recipients, ["buyer@example.com", "other@example.com"])
        for message in mail.outbox:
            self.assertEqual(message.subject, "Back in stock: Rose Aurum")
            self.assertIn(self.product.name, message.body)
            self.assertIn(self.product.slug, message.body)
        self.assertEqual(
            RestockNotification.objects.filter(notified_at__isnull=False).count(),
            2,
        )

    def test_spent_row_does_not_remail_without_sellout(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.product.adjust_stock(None, 3, "restock")
        result = notifications.drain_notifications()
        self.assertEqual(result.examined, 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_rearm_after_sellout(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 7, "restock")
        self.assertEqual(len(mail.outbox), 1)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Back in stock", mail.outbox[1].subject)

    def test_rearm_clears_a_claim_whose_send_never_happened(self):
        """A row stamped spent by a cycle that never enqueued must not wedge the product out of future notifications; this stamps the state such a process leaves behind."""
        self._opt_in(self.buyer)
        RestockNotification.objects.filter(user=self.buyer).update(
            notified_at=timezone.now()
        )
        self.product.adjust_stock(None, 5, "restock")
        result = notifications.drain_notifications()
        self.assertEqual(result.examined, 0)
        self.assertEqual(len(mail.outbox), 0)
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 6, "restock")
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)
        self.assertIsNotNone(
            RestockNotification.objects.get(user=self.buyer).notified_at
        )

    def test_stock_increase_that_is_not_a_zero_crossing_does_not_fire(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        notifications.drain_notifications()
        del mail.outbox[:]
        self.product.adjust_stock(None, 5, "restock")
        result = notifications.drain_notifications()
        self.assertEqual(result.examined, 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_sale_decrement_never_fires_the_trigger(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        notifications.drain_notifications()
        base = len(mail.outbox)
        self.product.adjust_stock(None, -1, "damage")
        result = notifications.drain_notifications()
        self.assertEqual(result.examined, 0)
        self.assertEqual(len(mail.outbox), base)

    def test_send_failure_is_logged_and_never_blocks_the_loop(self):
        self._opt_in(self.buyer)
        self._opt_in(self.other, client=self.fresh_client())
        self.product.adjust_stock(None, 5, "restock")

        # Keyed on the recipient, not call order: an order-dependent side_effect list turns this into a
        # coin flip on the other engine.
        def fail_one_recipient(template, context, subject, recipient, **kwargs):
            if recipient == "buyer@example.com":
                raise Exception("smtp down")

        with mock.patch.object(
            notifications, "send_email", side_effect=fail_one_recipient
        ) as send_mock:
            with self.assertLogs("common.notifications", level="ERROR") as logs:
                result = notifications.drain_notifications()
        self.assertIn("smtp down", "\n".join(logs.output))
        self.assertEqual(send_mock.call_count, 2)
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.failed, 1)
        # The failed row stays durable for retry (FAILED, attempt spent by
        # the claim); its opt-in is spent at enqueue, not released by hand.
        failed_row = NotificationOutbox.objects.get(status="failed")
        self.assertEqual(failed_row.event_type, "product.back_in_stock")
        self.assertEqual(failed_row.attempts, 1)
        self.assertIn("smtp down", failed_row.last_error)
        self.assertEqual(
            RestockNotification.objects.filter(notified_at__isnull=False).count(),
            2,
        )

    def test_failed_send_is_retried_from_the_outbox(self):
        """A drain-time SMTP failure retries from the durable outbox row after its backoff, not on the next stock crossing."""
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        with mock.patch.object(
            notifications, "send_email", side_effect=Exception("smtp down")
        ):
            with self.assertLogs("common.notifications", level="ERROR"):
                result = notifications.drain_notifications()
        self.assertEqual(result.failed, 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNotNone(
            RestockNotification.objects.get(user=self.buyer).notified_at
        )
        # Backoff has not elapsed: an immediate pass claims nothing.
        self.assertEqual(notifications.drain_notifications().examined, 0)
        NotificationOutbox.objects.filter(status="failed").update(
            next_attempt_at=timezone.now() - timezone.timedelta(seconds=1)
        )
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)

    def test_claim_before_enqueue_drops_a_row_another_cycle_already_won(self):
        """The claim is the mutual exclusion and it happens BEFORE the enqueue, so a second stock cycle cannot enqueue rows still ahead of us."""
        self._opt_in(self.buyer)
        self._opt_in(self.other, client=self.fresh_client())
        real_enqueue = notifications.enqueue_durable

        def concurrent_cycle(event_type, context, occurrence=None):
            # Another cycle wins every row but the one being enqueued now.
            RestockNotification.objects.exclude(pk=context["preference"].pk).update(
                notified_at=timezone.now()
            )
            return real_enqueue(event_type, context, occurrence=occurrence)

        with mock.patch.object(
            notifications, "enqueue_durable", side_effect=concurrent_cycle
        ) as enqueue_mock:
            self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(enqueue_mock.call_count, 1)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(
            RestockNotification.objects.filter(notified_at__isnull=False).count(),
            2,
        )

    def test_claim_skips_a_row_that_opted_out_after_the_capture(self):
        """The armed list is captured at fan-out start, so the per-row claim must re-check active=True or an opt-out is resurrected."""
        self._opt_in(self.buyer)
        self._opt_in(self.other, client=self.fresh_client())
        real_enqueue = notifications.enqueue_durable

        def opt_out_the_others(event_type, context, occurrence=None):
            RestockNotification.objects.exclude(pk=context["preference"].pk).update(
                active=False
            )
            return real_enqueue(event_type, context, occurrence=occurrence)

        with mock.patch.object(
            notifications, "enqueue_durable", side_effect=opt_out_the_others
        ) as enqueue_mock:
            self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(enqueue_mock.call_count, 1)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        opted_out = list(RestockNotification.objects.filter(active=False))
        self.assertEqual(len(opted_out), 1)
        self.assertIsNone(opted_out[0].notified_at)

    def test_no_smtp_in_the_stock_write_path_mail_after_drain(self):
        """No socket opens while the product row is locked: adjust_stock only writes intent+outbox rows, and the drain sends."""
        self._opt_in(self.buyer)
        with mock.patch.object(notifications, "send_email") as send_mock:
            self.product.adjust_stock(None, 5, "restock")
            self.assertEqual(send_mock.call_count, 0)
            self.assertEqual(len(mail.outbox), 0)
            self.assertEqual(NotificationOutbox.objects.count(), 1)
            self.assertEqual(NotificationIntent.objects.count(), 1)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_transaction_rollback_also_rolls_the_spent_stamp(self):
        """An exception inside adjust_stock leaves the stock and the spent stamp untouched; the rollback-must-not-enqueue invariant belongs to the test below."""
        self._opt_in(self.buyer)
        from products.models import StockMovement

        with (
            mock.patch.object(notifications, "send_email", return_value=None),
            mock.patch.object(
                StockMovement.objects, "create", side_effect=RuntimeError("db down")
            ),
        ):
            with self.assertRaises(RuntimeError):
                self.product.adjust_stock(None, 5, "restock")
        preference = RestockNotification.objects.get(user=self.buyer)
        self.assertIsNone(preference.notified_at)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        # The in-memory copy kept the pre-rollback value; the DB is truth.
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 0)
        self.assertEqual(self.product.restock_cycle, 0)

    def test_rollback_of_the_stock_write_discards_the_durable_intent(self):
        """Rollback-together, measured as ZERO intents: claim, cycle bump and enqueue die with the stock transaction."""
        self._opt_in(self.buyer)
        with mock.patch.object(notifications, "send_email") as send_mock:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    self.product.adjust_stock(None, 5, "restock")
                    raise RuntimeError("later in the stock write failed")
        self.assertEqual(send_mock.call_count, 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 0)
        self.assertEqual(self.product.restock_cycle, 0)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)

    def test_trigger_fires_on_the_rest_endpoint_path_too(self):
        self._opt_in(self.buyer)
        self.make_staff()
        _, token = self.api_login(username="staff")
        res = self.client.post(
            "/api/v1/store/products/inventory/adjustments/",
            {
                "product_id": self.product.id,
                "delta": 4,
                "reason": "restock",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)

    # MERCHANT-DELIST-C2: a restock while the product is off sale is suppressed, because the mail
    # would link to a 404; relist releases the waiting rows through the same fan-out.

    def _delist(self):
        Product.objects.filter(pk=self.product.pk).update(is_active=False)

    def test_a_restock_while_delisted_sends_no_mail_and_leaves_optins_waiting(self):
        self._opt_in(self.buyer)
        self._delist()
        self.product.adjust_stock(None, 5, "restock")
        result = notifications.drain_notifications()
        self.assertEqual(result.examined, 0)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        preference = RestockNotification.objects.get(user=self.buyer)
        self.assertTrue(preference.active)
        self.assertIsNone(preference.notified_at)
        # The suppressed crossing is still an episode: the cycle bumped.
        self.product.refresh_from_db()
        self.assertEqual(self.product.restock_cycle, 1)

    def test_relist_releases_the_waiting_optins(self):
        """Suppression is not silence: relist is the moment the product is buyable again, and the waiting rows are enqueued then (mail lands at drain)."""
        from django.contrib.auth.models import User

        User.objects.create_superuser(
            "releaser", "releaser@example.com", "S3cure-Passphrase!"
        )
        self._opt_in(self.buyer)
        self._delist()
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(
            self.client.login(username="releaser", password="S3cure-Passphrase!")
        )
        res = self.client.post(
            "/admin/products/product/",
            {
                "action": "relist_products",
                "_selected_action": [str(self.product.id)],
                "select_across": "0",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        self.assertIs(self.product.is_active, True)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        preference = RestockNotification.objects.get(user=self.buyer)
        intent = NotificationIntent.objects.get()
        self.assertEqual(
            intent.occurrence,
            f"restock:{self.product.pk}:1:{preference.pk}",
        )
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)
        self.assertIsNotNone(
            RestockNotification.objects.get(user=self.buyer).notified_at
        )

    def test_relist_with_no_stock_releases_nothing(self):
        from django.contrib.auth.models import User

        User.objects.create_superuser(
            "releaser2", "releaser2@example.com", "S3cure-Passphrase!"
        )
        self._opt_in(self.buyer)
        self._delist()
        self.product.adjust_stock(None, 5, "restock")
        self.product.adjust_stock(None, -5, "sale")
        del mail.outbox[:]
        self.assertTrue(
            self.client.login(username="releaser2", password="S3cure-Passphrase!")
        )
        res = self.client.post(
            "/admin/products/product/",
            {
                "action": "relist_products",
                "_selected_action": [str(self.product.id)],
                "select_across": "0",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.assertEqual(notifications.drain_notifications().examined, 0)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)
        self.product.adjust_stock(None, 4, "restock")
        self.product.refresh_from_db()
        # Episode 1 was the delisted crossing; this crossing is episode 2.
        self.assertEqual(self.product.restock_cycle, 2)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)


@tag("restock")
class RestockModelTests(ApiTestCase):
    def test_unique_user_product_constraint(self):
        product = self.make_product(stock=0)
        user = self.make_user("dup")
        RestockNotification.objects.create(user=user, product=product)
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                RestockNotification.objects.create(user=user, product=product)

    def test_str_names_state(self):
        product = self.make_product(stock=0)
        user = self.make_user("repr")
        row = RestockNotification.objects.create(user=user, product=product)
        self.assertIn("active", str(row))
        row.active = False
        row.save()
        self.assertIn("opted out", str(row))


@tag("restock")
class RestockGuestOptInTests(ApiTestCase):
    """The guest half: an unauthenticated POST carrying a submitted email arms a row (user NULL, email column), and the trigger mails THAT address while the authenticated path keeps mailing user.email."""

    def setUp(self):
        self.product = self.make_product(name="Oud Noir", stock=0)
        self.user = self.make_user("acct")

    def _url(self, product=None):
        return f"/api/v1/store/products/{(product or self.product).slug}/restock-notifications/"

    def _guest_post(self, payload, **kwargs):
        return self.client.post(self._url(), payload, format="json", **kwargs)

    def test_guest_post_with_email_arms_and_trigger_mails_submitted_address(self):
        res = self._guest_post({"email": "Guest@Example.COM"})
        self.assertEqual(res.status_code, 202, res.data)
        self.assertEqual(
            set(res.data),
            {"product_id", "slug", "active"},
        )
        self.assertEqual(res.data["product_id"], self.product.id)
        preference = RestockNotification.objects.get(product=self.product)
        self.assertIsNone(preference.user_id)
        # Normalized before storage: strip + lower, so case and padding variants converge on one row
        # and one throttle identity.
        self.assertEqual(preference.email, "guest@example.com")
        self.assertTrue(preference.active)
        self.assertIsNone(preference.notified_at)
        # The trigger mails the SUBMITTED address, and no account existed for it -- the user table is
        # never consulted on the guest path.
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["guest@example.com"])

    def test_guest_post_without_email_keeps_the_prior_401_bytes(self):
        no_email = self._guest_post({})
        padding_only = self._guest_post({"email": "   "})
        not_a_string = self._guest_post({"email": 123})
        guest_delete = self.client.delete(self._url(), format="json")
        for res in (no_email, padding_only, not_a_string, guest_delete):
            self.assertEqual(res.status_code, 401, res.data)
            self.assertEqual(res.content, no_email.content)
        self.assertEqual(RestockNotification.objects.count(), 0)

    def test_guest_malformed_json_body_keeps_the_prior_401_bytes(self):
        malformed = self.client.post(
            self._url(), b"{not json", content_type="application/json"
        )
        no_email = self._guest_post({})
        malformed_delete = self.client.delete(
            self._url(), b"{not json", content_type="application/json"
        )
        for res in (malformed, no_email, malformed_delete):
            self.assertEqual(res.status_code, 401, res.data)
            self.assertEqual(res.content, no_email.content)
        self.assertEqual(malformed.data["code"], "not_authenticated")
        self.assertEqual(RestockNotification.objects.count(), 0)
        valid = self._guest_post({"email": "valid@example.org"})
        invalid = self._guest_post({"email": "not-an-email"})
        self.assertEqual(valid.status_code, 202, valid.data)
        self.assertEqual(invalid.status_code, 202, invalid.data)
        self.assertEqual(valid.content, invalid.content)

    def test_authed_malformed_json_body_is_ignored_like_any_other_body(self):
        self.api_login(username=self.user.username)
        malformed = self.client.post(
            self._url(), b"{not json", content_type="application/json"
        )
        other = self.make_user("acct2")
        other_client = self.fresh_client()
        self.api_login(username=other.username, client=other_client)
        empty = other_client.post(self._url())
        self.assertEqual(malformed.status_code, 201, malformed.data)
        self.assertEqual(empty.status_code, 201, empty.data)
        self.assertEqual(malformed.content, empty.content)
        self.assertEqual(
            RestockNotification.objects.filter(user__isnull=False).count(), 2
        )

    def test_guest_invalid_email_is_accepted_uniformly_and_arms_nothing(self):
        valid = self._guest_post({"email": "valid@example.org"})
        invalid = self._guest_post({"email": "not-an-email"})
        overlong = self._guest_post({"email": f"{'a' * 250}@b.co"})
        self.assertEqual(valid.status_code, 202, valid.data)
        self.assertEqual(invalid.status_code, 202, invalid.data)
        self.assertEqual(invalid.content, valid.content)
        self.assertEqual(overlong.content, valid.content)
        self.assertEqual(
            list(RestockNotification.objects.values_list("email", flat=True)),
            ["valid@example.org"],
        )

    def test_guest_repeat_optin_is_uniform_and_rearms(self):
        first = self._guest_post({"email": "repeat@example.org"})
        RestockNotification.objects.filter(user__isnull=True).update(
            notified_at=timezone.now()
        )
        second = self._guest_post({"email": "REPEAT@example.org "})
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202, second.data)
        self.assertEqual(second.content, first.content)
        self.assertEqual(RestockNotification.objects.count(), 1)
        preference = RestockNotification.objects.get(user__isnull=True)
        self.assertTrue(preference.active)
        self.assertIsNone(preference.notified_at)

    def test_authed_post_ignores_submitted_email_and_mails_the_account_address(self):
        _, token = self.api_login(username=self.user.username)
        res = self.client.post(
            self._url(), {"email": "someoneelse@example.org"}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            set(res.data),
            {"product_id", "slug", "active"},
        )
        preference = RestockNotification.objects.get(user=self.user)
        self.assertEqual(preference.email, "")
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["acct@example.com"])

    def test_guest_response_does_not_depend_on_registration(self):
        self.assertEqual(self.user.email, "acct@example.com")
        registered = self._guest_post({"email": "acct@example.com"})
        unregistered = self._guest_post({"email": "stranger@nowhere.test"})
        self.assertEqual(registered.status_code, 202)
        self.assertEqual(unregistered.status_code, 202)
        self.assertEqual(unregistered.content, registered.content)
        self.assertEqual(
            RestockNotification.objects.filter(user__isnull=True).count(), 2
        )
        self.assertEqual(RestockNotification.objects.filter(user=self.user).count(), 0)

    def test_guest_in_stock_refusal_matches_authed_bytes(self):
        self.product.variants.update(stock=5)
        guest = self._guest_post({"email": "guest@example.com"})
        _, token = self.api_login(username=self.user.username)
        authed = self.client.post(self._url(), format="json")
        self.assertEqual(guest.status_code, 400, guest.data)
        self.assertEqual(authed.status_code, 400, authed.data)
        self.assertEqual(guest.content, authed.content)
        self.assertEqual(RestockNotification.objects.count(), 0)

    def test_unknown_and_delisted_remain_uniform_for_guests(self):
        guest_unknown = self.client.post(
            "/api/v1/store/products/no-such-fragrance/restock-notifications/",
            {"email": "guest@example.com"},
            format="json",
        )
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        guest_delisted = self._guest_post({"email": "guest@example.com"})
        self.assertEqual(guest_unknown.status_code, 404, guest_unknown.data)
        self.assertEqual(guest_delisted.status_code, 404, guest_delisted.data)
        self.assertEqual(guest_delisted.content, guest_unknown.content)
        self.assertEqual(RestockNotification.objects.count(), 0)

    def test_guest_row_spends_and_rearms_like_account_rows(self):
        self._guest_post({"email": "cycle@example.org"})
        self.product.adjust_stock(None, 5, "restock")
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        self.product.adjust_stock(None, 3, "restock")
        self.assertEqual(notifications.drain_notifications().examined, 0)
        self.assertEqual(len(mail.outbox), 1)
        self.product.adjust_stock(None, -8, "sale")
        self.product.adjust_stock(None, 6, "restock")
        self.assertEqual(len(mail.outbox), 1)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, ["cycle@example.org"])

    def test_guest_send_failure_retries_from_the_outbox(self):
        self._guest_post({"email": "flaky@example.org"})
        self.product.adjust_stock(None, 5, "restock")
        with mock.patch.object(
            notifications, "send_email", side_effect=Exception("smtp down")
        ):
            with self.assertLogs("common.notifications", level="ERROR") as logs:
                result = notifications.drain_notifications()
        self.assertIn("smtp down", "\n".join(logs.output))
        self.assertEqual(result.failed, 1)
        self.assertEqual(len(mail.outbox), 0)
        # Claimed at enqueue and spent; the durable row carries the retry.
        self.assertIsNotNone(
            RestockNotification.objects.get(user__isnull=True).notified_at
        )
        NotificationOutbox.objects.filter(status="failed").update(
            next_attempt_at=timezone.now() - timezone.timedelta(seconds=1)
        )
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["flaky@example.org"])


@tag("restock")
class RestockGuestThrottleTests(ApiTestCase):
    """Two throttles run on the endpoint: per-IP 'restock' and per-(IP + email) 'restock-guest'; each engagement test leaves the OTHER budget looser than the one under test."""

    def setUp(self):
        self.product = self.make_product(name="Rose Aurum", stock=0)

    def _post(self, email, ip="127.0.0.1"):
        return self.client.post(
            f"/api/v1/store/products/{self.product.slug}/restock-notifications/",
            {"email": email},
            format="json",
            REMOTE_ADDR=ip,
        )

    def _rates(self, restock="5/min", guest="5/min"):
        rates = dict(api_settings.DEFAULT_THROTTLE_RATES)
        rates["restock"] = restock
        rates["restock-guest"] = guest
        return rates

    def test_pair_budget_bounds_repeat_submissions_of_one_pair(self):
        with mock.patch.object(
            ScopedRateThrottle, "THROTTLE_RATES", self._rates("10/min", "2/min")
        ):
            cache.clear()
            self.assertEqual(self._post("flood@example.org").status_code, 202)
            self.assertEqual(self._post("flood@example.org").status_code, 202)
            throttled = self._post("flood@example.org")
        self.assertEqual(throttled.status_code, 429, throttled.data)
        self.assertEqual(
            RestockNotification.objects.filter(user__isnull=True).count(), 1
        )

    def test_ip_budget_bounds_one_client_rotating_addresses(self):
        with mock.patch.object(
            ScopedRateThrottle, "THROTTLE_RATES", self._rates("2/min", "10/min")
        ):
            cache.clear()
            self.assertEqual(self._post("a1@example.org").status_code, 202)
            self.assertEqual(self._post("a2@example.org").status_code, 202)
            throttled = self._post("a3@example.org")
        self.assertEqual(throttled.status_code, 429, throttled.data)

    def test_pair_budget_is_keyed_on_the_normalized_pair(self):
        with mock.patch.object(
            ScopedRateThrottle, "THROTTLE_RATES", self._rates("10/min", "2/min")
        ):
            cache.clear()
            self.assertEqual(self._post("Case@Example.org").status_code, 202)
            self.assertEqual(self._post("case@example.org ").status_code, 202)
            throttled = self._post("CASE@example.ORG")
        self.assertEqual(throttled.status_code, 429, throttled.data)

    def test_authed_budget_is_still_the_user_keyed_one(self):
        self.make_user("floodacct")
        self.api_login(username="floodacct")
        with mock.patch.object(
            ScopedRateThrottle, "THROTTLE_RATES", self._rates("2/min", "1/min")
        ):
            cache.clear()
            for expected in (201, 200):
                res = self.client.post(
                    f"/api/v1/store/products/{self.product.slug}/restock-notifications/",
                    format="json",
                )
                self.assertEqual(res.status_code, expected, res.data)
            throttled = self.client.post(
                f"/api/v1/store/products/{self.product.slug}/restock-notifications/",
                format="json",
            )
        self.assertEqual(throttled.status_code, 429, throttled.data)


@tag("restock")
class RestockDurableTests(ApiTestCase):
    """#241 pins: durable enqueue, per-episode occurrence, drain guards."""

    def setUp(self):
        self.product = self.make_product(name="Durable Rose", stock=0)
        self.buyer = self.make_user("durablebuyer")
        self.other = self.make_user("durableother")

    def _opt_in(self, user):
        RestockNotification.objects.create(user=user, product=self.product)

    def _guest_opt_in(self, email):
        return RestockNotification.objects.create(
            user=None, email=email, product=self.product
        )

    def test_handler_is_registered_with_the_back_in_stock_template(self):
        entry = notifications.get_handler_registration("product.back_in_stock")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.template_name, "back_in_stock")
        self.assertEqual(entry.channels, ("email",))
        self.assertEqual(entry.category, "catalogue")

    def test_enqueue_is_durable_with_episode_and_recipient_occurrence(self):
        self._opt_in(self.buyer)
        self._opt_in(self.other)
        guest = self._guest_opt_in("durableguest@example.org")
        buyer_pref = RestockNotification.objects.get(user=self.buyer)
        other_pref = RestockNotification.objects.get(user=self.other)
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 3)
        self.assertEqual(
            {row.status for row in NotificationOutbox.objects.all()}, {"pending"}
        )
        self.assertEqual(NotificationIntent.objects.count(), 3)
        self.assertEqual(
            {intent.status for intent in NotificationIntent.objects.all()}, {"done"}
        )
        self.assertEqual(
            set(NotificationIntent.objects.values_list("occurrence", flat=True)),
            {
                f"restock:{self.product.pk}:1:{buyer_pref.pk}",
                f"restock:{self.product.pk}:1:{other_pref.pk}",
                f"restock:{self.product.pk}:1:{guest.pk}",
            },
        )
        self.assertEqual(
            {row.event_type for row in NotificationOutbox.objects.all()},
            {"product.back_in_stock"},
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.restock_cycle, 1)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 3)
        self.assertEqual(
            sorted(message.to[0] for message in mail.outbox),
            [
                "durablebuyer@example.com",
                "durableguest@example.org",
                "durableother@example.com",
            ],
        )

    def test_second_release_for_the_same_episode_enqueues_nothing_new(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        Product.register_back_in_stock_release(self.product)
        Product.register_back_in_stock_release(self.product)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        self.assertEqual(NotificationIntent.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_next_episode_after_sellout_enqueues_a_fresh_occurrence(self):
        self._opt_in(self.buyer)
        pref = RestockNotification.objects.get(user=self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 3, "restock")
        self.assertEqual(
            set(NotificationIntent.objects.values_list("occurrence", flat=True)),
            {
                f"restock:{self.product.pk}:1:{pref.pk}",
                f"restock:{self.product.pk}:2:{pref.pk}",
            },
        )
        self.assertEqual(notifications.drain_notifications().sent, 2)
        # Both rows drain, but episode 1 is superseded by episode 2: the
        # subscriber gets exactly one (latest-cycle) mail (#241 Devin).
        self.assertEqual(len(mail.outbox), 1)

    def test_opt_out_before_drain_suppresses_the_mail(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        RestockNotification.objects.filter(user=self.buyer).update(
            active=False, notified_at=None
        )
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 0)
        row = NotificationOutbox.objects.get()
        self.assertEqual(row.status, "sent")

    def test_delisted_before_drain_defers_until_relist(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        result = notifications.drain_notifications()
        self.assertEqual(result.failed, 1)
        self.assertEqual(result.sent, 0)
        self.assertEqual(len(mail.outbox), 0)
        row = NotificationOutbox.objects.get()
        self.assertEqual(row.status, "failed")
        self.assertIn("delisted", row.last_error)
        Product.objects.filter(pk=self.product.pk).update(is_active=True)
        NotificationOutbox.objects.filter(pk=row.pk).update(
            next_attempt_at=timezone.now() - timezone.timedelta(seconds=1)
        )
        # Relist release finds the row already claimed: no second intent.
        Product.register_back_in_stock_release(Product.objects.get(pk=self.product.pk))
        self.assertEqual(NotificationIntent.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)

    def test_smtp_failure_dead_letters_at_the_attempt_bound(self):
        from django.test import override_settings

        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        with (
            override_settings(NOTIFICATION_OUTBOX_MAX_ATTEMPTS=1),
            mock.patch.object(
                notifications, "send_email", side_effect=Exception("smtp down")
            ),
            self.assertLogs("common.notifications", level="ERROR"),
        ):
            result = notifications.drain_notifications()
        self.assertEqual(result.dead, 1)
        self.assertEqual(len(mail.outbox), 0)
        row = NotificationOutbox.objects.get()
        self.assertEqual(row.status, "dead")
        self.assertEqual(row.attempts, 1)
        self.assertIn("smtp down", row.last_error)

    def test_stale_full_save_preserves_the_episode_counter(self):
        """A catalogue edit saved from a pre-restock snapshot must not roll restock_cycle back (#241 Devin)."""
        self._opt_in(self.buyer)
        stale = Product.objects.get(pk=self.product.pk)
        self.assertEqual(stale.restock_cycle, 0)
        self.product.adjust_stock(None, 5, "restock")
        stale.description = "Edited from a stale snapshot."
        stale.save()
        self.product.refresh_from_db()
        self.assertEqual(self.product.restock_cycle, 1)
        self.assertEqual(self.product.description, "Edited from a stale snapshot.")
        # The next episode is 2, so its occurrence cannot collide with 1.
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 3, "restock")
        pref = RestockNotification.objects.get(user=self.buyer)
        self.assertIn(
            f"restock:{self.product.pk}:2:{pref.pk}",
            set(NotificationIntent.objects.values_list("occurrence", flat=True)),
        )

    def test_intent_persist_failure_keeps_stock_write_and_releases_claim(self):
        """A failed intent write never rolls back stock truth (#250): stock+cycle commit, the claim is released, and the next crossing mails."""
        self._opt_in(self.buyer)
        with (
            mock.patch.object(
                notifications,
                "_dedup_key",
                side_effect=Exception("intent insert down"),
            ),
            self.assertLogs("products.models", level="ERROR") as logs,
        ):
            self.product.adjust_stock(None, 5, "restock")
        self.assertTrue(
            any("could not be persisted" in line for line in logs.output), logs.output
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.sellable_stock(), 5)
        self.assertEqual(self.product.restock_cycle, 1)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 3, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_enqueue_none_keeps_stock_write_and_releases_claim(self):
        """enqueue_durable -> None (intent insert failed) commits stock+cycle, releases the claim, and logs ERROR (#250)."""
        self._opt_in(self.buyer)
        with (
            mock.patch.object(notifications, "enqueue_durable", return_value=None),
            self.assertLogs("products.models", level="ERROR") as logs,
        ):
            self.product.adjust_stock(None, 5, "restock")
        self.assertTrue(
            any(str(self.product.pk) in line for line in logs.output), logs.output
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.sellable_stock(), 5)
        self.assertEqual(self.product.restock_cycle, 1)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 3, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_relist_intent_failure_keeps_release_and_rearms(self):
        """Relist with a failed intent write releases the claim so the retry mails (#250)."""
        self.product.adjust_stock(None, 5, "restock")
        self._opt_in(self.buyer)
        with (
            mock.patch.object(notifications, "enqueue_durable", return_value=None),
            self.assertLogs("products.models", level="ERROR"),
        ):
            Product.register_back_in_stock_release(self.product)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        self.assertEqual(self.product.sellable_stock(), 5)
        Product.register_back_in_stock_release(self.product)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_serializer_intent_failure_keeps_correction_and_rearms(self):
        """Serializer correction with a failed intent write commits stock+cycle and releases the claim (#250)."""
        self._opt_in(self.buyer)
        self.make_staff()
        self.api_login("staff")
        with (
            mock.patch.object(
                notifications,
                "_dedup_key",
                side_effect=Exception("intent insert down"),
            ),
            self.assertLogs("products.models", level="ERROR"),
        ):
            res = self.client.patch(
                f"/api/v1/store/products/{self.product.slug}/",
                {"variants": [{"name": "Default", "price": "499.99", "stock": 5}]},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 5)
        self.product.refresh_from_db()
        self.assertEqual(self.product.restock_cycle, 1)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 3, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_cod_rto_intent_failure_keeps_restock_and_releases_claim(self):
        """COD-RTO restock with a failed intent write commits the returned stock and releases the claim (#250)."""
        from decimal import Decimal

        from orders.models import Order
        from products.models import StockMovement
        from shipping.lifecycle import _restock_cod_rto_intact
        from shipping.models import Shipment

        self._opt_in(self.buyer)
        order = Order.objects.create(
            user=self.buyer,
            full_name="Durable Buyer",
            phone="9876543210",
            address="3 Plain Street",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("499.99"),
        )
        variant = self.product.variants.get(name="Default")
        StockMovement.objects.create(
            product=self.product,
            variant=variant,
            order=order,
            delta=-2,
            stock_after=0,
            reason=StockMovement.Reason.SALE,
        )
        shipment = Shipment.objects.create(order=order, tracking_number="RTO250DELTA1")
        with (
            mock.patch.object(notifications, "enqueue_durable", return_value=None),
            self.assertLogs("products.models", level="ERROR"),
        ):
            _restock_cod_rto_intact(shipment, order)
        self.product.refresh_from_db()
        self.assertEqual(self.product.sellable_stock(), 2)
        self.assertEqual(self.product.restock_cycle, 1)
        self.assertIsNone(RestockNotification.objects.get(user=self.buyer).notified_at)
        self.assertEqual(NotificationIntent.objects.count(), 0)
        self.assertTrue(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED, delta=2
            ).exists()
        )
        self.product.adjust_stock(None, -2, "sale")
        self.product.adjust_stock(None, 1, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_sellout_before_drain_suppresses_the_stale_mail(self):
        """Stock hits zero again before the drain: no mail links to an unbuyable product; the next episode still mails (#241 Devin)."""
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        self.product.adjust_stock(None, -5, "sale")
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.get().status, "sent")
        self.product.adjust_stock(None, 4, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Back in stock", mail.outbox[0].subject)

    def test_prepaid_sale_sellout_rearms_for_the_next_episode(self):
        """commit_order_sale selling the last unit re-arms the spent row, so the next restock mails again (#241 Devin); the stale episode-1 mail is suppressed at drain."""
        from decimal import Decimal

        from orders.inventory import commit_order_sale
        from orders.models import Order, OrderItem

        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 1, "restock")
        order = Order.objects.create(
            user=self.buyer,
            full_name="Durable Buyer",
            phone="9876543210",
            address="3 Plain Street",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("499.99"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
            subtotal=Decimal("499.99"),
        )
        commit_order_sale(order)
        self.assertEqual(self.product.sellable_stock(), 0)
        preference = RestockNotification.objects.get(user=self.buyer)
        self.assertIsNone(preference.notified_at)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 0)
        self.product.adjust_stock(None, 2, "restock")
        self.product.refresh_from_db()
        self.assertEqual(self.product.restock_cycle, 2)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])
        self.assertIn("Back in stock", mail.outbox[0].subject)

    def test_restock_before_drain_supersedes_the_older_episode(self):
        """Sellout + restock before any drain: the older cycle's row suppresses at drain, the latest sends exactly one mail (#241 Devin)."""
        from decimal import Decimal

        from orders.inventory import commit_order_sale
        from orders.models import Order, OrderItem

        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 1, "restock")
        order = Order.objects.create(
            user=self.buyer,
            full_name="Durable Buyer",
            phone="9876543210",
            address="3 Plain Street",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("499.99"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=1,
            subtotal=Decimal("499.99"),
        )
        commit_order_sale(order)
        self.product.adjust_stock(None, 2, "restock")
        self.assertEqual(NotificationOutbox.objects.count(), 2)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_retiring_the_only_stocked_variant_rearms(self):
        """Retiring the stocked variant (the variant-admin save seam) sells the product out: the spent row re-arms, the sibling restock enqueues a new episode, and only the latest cycle mails (#241 Devin)."""
        self._opt_in(self.buyer)
        stocked = self.product.variants.get(name="Default")
        sibling = self.make_variant(
            product=self.product, name="Large", price="499.99", stock=0
        )
        self.product.adjust_stock(None, 1, "restock", variant=stocked)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        stocked.is_active = False
        stocked.save()
        self.assertEqual(self.product.sellable_stock(), 0)
        preference = RestockNotification.objects.get(user=self.buyer)
        self.assertIsNone(preference.notified_at)
        self.product.adjust_stock(None, 2, "restock", variant=sibling)
        self.assertEqual(NotificationOutbox.objects.count(), 2)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 2)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])
        self.assertIn("Back in stock", mail.outbox[0].subject)

    def test_variant_deletion_sellout_rearms(self):
        """Deleting the last stocked (unreferenced) variant sells out: the spent row re-arms and the sibling restock mails (#241 gate)."""
        stocked = self.product.variants.get(name="Default")
        sibling = self.make_variant(
            product=self.product, name="Large", price="499.99", stock=0
        )
        stocked.__class__.objects.filter(pk=stocked.pk).update(stock=1)
        preference = RestockNotification.objects.create(
            user=self.buyer,
            product=self.product,
            notified_at=timezone.now(),
        )
        stocked.delete()
        self.assertEqual(self.product.sellable_stock(), 0)
        preference.refresh_from_db()
        self.assertIsNone(preference.notified_at)
        self.product.adjust_stock(None, 2, "restock", variant=sibling)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_admin_bulk_delete_sellout_rearms(self):
        """The admin bulk-delete path (queryset delete, bypassing the model override) re-arms on sellout too (#241 gate)."""
        from types import SimpleNamespace

        from django.contrib import admin as django_admin

        stocked = self.product.variants.get(name="Default")
        self.make_variant(product=self.product, name="Large", price="499.99", stock=0)
        stocked.__class__.objects.filter(pk=stocked.pk).update(stock=1)
        preference = RestockNotification.objects.create(
            user=self.buyer,
            product=self.product,
            notified_at=timezone.now(),
        )
        variant_admin = django_admin.site._registry[ProductVariant]
        variant_admin.delete_queryset(
            SimpleNamespace(user=self.buyer),
            ProductVariant.objects.filter(pk=stocked.pk),
        )
        self.assertEqual(self.product.sellable_stock(), 0)
        preference.refresh_from_db()
        self.assertIsNone(preference.notified_at)

    def test_serializer_correction_crossing_enqueues_durably(self):
        self._opt_in(self.buyer)
        self.make_staff()
        self.api_login("staff")
        res = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "499.99", "stock": 5},
                ]
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 5)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        intent = NotificationIntent.objects.get()
        pref = RestockNotification.objects.get(user=self.buyer)
        self.assertEqual(intent.occurrence, f"restock:{self.product.pk}:1:{pref.pk}")
        self.product.refresh_from_db()
        self.assertEqual(self.product.restock_cycle, 1)
        from products.models import StockMovement

        movement = StockMovement.objects.get(product=self.product)
        self.assertEqual(movement.reason, "correction")
        self.assertEqual(movement.delta, 5)
        self.assertEqual(movement.stock_after, 5)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])
        self.assertEqual(mail.outbox[0].subject, "Back in stock: Durable Rose")

    def test_enqueue_failure_replays_the_persisted_intent(self):
        """Outbox write fails inside the stock transaction: the intent row survives PENDING and replay delivers it later."""
        self._opt_in(self.buyer)
        with mock.patch.object(
            notifications, "enqueue", side_effect=Exception("outbox down")
        ):
            self.product.adjust_stock(None, 5, "restock")
        self.product.refresh_from_db()
        self.assertEqual(self.product.sellable_stock(), 5)
        self.assertEqual(len(mail.outbox), 0)
        intent = NotificationIntent.objects.get()
        self.assertEqual(intent.status, "pending")
        self.assertEqual(intent.attempts, 1)
        self.assertIn("outbox down", intent.last_error)
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        replay = notifications.replay_pending_notification_intents()
        self.assertEqual(replay.delivered, 1)
        intent.refresh_from_db()
        self.assertEqual(intent.status, "done")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])

    def test_deleted_preference_dead_letters_instead_of_retrying(self):
        self._opt_in(self.buyer)
        self.product.adjust_stock(None, 5, "restock")
        from django.contrib.auth.models import User

        User.objects.get(username="durablebuyer").delete()
        result = notifications.drain_notifications()
        self.assertEqual(result.dead, 1)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.get().status, "dead")

    def test_variantless_restock_starts_no_episode(self):
        """A variant-less row cannot be bought, so no restock path may mail it."""
        from decimal import Decimal

        legacy = Product.objects.create(
            name="Unsold Rose",
            description="No variants yet.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        RestockNotification.objects.create(user=self.buyer, product=legacy)
        legacy.adjust_stock(None, 3, "restock")
        legacy.refresh_from_db()
        with transaction.atomic():
            Product.bulk_adjust_stock(None, [(legacy, None, -3, "sale", "")], {})
            Product.bulk_adjust_stock(None, [(legacy, None, 2, "restock", "")], {})
        legacy.refresh_from_db()
        self.assertEqual((legacy.stock, legacy.restock_cycle), (2, 0))
        self.assertEqual(NotificationOutbox.objects.count(), 0)

    def test_serializer_first_variant_crossing_enqueues(self):
        """Variant-less legacy product at 0 gains its first variant at 5: that is a crossing, not a migration (no phantom exemption)."""
        from decimal import Decimal

        legacy = Product.objects.create(
            name="Legacy Rose",
            description="No variants yet.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        RestockNotification.objects.create(user=self.buyer, product=legacy)
        self.make_staff()
        self.api_login("staff")
        res = self.client.patch(
            f"/api/v1/store/products/{legacy.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "10.00", "stock": 5},
                ]
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(NotificationOutbox.objects.count(), 1)
        legacy.refresh_from_db()
        self.assertEqual(legacy.restock_cycle, 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(mail.outbox[0].to, ["durablebuyer@example.com"])
        self.assertEqual(mail.outbox[0].subject, "Back in stock: Legacy Rose")


@tag("restock")
class RestockUnsubscribeTests(ApiTestCase):
    """#241 pins: signed unsubscribe works with no login, tampering fails.

    The credential rides in the mail link's URL fragment; the landing page
    POSTs it back in the body only on an explicit click (#241 Devin), so a
    mail scanner fetching the link unsubscribes nobody and the token never
    reaches an access log.
    """

    URL = "/api/v1/store/products/restock-unsubscribe/"

    def setUp(self):
        self.product = self.make_product(name="Unsub Rose", stock=0)

    def _url(self):
        return f"/api/v1/store/products/{self.product.slug}/restock-notifications/"

    def _mailed_credentials(self):
        # #79 PR4: the mailed link names the v1 store endpoint (the legacy
        # path stays mounted only for links already in the wild).
        match = re.search(
            r"/api/v1/store/products/restock-unsubscribe/"
            r"#unsubscribe/(\d+)/([^/\s]+)",
            mail.outbox[-1].body,
        )
        self.assertIsNotNone(match, mail.outbox[-1].body)
        self.assertNotIn("/api/products/restock-unsubscribe/", mail.outbox[-1].body)
        return int(match.group(1)), match.group(2)

    def _post(self, preference_id, token, client=None):
        return (client or self.fresh_client()).post(
            self.URL,
            {"preference_id": preference_id, "token": token},
            format="json",
        )

    def _arm_and_drain(self, email="leave@example.org"):
        self.client.post(self._url(), {"email": email}, format="json")
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)

    def test_get_landing_page_unsubscribes_nobody(self):
        """A scanner fetching the emailed link gets the confirmation page only; the opt-in survives untouched, and the logic ships as a same-origin static script the CSP allows (#241 Devin)."""
        from django.contrib.staticfiles import finders

        self._arm_and_drain()
        pref_pk, _token = self._mailed_credentials()
        self.assertIsNotNone(finders.find("products/restock-unsubscribe.js"))
        res = self.fresh_client().get(self.URL)
        self.assertEqual(res.status_code, 200)
        self.assertIn(b"Unsubscribe", res.content)
        self.assertIn(b"/static/products/restock-unsubscribe.js", res.content)
        self.assertNotIn(b"location.hash", res.content)
        self.assertIn("script-src", res.headers.get("Content-Security-Policy", ""))
        self.assertIn("'self'", res.headers.get("Content-Security-Policy", ""))
        self.assertTrue(RestockNotification.objects.get(pk=pref_pk).active)

    def test_guest_signed_post_unsubscribes_without_login(self):
        self._arm_and_drain()
        pref_pk, token = self._mailed_credentials()
        preference = RestockNotification.objects.get(pk=pref_pk)
        self.assertIsNone(preference.user_id)
        self.assertEqual(preference.email, "leave@example.org")
        self.assertIn("restock-unsubscribe/#unsubscribe/", mail.outbox[0].body)
        res = self._post(pref_pk, token)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data, {"active": False})
        preference.refresh_from_db()
        self.assertFalse(preference.active)
        self.assertIsNone(preference.notified_at)
        # And the row stays opted out for the next episode.
        self.product.adjust_stock(None, -5, "sale")
        self.product.adjust_stock(None, 4, "restock")
        self.assertEqual(notifications.drain_notifications().examined, 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_account_signed_post_unsubscribes_without_login(self):
        user = self.make_user("leaveracct")
        self.api_login(username=user.username)
        self.client.post(self._url(), format="json")
        self.product.adjust_stock(None, 5, "restock")
        self.assertEqual(notifications.drain_notifications().sent, 1)
        pref_pk, token = self._mailed_credentials()
        self.assertEqual(RestockNotification.objects.get(pk=pref_pk).user_id, user.pk)
        res = self._post(pref_pk, token)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(RestockNotification.objects.get(pk=pref_pk).active)

    def test_tampered_token_is_uniform_404_and_keeps_the_optin(self):
        self._arm_and_drain(email="keep@example.org")
        pref_pk, token = self._mailed_credentials()
        flipped = token[:-1] + ("A" if token[-1] != "A" else "B")
        res = self._post(pref_pk, flipped)
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(
            res.data, {"error": "Not found", "code": "not_found", "details": {}}
        )
        self.assertTrue(RestockNotification.objects.get(pk=pref_pk).active)

    def test_token_naming_another_row_does_not_unsubscribe_this_one(self):
        from products.notifications import unsubscribe_token

        first = RestockNotification.objects.create(
            user=None, email="first@example.org", product=self.product
        )
        second = RestockNotification.objects.create(
            user=None, email="second@example.org", product=self.product
        )
        res = self._post(first.pk, unsubscribe_token(second.pk))
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(
            res.data, {"error": "Not found", "code": "not_found", "details": {}}
        )
        self.assertTrue(RestockNotification.objects.get(pk=first.pk).active)
        self.assertTrue(RestockNotification.objects.get(pk=second.pk).active)

    def test_unknown_preference_with_a_valid_signature_is_404(self):
        from products.notifications import unsubscribe_token

        ghost = RestockNotification.objects.create(
            user=None, email="ghost@example.org", product=self.product
        )
        ghost_pk = ghost.pk
        ghost.delete()
        res = self._post(ghost_pk, unsubscribe_token(ghost_pk))
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(
            res.data, {"error": "Not found", "code": "not_found", "details": {}}
        )

    def test_unsubscribe_posts_are_throttled_per_ip(self):
        self._arm_and_drain()
        pref_pk, token = self._mailed_credentials()
        with mock.patch.object(
            ScopedRateThrottle,
            "THROTTLE_RATES",
            {
                **dict(api_settings.DEFAULT_THROTTLE_RATES),
                "restock-unsubscribe": "2/min",
            },
        ):
            cache.clear()
            self.assertEqual(self._post(pref_pk, "bogus").status_code, 404)
            self.assertEqual(self._post(pref_pk, "bogus").status_code, 404)
            throttled = self._post(pref_pk, token)
        self.assertEqual(throttled.status_code, 429, throttled.data)
        self.assertTrue(RestockNotification.objects.get(pk=pref_pk).active)


@tag("restock")
class RestockConcurrencyTests(TransactionTestCase):
    """#241 PG pin: racing crossings enqueue exactly once per subscriber."""

    def test_concurrent_crossings_enqueue_once_per_subscriber(self):
        if not connection.features.has_select_for_update:
            self.skipTest("row locks required: this pin runs on PostgreSQL")
        from decimal import Decimal

        from django.db import close_old_connections

        product = Product.objects.create(
            name="Concurrent Rose",
            description="Contended restock.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        product.variants.create(name="Default", price=Decimal("10.00"), stock=0)
        from django.contrib.auth.models import User

        for name in ("racer1", "racer2"):
            user = User.objects.create_user(
                username=name, email=f"{name}@example.com", password="x"
            )
            RestockNotification.objects.create(user=user, product=product)
        barrier = threading.Barrier(2)
        errors = []

        def attempt():
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                Product.objects.get(pk=product.pk).adjust_stock(None, 3, "restock")
            except Exception as exc:  # collected, asserted empty below
                errors.append(exc)
            finally:
                # Explicit close: close_old_connections keeps a fresh
                # connection open, which blocks test-DB teardown.
                connection.close()

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 6)
        self.assertEqual(product.restock_cycle, 1)
        self.assertEqual(NotificationOutbox.objects.count(), 2)
        self.assertEqual(NotificationIntent.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 0)
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 2)
        self.assertEqual(
            sorted(message.to[0] for message in mail.outbox),
            ["racer1@example.com", "racer2@example.com"],
        )

    def test_concurrent_retirements_rearm_exactly_once(self):
        """Two staff retirements racing to zero serialize on the product lock: the spent row is re-armed (#241 Devin), whichever save commits last."""
        if not connection.features.has_select_for_update:
            self.skipTest("row locks required: this pin runs on PostgreSQL")
        from decimal import Decimal

        from django.contrib.auth.models import User
        from django.db import close_old_connections

        product = Product.objects.create(
            name="Retire Race Rose",
            description="Contended retirements.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        small = product.variants.create(name="Small", price=Decimal("10.00"), stock=1)
        large = product.variants.create(name="Large", price=Decimal("10.00"), stock=1)
        user = User.objects.create_user(
            username="retirewatcher", email="retirewatcher@example.com", password="x"
        )
        preference = RestockNotification.objects.create(
            user=user, product=product, notified_at=timezone.now()
        )
        barrier = threading.Barrier(2)
        errors = []

        def retire(variant_pk):
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                variant = ProductVariant.objects.get(pk=variant_pk)
                variant.is_active = False
                variant.save()
            except Exception as exc:  # collected, asserted empty below
                errors.append(exc)
            finally:
                connection.close()

        threads = [
            threading.Thread(target=retire, args=(small.pk,)),
            threading.Thread(target=retire, args=(large.pk,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(product.sellable_stock(), 0)
        preference.refresh_from_db()
        self.assertIsNone(preference.notified_at)

    def _staff_user(self, username):
        from django.contrib.auth.models import Group, User

        from common.roles import ROLE_ADMIN

        user = User.objects.create_user(
            username=username, email=f"{username}@example.com", password="x"
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_ADMIN)[0])
        return user

    def _patch_adjust_race(self, product, payload_stock=5):
        """One PATCH thread vs one adjust_stock thread, barrier-synchronized; returns (statuses, errors)."""
        from django.db import close_old_connections
        from rest_framework.test import APIClient

        staff = self._staff_user(f"patchstaff-{product.pk}")
        barrier = threading.Barrier(2)
        statuses, errors = [], []

        def patch_thread():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=staff)
                barrier.wait(timeout=30)
                res = client.patch(
                    f"/api/v1/store/products/{product.slug}/",
                    {
                        "variants": [
                            {
                                "name": "Default",
                                "price": "10.00",
                                "stock": payload_stock,
                            }
                        ]
                    },
                    format="json",
                )
                statuses.append(res.status_code)
            except Exception as exc:  # collected, asserted empty below
                errors.append(exc)
            finally:
                connection.close()

        def adjust_thread():
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                Product.objects.get(pk=product.pk).adjust_stock(None, 3, "restock")
            except Exception as exc:  # collected, asserted empty below
                errors.append(exc)
            finally:
                connection.close()

        threads = [
            threading.Thread(target=patch_thread),
            threading.Thread(target=adjust_thread),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        return statuses, errors

    def test_concurrent_patch_and_adjust_variantless_one_bump(self):
        """Variant-less PATCH racing adjust_stock: exactly one cycle bump, one intent, one mail (#241 gate)."""
        if not connection.features.has_select_for_update:
            self.skipTest("row locks required: this pin runs on PostgreSQL")
        from decimal import Decimal

        from django.contrib.auth.models import User

        product = Product.objects.create(
            name="Patch Race Legacy",
            description="Variant-less race.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        user = User.objects.create_user(
            username="patchracer", email="patchracer@example.com", password="x"
        )
        RestockNotification.objects.create(user=user, product=product)
        statuses, errors = self._patch_adjust_race(product)
        self.assertEqual(errors, [])
        self.assertEqual(statuses, [200])
        product.refresh_from_db()
        self.assertEqual(product.restock_cycle, 1)
        self.assertEqual(NotificationIntent.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["patchracer@example.com"])

    def test_concurrent_patch_and_adjust_variantful_one_bump(self):
        """Variant-ful PATCH racing adjust_stock: exactly one cycle bump, one intent, one mail (#241 gate)."""
        if not connection.features.has_select_for_update:
            self.skipTest("row locks required: this pin runs on PostgreSQL")
        from decimal import Decimal

        from django.contrib.auth.models import User

        product = Product.objects.create(
            name="Patch Race Variant",
            description="Variant-ful race.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        product.variants.create(name="Default", price=Decimal("10.00"), stock=0)
        user = User.objects.create_user(
            username="patchracer2", email="patchracer2@example.com", password="x"
        )
        RestockNotification.objects.create(user=user, product=product)
        statuses, errors = self._patch_adjust_race(product)
        self.assertEqual(errors, [])
        self.assertEqual(statuses, [200])
        product.refresh_from_db()
        self.assertEqual(product.restock_cycle, 1)
        self.assertEqual(NotificationIntent.objects.count(), 1)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["patchracer2@example.com"])

    def test_concurrent_stale_full_saves_never_regress_cycle(self):
        """A stale instance full-saving in a tight loop while adjust_stock bumps 30 episodes: the cycle is monotonic and every occurrence is unique (#241 gate)."""
        if not connection.features.has_select_for_update:
            self.skipTest("row locks required: this pin runs on PostgreSQL")
        from decimal import Decimal

        from django.contrib.auth.models import User
        from django.db import close_old_connections

        product = Product.objects.create(
            name="Stale Save Rose",
            description="Contended saves.",
            price=Decimal("10.00"),
            size=50,
            category="Floral",
            stock=0,
        )
        product.variants.create(name="Default", price=Decimal("10.00"), stock=0)
        preference = RestockNotification.objects.create(
            user=User.objects.create_user(
                username="stalewatcher", email="stalewatcher@example.com", password="x"
            ),
            product=product,
        )
        stale = Product.objects.get(pk=product.pk)
        barrier = threading.Barrier(2)
        errors = []

        def saver():
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                for i in range(200):
                    stale.description = f"edit-{i}"
                    stale.save()
            except Exception as exc:  # collected, asserted empty below
                errors.append(exc)
            finally:
                connection.close()

        def adjuster():
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                for _ in range(30):
                    Product.objects.get(pk=product.pk).adjust_stock(None, 1, "restock")
                    Product.objects.get(pk=product.pk).adjust_stock(None, -1, "sale")
            except Exception as exc:  # collected, asserted empty below
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=saver), threading.Thread(target=adjuster)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        self.assertEqual(errors, [])
        product.refresh_from_db()
        self.assertEqual(product.restock_cycle, 30)
        occurrences = set(
            NotificationIntent.objects.values_list("occurrence", flat=True)
        )
        self.assertEqual(len(occurrences), 30)
        self.assertIn(f"restock:{product.pk}:30:{preference.pk}", occurrences)

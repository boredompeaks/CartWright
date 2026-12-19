"""Issue #166: a queued (recorded, unapplied) capture blocks every cancel door."""

import threading
import unittest
from decimal import Decimal
from unittest.mock import patch

from django.apps import apps
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group, User
from django.db import connection, transaction
from django.test import Client, TransactionTestCase, tag

from common.roles import ROLE_SUPPORT
from orders.admin import OrderAdmin
from orders.models import Order, PaymentEvent
from orders.tests_webhooks import WebhookTestCase
from orders.webhooks import _apply_captured, replay_recorded_event
from tests.lock_wait_support import relaxed_lock_timeout


@tag("orders")
class QueuedCaptureCancelGuardTests(WebhookTestCase):
    def _set_maintenance(self, active):
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = active
        row.save()
        return row

    def _queue_capture(self, order, event_id):
        # The REAL queue entry path: signed webhook delivered under maintenance.
        self._set_maintenance(True)
        try:
            response = self.deliver(self.capture_event(order), event_id=event_id)
        finally:
            self._set_maintenance(False)
        self.assertEqual(response.status_code, 200, response.content)
        event = PaymentEvent.objects.get(event_id=event_id)
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED, event_id)
        self.assertEqual(event.event_type, "payment.captured")
        self.assertEqual(event.order, order)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")
        return event

    @staticmethod
    def _support(username="supp166"):
        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        return user

    def _admin_login(self, username="boss166"):
        if not User.objects.filter(username=username).exists():
            User.objects.create_superuser(
                username, f"{username}@example.com", "S3cure-Passphrase!"
            )
        self.assertTrue(
            self.client.login(username=username, password="S3cure-Passphrase!")
        )

    def _change_form_cancel(self, order):
        return self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "cancelled",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )

    def test_queued_shape_and_predicate_are_capture_specific(self):
        order = self.make_pending_order()
        self._queue_capture(order, "evt_Q166_SHAPE")
        self.assertTrue(order.has_queued_capture())
        sibling = self.make_pending_order(
            gateway_order="order_Q166_SIB", gateway_payment=None, username="sib166"
        )
        # A recorded NON-capture event does not count as a queued capture.
        PaymentEvent.objects.create(
            event_id="evt_Q166_AUTH",
            event_type="payment.authorized",
            order=sibling,
            payload={},
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        self.assertFalse(sibling.has_queued_capture())
        self.assertFalse(Order().has_queued_capture())

    def test_api_cancel_refused_for_queued_capture(self):
        order = self.make_pending_order()
        self._queue_capture(order, "evt_Q166_API")
        self.client.force_authenticate(self._support())
        res = self.client.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        self.assertIn("queued", res.data["error"])
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)
        self.assertEqual(order.payment_status, "pending")

    def test_admin_change_form_cancel_refused_for_queued_capture(self):
        order = self.make_pending_order()
        self._queue_capture(order, "evt_Q166_FORM")
        self._admin_login()
        res = self._change_form_cancel(order)
        self.assertEqual(res.status_code, 200)
        self.assertIn("queued", res.content.decode().lower())
        from django.contrib.messages import constants as message_constants

        contexts = res.context if isinstance(res.context, list) else [res.context]
        seen = [
            (message.level, str(message))
            for context in contexts
            for message in (context.get("messages") or [])
        ]
        self.assertTrue(
            any(
                level == message_constants.ERROR and "queued" in text.lower()
                for level, text in seen
            ),
            seen,
        )
        # #79 PR4: the staff hint names the canonical v1 refund endpoint.
        queued_text = " ".join(text for _level, text in seen)
        self.assertIn("POST /api/v1/admin/orders/<id>/refund/", queued_text)
        self.assertNotIn("/api/admin/orders/", queued_text)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)

    def _make_order(self, status, payment_status):
        """Direct-insert an order in a captured shape (no lifecycle edges)."""
        order = Order.objects.create(
            user=self.make_user(username=f"buyer-{status}-{payment_status}"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status=status,
            payment_status=payment_status,
            razorpay_payment_id=f"pay_{status}_{payment_status}",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        return order

    def test_admin_change_form_cancel_refused_for_held_capture_names_v1_refund(self):
        # #79 PR4: the held-capture hint is emitted with the v1 endpoint.
        order = self._make_order("pending", "captured")
        self._admin_login()
        res = self._change_form_cancel(order)
        self.assertEqual(res.status_code, 200)
        content = res.content.decode()
        # Rendered through Django's message list, so the angle brackets are
        # HTML-escaped on the wire.
        self.assertIn("POST /api/v1/admin/orders/&lt;id&gt;/refund/", content)
        self.assertNotIn("POST /api/admin/orders/&lt;id&gt;/refund/", content)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)

    def test_bulk_cancel_paid_skip_names_v1_refund_endpoint(self):
        # #79 PR4: the bulk paid-skip warning is emitted with the v1 endpoint.
        paid = self._make_order("confirmed", "captured")
        self._admin_login()
        res = self.client.post(
            "/admin/orders/order/",
            {
                "action": "cancel_pending",
                "_selected_action": [str(paid.id)],
                "select_across": "0",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        content = res.content.decode()
        self.assertIn("POST /api/v1/admin/orders/&lt;id&gt;/refund/", content)
        self.assertNotIn("POST /api/admin/orders/&lt;id&gt;/refund/", content)
        paid.refresh_from_db()
        self.assertEqual(paid.status, "confirmed")

    def test_change_form_resyncs_stale_payment_status_under_lock(self):
        # Devin #199-1 follow-through: a form instance loaded before the
        # capture landed must be re-read under the lock, not trusted.
        from django.contrib.admin import site as admin_site
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from django.utils import timezone

        order = self.make_pending_order()
        stale = Order.objects.get(pk=order.pk)
        fresh = Order.objects.get(pk=order.pk)
        fresh.payment_status = "captured"
        fresh.razorpay_payment_id = "pay_STALE166"
        fresh.paid_at = timezone.now()
        fresh.save(update_fields=["payment_status", "razorpay_payment_id", "paid_at"])
        self.assertEqual(stale.payment_status, "pending")

        order_admin = OrderAdmin(Order, admin_site)
        request = RequestFactory().post(f"/admin/orders/order/{order.id}/change/")
        request.user = self.make_staff("staleboss166")
        request.session = {}
        request._messages = FallbackStorage(request)
        form = order_admin.get_form(request, stale)(
            data={
                "user": stale.user_id,
                "full_name": stale.full_name,
                "phone": stale.phone,
                "address": stale.address,
                "city": stale.city,
                "state": stale.state,
                "pincode": stale.pincode,
                "status": "cancelled",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            instance=stale,
        )
        self.assertTrue(form.is_valid(), form.errors)
        order_admin.save_model(request, form.instance, form, change=True)
        self.assertEqual(form.instance.payment_status, "captured")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)

    def test_stale_payment_resync_does_not_crash_a_passing_save(self):
        # Devin #199 round 2: syncing payment_status onto the form instance
        # must re-baseline the gateway-field guard, or a passing save 500s.
        from django.contrib.admin import site as admin_site
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory
        from django.utils import timezone

        order = self.make_pending_order()
        stale = Order.objects.get(pk=order.pk)
        fresh = Order.objects.get(pk=order.pk)
        fresh.status = "confirmed"
        fresh.payment_status = "captured"
        fresh.razorpay_payment_id = "pay_STALE166B"
        fresh.paid_at = timezone.now()
        fresh.save(
            update_fields=["status", "payment_status", "razorpay_payment_id", "paid_at"]
        )

        order_admin = OrderAdmin(Order, admin_site)
        request = RequestFactory().post(f"/admin/orders/order/{order.id}/change/")
        request.user = self.make_staff("staleboss166b")
        request.session = {}
        request._messages = FallbackStorage(request)
        form = order_admin.get_form(request, stale)(
            data={
                "user": stale.user_id,
                "full_name": stale.full_name,
                "phone": stale.phone,
                "address": stale.address,
                "city": stale.city,
                "state": stale.state,
                "pincode": stale.pincode,
                "status": "confirmed",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            instance=stale,
        )
        self.assertTrue(form.is_valid(), form.errors)
        order_admin.save_model(request, form.instance, form, change=True)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")

    def test_bulk_cancel_skips_queued_and_cancels_sibling(self):
        queued = self.make_pending_order()
        self._queue_capture(queued, "evt_Q166_BULK")
        sibling = self.make_pending_order(
            gateway_order="order_Q166_SIB2", gateway_payment=None, username="sib166b"
        )
        self._admin_login()
        res = self.client.post(
            "/admin/orders/order/",
            {
                "action": "cancel_pending",
                "_selected_action": [str(queued.id), str(sibling.id)],
                "select_across": "0",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        content = res.content.decode().lower()
        self.assertIn("1 unpaid order(s) cancelled", content)
        self.assertIn("1 order(s) skipped", content)
        self.assertIn("queued", content)
        queued.refresh_from_db()
        sibling.refresh_from_db()
        self.assertEqual(queued.status, "pending")
        self.assertIsNone(queued.cancelled_at)
        self.assertEqual(sibling.status, "cancelled")
        self.assertIsNotNone(sibling.cancelled_at)
        # Devin #199-3: only the actually-cancelled sibling gets a history
        # entry; the skipped queued order must not read as cancelled.
        from django.contrib.admin.models import LogEntry

        self.assertTrue(
            LogEntry.objects.filter(
                object_id=str(sibling.id), change_message__icontains="cancelled"
            ).exists()
        )
        self.assertFalse(
            LogEntry.objects.filter(
                object_id=str(queued.id), change_message__icontains="cancelled"
            ).exists()
        )

    def test_bulk_confirmation_does_not_promise_cancelling_queued(self):
        queued = self.make_pending_order()
        self._queue_capture(queued, "evt_Q166_CONF")
        sibling = self.make_pending_order(
            gateway_order="order_Q166_SIB3", gateway_payment=None, username="sib166c"
        )
        details = OrderAdmin(Order, AdminSite()).confirmation_details(
            None, "cancel_pending", [queued, sibling]
        )
        self.assertEqual(
            details["summary"],
            f"1 of 2 selected order(s) will be cancelled, totalling 1200.50 "
            f"{sibling.currency}",
        )
        rows = {row["label"]: row for row in details["rows"]}
        queued_row = rows[f"Order #{queued.id} - {queued.user.username}"]
        # Exact pin, matching this door's existing held-row contract pin.
        self.assertEqual(
            queued_row["fields"][2],
            (
                "Resulting state",
                "pending → unchanged (captured payment queued — wait for "
                "it to settle, never cancelled here)",
            ),
        )

    def test_cancel_succeeds_after_event_terminally_refused(self):
        order = self.make_pending_order()
        event = self._queue_capture(order, "evt_Q166_REFUSED")
        PaymentEvent.objects.filter(pk=event.pk).update(
            outcome=PaymentEvent.Outcome.REFUSED
        )
        self.assertFalse(order.has_queued_capture())
        self.client.force_authenticate(self._support("supp166r"))
        res = self.client.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertIsNotNone(order.cancelled_at)

    def test_after_applied_cancel_follows_existing_captured_rules(self):
        order = self.make_pending_order()
        event = self._queue_capture(order, "evt_Q166_APPLIED")
        self.assertEqual(replay_recorded_event(event), PaymentEvent.Outcome.APPLIED)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertFalse(order.has_queued_capture())
        self.client.force_authenticate(self._support("supp166a"))
        res = self.client.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertIsNone(order.cancelled_at)

    def test_no_event_order_api_cancel_unchanged(self):
        order = self.make_pending_order()
        self.assertFalse(order.has_queued_capture())
        self.client.force_authenticate(self._support("supp166n"))
        res = self.client.post(f"/api/v1/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")

    def test_queued_capture_fulfil_confirm_allowed_but_ship_blocked(self):
        # Evidence only (#166 scope is cancel): confirm is reachable and the
        # capture still replays onto a confirmed row; ship stays gated on
        # real captured money by the existing precondition.
        order = self.make_pending_order()
        self._queue_capture(order, "evt_Q166_FULFIL")
        self.client.force_authenticate(self._support("supp166f"))
        res = self.client.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], "confirmed")
        res = self.client.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "pending")


@tag("orders")
@unittest.skipUnless(connection.vendor == "postgresql", "row-lock race proof")
class QueuedCaptureAdminRaceTests(TransactionTestCase):
    """Devin #199-1: the change-form check/write must not interleave with a
    webhook committing its queued capture under the order-row lock."""

    @relaxed_lock_timeout()
    def test_webhook_commit_cannot_land_between_check_and_cancel_write(self):
        buyer = User.objects.create_user("racebuyer166", "r166@example.com", "x")
        order = Order.objects.create(
            user=buyer,
            full_name="Race Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            razorpay_order_id="order_RACE166",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = True
        row.save()
        User.objects.create_superuser(
            "raceboss166", "race166@example.com", "S3cure-Passphrase!"
        )
        body = {
            "entity": "event",
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "entity": "payment",
                        "id": "pay_RACE166",
                        "amount": 120050,
                        "currency": "INR",
                        "order_id": "order_RACE166",
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }
        original = OrderAdmin._status_change_blocked
        checked = threading.Event()
        webhook_done = threading.Event()
        errors = {}

        def checking_then_waiting(admin_self, request, obj, old):
            result = original(admin_self, request, obj, old)
            checked.set()
            webhook_done.wait(timeout=3)
            return result

        def webhook_thread():
            try:
                if not checked.wait(timeout=10):
                    errors["webhook"] = "admin check never ran"
                    return
                with transaction.atomic():
                    event = PaymentEvent(
                        event_id="evt_RACE166",
                        event_type="payment.captured",
                        payload=body,
                    )
                    event.outcome = _apply_captured(event, body)
                    event.save()
            except Exception as exc:  # surfaced by assertions below
                errors["webhook"] = repr(exc)
            finally:
                webhook_done.set()
                connection.close()

        def admin_thread():
            try:
                client = Client()
                if not client.login(
                    username="raceboss166", password="S3cure-Passphrase!"
                ):
                    errors["admin"] = "login failed"
                    return
                client.post(
                    f"/admin/orders/order/{order.id}/change/",
                    {
                        "user": order.user_id,
                        "full_name": order.full_name,
                        "phone": order.phone,
                        "address": order.address,
                        "city": order.city,
                        "state": order.state,
                        "pincode": order.pincode,
                        "status": "cancelled",
                        "_save": "Save",
                        "items-TOTAL_FORMS": "0",
                        "items-INITIAL_FORMS": "0",
                        "items-MIN_NUM_FORMS": "0",
                        "items-MAX_NUM_FORMS": "1000",
                    },
                )
            except Exception as exc:  # surfaced by assertions below
                errors["admin"] = repr(exc)
            finally:
                connection.close()

        threads = [
            threading.Thread(target=webhook_thread),
            threading.Thread(target=admin_thread),
        ]
        with patch.object(OrderAdmin, "_status_change_blocked", checking_then_waiting):
            threads[1].start()
            threads[0].start()
            for thread in threads:
                thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "a race thread hung")
        self.assertEqual(errors, {})
        order.refresh_from_db()
        stranded = (
            order.status == "cancelled"
            and PaymentEvent.objects.filter(
                order=order,
                event_type="payment.captured",
                outcome=PaymentEvent.Outcome.RECORDED,
            ).exists()
        )
        self.assertFalse(stranded, "cancelled with a queued capture committed")

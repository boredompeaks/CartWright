"""Issue #166: a queued (recorded, unapplied) capture blocks every cancel door."""

from django.apps import apps
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group, User
from django.test import tag

from common.roles import ROLE_SUPPORT
from orders.admin import OrderAdmin
from orders.models import Order, PaymentEvent
from orders.tests_webhooks import WebhookTestCase
from orders.webhooks import replay_recorded_event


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
        res = self.client.post(f"/api/admin/orders/{order.id}/cancel/")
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
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.cancelled_at)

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
        res = self.client.post(f"/api/admin/orders/{order.id}/cancel/")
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
        res = self.client.post(f"/api/admin/orders/{order.id}/cancel/")
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertIsNone(order.cancelled_at)

    def test_no_event_order_api_cancel_unchanged(self):
        order = self.make_pending_order()
        self.assertFalse(order.has_queued_capture())
        self.client.force_authenticate(self._support("supp166n"))
        res = self.client.post(f"/api/admin/orders/{order.id}/cancel/")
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
        res = self.client.post(f"/api/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], "confirmed")
        res = self.client.post(f"/api/admin/orders/{order.id}/fulfill/")
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "pending")

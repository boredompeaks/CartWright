"""Issue #186 audit-log residuals: every money/order writer is visible
exactly once on the AuditEvent-backed audit page.

Hand-written literal oracles. On the pre-fix tree the refund writers, the
admin fulfil/cancel API and Django-admin auto-log wrote LogEntry rows only,
so the AuditEvent page showed nothing for them (base-fail); after the fix
each writer records its AuditEvent beside the LogEntry (head-pass).
"""

import itertools
import re
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import RequestFactory, tag
from django.utils import timezone

from common.models import AuditEvent
from common.roles import ROLE_ADMIN, ROLE_FINANCE
from common.testing import ApiTestCase, refund_answer
from orders.models import Order, Refund
from orders.provider import ProviderUnavailable
from orders.refunds import (
    RefundGatewayError,
    RefundGatewayRefused,
    Reservation,
    issue_refund,
    settle_refund,
)
from orders.refunds import gateway as refund_gateway

TEST_PASSWORD = "S3cure-Passphrase!"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


@tag("e2e")
class Audit186RefundVisibilityTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("a186-buyer")
        self.finance = make_role_user(ROLE_FINANCE, "a186-fin")
        self.chief = make_role_user(ROLE_ADMIN, "a186-chief")
        self._seq = itertools.count(1)

    def request_by(self, user=None):
        request = RequestFactory().post("/")
        request.user = user or self.finance
        return request

    def captured_order(self, total="900.00"):
        n = next(self._seq)
        return Order.objects.create(
            user=self.buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal(total),
            paid_at=timezone.now(),
            razorpay_order_id=f"order_A186-{n}",
            razorpay_payment_id=f"pay_A186-{n}",
        )

    def _page_types(self, query=""):
        self.client.force_login(self.chief)
        page = self.client.get(f"/admin/audit-log/{query}")
        self.assertEqual(page.status_code, 200)
        return page

    def test_refund_settled_is_visible_on_the_page_exactly_once(self):
        order = self.captured_order()
        with mock.patch.object(
            refund_gateway,
            "refund_payment",
            return_value=refund_answer("rfnd_A186SETTLED"),
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                amount=Decimal("100.00"),
                reason="a186 settled",
                idempotency_key="a186-settled-001",
                source="api",
            )
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        events = AuditEvent.objects.filter(event_type="refund.settled", order=order)
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, self.finance)
        # Devin: staff API settles are API-sourced, not SYSTEM.
        self.assertEqual(event.source, AuditEvent.Source.API)
        self.assertEqual(event.detail["gateway_refund_id"], "rfnd_A186SETTLED")
        self.assertEqual(event.detail["refund_id"], receipt.refund.pk)
        self.assertEqual(event.detail["amount"], "100.00")
        page = self._page_types("?type=refund.settled")
        self.assertEqual(page.context["entries"].paginator.count, 1)
        self.assertContains(page, "rfnd_A186SETTLED")

    def test_system_settled_refund_is_visible_with_no_actor(self):
        # Strix LOW: the held-capture auto-refund settles with
        # SimpleNamespace(user=None); its money move must still land a
        # refund.settled AuditEvent (actor-less), exactly once.
        from types import SimpleNamespace

        order = self.captured_order()
        row = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="a186 system",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            actor=self.finance,
        )
        receipt = settle_refund(
            reservation=Reservation(
                refund=row,
                order=order,
                remaining=order.refundable_remaining,
                replayed=False,
            ),
            gateway_refund_id="rfnd_A186SYSTEM",
            request=SimpleNamespace(user=None),
            source="held_auto_refund",
            on_settled=None,
        )
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        events = AuditEvent.objects.filter(event_type="refund.settled", order=order)
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertIsNone(event.actor)
        self.assertEqual(event.source, AuditEvent.Source.SYSTEM)
        self.assertEqual(event.detail["gateway_refund_id"], "rfnd_A186SYSTEM")

    def test_refund_gateway_refused_is_visible_on_the_page(self):
        order = self.captured_order()
        with mock.patch.object(
            refund_gateway,
            "refund_payment",
            side_effect=RefundGatewayRefused("provider refused"),
        ):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    amount=Decimal("100.00"),
                    reason="a186 refused",
                    idempotency_key="a186-refused-001",
                    source="test",
                )
        row = Refund.objects.get(order=order)
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertEqual(row.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        events = AuditEvent.objects.filter(
            event_type="payment.refund_refused", order=order
        )
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, self.finance)
        self.assertEqual(event.detail["refund_id"], row.pk)
        self.assertEqual(event.detail["amount"], "100.00")
        page = self._page_types("?type=payment.refund_refused")
        self.assertEqual(page.context["entries"].paginator.count, 1)

    def test_refund_gateway_unknown_is_visible_on_the_page(self):
        order = self.captured_order()
        with mock.patch.object(
            refund_gateway,
            "refund_payment",
            side_effect=RefundGatewayError("provider timed out"),
        ):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    amount=Decimal("100.00"),
                    reason="a186 unknown",
                    idempotency_key="a186-unknown-001",
                    source="test",
                )
        row = Refund.objects.get(order=order)
        self.assertEqual(row.status, Refund.Status.PENDING)
        events = AuditEvent.objects.filter(
            event_type="payment.refund_unknown", order=order
        )
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.get().detail["refund_id"], row.pk)
        page = self._page_types("?type=payment.refund_unknown")
        self.assertEqual(page.context["entries"].paginator.count, 1)

    def test_expired_reopen_blocked_is_visible_on_the_page(self):
        order = self.captured_order()
        row = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="a186 expired",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            gateway_refund_id="rfnd_A186EXPIRED",
            actor=self.finance,
            idempotency_key="a186-expired-001",
        )

        class _StubAdapter:
            def fetch_refund(self, payment_id, refund_id):
                raise ProviderUnavailable("lookup down")

            def create_refund(self, *args, **kwargs):  # pragma: no cover
                raise AssertionError("blocked reopen must not create")

        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=_StubAdapter()
        ):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    reason="a186 retry",
                    idempotency_key="a186-expired-001",
                    source="test",
                )
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        events = AuditEvent.objects.filter(
            event_type="payment.refund_reopen_blocked", order=order
        )
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.get().detail["refund_id"], row.pk)
        page = self._page_types("?type=payment.refund_reopen_blocked")
        self.assertEqual(page.context["entries"].paginator.count, 1)


@tag("e2e")
class Audit186AdminApiVisibilityTests(ApiTestCase):
    LIST_URL = "/api/v1/admin/orders/"

    def setUp(self):
        self.buyer = self.make_user("a186-seam-buyer")
        self.order = Order.objects.create(
            user=self.buyer,
            full_name="Seam Buyer",
            phone="9999999999",
            address="1 Test Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            total_amount=Decimal("750.00"),
            status="pending",
        )

    def test_fulfil_via_api_is_visible_on_the_audit_page(self):
        staff = self.make_staff("a186-fulfil")
        self.client.force_authenticate(staff)
        res = self.client.post(f"{self.LIST_URL}{self.order.id}/fulfill/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], "confirmed")
        events = AuditEvent.objects.filter(
            event_type="order.fulfilled", order=self.order
        )
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, staff)
        self.assertEqual(event.source, AuditEvent.Source.API)
        self.assertEqual(event.detail["from_status"], "pending")
        self.assertEqual(event.detail["to_status"], "confirmed")
        chief = make_role_user(ROLE_ADMIN, "a186-chief2")
        self.client.force_login(chief)
        page = self.client.get("/admin/audit-log/?type=order.fulfilled")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["entries"].paginator.count, 1)

    def test_cancel_via_api_is_visible_on_the_audit_page(self):
        staff = self.make_staff("a186-cancel")
        self.client.force_authenticate(staff)
        res = self.client.post(f"{self.LIST_URL}{self.order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], "cancelled")
        events = AuditEvent.objects.filter(
            event_type="order.cancelled", order=self.order
        )
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, staff)
        self.assertEqual(event.source, AuditEvent.Source.API)
        self.assertEqual(event.detail["from_status"], "pending")
        self.assertEqual(event.detail["to_status"], "cancelled")
        # A replay cancel is a no-op and must not append a second event.
        res = self.client.post(f"{self.LIST_URL}{self.order.id}/cancel/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type="order.cancelled", order=self.order
            ).count(),
            1,
        )


@tag("e2e")
class Audit186DjangoAdminAutoLogTests(ApiTestCase):
    def test_admin_add_via_change_form_mirrors_to_audit_event(self):
        # Django's admin auto-log (LogEntry) is the only trail for this
        # writer on the pre-fix tree; the page must show it exactly once.
        finance = make_role_user(ROLE_FINANCE, "a186-adminfin")
        self.client.force_login(finance)
        res = self.client.post(
            "/admin/shipping/shippingprovider/add/",
            {
                "name": "A186 Carrier",
                "code": "a186-carrier",
                "tracking_url_template": "https://track.example.com/{tracking_number}",
                "is_active": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, getattr(res, "context", None))
        from shipping.models import ShippingProvider

        provider = ShippingProvider.objects.get(code="a186-carrier")
        events = AuditEvent.objects.filter(event_type="staff.admin_addition")
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, finance)
        self.assertEqual(event.source, AuditEvent.Source.ADMIN)
        self.assertEqual(event.detail["model"], "shipping.shippingprovider")
        self.assertEqual(event.detail["object_id"], str(provider.pk))
        self.assertIn("added", event.detail["change_message"])
        chief = make_role_user(ROLE_ADMIN, "a186-chief3")
        self.client.force_login(chief)
        page = self.client.get("/admin/audit-log/?type=staff.admin_addition")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["entries"].paginator.count, 1)

    def test_reused_request_id_header_does_not_suppress_later_admin_save(self):
        # Strix MEDIUM: X-Request-ID is caller-supplied. Reusing one header
        # value across two admin saves must not let the second save's
        # mirror be suppressed as a "twin" of the first.
        finance = make_role_user(ROLE_FINANCE, "a186-ridfin")
        self.client.force_login(finance)
        headers = {"X-Request-ID": "a186-reused-rid"}
        res = self.client.post(
            "/admin/shipping/shippingprovider/add/",
            {
                "name": "Rid Carrier",
                "code": "rid-carrier",
                "tracking_url_template": "https://track.example.com/{tracking_number}",
                "is_active": "on",
                "_save": "Save",
            },
            headers=headers,
        )
        self.assertEqual(res.status_code, 302, getattr(res, "context", None))
        from shipping.models import ShippingProvider

        provider = ShippingProvider.objects.get(code="rid-carrier")
        res = self.client.post(
            f"/admin/shipping/shippingprovider/{provider.pk}/change/",
            {
                "name": "Rid Carrier Renamed",
                "code": "rid-carrier",
                "tracking_url_template": "https://track.example.com/{tracking_number}",
                "is_active": "on",
                "_save": "Save",
            },
            headers=headers,
        )
        self.assertEqual(res.status_code, 302, getattr(res, "context", None))
        self.assertEqual(
            AuditEvent.objects.filter(event_type="staff.admin_addition").count(),
            1,
        )
        changes = AuditEvent.objects.filter(event_type="staff.admin_change")
        self.assertEqual(changes.count(), 1)
        self.assertEqual(changes.get().detail["object_id"], str(provider.pk))

    def test_blocked_order_status_save_publishes_no_mirror_event(self):
        # Strix LOW: OrderAdmin.save_model refuses this cancel (held
        # capture) yet Django still calls log_change. The mirror must not
        # publish a page row claiming a change that never persisted.
        if not User.objects.filter(username="a186boss").exists():
            User.objects.create_superuser(
                "a186boss", "a186boss@example.com", TEST_PASSWORD
            )
        self.assertTrue(self.client.login(username="a186boss", password=TEST_PASSWORD))
        buyer = self.make_user("a186-blocked-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Seam Buyer",
            phone="9999999999",
            address="1 Test Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            total_amount=Decimal("750.00"),
            status="pending",
            payment_status="captured",
            razorpay_payment_id="pay_A186BLOCKED",
            paid_at=timezone.now(),
        )
        res = self.client.post(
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
        self.assertEqual(res.status_code, 200)
        self.assertIn("captured payment is held", res.content.decode().lower())
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type="staff.admin_change", order=order
            ).count(),
            0,
        )

    def test_twin_covers_only_its_fields_other_fields_still_mirror(self):
        # Strix review 2: the staff_roles twin covers only the roles part
        # of a user save. A roles-only log_change is fully covered (no
        # mirror row); a profile+roles log_change still mirrors, with the
        # covered label filtered out of the mirrored message.
        from django.contrib import admin as django_admin

        from common.audit import log_mutation
        from common.roles import ROLE_SUPPORT

        chief = make_role_user(ROLE_ADMIN, "a186-twinchief")
        user_admin = django_admin.site._registry[User]
        request = RequestFactory().post("/")
        request.user = chief

        roles_only = make_role_user(ROLE_SUPPORT, "a186-roleonly")
        log_mutation(
            request,
            roles_only,
            AuditEvent.EventType.STAFF_ROLES_UPDATED,
            "staff_roles_updated",
            AuditEvent.Source.ADMIN,
            changes=[("staff_roles", ["support"], ["marketing"])],
        )
        user_admin.log_change(
            request, roles_only, [{"changed": {"fields": ["Staff roles"]}}]
        )
        self.assertEqual(
            AuditEvent.objects.filter(event_type="staff.admin_change").count(),
            0,
        )

        both = make_role_user(ROLE_SUPPORT, "a186-bothfields")
        log_mutation(
            request,
            both,
            AuditEvent.EventType.STAFF_ROLES_UPDATED,
            "staff_roles_updated",
            AuditEvent.Source.ADMIN,
            changes=[("staff_roles", ["support"], ["marketing"])],
        )
        user_admin.log_change(
            request,
            both,
            [{"changed": {"fields": ["Email", "Staff roles"]}}],
        )
        mirrors = AuditEvent.objects.filter(event_type="staff.admin_change")
        self.assertEqual(mirrors.count(), 1)
        mirror = mirrors.get()
        self.assertEqual(mirror.detail["object_id"], str(both.pk))
        self.assertIn("Email", mirror.detail["change_message"])
        self.assertNotIn("Staff roles", mirror.detail["change_message"])

    def test_successful_order_change_form_mirrors_exactly_once(self):
        # The aborted-save guard must not over-skip: a legal status move
        # through the change form persists and mirrors exactly once.
        if not User.objects.filter(username="a186boss2").exists():
            User.objects.create_superuser(
                "a186boss2", "a186boss2@example.com", TEST_PASSWORD
            )
        self.assertTrue(self.client.login(username="a186boss2", password=TEST_PASSWORD))
        buyer = self.make_user("a186-ok-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Seam Buyer",
            phone="9999999999",
            address="1 Test Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            total_amount=Decimal("750.00"),
            status="pending",
        )
        res = self.client.post(
            f"/admin/orders/order/{order.id}/change/",
            {
                "user": order.user_id,
                "full_name": order.full_name,
                "phone": order.phone,
                "address": order.address,
                "city": order.city,
                "state": order.state,
                "pincode": order.pincode,
                "status": "confirmed",
                "_save": "Save",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type="staff.admin_change", order=order
            ).count(),
            1,
        )

    def test_rejected_last_variant_deletion_publishes_no_mirror(self):
        # Devin BUG: delete mirrors must run only after a successful
        # delete. The last-variant guard refuses before any deletion, so
        # no staff.admin_deletion row may appear; a permitted delete of
        # one of two variants mirrors exactly once.
        from django.contrib import admin as django_admin
        from django.core.exceptions import ValidationError

        from products.models import ProductVariant

        chief = make_role_user(ROLE_ADMIN, "a186-delboss")
        request = RequestFactory().post("/admin/")
        request.user = chief
        variant_admin = django_admin.site._registry[ProductVariant]
        product = self.make_product(name="Del Rose", stock=3)
        only = product.variants.get()
        with self.assertRaises(ValidationError):
            variant_admin.delete_queryset(
                request, ProductVariant.objects.filter(pk=only.pk)
            )
        self.assertTrue(ProductVariant.objects.filter(pk=only.pk).exists())
        self.assertEqual(
            AuditEvent.objects.filter(event_type="staff.admin_deletion").count(),
            0,
        )

        sibling = self.make_variant(product=product, name="Second", stock=1)
        variant_admin.delete_queryset(
            request, ProductVariant.objects.filter(pk=sibling.pk)
        )
        self.assertFalse(ProductVariant.objects.filter(pk=sibling.pk).exists())
        deletions = AuditEvent.objects.filter(event_type="staff.admin_deletion")
        self.assertEqual(deletions.count(), 1)
        self.assertEqual(deletions.get().detail["object_id"], str(sibling.pk))
        self.assertEqual(deletions.get().detail["model"], "products.productvariant")

    def test_unchanged_save_empty_message_publishes_no_mirror(self):
        # Devin BUG: Django logs an empty change message for an unchanged
        # save (e.g. SiteSettings untouched). Object history keeps its
        # entry; the audit page must not invent a change.
        from django.contrib import admin as django_admin
        from django.contrib.admin.models import LogEntry

        from ops.models import SiteSettings

        chief = make_role_user(ROLE_ADMIN, "a186-quietboss")
        request = RequestFactory().post("/admin/")
        request.user = chief
        settings_obj = SiteSettings.load()
        settings_admin = django_admin.site._registry[SiteSettings]
        settings_admin.log_change(request, settings_obj, [])
        self.assertTrue(
            LogEntry.objects.filter(object_id=str(settings_obj.pk), user=chief).exists()
        )
        self.assertEqual(
            AuditEvent.objects.filter(event_type="staff.admin_change").count(),
            0,
        )

    def test_confirmation_note_is_redacted_from_mirror_and_log(self):
        # Devin SEC: free-text staff notes can carry customer contact
        # details; the mirror (and the INFO log AuditEvent.record writes)
        # must carry only the action, never the note text.
        from django.contrib import admin as django_admin

        from shipping.models import ShippingProvider

        finance = make_role_user(ROLE_FINANCE, "a186-noteboss")
        request = RequestFactory().post("/admin/")
        request.user = finance
        provider = ShippingProvider.objects.create(
            name="Note Carrier", code="note-carrier"
        )
        provider_admin = django_admin.site._registry[ShippingProvider]
        with self.assertLogs("common.audit", level="INFO") as logs:
            provider_admin.log_change(
                request,
                provider,
                "Bulk action: order cancelled. "
                "Reason: customer phone 9999999999 unreachable",
            )
        mirrors = AuditEvent.objects.filter(event_type="staff.admin_change")
        self.assertEqual(mirrors.count(), 1)
        self.assertEqual(
            mirrors.get().detail["change_message"],
            "Bulk action: order cancelled. Reason: <redacted>",
        )
        self.assertNotIn("9999999999", "\n".join(logs.output))

    def test_reason_before_later_note_marker_is_fully_redacted(self):
        # Devin SEC round 2: redaction must cut at the EARLIEST marker —
        # contact details sitting between Reason: and a later Note: must
        # not survive in the retained prefix (detail or INFO log line).
        from django.contrib import admin as django_admin

        from shipping.models import ShippingProvider

        finance = make_role_user(ROLE_FINANCE, "a186-noteboss2")
        request = RequestFactory().post("/admin/")
        request.user = finance
        provider = ShippingProvider.objects.create(
            name="Note2 Carrier", code="note2-carrier"
        )
        provider_admin = django_admin.site._registry[ShippingProvider]
        with self.assertLogs("common.audit", level="INFO") as logs:
            provider_admin.log_change(
                request,
                provider,
                "Bulk action: order cancelled. "
                "Reason: call customer at 9999999999. Note: leave at door",
            )
        mirrors = AuditEvent.objects.filter(event_type="staff.admin_change")
        self.assertEqual(mirrors.count(), 1)
        self.assertEqual(
            mirrors.get().detail["change_message"],
            "Bulk action: order cancelled. Reason: <redacted>",
        )
        joined = "\n".join(logs.output)
        self.assertNotIn("9999999999", joined)
        self.assertNotIn("leave at door", joined)

    def test_shipment_retry_sync_transition_appears_on_the_page(self):
        # Devin BUG: an unchanged shipment resave retries the order sync;
        # when the order transition now succeeds it must reach the audit
        # page even though the parcel form itself changed nothing.
        from django.contrib import admin as django_admin
        from django.contrib.messages.storage.cookie import CookieStorage

        from shipping.models import Shipment

        chief = make_role_user(ROLE_ADMIN, "a186-shipboss")
        request = RequestFactory().post("/admin/")
        request.user = chief
        request._messages = CookieStorage(request)
        buyer = self.make_user("a186-ship-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Seam Buyer",
            phone="9999999999",
            address="1 Test Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            total_amount=Decimal("750.00"),
            status="pending",
            payment_status="pending",
        )
        from orders.models import OrderItem

        product = self.make_product(name="Ship Rose", stock=5)
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=1,
            subtotal=product.price,
        )
        shipment = Shipment.objects.create(
            order=order, tracking_number="A186TRK1", status="dispatched"
        )
        shipment_admin = django_admin.site._registry[Shipment]
        # First save: the order cannot ship yet (pending) — no transition,
        # no order AuditEvent.
        shipment_admin.save_model(request, shipment, form=None, change=True)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(
            AuditEvent.objects.filter(event_type="order.shipped", order=order).count(),
            0,
        )
        # The order becomes eligible, then the unchanged parcel is resaved.
        order.status = "confirmed"
        order.payment_status = "captured"
        order.save(update_fields=["status", "payment_status"])
        shipment_admin.save_model(request, shipment, form=None, change=True)
        shipment_admin.log_change(request, shipment, [])
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        events = AuditEvent.objects.filter(event_type="order.shipped", order=order)
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, chief)
        self.assertEqual(event.source, AuditEvent.Source.ADMIN)
        self.assertEqual(event.detail["from_status"], "confirmed")
        self.assertEqual(event.detail["to_status"], "shipped")
        self.assertEqual(event.detail["shipment_id"], shipment.pk)
        self.assertEqual(event.detail["trigger"], "admin_change_form")

    def test_carrier_scan_sync_is_not_attributed_to_an_admin_form(self):
        # Devin round 3: actorless syncs (carrier poll/webhook) record
        # trigger=carrier_scan with SYSTEM source, never admin_change_form.
        from orders.models import OrderItem
        from shipping.lifecycle import sync_order_status
        from shipping.models import Shipment

        buyer = self.make_user("a186-carrier-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Seam Buyer",
            phone="9999999999",
            address="1 Test Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            total_amount=Decimal("750.00"),
            status="confirmed",
            payment_status="captured",
        )
        product = self.make_product(name="Carrier Rose", stock=5)
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=1,
            subtotal=product.price,
        )
        shipment = Shipment.objects.create(
            order=order, tracking_number="A186TRK2", status="dispatched"
        )

        result = sync_order_status(shipment)

        self.assertEqual(result.moved_to, "shipped")
        events = AuditEvent.objects.filter(event_type="order.shipped", order=order)
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertIsNone(event.actor)
        self.assertEqual(event.source, AuditEvent.Source.SYSTEM)
        self.assertEqual(event.detail["trigger"], "carrier_scan")

    def test_coupon_toggle_with_structured_twin_is_not_doubled(self):
        # CouponAdmin.save_model already writes a structured AuditEvent;
        # the generic admin mirror must not add a second page row.
        chief = make_role_user(ROLE_ADMIN, "a186-chief4")
        self.client.force_login(chief)
        coupon = self.make_coupon(code="A186SAVE")
        grid = dict(
            re.findall(
                r'name="(form-[A-Z_]+)" value="([^"]*)"',
                self.client.get("/admin/orders/coupon/").content.decode(),
            )
        )
        payload = {**grid, "_save": "Save", "form-0-id": str(coupon.pk)}
        res = self.client.post("/admin/orders/coupon/", payload, follow=True)
        self.assertEqual(res.status_code, 200)
        coupon.refresh_from_db()
        self.assertFalse(coupon.active)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.CATALOGUE_UPDATED
            ).count(),
            1,
        )
        self.assertEqual(
            AuditEvent.objects.filter(event_type="staff.admin_change").count(),
            0,
        )

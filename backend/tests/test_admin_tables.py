"""Human-readable activity/audit tables that fit their modules."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from backoffice.audit_format import format_audit_entry, model_display_name
from common import models as common_models
from common.models import AuditEvent

TEST_PASSWORD = "S3cure-Passphrase!"
LEAK_MARKERS = (
    "products.product",
    "object_id",
    "change_message",
    "request_id",
    "[{",
)


def make_entry(detail, actor="chief", order_id=None):
    return format_audit_entry(
        SimpleNamespace(
            detail=detail,
            actor=SimpleNamespace(username=actor) if actor else None,
            order_id=order_id,
            event_type="catalogue.updated",
            created_at=timezone.now(),
            get_event_type_display=lambda: "Catalogue item updated",
        )
    )


class AuditFormatTests(SimpleTestCase):
    def test_admin_mirror_messages_are_human(self):
        added = make_entry(
            {
                "model": "products.product",
                "object_id": "1",
                "action": "addition",
                "change_message": json.dumps([{"added": {}}]),
                "object_repr": "product #1",
            }
        )
        self.assertEqual(added["object"], "Product #1")
        self.assertEqual(added["details"], ["Added"])

        changed = make_entry(
            {
                "model": "products.product",
                "object_id": "1",
                "action": "change",
                "change_message": json.dumps(
                    [{"changed": {"fields": ["Status", "Price"]}}]
                ),
                "object_repr": "product #1",
            }
        )
        self.assertEqual(changed["details"], ["Changed: Status, Price"])

        deleted = make_entry(
            {
                "model": "products.product",
                "object_id": "1",
                "action": "deletion",
                "change_message": json.dumps([{"deleted": {}}]),
                "object_repr": "product #1",
            }
        )
        self.assertEqual(deleted["details"], ["Deleted"])

        for display in (added, changed, deleted):
            text = " ".join([display["object"], *display["details"]])
            for marker in ("model:", "object_id", "request_id", "[{"):
                self.assertNotIn(marker, text)

    def test_model_label_maps_to_human_name(self):
        self.assertEqual(model_display_name("products.product"), "Product")
        self.assertEqual(model_display_name("orders.coupon"), "Coupon")
        self.assertEqual(model_display_name("weird.widget"), "Widget")

    def test_lifecycle_status_transition_is_human(self):
        display = make_entry(
            {
                "from_status": "pending",
                "to_status": "confirmed",
                "trigger": "admin_change_form",
                "shipment_id": 12,
            },
            order_id=7,
        )
        self.assertEqual(display["object"], "Order #7")
        self.assertIn("Status: pending → confirmed", display["details"])
        self.assertIn("Shipment #12", display["details"])
        self.assertNotIn("trigger", " ".join(display["details"]))

    def test_redacted_changes_render_before_after_and_hide_secrets(self):
        display = make_entry(
            {
                "changes": [
                    {"field": "price", "before": "10.00", "after": "11.00"},
                    {"field": "secret", "before": "old", "after": "new"},
                ]
            }
        )
        self.assertEqual(display["details"], ["Price: 10.00 → 11.00"])

    def test_unknown_scalar_keys_are_humanized(self):
        display = make_entry(
            {
                "reason_code": "mint_recovery_unavailable",
                "other": 1,
                "object_repr": "Rose",
            }
        )
        self.assertIn("Reason code: mint_recovery_unavailable", display["details"])
        self.assertIn("Other: 1", display["details"])

    def test_json_looking_blob_is_dropped(self):
        display = make_entry(
            {
                "blob": '{"a": 1}',
                "note": '[{"x": 1}]',
                "change_message": 'Bulk action [broken] {"x": 1}',
            }
        )
        self.assertEqual(display["details"], [])

    def test_scalar_lists_are_joined(self):
        display = make_entry({"fields": ["Status", "Price"], "empty": []})
        self.assertEqual(display["details"], ["Fields: Status, Price"])

    def test_internal_keys_are_hidden(self):
        display = make_entry(
            {
                "request_id": "req-leak-1",
                "items": "x",
                "object_repr": "Rose",
            }
        )
        self.assertEqual(display["details"], [])
        self.assertEqual(display["object"], "Rose")


def viewer():
    """A request context for someone allowed to read the audit stream."""
    user = User(username="stream-viewer", is_superuser=True, is_active=True)
    return {"request": SimpleNamespace(user=user)}


def render_activity(limit=10):
    template = Template("{% load activity %}{% activity_stream limit=limit %}")
    return template.render(Context({"limit": limit, **viewer()}))


def make_staff(username="tables-staff"):
    return User.objects.create_superuser(
        username, f"{username}@example.com", TEST_PASSWORD
    )


class ActivityStreamPresentationTests(TestCase):
    def setUp(self):
        self.staff = make_staff()

    def test_stream_renders_human_fields_without_raw_internals(self):
        with mock.patch.object(
            common_models, "current_request_id", return_value="req-stream-secret"
        ):
            AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_UPDATED,
                actor=self.staff,
                detail={
                    "model": "products.product",
                    "object_id": "1",
                    "action": "change",
                    "change_message": json.dumps([{"changed": {"fields": ["Status"]}}]),
                    "object_repr": "product #1",
                },
            )
        html = render_activity()
        self.assertIn("Product #1", html)
        self.assertIn("tables-staff", html)
        self.assertIn("Catalogue item updated", html)
        self.assertIn("Changed: Status", html)
        for marker in (*LEAK_MARKERS, "req-stream-secret"):
            self.assertNotIn(marker, html)

    def test_stream_heading_and_fit_table_class(self):
        html = render_activity()
        self.assertIn("bo-fit-table", html)
        self.assertRegex(html, r'<div class="module">\s*<h2[^>]*>Recent activity</h2>')


class AuditLogPresentationTests(TestCase):
    def setUp(self):
        self.staff = make_staff("audit-tables")
        self.client.force_login(self.staff)

    def test_audit_page_renders_human_fields_without_leaks(self):
        with mock.patch.object(
            common_models, "current_request_id", return_value="req-audit-secret"
        ):
            AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_UPDATED,
                actor=self.staff,
                detail={
                    "model": "products.product",
                    "object_id": "1",
                    "action": "change",
                    "change_message": json.dumps(
                        [{"changed": {"fields": ["Status", "Price"]}}]
                    ),
                    "object_repr": "product #1",
                },
            )
        page = self.client.get("/admin/audit-log/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Product #1")
        self.assertContains(page, "Changed: Status, Price")
        self.assertContains(page, "bo-fit-table")
        self.assertContains(page, "req-audit-secret")
        for marker in LEAK_MARKERS:
            self.assertNotContains(page, marker)

    def test_filters_and_pagination_still_work(self):
        for index in range(3):
            AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_CREATED,
                actor=self.staff,
                detail={"object_repr": f"Row-{index}"},
            )
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            actor=self.staff,
            detail={"object_repr": "Paid-Row"},
        )
        filtered = self.client.get("/admin/audit-log/?type=catalogue.created")
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.context["entries"].paginator.count, 3)
        self.assertContains(filtered, "Row-0")
        self.assertNotContains(filtered, "Paid-Row")


class DashboardTableLayoutTests(TestCase):
    def setUp(self):
        self.staff = make_staff("dashboard-tables")
        self.client.force_login(self.staff)

    def test_dashboard_tables_and_activity_module_fit(self):
        page = self.client.get("/admin/dashboard/")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn('class="bo-dashboard"', html)
        self.assertIn("bo-fit-table", html)
        self.assertRegex(html, r'<div class="module">\s*<h2[^>]*>Recent activity</h2>')
        for tag in re.findall(r"<table[^>]*>", html):
            self.assertNotIn("width:", tag)

    def test_stylesheet_widths_tables_to_the_module(self):
        path = finders.find("backoffice/backoffice.css")
        self.assertIsNotNone(path)
        css = Path(path).read_text(encoding="utf-8")
        self.assertIn(".bo-dashboard table", css)
        self.assertIn(".bo-fit-table", css)
        self.assertRegex(css, r"width:\s*100%")

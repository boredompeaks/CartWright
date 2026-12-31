import json
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from orders.models import Order


class AdminIntegrationTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(
            username="integration-boss",
            email="boss@example.com",
            password="S3cure-Passphrase!",
        )
        self.client.force_login(self.superuser)

    def make_order(self):
        return Order.objects.create(
            full_name="Test Buyer",
            phone="9876543210",
            address="1 Test Way",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            guest_email="guest@example.com",
            guest_token=uuid4().hex,
            status="pending",
            total_amount=Decimal("100.00"),
        )

    def test_dashboard_kpi_cards_deep_link_and_show_activity(self):
        response = self.client.get("/admin/dashboard/")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn(
            reverse("admin:orders_order_changelist") + "?status__exact=confirmed", html
        )
        self.assertIn("Recent activity", html)
        self.assertIn("No activity yet.", html)
        self.assertIn("backoffice-revision-url", html)
        self.assertIn("backoffice/live-refresh.js", html)

    def test_order_changelist_enables_live_refresh(self):
        response = self.client.get(reverse("admin:orders_order_changelist"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn(reverse("backoffice:live_revision"), html)
        self.assertIn("backoffice/live-refresh.js", html)

    def test_order_change_shows_related_links_and_activity_without_live_refresh(self):
        order = self.make_order()
        response = self.client.get(
            reverse("admin:orders_order_change", args=[order.pk])
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Related for this order", html)
        self.assertIn("Shipments", html)
        self.assertIn(f"q={order.order_number}", html)
        self.assertIn("Activity", html)
        # Change forms must not auto-reload (unsaved edits).
        self.assertNotIn("backoffice-revision-url", html)

    def test_live_revision_endpoint_is_wired_for_staff(self):
        response = self.client.get(reverse("backoffice:live_revision"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("rev", json.loads(response.content))

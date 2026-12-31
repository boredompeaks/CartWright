import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from django.contrib.auth.models import AnonymousUser, User
from django.contrib.staticfiles import finders
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from backoffice.revision import REVISION_QUERY_COUNT, get_revision
from backoffice.templatetags.admin_links import (
    admin_add_url,
    admin_list_url,
    admin_object_url,
)
from backoffice.views_live import revision
from common.models import AuditEvent
from common.testing import ApiTestCase
from ops.models import SiteSettings
from orders.models import Order, OrderStatusEvent
from products.models import Product, ProductVariant, StockMovement
from shipping.models import Shipment, ShipmentEvent

TEST_PASSWORD = "S3cure-Passphrase!"


def make_order(user=None, **overrides):
    fields = {
        "user": user,
        "full_name": "Test Buyer",
        "phone": "9876543210",
        "address": "1 Test Way",
        "city": "Mumbai",
        "state": "Maharashtra",
        "pincode": "400001",
        "status": "pending",
        "total_amount": Decimal("100.00"),
    }
    if user is None:
        fields["guest_email"] = "guest@example.com"
        fields["guest_token"] = uuid4().hex
    fields.update(overrides)
    return Order.objects.create(**fields)


def make_staff(username="live-staff"):
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )


def viewer():
    """A request context for someone allowed to read the audit stream."""
    user = User(username="stream-viewer", is_superuser=True, is_active=True)
    return {"request": SimpleNamespace(user=user)}


def render_activity(**context):
    template = Template("{% load activity %}{% activity_stream limit=limit %}")
    return template.render(Context({**context, **viewer()}))


class RevisionTokenTests(TestCase):
    def test_stable_across_repeated_calls(self):
        first = get_revision()
        self.assertEqual(len(first), 64)
        self.assertEqual(first, get_revision())
        int(first, 16)

    def test_changes_after_new_order(self):
        before = get_revision()
        make_order()
        self.assertNotEqual(before, get_revision())

    def test_changes_after_new_product_and_variant(self):
        before = get_revision()
        product = Product.objects.create(
            name="Live Rose",
            description="A fragrance.",
            price=Decimal("10.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        after_product = get_revision()
        self.assertNotEqual(before, after_product)
        ProductVariant.objects.create(
            product=product, name="Default", sku="LIVE-0001", price=Decimal("10.00")
        )
        self.assertNotEqual(after_product, get_revision())

    def test_changes_after_new_order_status_event(self):
        order = make_order()
        before = get_revision()
        OrderStatusEvent.objects.create(
            order=order,
            from_status=None,
            to_status="pending",
            trigger="order_create",
        )
        self.assertNotEqual(before, get_revision())

    def test_changes_after_new_shipment_event(self):
        order = make_order()
        shipment = Shipment.objects.create(order=order, tracking_number="LIVE-AWB-1")
        before = get_revision()
        ShipmentEvent.objects.create(
            shipment=shipment, from_status=None, to_status="dispatched"
        )
        self.assertNotEqual(before, get_revision())

    def test_changes_after_new_stock_movement(self):
        product = Product.objects.create(
            name="Live Movement",
            description="A fragrance.",
            price=Decimal("10.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        before = get_revision()
        StockMovement.objects.create(
            product=product,
            delta=3,
            stock_after=3,
            reason=StockMovement.Reason.RESTOCK,
        )
        self.assertNotEqual(before, get_revision())

    def test_changes_after_new_audit_event(self):
        before = get_revision()
        AuditEvent.record(AuditEvent.EventType.CATALOGUE_CREATED)
        self.assertNotEqual(before, get_revision())

    def test_changes_after_site_settings_row_created(self):
        before = get_revision()
        SiteSettings.load()
        self.assertNotEqual(before, get_revision())

    def test_query_count_is_constant_in_row_count(self):
        with self.assertNumQueries(REVISION_QUERY_COUNT):
            small = get_revision()
        for index in range(15):
            Product.objects.create(
                name=f"Bulk {index}",
                description="A fragrance.",
                price=Decimal("10.00"),
                size=50,
                stock=1,
                category="Floral",
            )
        with self.assertNumQueries(REVISION_QUERY_COUNT):
            large = get_revision()
        self.assertNotEqual(small, large)
        self.assertEqual(REVISION_QUERY_COUNT, 8)


class RevisionViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.staff = make_staff()

    def test_active_staff_gets_revision_with_no_store(self):
        request = self.factory.get("/admin/live/revision/")
        request.user = self.staff
        response = revision(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"rev": get_revision()})
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_anonymous_is_forbidden(self):
        request = self.factory.get("/admin/live/revision/")
        request.user = AnonymousUser()
        response = revision(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.content), {"error": "Forbidden"})

    def test_non_staff_is_forbidden(self):
        request = self.factory.get("/admin/live/revision/")
        request.user = User.objects.create_user(
            username="plain", email="plain@example.com", password=TEST_PASSWORD
        )
        response = revision(request)
        self.assertEqual(response.status_code, 403)

    def test_inactive_staff_is_forbidden(self):
        self.staff.is_active = False
        self.staff.save(update_fields=["is_active"])
        request = self.factory.get("/admin/live/revision/")
        request.user = self.staff
        response = revision(request)
        self.assertEqual(response.status_code, 403)

    def test_post_is_method_not_allowed(self):
        request = self.factory.post("/admin/live/revision/")
        request.user = self.staff
        response = revision(request)
        self.assertEqual(response.status_code, 405)


class AdminLinkTagTests(ApiTestCase):
    def setUp(self):
        self.order = make_order()
        self.product = self.make_product(name="Link Rose")

    def test_list_url_accepts_label_model_and_instance(self):
        expected = reverse("admin:orders_order_changelist") + "?status__exact=pending"
        self.assertEqual(
            admin_list_url("orders.order", status__exact="pending"), expected
        )
        self.assertEqual(admin_list_url(Order, status__exact="pending"), expected)
        self.assertEqual(admin_list_url(self.order, status__exact="pending"), expected)

    def test_list_url_expands_multiple_values(self):
        url = admin_list_url("orders.order", status__exact=["pending", "paid"])
        self.assertEqual(
            url,
            reverse("admin:orders_order_changelist")
            + "?status__exact=pending&status__exact=paid",
        )

    def test_object_url_points_at_change_page(self):
        self.assertEqual(
            admin_object_url(self.order),
            reverse("admin:orders_order_change", args=[self.order.pk]),
        )

    def test_add_url_points_at_add_page(self):
        self.assertEqual(
            admin_add_url("products.product"),
            reverse("admin:products_product_add"),
        )
        self.assertEqual(
            admin_add_url(Product),
            reverse("admin:products_product_add"),
        )

    def test_bad_labels_and_objects_return_empty_string(self):
        self.assertEqual(admin_list_url("nope.nothing"), "")
        self.assertEqual(admin_list_url(object()), "")
        self.assertEqual(admin_add_url("nope.nothing"), "")
        self.assertEqual(admin_object_url(object()), "")

    def test_tags_render_without_raising(self):
        template = Template(
            "{% load admin_links %}"
            "{% admin_list_url 'nope.nothing' %}|"
            "{% admin_object_url bad %}"
        )
        self.assertEqual(template.render(Context({"bad": object()})), "|")


class ActivityStreamTests(TestCase):
    def setUp(self):
        self.staff = make_staff("stream-actor")

    def test_renders_entry_after_creation(self):
        AuditEvent.record(
            AuditEvent.EventType.CATALOGUE_CREATED,
            actor=self.staff,
            detail={"object_repr": "Stream Rose"},
        )
        html = render_activity(limit=10)
        self.assertIn("Stream Rose", html)
        self.assertIn("stream-actor", html)
        self.assertIn("Catalogue item created", html)
        for heading in ("When", "Actor", "Action", "Details"):
            self.assertIn(heading, html)

    def test_empty_state(self):
        self.assertIn("No activity yet.", render_activity(limit=10))

    def test_limit_is_honoured(self):
        for index in range(3):
            AuditEvent.record(
                AuditEvent.EventType.CATALOGUE_CREATED,
                actor=self.staff,
                detail={"object_repr": f"Marker-{index}"},
            )
        html = render_activity(limit=2)
        self.assertIn("Marker-2", html)
        self.assertIn("Marker-1", html)
        self.assertNotIn("Marker-0", html)

        self.assertIn("Marker-2", render_activity(limit=999))
        self.assertNotIn("Marker-1", render_activity(limit=0))

    def test_order_filter_restricts_entries(self):
        first = make_order()
        second = make_order()
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            actor=self.staff,
            order=first,
            detail={"object_repr": "First-Marker"},
        )
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            actor=self.staff,
            order=second,
            detail={"object_repr": "Second-Marker"},
        )
        template = Template(
            "{% load activity %}{% activity_stream limit=10 order=order %}"
        )
        html = template.render(Context({"order": first, **viewer()}))
        self.assertIn("First-Marker", html)
        self.assertNotIn("Second-Marker", html)

    def test_order_entry_never_leaks_customer_email_or_username(self):
        buyer = User.objects.create_user(
            username="buyer-secret-user",
            email="buyer-secret@example.com",
            password=TEST_PASSWORD,
        )
        order = make_order(user=buyer)
        AuditEvent.record(
            AuditEvent.EventType.ORDER_CREATED,
            actor=self.staff,
            order=order,
        )
        html = render_activity(limit=10)
        self.assertNotIn("buyer-secret@example.com", html)
        self.assertNotIn("buyer-secret-user", html)
        self.assertIn(f"Order #{order.pk}", html)


class LiveRefreshStaticTests(SimpleTestCase):
    def test_static_script_exists_with_expected_markers(self):
        path = finders.find("backoffice/live-refresh.js")
        self.assertIsNotNone(path)
        source = Path(path).read_text(encoding="utf-8")
        for marker in (
            "data-revision-url",
            "data-revision",
            "data-poll-seconds",
            "document.hidden",
            "activeElement",
        ):
            self.assertIn(marker, source)

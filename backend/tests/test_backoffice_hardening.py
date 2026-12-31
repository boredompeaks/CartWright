"""Behaviour pins for the backoffice: gallery, access, exports, dates, live refresh."""

import csv
import json
import shutil
import subprocess
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib import import_module
from io import BytesIO
from types import SimpleNamespace
from unittest import mock, skipUnless
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.template import Context, Template
from django.test import override_settings
from django.utils import timezone
from PIL import Image

from backoffice.export import iter_csv
from backoffice.forms import PreferencesForm
from backoffice.models import StaffPreference
from common import models as common_models
from common.admin import CONFIRM_FIELD, CONFIRMATION_YES
from common.models import AuditEvent
from common.roles import (
    ROLE_ADMIN,
    ROLE_CATALOGUE,
    ROLE_FINANCE,
    ROLE_INVENTORY,
    ROLE_SUPERADMIN,
    ROLE_SUPPORT,
    sync_role_groups,
)
from common.testing import TEST_MEDIA_ROOT, ApiTestCase
from ops.models import SiteSettings
from ops.services import get_sales_series
from orders.models import Order
from products.models import Product, ProductImage
from products.serializers import _ProductWriteSerializer

PASSWORD = "S3cure-Passphrase!"


def png(name="a.png"):
    buffer = BytesIO()
    Image.new("RGB", (2, 2)).save(buffer, "PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


def make_staff(username, role):
    user = User.objects.create_user(
        username, f"{username}@example.com", PASSWORD, is_staff=True
    )
    user.groups.add(sync_role_groups()[role])
    return user


def make_root(username="root"):
    return User.objects.create_superuser(username, f"{username}@example.com", PASSWORD)


def make_order(**fields):
    defaults = {
        "guest_email": "buyer@example.com",
        "guest_token": uuid4().hex,
        "full_name": "Buyer",
        "phone": "9876543210",
        "address": "1 Way",
        "city": "Pune",
        "state": "MH",
        "pincode": "411001",
        "status": "confirmed",
        "total_amount": Decimal("100.00"),
    }
    defaults.update(fields)
    return Order.objects.create(**defaults)


def set_store_timezone(name):
    row = SiteSettings.load()
    row.timezone = name
    row.save()


@override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
class GalleryTests(ApiTestCase):
    def setUp(self):
        self.client.force_login(make_root())
        self.product = self.make_product(name="Kept")

    def url(self):
        return f"/admin/products/product/{self.product.pk}/change/"

    def post(self, rows=(), deleted=()):
        """Post the change page as rendered, with ``rows`` overriding inline rows."""
        existing = list(self.product.images.order_by("position", "id"))
        data = {
            "name": self.product.name,
            "description": self.product.description,
            "price": str(self.product.price),
            "size": str(self.product.size),
            "stock": str(self.product.stock),
            "category": self.product.category,
            "images-INITIAL_FORMS": str(len(existing)),
            "images-MIN_NUM_FORMS": "0",
            "images-MAX_NUM_FORMS": "10",
            "stock_movements-TOTAL_FORMS": "0",
            "stock_movements-INITIAL_FORMS": "0",
            "stock_movements-MIN_NUM_FORMS": "0",
            "stock_movements-MAX_NUM_FORMS": "1000",
        }
        forms = [
            {
                "id": str(image.pk),
                "product": str(self.product.pk),
                "position": str(image.position),
                "is_primary": "on" if image.is_primary else "",
            }
            for image in existing
        ]
        for index, row in dict(rows).items():
            if index == len(forms):
                forms.append({"position": "1", "product": str(self.product.pk)})
            forms[index].update(row)
        for index in deleted:
            forms[index]["DELETE"] = "on"
        data["images-TOTAL_FORMS"] = str(len(forms))
        for index, form in enumerate(forms):
            for name, value in form.items():
                if value != "":
                    data[f"images-{index}-{name}"] = value
        return self.client.post(self.url(), data)

    def row(self, name, primary=False, position=0):
        return ProductImage.objects.create(
            product=self.product,
            image=png(name),
            is_primary=primary,
            position=position,
        )

    def legacy_image(self):
        self.product.image = png("legacy.png")
        self.product.save()
        return self.product.image.name

    def stored_image(self):
        self.product.refresh_from_db()
        return self.product.image.name

    def test_saving_a_product_with_no_gallery_keeps_its_image(self):
        name = self.legacy_image()

        self.assertEqual(self.post().status_code, 302)

        self.assertEqual(self.stored_image(), name)
        self.assertEqual(self.product.images.get().image.name, name)

    def test_adding_a_second_picture_keeps_the_legacy_one_primary(self):
        name = self.legacy_image()

        response = self.post({0: {"image": png("new.png")}})
        self.assertEqual(response.status_code, 302)

        self.assertEqual(self.stored_image(), name)
        self.assertEqual(self.product.images.count(), 2)

    def test_removing_every_gallery_row_still_clears_the_image(self):
        image = self.row("only.png", primary=True)
        Product.objects.filter(pk=self.product.pk).update(image=image.image.name)

        self.assertEqual(self.post(deleted=[0]).status_code, 302)

        self.assertFalse(self.stored_image())

    def test_ticking_another_primary_switches_in_one_save(self):
        first = self.row("a.png", primary=True)
        second = self.row("b.png", position=1)

        self.assertEqual(self.post({1: {"is_primary": "on"}}).status_code, 302)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.is_primary, second.is_primary), (False, True))
        self.assertEqual(self.stored_image(), second.image.name)

    def test_moving_the_tick_with_an_edit_on_the_old_primary(self):
        first = self.row("a.png", primary=True)
        second = self.row("b.png", position=1)

        response = self.post(
            {0: {"is_primary": "", "alt_text": "old"}, 1: {"is_primary": "on"}}
        )

        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(
            (first.is_primary, first.alt_text, second.is_primary), (False, "old", True)
        )

    def test_two_newly_ticked_primaries_are_refused(self):
        self.row("a.png")
        self.row("b.png", position=1)

        response = self.post({0: {"is_primary": "on"}, 1: {"is_primary": "on"}})

        self.assertContains(response, "Choose only one primary image.")
        self.assertFalse(self.product.images.filter(is_primary=True).exists())

    def test_a_row_whose_file_is_gone_does_not_block_the_save(self):
        ProductImage.objects.create(
            product=self.product, image="products/gone.png", is_primary=True
        )

        self.assertEqual(self.post().status_code, 302)

    def test_an_api_image_upload_reaches_the_gallery(self):
        self.client.force_authenticate(make_staff("api", ROLE_CATALOGUE))
        old = self.row("old.png", primary=True)

        response = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {"image": png("api.png")},
            format="multipart",
        )

        self.assertEqual(response.status_code, 200, response.data)
        old.refresh_from_db()
        self.assertEqual(old.image.name, self.stored_image())
        self.assertIn("api", old.image.name)

    def patch_image(self, image, format, status=200, **extra):
        staff = User.objects.filter(username="api").first()
        self.client.force_authenticate(staff or make_staff("api", ROLE_CATALOGUE))
        response = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {"image": image, **extra},
            format=format,
        )
        self.assertEqual(response.status_code, status, response.data)
        return response

    def test_an_api_upload_overwrites_no_picture_when_none_is_primary(self):
        first = self.row("one.png")
        name = first.image.name

        self.patch_image(png("new.png"), "multipart")

        first.refresh_from_db()
        self.assertEqual(first.image.name, name)
        self.assertEqual(
            self.product.images.get(is_primary=True).image.name, self.stored_image()
        )

    def test_an_image_cleared_through_the_api_stays_cleared(self):
        image = self.row("only.png", primary=True)
        Product.objects.filter(pk=self.product.pk).update(image=image.image.name)

        self.patch_image(None, "json")
        self.client.force_login(User.objects.get(username="root"))
        self.assertEqual(self.post().status_code, 302)

        self.assertFalse(self.stored_image())
        self.assertFalse(self.product.images.exists())

    def test_clearing_a_photo_a_variant_keeps_naming_unsets_both(self):
        image = self.row("only.png", primary=True)
        Product.objects.filter(pk=self.product.pk).update(image=image.image.name)
        variant = self.product.variants.get()

        self.patch_image(
            None, "json", variants=[{"name": variant.name, "image": image.pk}]
        )

        variant.refresh_from_db()
        self.assertIsNone(variant.image_id)
        self.assertFalse(self.product.images.exists())

    def test_a_clear_drops_the_photo_uploaded_since_the_product_was_read(self):
        stale = Product.objects.get(pk=self.product.pk)
        self.patch_image(png("newer.png"), "multipart")

        clear = _ProductWriteSerializer(stale, data={"image": None}, partial=True)
        clear.is_valid(raise_exception=True)
        with transaction.atomic():
            clear.save()

        self.assertFalse(self.stored_image())
        self.assertFalse(self.product.images.exists())

    def test_an_api_upload_cannot_grow_a_full_gallery(self):
        for index in range(10):
            self.row(f"{index}.png", position=index)

        response = self.patch_image(png("new.png"), "multipart", status=400)

        self.assertIn("image", response.data["details"])
        self.assertEqual(self.product.images.count(), 10)
        self.assertFalse(self.stored_image())

    def test_an_api_upload_is_validated_and_gated_like_the_admin_upload(self):
        url = f"/api/v1/store/products/{self.product.slug}/"
        fake = SimpleUploadedFile("a.png", b"not an image", "image/png")
        self.patch_image(fake, "multipart", status=400)
        with override_settings(MAX_UPLOAD_MB=0):
            self.patch_image(png("big.png"), "multipart", status=400)
        self.client.force_authenticate(make_staff("stock", ROLE_INVENTORY))

        denied = self.client.patch(url, {"image": png()}, format="multipart")

        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertFalse(self.product.images.exists())

    def test_saving_never_drops_a_photo_the_gallery_does_not_hold(self):
        # The variant migration pools variant photos, so a gallery can be
        # non-empty and still miss the product's own photo.
        Product.objects.filter(pk=self.product.pk).update(image="products/front.png")
        self.row("variant.png")

        self.assertEqual(self.post().status_code, 302)

        self.assertEqual(self.stored_image(), "products/front.png")
        self.assertEqual(
            list(self.product.images.filter(is_primary=True).values_list("image")),
            [("products/front.png",)],
        )

    def test_more_pooled_photos_than_the_cap_can_be_saved_but_not_grown(self):
        for index in range(11):
            self.row(f"{index}.png", position=index, primary=index == 0)

        self.assertEqual(self.post().status_code, 302)
        response = self.post({11: {"image": png("new.png")}})

        self.assertContains(response, "at most 10 images")
        self.assertEqual(self.product.images.count(), 11)

    def test_a_gallery_edit_reaches_the_cached_catalogue(self):
        image = self.row("a.png", primary=True)
        listing = "/api/v1/store/products/"
        self.client.logout()
        self.client.get(listing)

        with self.captureOnCommitCallbacks(execute=True):
            image.alt_text = "Fresh"
            image.save()

        self.assertIn("Fresh", self.client.get(listing).content.decode())

    def test_backfill_is_chunked_rerunnable_and_reverses_without_loss(self):
        migration = import_module("products.migrations.0031_backfill_product_gallery")
        legacy = self.legacy_image()
        second = self.make_product(name="Second")
        Product.objects.filter(pk=second.pk).update(image="products/s.png")
        kept = self.make_product(name="Has gallery")
        ProductImage.objects.create(
            product=kept, image="products/gallery/k.png", alt_text="k"
        )
        editor = SimpleNamespace(connection=connection)

        with mock.patch.object(migration, "CHUNK", 1):
            migration.backfill(apps, editor)
            migration.backfill(apps, editor)

        self.assertEqual(
            sorted(ProductImage.objects.values_list("image", "is_primary")),
            sorted(
                [
                    (legacy, True),
                    ("products/s.png", True),
                    ("products/gallery/k.png", False),
                ]
            ),
        )
        rows = list(ProductImage.objects.values_list("pk", flat=True))
        reverse = migration.Migration.operations[0].reverse_code
        reverse(apps, editor)
        self.assertEqual(list(ProductImage.objects.values_list("pk", flat=True)), rows)


class AuditStreamGateTests(ApiTestCase):
    def setUp(self):
        self.order = make_order()
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            actor=make_root("ledger-actor"),
            order=self.order,
        )

    def test_report_readers_without_staff_manage_see_no_stream(self):
        self.client.force_login(make_staff("money", ROLE_FINANCE))
        for url in (
            "/admin/dashboard/",
            f"/admin/orders/order/{self.order.pk}/change/",
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "Recent activity")
            self.assertNotContains(response, "ledger-actor")

    def test_the_tag_refuses_a_context_without_a_viewer(self):
        html = Template("{% load activity %}{% activity_stream %}").render(Context({}))
        self.assertNotIn("ledger-actor", html)

    def test_staff_managers_still_see_it(self):
        self.client.force_login(make_staff("boss", ROLE_ADMIN))
        self.assertContains(self.client.get("/admin/dashboard/"), "ledger-actor")


class SuperadminCeilingTests(ApiTestCase):
    def setUp(self):
        self.client.force_login(make_staff("tier", ROLE_SUPERADMIN))

    def post(self, target, **overrides):
        data = {
            "username": target.username,
            "email": target.email,
            "is_active": "on",
            "date_joined_0": "2026-01-01",
            "date_joined_1": "00:00:00",
            "orders-TOTAL_FORMS": "0",
            "orders-INITIAL_FORMS": "0",
            "orders-MIN_NUM_FORMS": "0",
            "orders-MAX_NUM_FORMS": "1000",
        }
        data.update(overrides)
        data = {key: value for key, value in data.items() if value is not None}
        response = self.client.post(f"/admin/auth/user/{target.pk}/change/", data)
        target.refresh_from_db()
        return response

    def roles(self, user):
        return set(user.groups.values_list("name", flat=True))

    def test_operational_staff_can_be_deactivated_and_keep_their_roles(self):
        for role in (ROLE_SUPPORT, ROLE_ADMIN):
            target = make_staff(f"t-{role}", role)

            response = self.post(target, is_active=None)

            self.assertEqual(response.status_code, 302, role)
            self.assertFalse(target.is_active)
            self.assertEqual(self.roles(target), {role})

    def test_granting_the_own_role_keeps_the_roles_above_the_ceiling(self):
        target = make_staff("grantee", ROLE_SUPPORT)
        superadmin = sync_role_groups()[ROLE_SUPERADMIN]

        response = self.post(
            target,
            staff_roles=[str(superadmin.pk)],
            **{CONFIRM_FIELD: CONFIRMATION_YES},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.roles(target), {ROLE_SUPPORT, ROLE_SUPERADMIN})

    def test_an_account_above_the_ceiling_cannot_be_revived_or_taken_over(self):
        target = make_staff("dormant", ROLE_ADMIN)
        User.objects.filter(pk=target.pk).update(is_active=False)

        self.post(target, username="mine", email="mine@example.com")

        self.assertFalse(target.is_active)
        self.assertEqual(
            (target.username, target.email), ("dormant", "dormant@example.com")
        )
        response = self.client.post(
            f"/admin/auth/user/{target.pk}/password/",
            {"password1": "An0ther-Passphrase!", "password2": "An0ther-Passphrase!"},
        )
        self.assertEqual(response.status_code, 403)
        target.refresh_from_db()
        self.assertTrue(target.check_password(PASSWORD))


class ExportTests(ApiTestCase):
    def test_formula_openers_are_quoted_and_numbers_stay_numbers(self):
        cells = [
            "=1",
            "+1",
            "-1",
            "@a",
            "\tx",
            "\rx",
            "\n=1",
            "safe",
            Decimal("-2.50"),
            -3,
        ]

        parsed = list(csv.reader(iter_csv(["h"], [cells])))[1:]

        self.assertEqual(
            parsed[0],
            [
                "'=1",
                "'+1",
                "'-1",
                "'@a",
                "'\tx",
                "'\rx",
                "'\n=1",
                "safe",
                "-2.50",
                "-3",
            ],
        )

    def export(self, model_path, objects, **extra):
        return self.client.post(
            f"/admin/{model_path}/",
            {
                "action": "export_csv",
                "_selected_action": [obj.pk for obj in objects],
                **extra,
            },
        )

    def test_a_large_export_streams_instead_of_reaching_media_storage(self):
        self.client.force_login(make_root())
        products = Product.objects.bulk_create(
            Product(
                name=f"p{n}",
                slug=f"p{n}",
                price=Decimal("1.00"),
                size=1,
                stock=1,
                category="c",
                description="d",
            )
            for n in range(5000)
        )
        with (
            mock.patch.object(default_storage, "is_object_store", True, create=True),
            mock.patch.object(default_storage, "save") as save,
        ):
            response = self.export("products/product", products[:1], select_across="1")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        save.assert_not_called()

    def test_product_export_times_are_in_store_time(self):
        self.client.force_login(make_root())
        set_store_timezone("Asia/Kolkata")
        product = self.make_product(name="Timed")
        Product.objects.filter(pk=product.pk).update(
            created_at=datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
        )

        response = self.export("products/product", [product])

        body = b"".join(response.streaming_content).decode()
        self.assertIn("2026-12-21 01:30:00+05:30", body)


class SalesDayTests(ApiTestCase):
    def test_days_are_the_stores_whatever_zone_the_viewer_picked(self):
        set_store_timezone("Asia/Kolkata")
        order = make_order()
        Order.objects.filter(pk=order.pk).update(
            created_at=datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
        )
        fixed = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
        for viewer in ("UTC", "America/New_York"):
            with (
                timezone.override(viewer),
                mock.patch.object(timezone, "now", return_value=fixed),
            ):
                series = get_sales_series(days=5)
            self.assertEqual(
                [row["date"] for row in series if row["orders"]],
                [date(2026, 12, 21)],
                viewer,
            )

    def test_the_dashboard_ignores_the_viewer_preference(self):
        set_store_timezone("Asia/Kolkata")
        root = make_root()
        StaffPreference.objects.create(user=root, timezone="America/New_York")
        self.client.force_login(root)
        order = make_order()
        Order.objects.filter(pk=order.pk).update(
            created_at=datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
        )
        fixed = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
        with mock.patch.object(timezone, "now", return_value=fixed):
            response = self.client.get("/admin/dashboard/")

        days = [r["date"] for r in response.context["sales_series"] if r["orders"]]
        self.assertEqual(days, [date(2026, 12, 21)])


class OperatorDetailTests(ApiTestCase):
    def setUp(self):
        self.root = make_root()
        self.client.force_login(self.root)

    def test_the_dashboard_names_the_payment_mode(self):
        for key, label in (
            ("rzp_test_x", "Ready (test mode)"),
            ("rzp_live_x", "Ready (live mode)"),
            ("", "Not set up"),
        ):
            with override_settings(RAZORPAY_KEY_ID=key):
                self.assertContains(self.client.get("/admin/dashboard/"), label)

    def test_the_audit_page_shows_the_request_id(self):
        with mock.patch.object(
            common_models, "current_request_id", return_value="req-shown-1"
        ):
            AuditEvent.record(AuditEvent.EventType.CATALOGUE_UPDATED, actor=self.root)
        self.assertContains(self.client.get("/admin/audit-log/"), "req-shown-1")

    def test_admin_language_choices_do_not_narrow_the_published_languages(self):
        self.assertIn("de", dict(settings.LANGUAGES))
        offered = [code for code, _ in PreferencesForm().fields["language"].choices]
        self.assertEqual(offered, ["", "en-us", "fr", "sw", "rw"])


# Minimal DOM: each case mutates the page, then the poll sees a new revision.
LIVE_REFRESH_HARNESS = """
const vm = require("vm"), fs = require("fs");
const source = fs.readFileSync(process.argv[1], "utf8");
const field = (over) => Object.assign(
  {type: "text", value: "", defaultValue: "", checked: false,
   defaultChecked: false}, over);
const select = (selectedIndex, defaults) => ({type: "select-one", selectedIndex,
  options: defaults.map((d) => ({defaultSelected: d, selected: false}))});
const cases = {
  untouched: [field({}), field({type: "checkbox"}), select(0, [false, false]),
              select(1, [false, true])],
  typed: [field({value: "12", defaultValue: "5"})],
  ticked: [field({type: "checkbox", checked: true})],
  chosen: [select(1, [false, false])],
  attached: [field({type: "file", files: [{}]})],
};
(async () => {
  const out = {};
  for (const [name, fields] of Object.entries(cases)) {
    let tick = null, reloaded = false, rev = "1";
    const window = {
      setTimeout: (fn) => { tick = fn; },
      fetch: () => Promise.resolve(
        {ok: true, json: () => Promise.resolve({rev})}),
      location: {reload: () => { reloaded = true; }},
    };
    const root = {getAttribute: (n) =>
      ({"data-revision-url": "/r", "data-revision": "1"})[n] || null};
    const document = {documentElement: root, body: root, readyState: "complete",
      hidden: false, activeElement: null, querySelector: () => null,
      querySelectorAll: () => fields};
    vm.runInNewContext(source, {window, document, parseInt, Math, Boolean, Array,
      Error});
    rev = "2";
    tick();
    await new Promise((done) => setImmediate(done));
    out[name] = reloaded;
  }
  console.log(JSON.stringify(out));
})();
"""


@skipUnless(shutil.which("node"), "node is needed to execute the admin script")
class LiveRefreshTests(ApiTestCase):
    def test_reload_only_when_nothing_would_be_lost(self):
        result = subprocess.run(
            [
                shutil.which("node"),
                "-e",
                LIVE_REFRESH_HARNESS,
                finders.find("backoffice/live-refresh.js"),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )

        self.assertEqual(
            json.loads(result.stdout),
            {
                "untouched": True,
                "typed": False,
                "ticked": False,
                "chosen": False,
                "attached": False,
            },
        )

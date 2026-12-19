"""Issue #112 invariants.

1. ProductVariant admin rides the role capability map like ProductAdmin:
   staff without the products write/publish capability cannot add, change
   or delete variant rows (view follows products.read).
2. Deleting a product cannot cascade away its StockMovement ledger:
   the FK is PROTECT, the REST DELETE surfaces a 409 (delist instead),
   and a movement-free product still deletes with 204.
"""

from django.contrib.auth.models import Group, User
from django.db import models
from django.db.models import ProtectedError
from django.test import tag

from common.testing import ApiTestCase
from products.models import Product, ProductVariant, StockMovement


def _staff_with_role(username, role, django_perms=False):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="S3cure-Passphrase!",
        is_staff=True,
    )
    if role:
        user.groups.add(Group.objects.get_or_create(name=role)[0])
    if django_perms:
        # The bypass shape: legacy Django model permissions on ProductVariant
        # but NO role capability (support/finance). A plain ModelAdmin honours
        # the Django perms; RoleAwareModelAdmin must not.
        from django.contrib.auth.models import Permission

        user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="products",
                content_type__model="productvariant",
            )
        )
    return user


@tag("products")
class ProductVariantAdminRoleTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum")
        self.variant = ProductVariant.objects.create(
            product=self.product, name="Standard 50ml", sku="RA-STD-001"
        )

    def _login(self, user):
        self.client.force_login(user)

    def test_support_staff_cannot_add_variant_via_admin(self):
        self._login(_staff_with_role("sup1", "support", django_perms=True))
        res = self.client.get("/admin/products/productvariant/add/")
        self.assertEqual(res.status_code, 403, res.content[:500])
        res = self.client.post(
            "/admin/products/productvariant/add/",
            {
                "product": self.product.pk,
                "name": "Sneaky",
                "sku": "SNEAK-001",
                "price": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 403, res.content[:500])
        self.assertFalse(ProductVariant.objects.filter(sku="SNEAK-001").exists())

    def test_support_staff_cannot_change_variant_via_admin(self):
        self._login(_staff_with_role("sup2", "support", django_perms=True))
        res = self.client.get(
            f"/admin/products/productvariant/{self.variant.pk}/change/"
        )
        # Support holds products.read, so the change URL opens as the
        # read-only view page Django renders for view-only users — never an
        # editable form. The write itself must be denied below.
        self.assertEqual(res.status_code, 200, res.content[:500])
        self.assertContains(res, "View product variant")
        res = self.client.post(
            f"/admin/products/productvariant/{self.variant.pk}/change/",
            {
                "product": self.product.pk,
                "name": "Hijacked",
                "sku": self.variant.sku,
                "price": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 403, res.content[:500])
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.name, "Standard 50ml")

    def test_support_staff_cannot_delete_variant_via_admin(self):
        self._login(_staff_with_role("sup3", "support", django_perms=True))
        res = self.client.get(
            f"/admin/products/productvariant/{self.variant.pk}/delete/"
        )
        self.assertEqual(res.status_code, 403, res.content[:500])
        res = self.client.post(
            f"/admin/products/productvariant/{self.variant.pk}/delete/",
            {"post": "yes"},
        )
        self.assertEqual(res.status_code, 403, res.content[:500])
        self.assertTrue(ProductVariant.objects.filter(pk=self.variant.pk).exists())

    def test_finance_staff_without_products_read_cannot_view_variant_admin(self):
        self._login(_staff_with_role("fin1", "finance", django_perms=True))
        res = self.client.get("/admin/products/productvariant/")
        self.assertEqual(res.status_code, 403, res.content[:500])

    def test_roleless_staff_cannot_add_variant_via_admin(self):
        self._login(_staff_with_role("norole1", None, django_perms=True))
        res = self.client.post(
            "/admin/products/productvariant/add/",
            {
                "product": self.product.pk,
                "name": "Sneaky2",
                "sku": "SNEAK-002",
                "price": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 403, res.content[:500])
        self.assertFalse(ProductVariant.objects.filter(sku="SNEAK-002").exists())

    def test_catalogue_staff_can_add_change_and_delete_variant(self):
        self._login(_staff_with_role("cat1", "catalogue"))
        res = self.client.post(
            "/admin/products/productvariant/add/",
            {
                "product": self.product.pk,
                "name": "Deluxe 100ml",
                "sku": "RA-DLX-001",
                "price": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        created = ProductVariant.objects.get(sku="RA-DLX-001")
        res = self.client.post(
            f"/admin/products/productvariant/{created.pk}/change/",
            {
                "product": self.product.pk,
                "name": "Deluxe Renamed",
                "sku": "RA-DLX-001",
                "price": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        created.refresh_from_db()
        self.assertEqual(created.name, "Deluxe Renamed")
        res = self.client.post(
            f"/admin/products/productvariant/{created.pk}/delete/",
            {"post": "yes"},
        )
        self.assertEqual(res.status_code, 302, res.content[:2000])
        self.assertFalse(ProductVariant.objects.filter(pk=created.pk).exists())


@tag("products")
class StockMovementProtectTests(ApiTestCase):
    def setUp(self):
        self.staff = self.make_staff()
        self.product = self.make_product(name="Ledger Rose", stock=10)
        self.product.adjust_stock(
            self.staff, 5, StockMovement.Reason.RESTOCK, "opening audit"
        )

    def test_stockmovement_product_fk_is_protect(self):
        field = StockMovement._meta.get_field("product")
        self.assertIs(field.remote_field.on_delete, models.PROTECT)

    def test_product_delete_is_blocked_and_ledger_survives(self):
        with self.assertRaises(ProtectedError):
            self.product.delete()
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(
            StockMovement.objects.filter(product_id=self.product.pk).count(), 1
        )

    def test_product_queryset_delete_is_blocked_and_ledger_survives(self):
        with self.assertRaises(ProtectedError):
            Product.objects.filter(pk=self.product.pk).delete()
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(
            StockMovement.objects.filter(product_id=self.product.pk).count(), 1
        )

    def test_rest_delete_of_product_with_movements_is_409_not_204(self):
        self.api_login("staff")
        res = self.client.delete(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(res.status_code, 409, getattr(res, "data", res.content))
        self.assertEqual(
            res.data,
            {
                "error": (
                    "Product has stock movements and cannot be deleted; "
                    "delist it instead to preserve the inventory audit trail."
                ),
                "code": "conflict",
                "details": {},
            },
        )
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(
            StockMovement.objects.filter(product_id=self.product.pk).count(), 1
        )
        # The DELETION audit rows written before the refused delete rolled
        # back with it: a refused delete must not read as deleted.
        from common.models import AuditEvent

        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.CATALOGUE_DELETED
            ).count(),
            0,
        )

    def test_rest_delete_of_movement_free_product_still_204(self):
        bare = self.make_product(name="Bare Rose", stock=3)
        self.api_login("staff")
        res = self.client.delete(f"/api/v1/store/products/{bare.slug}/")
        self.assertEqual(res.status_code, 204, getattr(res, "data", res.content))
        self.assertFalse(Product.objects.filter(pk=bare.pk).exists())

    def test_blind_probe_superuser_variant_admin_still_works(self):
        self.client.force_login(
            User.objects.create_superuser(
                "root112", "root112@example.com", "S3cure-Passphrase!"
            )
        )
        res = self.client.post(
            "/admin/products/productvariant/add/",
            {
                "product": self.product.pk,
                "name": "Root Variant",
                "sku": "ROOT-001",
                "price": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, res.content[:1000])
        created = ProductVariant.objects.get(sku="ROOT-001")
        res = self.client.post(
            f"/admin/products/productvariant/{created.pk}/delete/",
            {"post": "yes"},
        )
        self.assertEqual(res.status_code, 302, res.content[:1000])
        self.assertFalse(ProductVariant.objects.filter(pk=created.pk).exists())

    def test_blind_probe_anonymous_variant_admin_redirects_to_login(self):
        res = self.client.get("/admin/products/productvariant/")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/admin/login/", res.url)

    def test_blind_probe_inventory_and_marketing_cannot_write_variants(self):
        for username, role in (("inv112", "inventory"), ("mkt112", "marketing")):
            with self.subTest(role=role):
                self.client.force_login(
                    _staff_with_role(username, role, django_perms=True)
                )
                res = self.client.post(
                    "/admin/products/productvariant/add/",
                    {
                        "product": self.product.pk,
                        "name": "Probe",
                        "sku": f"PROBE-{role[:3].upper()}",
                        "price": "",
                        "_save": "Save",
                    },
                )
                self.assertEqual(res.status_code, 403, res.content[:500])
                self.client.logout()
        self.assertEqual(
            ProductVariant.objects.filter(sku__startswith="PROBE-").count(), 0
        )

    def test_blind_probe_rest_patch_and_admin_delist_survive_on_ledgered_product(self):
        self.api_login("staff")
        res = self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {"description": "Still editable."},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.client.force_login(self.staff)
        res = self.client.post(
            "/admin/products/product/",
            {
                "action": "delist_products",
                "_selected_action": [str(self.product.pk)],
                "confirm": "yes",
            },
        )
        self.assertIn(res.status_code, (200, 302), res.content[:1000])
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertEqual(
            StockMovement.objects.filter(product_id=self.product.pk).count(), 1
        )

    def test_blind_probe_bulk_admin_delete_cannot_erase_ledger(self):
        self.client.force_login(self.staff)
        res = self.client.post(
            "/admin/products/product/",
            {
                "action": "delete_selected",
                "_selected_action": [str(self.product.pk)],
                "post": "yes",
            },
        )
        self.assertIn(res.status_code, (200, 302), res.content[:1000])
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(
            StockMovement.objects.filter(product_id=self.product.pk).count(), 1
        )

    def test_blind_probe_movement_free_product_with_variant_still_deletes(self):
        bare = self.make_product(name="Variant Bare", stock=2)
        ProductVariant.objects.create(product=bare, name="Std", sku="VB-001")
        self.api_login("staff")
        res = self.client.delete(f"/api/v1/store/products/{bare.slug}/")
        self.assertEqual(res.status_code, 204, getattr(res, "data", res.content))
        self.assertFalse(ProductVariant.objects.filter(sku="VB-001").exists())

    def test_admin_delete_of_product_with_movements_does_not_delete(self):
        self.client.force_login(self.staff)
        res = self.client.post(
            f"/admin/products/product/{self.product.pk}/delete/",
            {"post": "yes"},
        )
        # Django admin renders the protected/cannot-delete page (200) rather
        # than a 500 or a deletion; the row and its ledger must survive.
        self.assertEqual(res.status_code, 200, res.content[:2000])
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(
            StockMovement.objects.filter(product_id=self.product.pk).count(), 1
        )

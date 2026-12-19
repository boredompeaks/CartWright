"""#108/#130 slice E: the changelist inline price/stock surface is gone.

The legacy columns are frozen, so no inline cell exists for any role and
a forged bulk POST naming them is inert. Stock still moves through the
ledger-keyed ``adjust_stock`` action, now variant-keyed (sole-variant
resolution; a multi-variant product is refused with a message).
"""

import re

from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.test import RequestFactory, tag

from common.roles import ROLE_ADMIN, ROLE_INVENTORY
from common.testing import ApiTestCase
from products import catalogue
from products.admin import ProductAdmin
from products.models import Product, ProductVariant, StockMovement

TEST_PASSWORD = "S3cure-Passphrase!"
CHANGELIST = "/admin/products/product/"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def _grid(client):
    res = client.get(CHANGELIST)
    assert res.status_code == 200, res.status_code
    return dict(
        re.findall(r'name="(form-[A-Z_]+)" value="([^"]*)"', res.content.decode())
    )


@tag("e2e")
class InlineSurfaceFrozenTests(ApiTestCase):
    def setUp(self):
        self.chief = make_role_user(ROLE_ADMIN, "inline-chief")
        self.product = self.make_product(name="Inline Rose", stock=3)
        self.client.force_login(self.chief)

    def test_no_inline_price_or_stock_cell_for_any_role(self):
        self.assertEqual(ProductAdmin.list_editable, ())
        res = self.client.get(CHANGELIST)
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'name="form-0-stock"')
        self.assertNotContains(res, 'name="form-0-price"')

    def test_forged_inline_post_is_inert_and_writes_no_movement(self):
        payload = {
            **_grid(self.client),
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-0-id": str(self.product.id),
            "form-0-price": "999.00",
            "form-0-stock": "999",
            "_save": "Save",
        }
        res = self.client.post(CHANGELIST, payload, follow=True)
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        variant = self.product.variants.get()
        self.assertEqual(variant.stock, 3)
        self.assertEqual(variant.price, self.product.price)
        self.assertEqual(self.product.stock, 3)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_changelist_view_does_not_narrow_the_registered_admin(self):
        product_admin = admin.site._registry[Product]
        request = RequestFactory().get(CHANGELIST)
        request.user = self.chief
        before = product_admin.list_editable
        product_admin.changelist_view(request)
        self.assertEqual(product_admin.list_editable, before)

    def test_role_without_change_permission_cannot_move_stock(self):
        keeper = make_role_user(ROLE_INVENTORY, "inline-keeper")
        client = self.fresh_client()
        client.force_login(keeper)
        payload = {
            **_grid(client),
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-0-id": str(self.product.id),
            "form-0-stock": "999",
            "_save": "Save",
        }
        res = client.post(CHANGELIST, payload, follow=True)
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 3)
        self.assertEqual(StockMovement.objects.count(), 0)


@tag("e2e")
class AdminFreezeSurfacePinTests(ApiTestCase):
    def setUp(self):
        self.chief = make_role_user(ROLE_ADMIN, "freeze-chief")
        self.client.force_login(self.chief)
        self.product_admin = admin.site._registry[Product]

    def test_readonly_fields_freeze_price_and_stock_on_variant_products(self):
        variant_product = self.make_product(name="Frozen Rose", stock=3)
        fields = self.product_admin.get_readonly_fields(
            type("R", (), {"user": self.chief})(), variant_product
        )
        self.assertIn("price", fields)
        self.assertIn("stock", fields)
        bare = Product.objects.create(
            name="Bare Admin",
            description="d",
            price="10.00",
            size=50,
            stock=3,
            category="Floral",
        )
        bare_fields = self.product_admin.get_readonly_fields(
            type("R", (), {"user": self.chief})(), bare
        )
        self.assertIn("stock", bare_fields)
        self.assertNotIn("price", bare_fields)

    def test_display_columns_describe_and_render_derived_values(self):
        self.assertEqual(self.product_admin.display_price.short_description, "Price")
        self.assertEqual(self.product_admin.display_stock.short_description, "Stock")
        unpriced = self.make_product(name="Unpriced", price="10.00", stock=1)
        self.update_variants(unpriced, price=None)
        self.assertEqual(self.product_admin.display_price(unpriced), "—")
        priced = self.make_product(name="Priced", price="42.50", stock=4)
        self.assertEqual(self.product_admin.display_price(priced), "42.50")
        self.assertEqual(self.product_admin.display_stock(priced), 4)

    def test_stock_flag_boundaries(self):
        self.assertEqual(self.product_admin.stock_flag.short_description, "Stock")
        product = self.make_product(name="Flag Rose", stock=5)
        rendered = str(self.product_admin.stock_flag(product))
        self.assertEqual(rendered, '<strong style="color:#e6a700;">low (5)</strong>')
        product.variants.update(stock=6)
        self.assertEqual(self.product_admin.stock_flag(product), 6)

    def test_relist_registers_only_sellable_targets(self):
        from unittest.mock import patch

        empty = self.make_product(name="Relist Empty", stock=5)
        empty.variants.update(stock=0)
        one = self.make_product(name="Relist One", stock=0)
        one.variants.update(stock=1)
        Product.objects.filter(pk__in=[empty.pk, one.pk]).update(is_active=False)
        registered = []
        version = catalogue.catalogue_version()
        with patch.object(Product, "register_back_in_stock_release", registered.append):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.client.post(
                    CHANGELIST,
                    {
                        "action": "relist_products",
                        "_selected_action": [str(empty.pk), str(one.pk)],
                        "select_across": "0",
                        "confirm": "yes",
                    },
                )
        self.assertEqual(res.status_code, 302, res.status_code)
        self.assertEqual([p.pk for p in registered], [one.pk])
        # The bulk update() skips post_save, so the action must invalidate.
        self.assertNotEqual(catalogue.catalogue_version(), version)


@tag("e2e")
class VariantAdminGuardPinTests(ApiTestCase):
    def setUp(self):
        self.chief = make_role_user(ROLE_ADMIN, "variant-guard-chief")
        self.client.force_login(self.chief)
        self.variant_admin = admin.site._registry[ProductVariant]

    def test_product_is_readonly_on_variant_change(self):
        product = self.make_product(name="Guard Rose", stock=3)
        variant = product.variants.get()
        fields = self.variant_admin.get_readonly_fields(
            type("R", (), {"user": self.chief})(), variant
        )
        self.assertIn("product", fields)
        add_fields = self.variant_admin.get_readonly_fields(
            type("R", (), {"user": self.chief})(), None
        )
        self.assertNotIn("product", add_fields)

    def test_last_variant_delete_view_redirects_with_message_not_500(self):
        product = self.make_product(name="Guard HTTP", stock=3)
        sole = product.variants.get()
        res = self.client.post(
            f"/admin/products/productvariant/{sole.pk}/delete/",
            {"post": "yes"},
        )
        self.assertEqual(res.status_code, 302, res.status_code)
        self.assertTrue(ProductVariant.objects.filter(pk=sole.pk).exists())

    def test_last_variant_delete_without_permission_is_uniform_403(self):
        from common.roles import ROLE_SUPPORT

        catalogue = make_role_user(ROLE_SUPPORT, "variant-guard-scribe")
        self.client.force_login(catalogue)
        product = self.make_product(name="Guard Oracle", stock=3)
        sole = product.variants.get()
        res = self.client.post(
            f"/admin/products/productvariant/{sole.pk}/delete/",
            {"post": "yes"},
        )
        self.assertEqual(res.status_code, 403)
        self.assertTrue(ProductVariant.objects.filter(pk=sole.pk).exists())

    def test_last_variant_delete_is_refused(self):
        from django.core.exceptions import ValidationError

        from products.models import ProductVariant

        product = self.make_product(name="Guard Last", stock=3)
        sole = product.variants.get()
        request = type("R", (), {"user": self.chief})()
        with self.assertRaises(ValidationError):
            self.variant_admin.delete_model(request, sole)
        self.assertTrue(ProductVariant.objects.filter(pk=sole.pk).exists())
        second = self.make_variant(
            product=product, name="Second", price="10.00", stock=1
        )
        self.variant_admin.delete_model(request, second)
        self.assertFalse(ProductVariant.objects.filter(pk=second.pk).exists())


@tag("e2e")
class AdjustStockActionNoRegressionTests(ApiTestCase):
    def setUp(self):
        self.chief = make_role_user(ROLE_ADMIN, "action-chief")
        self.product = self.make_product(name="Action Rose", stock=10)
        self.client.force_login(self.chief)

    def _apply(self, delta, reason):
        return self.client.post(
            CHANGELIST,
            {
                "action": "adjust_stock",
                "_selected_action": [str(self.product.id)],
                "select_across": "0",
                "apply": "1",
                "delta": delta,
                "reason": reason,
                "note": "supplier delivery",
            },
            follow=True,
        )

    def test_adjust_stock_action_still_writes_its_ledger_row(self):
        res = self._apply("20", "restock")
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        variant = self.product.variants.get()
        # Post-flip the action lands on the sole variant, variant-keyed.
        self.assertEqual(variant.stock, 30)
        self.assertEqual(self.product.stock, 10)
        movement = StockMovement.objects.get(product=self.product)
        self.assertEqual(movement.delta, 20)
        self.assertEqual(movement.stock_after, 30)
        self.assertEqual(movement.variant_id, variant.id)
        self.assertEqual(movement.reason, "restock")
        self.assertEqual(movement.created_by, self.chief)

    def test_adjust_stock_action_still_refuses_a_below_zero_result(self):
        res = self._apply("-50", "damage")
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(self.product.variants.get().stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_adjust_stock_action_refuses_a_multi_variant_product(self):
        self.make_variant(product=self.product, name="Second", price="10.00", stock=1)
        res = self._apply("5", "restock")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "requires an explicit variant")
        self.assertEqual(StockMovement.objects.count(), 0)

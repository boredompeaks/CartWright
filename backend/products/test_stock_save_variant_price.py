"""Issue #131 regression: a stock-only product save must not materialise
an unset (NULL = inherit) sole-variant price, while a real price change
still syncs. task: T-20261210-003
"""

from decimal import Decimal

from django.test import TestCase

from products.models import ProductVariant, products


class StockOnlySaveVariantPriceTests(TestCase):
    def make_product_with_unset_variant(self):
        product = products.objects.create(
            name="Unset Variant Price",
            description="A fragrance with rose and musk notes.",
            price=Decimal("10.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        variant = ProductVariant.objects.create(
            product=product, name="Default", price=None, stock=10
        )
        return product, variant

    def test_stock_only_save_leaves_unset_variant_price_unset(self):
        product, variant = self.make_product_with_unset_variant()
        self.assertIsNone(variant.price)

        product.stock = 3
        product.save(update_fields=["stock"])

        variant.refresh_from_db()
        # #131: the stock save must leave the inherited price unset...
        self.assertIsNone(variant.price)
        # ...while the sole-variant stock sync itself is retained.
        self.assertEqual(variant.stock, 3)

    def test_price_change_still_syncs_sole_variant_price(self):
        product, variant = self.make_product_with_unset_variant()

        # task: T-20261210-004 — a stock-only save first, so this test is
        # red on the pre-#131 code (which materialises the inherited
        # price) instead of only characterising the unchanged price path.
        product.stock = 3
        product.save(update_fields=["stock"])
        variant.refresh_from_db()
        self.assertIsNone(variant.price)

        # A genuine price change through save() must still sync.
        product.price = Decimal("7.00")
        product.save()

        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("7.00"))

        # Direct sync with no argument exercises the price_changed
        # default on its own (task: T-20261210-004).
        ProductVariant.objects.filter(pk=variant.pk).update(price=None)
        product._sync_single_variant()

        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("7.00"))
        self.assertEqual(variant.stock, 3)

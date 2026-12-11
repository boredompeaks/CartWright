"""#108/#130 slice E freeze pins (supersedes the #131 sync regression).

Post-flip the legacy price/stock columns are frozen on a product with
variants: a direct ``products.save()`` mutation is refused, the variant
row is untouched (an unset NULL price stays unset), and variant writes
are the live path.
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

    def test_stock_only_save_is_refused_and_variant_untouched(self):
        product, variant = self.make_product_with_unset_variant()

        product.stock = 3
        with self.assertRaises(ValueError) as caught:
            product.save(update_fields=["stock"])
        self.assertEqual(
            str(caught.exception),
            "products.stock is frozen once variants exist "
            "(#108/#130 variant authority); write the variant row instead "
            "(field: stock)",
        )

        variant.refresh_from_db()
        product.refresh_from_db()
        self.assertIsNone(variant.price)
        self.assertEqual(variant.stock, 10)
        self.assertEqual(product.stock, 10)

    def test_price_change_save_is_refused_and_variant_untouched(self):
        product, variant = self.make_product_with_unset_variant()

        product.price = Decimal("7.00")
        with self.assertRaises(ValueError):
            product.save()

        variant.refresh_from_db()
        product.refresh_from_db()
        self.assertIsNone(variant.price)
        self.assertEqual(product.price, Decimal("10.00"))

    def test_variant_price_write_is_the_live_path(self):
        product, variant = self.make_product_with_unset_variant()

        variant.price = Decimal("7.00")
        variant.stock = 3
        variant.save(update_fields=["price", "stock"])

        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("7.00"))
        self.assertEqual(variant.stock, 3)
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("10.00"))
        self.assertEqual(product.stock, 10)

    def test_name_only_update_fields_ignores_pending_legacy_edits(self):
        # The guard keys on update_fields: a name-only write must not be
        # refused (or write) a merely in-memory legacy price edit.
        product, variant = self.make_product_with_unset_variant()
        product.name = "Only Name Moves"
        product.price = Decimal("77.00")
        product.save(update_fields=["name"])
        product.refresh_from_db()
        self.assertEqual(product.name, "Only Name Moves")
        self.assertEqual(product.price, Decimal("10.00"))
        variant.refresh_from_db()
        self.assertIsNone(variant.price)

    def test_non_legacy_save_on_variant_product_still_works(self):
        product, variant = self.make_product_with_unset_variant()

        product.name = "Renamed Fragrance"
        product.save(update_fields=["name"])

        product.refresh_from_db()
        self.assertEqual(product.name, "Renamed Fragrance")
        variant.refresh_from_db()
        self.assertEqual(variant.stock, 10)

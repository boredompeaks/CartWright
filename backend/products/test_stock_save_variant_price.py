"""#108/#130 slice E freeze pins (supersedes the #131 sync regression).

Post-flip the legacy price/stock columns are frozen on a product with
variants: a direct ``Product.save()`` mutation is refused, the variant
row is untouched (an unset NULL price stays unset), and variant writes
are the live path.
"""

import threading
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection, connections
from django.test import TestCase, TransactionTestCase

from products.models import Product, ProductVariant
from tests.lock_wait_support import relaxed_lock_timeout


class StockOnlySaveVariantPriceTests(TestCase):
    def make_product_with_unset_variant(self):
        product = Product.objects.create(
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


def _make_legacy_product():
    return Product.objects.create(
        name="Prefetch Cache Rose",
        description="A fragrance with rose and musk notes.",
        price=Decimal("30.00"),
        size=50,
        stock=10,
        category="Floral",
    )


class PrefetchFreezeGuardTests(TestCase):
    """#187 F5: a stale prefetched ``variants`` cache must not decide the
    freeze guard either way — the guard reads authoritative DB state."""

    def test_prefetched_empty_cache_partial_price_save_refused(self):
        product = _make_legacy_product()
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        self.assertEqual(list(stale.variants.all()), [])

        ProductVariant.objects.create(
            product=product, name="Late", price=Decimal("30.00"), stock=10
        )
        stale.price = Decimal("1.00")
        with self.assertRaises(ValueError):
            stale.save(update_fields=["price"])

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("30.00"))

    def test_prefetched_empty_cache_full_price_save_refused(self):
        product = _make_legacy_product()
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        ProductVariant.objects.create(
            product=product, name="Late", price=Decimal("30.00"), stock=10
        )

        stale.price = Decimal("1.00")
        with self.assertRaises(ValueError):
            stale.save()

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("30.00"))

    def test_prefetched_empty_cache_full_stock_save_refused(self):
        # The guard compares before the #241 full-save stock preservation
        # copy, so a stale stock edit on a variant product is refused,
        # not silently overwritten.
        product = _make_legacy_product()
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        ProductVariant.objects.create(
            product=product, name="Late", price=Decimal("30.00"), stock=10
        )

        stale.stock = 99
        with self.assertRaises(ValueError):
            stale.save()

        product.refresh_from_db()
        self.assertEqual(product.stock, 10)

    def test_prefetched_variantless_product_saves_still_work(self):
        product = _make_legacy_product()
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        self.assertEqual(list(stale.variants.all()), [])

        stale.price = Decimal("5.00")
        stale.save(update_fields=["price"])
        stale.stock = 7
        stale.save(update_fields=["stock"])
        stale.name = "Still Legacy"
        stale.save()

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("5.00"))
        self.assertEqual(product.name, "Still Legacy")
        self.assertEqual(product.stock, 7)

    def test_stale_nonempty_cache_after_variant_deleted_allows_legacy_save(self):
        product = _make_legacy_product()
        variant = ProductVariant.objects.create(
            product=product, name="Short Lived", price=Decimal("30.00"), stock=10
        )
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        self.assertEqual(len(list(stale.variants.all())), 1)
        variant.delete()

        stale.price = Decimal("5.00")
        stale.save(update_fields=["price"])

        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("5.00"))

    def test_name_only_partial_on_prefetched_stale_instance_still_works(self):
        product = _make_legacy_product()
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        ProductVariant.objects.create(
            product=product, name="Late", price=Decimal("30.00"), stock=10
        )

        stale.name = "Renamed Via Stale"
        stale.price = Decimal("77.00")  # pending only; not in update_fields
        stale.save(update_fields=["name"])

        product.refresh_from_db()
        self.assertEqual(product.name, "Renamed Via Stale")
        self.assertEqual(product.price, Decimal("30.00"))


@skipUnless(
    connection.vendor == "postgresql", "row-lock serialization needs PostgreSQL"
)
class PrefetchFreezeGuardRaceTests(TransactionTestCase):
    """A variant creation in flight (holding the product lock, uncommitted)
    serializes with a legacy price save: the save blocks on the product
    lock, then sees the committed variant and is refused."""

    @relaxed_lock_timeout()
    def test_creation_in_flight_then_prefetched_price_save_refused(self):
        product = _make_legacy_product()
        stale = Product.objects.prefetch_related("variants").get(pk=product.pk)
        self.assertEqual(list(stale.variants.all()), [])

        entered = threading.Event()
        release = threading.Event()
        creator_errors = []
        saver_errors = []
        original_save = ProductVariant._save_with_generated_sku

        def pausing_save(variant_self, *args, **kwargs):
            entered.set()
            if not release.wait(timeout=30):
                raise AssertionError("creator was never released")
            return original_save(variant_self, *args, **kwargs)

        def creator():
            close_old_connections()
            try:
                with patch.object(
                    ProductVariant, "_save_with_generated_sku", pausing_save
                ):
                    ProductVariant.objects.create(
                        product=product,
                        name="Late",
                        price=Decimal("30.00"),
                        stock=10,
                    )
            except Exception as exc:  # collected, asserted below
                creator_errors.append(exc)
            finally:
                connections.close_all()

        def saver():
            close_old_connections()
            try:
                stale.price = Decimal("1.00")
                stale.save(update_fields=["price"])
            except Exception as exc:  # collected, asserted below
                saver_errors.append(exc)
            finally:
                connections.close_all()

        creator_thread = threading.Thread(target=creator)
        saver_thread = threading.Thread(target=saver)
        creator_thread.start()
        try:
            self.assertTrue(entered.wait(timeout=30))
            saver_thread.start()
            # Head: the saver blocks on the product lock the creator holds.
            # Base: it finishes its (bypassing) write inside this window.
            saver_thread.join(timeout=2)
        finally:
            release.set()
        creator_thread.join(timeout=30)
        saver_thread.join(timeout=30)

        self.assertEqual(creator_errors, [])
        self.assertEqual(len(saver_errors), 1)
        self.assertIsInstance(saver_errors[0], ValueError)
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("30.00"))
        self.assertEqual(ProductVariant.objects.filter(product=product).count(), 1)

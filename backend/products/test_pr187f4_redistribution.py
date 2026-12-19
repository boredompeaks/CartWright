"""#187-F4 pins: per-variant StockMovement on constant-total redistribution.

Pre-fix writer (serializers._replace_variants): one product-level movement
(variant NULL, stock_after = aggregate) only when the aggregate delta was
non-zero; a constant-total redistribution (A 10->6, B 4->8) ledgered
nothing. Aggregate-change shapes below are the captured pre-fix literals
and must hold byte-for-byte post-fix.
"""

from decimal import Decimal
from types import SimpleNamespace

from django.test import tag

from common.testing import ApiTestCase
from products.models import Product, StockMovement


@tag("products")
class ConstantTotalRedistributionMovementTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")
        # Default 10 (make_product) + Large 4; legacy column frozen at 10.
        self.product = self.make_product(name="Redist Rose", price="10.00", stock=10)
        self.variant_a = self.product.variants.get(name="Default")
        self.variant_b = self.make_variant(
            product=self.product, name="Large", price="10.00", stock=4
        )

    def _patch(self, variants):
        return self.client.patch(
            f"/api/v1/store/products/{self.product.slug}/",
            {"variants": variants},
            format="json",
        )

    def _movements_by_variant(self):
        return {
            movement.variant.name: movement
            for movement in StockMovement.objects.filter(product=self.product)
        }

    def test_constant_total_redistribution_ledgers_per_variant(self):
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 6},
                {"name": "Large", "price": "10.00", "stock": 8},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 14)
        movements = StockMovement.objects.filter(product=self.product)
        self.assertEqual(movements.count(), 2)
        by_variant = self._movements_by_variant()
        self.assertEqual(set(by_variant), {"Default", "Large"})

        move_a = by_variant["Default"]
        self.assertEqual(move_a.variant_id, self.variant_a.id)
        self.assertEqual(move_a.delta, -4)
        self.assertEqual(move_a.stock_after, 6)
        self.assertEqual(move_a.reason, "correction")
        self.assertEqual(move_a.note, "catalogue variant replacement")
        self.assertIsNone(move_a.order_id)
        self.assertEqual(move_a.created_by.username, "staff")

        move_b = by_variant["Large"]
        self.assertEqual(move_b.variant_id, self.variant_b.id)
        self.assertEqual(move_b.delta, 4)
        self.assertEqual(move_b.stock_after, 8)
        self.assertEqual(move_b.reason, "correction")
        self.assertEqual(move_b.note, "catalogue variant replacement")
        self.assertIsNone(move_b.order_id)
        self.assertEqual(move_b.created_by.username, "staff")

        self.variant_a.refresh_from_db()
        self.variant_b.refresh_from_db()
        self.assertEqual(self.variant_a.stock, 6)
        self.assertEqual(self.variant_b.stock, 8)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)

    def test_aggregate_change_keeps_prefixed_product_level_shape(self):
        # Captured on base: total 14 -> 16 ledgers exactly one product-level
        # movement (variant NULL, stock_after = new aggregate).
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 12},
                {"name": "Large", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 16)
        movements = list(StockMovement.objects.filter(product=self.product))
        self.assertEqual(len(movements), 1)
        movement = movements[0]
        self.assertIsNone(movement.variant_id)
        self.assertEqual(movement.delta, 2)
        self.assertEqual(movement.stock_after, 16)
        self.assertEqual(movement.reason, "correction")
        self.assertEqual(movement.note, "catalogue variant replacement")
        self.assertIsNone(movement.order_id)
        self.assertEqual(movement.created_by.username, "staff")

    def test_aggregate_redistribution_keeps_prefixed_product_level_shape(self):
        # A 10->8, B 4->10: total 14 -> 18, one product-level +4 movement.
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 8},
                {"name": "Large", "price": "10.00", "stock": 10},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        movements = list(StockMovement.objects.filter(product=self.product))
        self.assertEqual(len(movements), 1)
        self.assertIsNone(movements[0].variant_id)
        self.assertEqual(movements[0].delta, 4)
        self.assertEqual(movements[0].stock_after, 18)

    def test_noop_patch_ledgers_nothing(self):
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 10},
                {"name": "Large", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 0)

        # Price-only edit (stock omitted = unchanged) also ledgers nothing.
        res = self._patch(
            [
                {"name": "Default", "price": "11.00"},
                {"name": "Large", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 0)
        self.variant_a.refresh_from_db()
        self.assertEqual(self.variant_a.stock, 10)
        self.assertEqual(self.variant_a.price, Decimal("11.00"))

    def test_single_aggregate_change_ledgers_one_movement(self):
        # Only Default moves (10->6); aggregate 14 -> 10 keeps the pre-fix
        # single product-level movement of -4.
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 6},
                {"name": "Large", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        movements = list(StockMovement.objects.filter(product=self.product))
        self.assertEqual(len(movements), 1)
        self.assertEqual(movements[0].delta, -4)
        self.assertEqual(movements[0].stock_after, 10)

    def test_unchanged_third_variant_writes_nothing(self):
        variant_c = self.make_variant(
            product=self.product, name="Small", price="10.00", stock=6
        )
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 6},
                {"name": "Large", "price": "10.00", "stock": 8},
                {"name": "Small", "price": "10.00", "stock": 6},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(StockMovement.objects.filter(product=self.product).count(), 2)
        self.assertEqual(
            StockMovement.objects.filter(
                product=self.product, variant=variant_c
            ).count(),
            0,
        )
        variant_c.refresh_from_db()
        self.assertEqual(variant_c.stock, 6)

    def test_constant_total_with_new_variant_ledgers_new_variant(self):
        # A 10->6 funds new C at 4; B unchanged at 4. Total stays 14.
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 6},
                {"name": "Large", "price": "10.00", "stock": 4},
                {"name": "Small", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 14)
        by_variant = self._movements_by_variant()
        self.assertEqual(set(by_variant), {"Default", "Small"})
        self.assertEqual(by_variant["Default"].delta, -4)
        self.assertEqual(by_variant["Default"].stock_after, 6)
        self.assertEqual(by_variant["Small"].delta, 4)
        self.assertEqual(by_variant["Small"].stock_after, 4)
        self.assertEqual(
            by_variant["Small"].variant_id,
            self.product.variants.get(name="Small").id,
        )

    def test_constant_total_drop_and_new_ledgers_both_sides(self):
        # B (4) dropped, C (4) added; A unchanged. Total stays 14. The
        # dropped row is retired (never deleted) once its movement exists.
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 10},
                {"name": "Small", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 14)
        by_variant = self._movements_by_variant()
        self.assertEqual(set(by_variant), {"Large", "Small"})
        self.assertEqual(by_variant["Large"].variant_id, self.variant_b.id)
        self.assertEqual(by_variant["Large"].delta, -4)
        self.assertEqual(by_variant["Large"].stock_after, 0)
        self.assertEqual(by_variant["Small"].delta, 4)
        self.assertEqual(by_variant["Small"].stock_after, 4)
        self.variant_b.refresh_from_db()
        self.assertIs(self.variant_b.is_active, False)
        self.assertEqual(self.variant_b.stock, 4)

    def test_retired_to_active_swap_at_constant_total_ledgers_both(self):
        # A active 6 -> inactive (stock still 6); B retired 6 -> active.
        self.variant_a.stock = 6
        self.variant_a.save(update_fields=["stock"])
        self.variant_b.stock = 6
        self.variant_b.is_active = False
        self.variant_b.save(update_fields=["stock", "is_active"])
        res = self._patch(
            [
                {
                    "name": "Default",
                    "price": "10.00",
                    "stock": 6,
                    "is_active": False,
                },
                {"name": "Large", "price": "10.00", "stock": 6, "is_active": True},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 6)
        by_variant = self._movements_by_variant()
        self.assertEqual(set(by_variant), {"Default", "Large"})
        self.assertEqual(by_variant["Default"].delta, -6)
        self.assertEqual(by_variant["Default"].stock_after, 0)
        self.assertEqual(by_variant["Large"].delta, 6)
        self.assertEqual(by_variant["Large"].stock_after, 6)

    def test_retired_retained_without_flag_stays_out_of_active_total(self):
        # Devin pin (PR220): Retired (inactive, 4) retained by name with no
        # is_active flag must not count toward the sellable total. A 10->6,
        # B 4->8 is constant-total at 14, so per-variant movements only.
        retired = self.make_variant(
            product=self.product,
            name="Retired",
            price="10.00",
            stock=4,
            is_active=False,
        )
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 6},
                {"name": "Large", "price": "10.00", "stock": 8},
                {"name": "Retired", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 14)
        by_variant = self._movements_by_variant()
        self.assertEqual(set(by_variant), {"Default", "Large"})
        self.assertEqual(by_variant["Default"].delta, -4)
        self.assertEqual(by_variant["Large"].delta, 4)
        self.assertEqual(
            StockMovement.objects.filter(product=self.product, variant=retired).count(),
            0,
        )
        retired.refresh_from_db()
        self.assertIs(retired.is_active, False)

    def test_retired_retained_without_flag_aggregate_decrease_stays_product_level(
        self,
    ):
        # Same retained-retired shape, but the true total falls 14 -> 10:
        # the pre-fix product-level -4 movement (stock_after=10) applies.
        retired = self.make_variant(
            product=self.product,
            name="Retired",
            price="10.00",
            stock=4,
            is_active=False,
        )
        res = self._patch(
            [
                {"name": "Default", "price": "10.00", "stock": 6},
                {"name": "Large", "price": "10.00", "stock": 4},
                {"name": "Retired", "price": "10.00", "stock": 4},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["stock"], 10)
        movements = list(StockMovement.objects.filter(product=self.product))
        self.assertEqual(len(movements), 1)
        self.assertIsNone(movements[0].variant_id)
        self.assertEqual(movements[0].delta, -4)
        self.assertEqual(movements[0].stock_after, 10)
        retired.refresh_from_db()
        self.assertIs(retired.is_active, False)

    def test_direct_replace_without_authenticated_actor_records_no_creator(self):
        from products.serializers import _ProductWriteSerializer

        serializer = _ProductWriteSerializer(
            context={"request": SimpleNamespace(user=SimpleNamespace())}
        )
        serializer._replace_variants(
            self.product,
            [
                {"name": "Default", "price": Decimal("10.00"), "stock": 6},
                {"name": "Large", "price": Decimal("10.00"), "stock": 8},
            ],
        )
        movements = list(StockMovement.objects.filter(product=self.product))
        self.assertEqual(len(movements), 2)
        for movement in movements:
            self.assertIsNone(movement.created_by)
            self.assertEqual(movement.reason, "correction")


@tag("products")
class LegacyNoVariantRedistributionTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")
        self.bare = Product.objects.create(
            name="Legacy Bare",
            description="No variant rows.",
            price=Decimal("10.00"),
            size=50,
            stock=7,
            category="Floral",
        )

    def test_legacy_stock_edit_and_first_variant_match_base(self):
        # Stock is read-only on update; the legacy column does not move and
        # no movement is ledgered (base behaviour, unchanged).
        res = self.client.patch(
            f"/api/v1/store/products/{self.bare.slug}/", {"stock": 9}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.bare.refresh_from_db()
        self.assertEqual(self.bare.stock, 7)
        self.assertEqual(self.bare.variants.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)

        # First variant at the same quantity is a migration, not a restock.
        res = self.client.patch(
            f"/api/v1/store/products/{self.bare.slug}/",
            {"variants": [{"name": "Default", "price": "10.00", "stock": 7}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.bare.variants.get().stock, 7)
        self.assertEqual(StockMovement.objects.count(), 0)

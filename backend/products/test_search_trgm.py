import unittest
from decimal import Decimal

from django.db import connection
from django.test import override_settings, tag

from common.testing import ApiTestCase
from products.models import Product

PG_ONLY = unittest.skipUnless(
    connection.vendor == "postgresql", "pg_trgm proof (PostgreSQL only)"
)
SQLITE_ONLY = unittest.skipIf(
    connection.vendor == "postgresql", "SQLite icontains fallback proof"
)


@tag("products")
class CatalogueSearchTrgmTests(ApiTestCase):
    def setUp(self):
        self.p_rose = self.make_product(
            name="Rose Water",
            category="Floral",
            price="100.00",
            stock=10,
            description="Fresh petals.",
            size=50,
        )
        # Variant stock 0 with a stocked legacy column: sellable follows the
        # variant rows once they exist, so this product is out of stock.
        self.p_oud = self.make_product(
            name="Oud Royale",
            category="Oriental",
            price="200.00",
            stock=10,
            description="Smoky oud with saffron.",
            size=100,
        )
        self.p_oud.variants.update(stock=0)
        self.p_jasmine = self.make_product(
            name="Jasmine Mist",
            category="Floral",
            price="300.00",
            stock=5,
            description="A rose and jasmine blend.",
            size=50,
        )
        # Only Rose carries a sized variant (30), distinct from product size.
        self.p_rose.variants.update(size_value=Decimal("30.00"))
        # Variant-less legacy row: still lists, but has no variant price,
        # stock or size (strict variant authority, no legacy fallback).
        self.p_legacy = Product.objects.create(
            name="Legacy Musk",
            description="Deep resinous musk.",
            price=Decimal("50.00"),
            size=75,
            stock=7,
            category="Woody",
        )

    def _ids(self, params):
        res = self.client.get("/api/v1/store/products/", params)
        self.assertEqual(res.status_code, 200, res.data)
        return res, [row["id"] for row in res.data["results"]]

    # -- PostgreSQL trigram behaviour -------------------------------------

    @PG_ONLY
    def test_trigram_indexes_exist_on_the_searched_columns(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename IN ('products_products', 'products_productvariant')"
            )
            found = {row[0] for row in cursor.fetchall()}
        self.assertTrue(
            {
                "products_name_trgm_idx",
                "products_description_trgm_idx",
                "products_category_trgm_idx",
                "products_variant_sku_trgm_idx",
            }
            <= found
        )

    @PG_ONLY
    def test_typo_query_surfaces_intended_product_first(self):
        _res, ids = self._ids({"search": "Rose Watr"})
        self.assertEqual(ids, [self.p_rose.id])

    @PG_ONLY
    def test_search_ranks_by_similarity_with_pk_tiebreaker(self):
        _res, ids = self._ids({"search": "rose"})
        self.assertEqual(ids, [self.p_rose.id, self.p_jasmine.id])

    @PG_ONLY
    def test_ordering_relevance_maps_to_similarity_ranking(self):
        _res, ids = self._ids({"search": "rose", "ordering": "relevance"})
        self.assertEqual(ids, [self.p_rose.id, self.p_jasmine.id])

    @PG_ONLY
    def test_explicit_ordering_still_wins_over_relevance(self):
        _res, ids = self._ids({"search": "rose", "ordering": "-price"})
        self.assertEqual(ids, [self.p_jasmine.id, self.p_rose.id])
        # Chronological is reachable explicitly during search (newest first).
        _res, ids = self._ids({"search": "rose", "ordering": "-created_at"})
        self.assertEqual(ids, [self.p_jasmine.id, self.p_rose.id])

    @PG_ONLY
    @override_settings(PRODUCTS_PAGE_SIZE=1)
    def test_relevance_ties_are_stable_across_pages(self):
        # task: PR210-delta1 — equal-relevance twins inserted pk-descending,
        # each fanned out over variants with refreshed stats. The fanout
        # flips aggregation to HashAggregate; under GroupAggregate the
        # GROUP BY (relevance, id) sort incidentally supplies pk-asc, so a
        # dropped or flipped (-id) tiebreaker would pass unnoticed. Here
        # only the explicit pk tiebreaker yields pk-asc pages.
        base = Product.objects.order_by("-id").values_list("id", flat=True).first() or 0
        for pk in range(base + 8, base, -1):
            twin = self.make_product(
                id=pk,
                name="Twin Amber",
                category="Woody",
                price="150.00",
                stock=3,
                description="Warm amber resin.",
            )
            for i in range(5):
                self.make_variant(
                    product=twin,
                    name=f"Spare {i}",
                    sku=f"TWIN-{pk}-{i}",
                    price="150.00",
                    stock=1,
                )
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE products_products")
            cursor.execute("ANALYZE products_productvariant")
        seen = []
        for page in range(1, 9):
            _res, ids = self._ids({"search": "Twin Amber", "page": page})
            seen += ids
        self.assertEqual(seen, list(range(base + 1, base + 9)))

    @PG_ONLY
    def test_description_words_match_exactly_but_not_mistyped(self):
        _res, ids = self._ids({"search": "saffron"})
        self.assertEqual(ids, [self.p_oud.id])
        _res, ids = self._ids({"search": "safron"})
        self.assertEqual(ids, [])

    @PG_ONLY
    def test_description_does_not_order_equal_name_and_category(self):
        twins = [
            self.make_product(
                name="Twin Cedar",
                category="Woody",
                price="150.00",
                stock=3,
                description=description,
            ).id
            for description in ("Plain.", "Twin Cedar")
        ]
        _res, ids = self._ids({"search": "Twin Cedar"})
        self.assertEqual(ids, twins)

    # -- SQLite fallback ----------------------------------------------------

    @SQLITE_ONLY
    def test_sqlite_search_keeps_icontains_semantics(self):
        _res, ids = self._ids({"search": "Rose Watr"})
        self.assertEqual(ids, [])
        _res, ids = self._ids({"search": "Rose Water"})
        self.assertEqual(ids, [self.p_rose.id])

    # -- Additive filters (both engines) ------------------------------------

    def test_in_stock_true_uses_the_sellable_definition(self):
        _res, ids = self._ids({"in_stock": "true"})
        # Newest-first default: jasmine, rose. Oud is out (its only variant
        # is at 0) and variant-less legacy has no sellable stock.
        self.assertEqual(ids, [self.p_jasmine.id, self.p_rose.id])
        _res, ids = self._ids({"in_stock": "false"})
        self.assertEqual(
            set(ids),
            {self.p_rose.id, self.p_oud.id, self.p_jasmine.id, self.p_legacy.id},
        )

    def test_in_stock_ignores_inactive_variant_stock(self):
        # Oud's only ACTIVE variant is at 0; stocked but retired rows must
        # not make it sellable (sellable sums active variants only).
        self.make_variant(
            product=self.p_oud,
            name="Retired",
            sku="OUD-RET",
            price="190.00",
            stock=9,
            is_active=False,
        )
        _res, ids = self._ids({"in_stock": "true"})
        self.assertEqual(ids, [self.p_jasmine.id, self.p_rose.id])
        # Without the filter (or with in_stock=false) Oud is still listed:
        # it has an active variant, it is merely out of stock.
        for params in ({}, {"in_stock": "false"}):
            with self.subTest(params=params):
                _res, ids = self._ids(params)
                self.assertEqual(
                    ids,
                    [
                        self.p_legacy.id,
                        self.p_jasmine.id,
                        self.p_oud.id,
                        self.p_rose.id,
                    ],
                )

    def test_in_stock_includes_sellable_one(self):
        # Boundary: sellable EXACTLY 1 (active variant stock=1) is in stock
        # — a `> 1` filter would wrongly drop it, while Oud at sellable 0
        # and the variant-less legacy row stay excluded.
        p_one = self.make_product(
            name="Solo Amber",
            category="Woody",
            price="120.00",
            stock=10,
            description="A single amber vial.",
            size=50,
        )
        p_one.variants.update(stock=1)
        _res, ids = self._ids({"in_stock": "true"})
        self.assertEqual(
            ids,
            [p_one.id, self.p_jasmine.id, self.p_rose.id],
        )

    def test_size_matches_active_variant_size_only(self):
        # Only active variant size_value is the size authority; Product.size
        # (legacy column) is not a catalogue filter input any more.
        _res, ids = self._ids({"size": "75"})
        self.assertEqual(ids, [])
        _res, ids = self._ids({"size": "30"})
        self.assertEqual(ids, [self.p_rose.id])
        _res, ids = self._ids({"size": "50"})
        self.assertEqual(ids, [])
        _res, ids = self._ids({"size": "999"})
        self.assertEqual(ids, [])
        # Boundary values are valid sizes that simply match nothing.
        for raw in ("0", "9223372036854775807"):
            with self.subTest(size=raw):
                _res, ids = self._ids({"size": raw})
                self.assertEqual(ids, [])

    def test_size_ignores_inactive_variants(self):
        self.make_variant(
            product=self.p_jasmine,
            name="Retired",
            sku="RET-99",
            price="10.00",
            stock=4,
            is_active=False,
            size_value=Decimal("99.00"),
        )
        _res, ids = self._ids({"size": "99"})
        self.assertEqual(ids, [])
        res, _ids = self._ids({"facets": "1"})
        self.assertEqual(res.data["facets"]["sizes"], [30])

    def test_invalid_size_is_a_400_naming_the_field(self):
        # task: PR210-delta1 — the field is named in the envelope details.
        for raw in ("abc", "50.5", "-1", "99999999999999999999", "NaN", "Infinity"):
            with self.subTest(size=raw):
                res = self.client.get("/api/v1/store/products/", {"size": raw})
                self.assertEqual(res.status_code, 400, res.data)
                self.assertIn("size", res.data["details"])

    def test_invalid_size_error_body_is_the_drf_contract(self):
        # task: PR210-delta1 — the DRF-standard list detail, byte-for-byte
        # inside the common.errors envelope (a string detail bypassed the
        # envelope entirely): unparseable and fractional share one body.
        for raw in ("abc", "30.5"):
            with self.subTest(size=raw):
                res = self.client.get("/api/v1/store/products/", {"size": raw})
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(
                    res.content,
                    b'{"error":"Validation failed.","code":"validation_error",'
                    b'"details":{"size":["must be a whole number"]}}',
                )
                self.assertEqual(
                    list(res.data["details"]["size"]), ["must be a whole number"]
                )

    # -- Facets ---------------------------------------------------------------

    def test_facets_literal_over_the_filtered_queryset(self):
        res, ids = self._ids({"facets": "1"})
        self.assertEqual(res.data["count"], 4)
        self.assertEqual(
            res.data["facets"],
            {
                "categories": [
                    {"value": "Floral", "count": 2},
                    {"value": "Oriental", "count": 1},
                    {"value": "Woody", "count": 1},
                ],
                "price_bounds": {"min": "100.00", "max": "300.00"},
                "sizes": [30],
            },
        )
        self.assertEqual(len(ids), 4)

    def test_facets_follow_filters_and_precede_pagination(self):
        with override_settings(PRODUCTS_PAGE_SIZE=1):
            res, ids = self._ids(
                {"facets": "1", "category": "floral", "in_stock": "true", "page": 1}
            )
        self.assertEqual(len(ids), 1)
        self.assertEqual(
            res.data["facets"],
            {
                "categories": [{"value": "Floral", "count": 2}],
                "price_bounds": {"min": "100.00", "max": "300.00"},
                "sizes": [30],
            },
        )

    def test_facets_category_counts_products_not_variant_rows(self):
        # A second active variant and a retired one must not inflate the
        # Floral bucket: facets count products, not joined variant rows.
        self.make_variant(
            product=self.p_rose,
            name="Travel",
            sku="ROSE-TRAVEL",
            price="80.00",
            stock=2,
            size_value=Decimal("30.00"),
        )
        self.make_variant(
            product=self.p_rose,
            name="Retired",
            sku="ROSE-RET",
            price="60.00",
            stock=9,
            is_active=False,
        )
        res, _ids = self._ids({"facets": "1"})
        self.assertEqual(
            res.data["facets"]["categories"],
            [
                {"value": "Floral", "count": 2},
                {"value": "Oriental", "count": 1},
                {"value": "Woody", "count": 1},
            ],
        )

    def test_facets_empty_and_absent_shapes(self):
        res = self.client.get("/api/v1/store/products/", {"category": "NoSuch"})
        self.assertNotIn("facets", res.data)
        res, ids = self._ids({"facets": "1", "category": "NoSuch"})
        self.assertEqual(ids, [])
        self.assertEqual(
            res.data["facets"],
            {
                "categories": [],
                "price_bounds": {"min": None, "max": None},
                "sizes": [],
            },
        )

    # -- Pre-existing params stay compatible ----------------------------------

    def test_existing_filters_and_ordering_regressions(self):
        # The variant-less row has no price, so it is last both ways.
        _res, ids = self._ids({"ordering": "price"})
        self.assertEqual(
            ids,
            [self.p_rose.id, self.p_oud.id, self.p_jasmine.id, self.p_legacy.id],
        )
        _res, ids = self._ids({"ordering": "-price"})
        self.assertEqual(
            ids,
            [self.p_jasmine.id, self.p_oud.id, self.p_rose.id, self.p_legacy.id],
        )
        _res, ids = self._ids({"category": "floral", "min_price": "150"})
        self.assertEqual(ids, [self.p_jasmine.id])
        _res, ids = self._ids({"search": "rose"})
        self.assertEqual(set(ids), {self.p_rose.id, self.p_jasmine.id})

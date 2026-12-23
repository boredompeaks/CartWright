"""Catalogue search: the result set, its wildcard handling and its plan."""

import io
import statistics
import unittest
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.models import Exists, OuterRef, Q
from django.test import SimpleTestCase, tag

from common.testing import ApiTestCase
from products.management.commands.catalogue_bench import _product_scans
from products.models import Product, ProductVariant
from products.views import _apply_search, _catalogue_queryset, _facets_for

IS_PG = connection.vendor == "postgresql"
PG_ONLY = unittest.skipUnless(IS_PG, "EXPLAIN index proof (PostgreSQL only)")


def _or_predicate(queryset, search):
    """The single-OR ``icontains`` form, frozen as the equivalence reference."""
    sku = Q(sku__icontains=search)
    match = (
        Q(name__icontains=search)
        | Q(description__icontains=search)
        | Q(category__icontains=search)
    )
    if IS_PG:
        sku |= Q(sku__trigram_similar=search)
        match |= (
            Q(name__trigram_similar=search)
            | Q(description__trigram_word_similar=search)
            | Q(category__trigram_similar=search)
        )
    variants = ProductVariant.objects.filter(product=OuterRef("pk"), is_active=True)
    return queryset.filter(match | Exists(variants.filter(sku)))


@tag("products")
class SubstringLookupSqlTests(SimpleTestCase):
    def test_other_engines_compile_to_an_escaped_like(self):
        sqlite = DatabaseWrapper({"NAME": ":memory:"}, "compile_only")
        query = Product.objects.filter(name__substring="a%b_c\\d").query
        (lookup,) = query.where.children
        sql, params = query.get_compiler(connection=sqlite).compile(lookup)
        self.assertEqual(sql, '"products_products"."name" LIKE %s ESCAPE \'\\\'')
        self.assertEqual(list(params), ["%a\\%b\\_c\\\\d%"])


@tag("bench")
class BenchScanSummaryTests(SimpleTestCase):
    def test_keeps_only_product_table_scan_nodes(self):
        plan = [
            "Nested Loop  (cost=0.00..1.00 rows=1 width=8)",
            "  ->  Seq Scan on products_products  (cost=0.00..1.00 rows=1)",
            "  ->  Bitmap Index Scan on products_variant_sku_trgm_idx  (cost=0.00)",
            "  ->  Seq Scan on orders_order  (cost=0.00..1.00 rows=1)",
        ]
        self.assertEqual(
            _product_scans(plan),
            [
                "Bitmap Index Scan on products_variant_sku_trgm_idx",
                "Seq Scan on products_products",
            ],
        )


@tag("products")
class CatalogueSearchMatchTests(ApiTestCase):
    def setUp(self):
        rows = (
            ("percent", "Pure 100% Oil", "Plain."),
            ("hundred", "Pure 1000 Oil", "Plain."),
            ("underscore", "Lot a_b", "Plain."),
            ("letter", "Lot axb", "Plain."),
            ("backslash", "Path c\\d", "Plain."),
            ("accent", "ÉCLAT Noir", "Plain."),
            ("body", "Quartz", "Hints of VETIVER."),
        )
        self.ids = {
            key: self.make_product(name=name, description=text, category="Woody").pk
            for key, name, text in rows
        }
        for key, sku, active in (
            ("body", "ZX-LIVE-1", True),
            ("body", "ZX-LIVE-2", True),
            ("letter", "ZX-GONE-9", False),
        ):
            self.make_variant(
                product=Product.objects.get(pk=self.ids[key]),
                name=sku,
                sku=sku,
                price="10.00",
                is_active=active,
            )

    def _found(self, search):
        queryset = _apply_search(_catalogue_queryset(), search)
        return list(queryset.order_by("pk").values_list("pk", flat=True))

    def _expect(self, *keys):
        return sorted(self.ids[key] for key in keys)

    def test_wildcards_in_the_term_are_literal(self):
        for term, keys in (
            ("0%", ("percent",)),
            ("a_b", ("underscore",)),
            ("c\\d", ("backslash",)),
            ("%", ("percent",)),
            ("_", ("underscore",)),
            ("\\", ("backslash",)),
        ):
            with self.subTest(term=term):
                self.assertEqual(self._found(term), self._expect(*keys))

    def test_case_insensitive_over_each_column_and_active_skus(self):
        for term, keys in (
            ("vetiver", ("body",)),
            ("zx-live", ("body",)),
            ("ZX-GONE-9", ()),
            ("qqqqqq", ()),
        ):
            with self.subTest(term=term):
                self.assertEqual(self._found(term), self._expect(*keys))

    @PG_ONLY
    def test_non_ascii_folding(self):
        self.assertEqual(self._found("éclat"), self._expect("accent"))

    def test_same_rows_as_the_single_or_predicate(self):
        for term in (
            "pure",
            "PURE 100",
            "lot",
            "oil",
            "o",
            "zx",
            "ZX-LIVE-2",
            "ZX-GONE-9",
            "woody",
            "Wody",
            "vetivr",
            "Quarz",
            "éclat",
            "ÉCLAT",
            "%",
            "_",
            "\\",
            "plain.",
            "nothing here",
        ):
            with self.subTest(term=term):
                reference = _or_predicate(_catalogue_queryset(), term)
                self.assertEqual(
                    self._found(term),
                    list(reference.order_by("pk").values_list("pk", flat=True)),
                )

    def test_facets_query_count(self):
        queryset = _apply_search(_catalogue_queryset(), "pure")
        with self.assertNumQueries(5):
            facets = _facets_for(queryset)
        self.assertEqual(facets["categories"], [{"value": "Woody", "count": 2}])


@tag("products")
@PG_ONLY
class CatalogueSearchPlanTests(ApiTestCase):
    def setUp(self):
        products = Product.objects.bulk_create(
            [
                Product(
                    name=f"Item {n}",
                    slug=f"item-{n}",
                    description="A long plain description of an ordinary item. " * 4,
                    price=Decimal("10.00"),
                    size=50,
                    category="Woody",
                )
                for n in range(10000)
            ],
            batch_size=1000,
        )
        ProductVariant.objects.bulk_create(
            [
                ProductVariant(product=product, name="One", sku=f"{product.pk:012d}")
                for product in products
            ],
            batch_size=1000,
        )
        with connection.cursor() as cursor:
            # Fresh rows sit in the GIN pending list, which inflates index cost.
            for column in ("name", "description", "category", "variant_sku"):
                cursor.execute(
                    f"SELECT gin_clean_pending_list('products_{column}_trgm_idx')"
                )
            cursor.execute("ANALYZE products_products")
            cursor.execute("ANALYZE products_productvariant")

    def test_selective_term_is_served_by_the_trigram_indexes(self):
        plan = _apply_search(Product.objects.all(), "zzqxv").explain()
        for column in ("name", "description", "category", "variant_sku"):
            self.assertIn(f"products_{column}_trgm_idx", plan, plan)
        self.assertNotIn("Seq Scan on products_", plan, plan)


@tag("bench")
@PG_ONLY
class CatalogueSearchBenchTests(ApiTestCase):
    def _report(self, variants, **options):
        output = io.StringIO()
        call_command(
            "catalogue_bench",
            "--search",
            products=20,
            variants_per_product=variants,
            stdout=output,
            **options,
        )
        return output.getvalue()

    def test_sku_case_is_measured_for_page_and_facets(self):
        with patch.object(statistics, "median", return_value=2.0):
            report = self._report(2)
        for part, queries, ms in (("page", 2, "4.00"), ("facets", 5, "10.00")):
            with self.subTest(part=part):
                self.assertRegex(
                    report,
                    rf"search_case sku term='[0-9A-F]{{12}}' part={part} "
                    rf"count=1 queries={queries} ms={ms} ",
                )

    def test_plans_rank_by_the_term_one_node_per_line(self):
        report = self._report(2, plans=True)
        self.assertRegex(report, r"Sort Key: .*similarity\(.*'rose'")
        self.assertIn("\nExecution Time: ", report)

    def test_sku_case_is_skipped_without_an_active_sku(self):
        report = self._report(0)
        self.assertIn("search_case sku skipped: no active SKU", report)
        self.assertIn("search_case one_char term='q'", report)

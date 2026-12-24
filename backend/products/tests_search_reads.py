"""Catalogue search: the result set, its wildcard handling and its plan."""

import io
import statistics
import unittest
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.db import DataError, connection
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.models import Exists, OuterRef, Q
from django.test import SimpleTestCase, tag
from django.test.utils import CaptureQueriesContext

from common.errors import error_envelope_exception_handler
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
        match |= Q(name__trigram_similar=search) | Q(category__trigram_similar=search)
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

    @PG_ONLY
    def test_mistyped_sku_finds_its_product(self):
        self.make_variant(
            product=Product.objects.get(pk=self.ids["accent"]),
            name="Numbered",
            sku="QKV7-NERO-5083",
            price="10.00",
        )
        self.assertEqual(self._found("QKV7-NERO-5038"), self._expect("accent"))

    def test_description_matches_a_fragment_inside_a_word(self):
        self.ids["blend"] = self.make_product(
            name="Plume",
            description="A patchoulivetiverblend accord.",
            category="Woody",
        ).pk
        self.assertEqual(self._found("ulivet"), self._expect("blend"))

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
            "a",
            "of",
            "ro",
            "%%",
            "a_",
            ".",
            "--- !",
            "1",
            "10",
            "é",
            "pure 1000 oil",
            "lot axb",
        ):
            with self.subTest(term=term):
                reference = _or_predicate(_catalogue_queryset(), term)
                self.assertEqual(
                    self._found(term),
                    list(reference.order_by("pk").values_list("pk", flat=True)),
                )

    @PG_ONLY
    def test_one_and_two_letter_words_skip_the_fuzzy_operators(self):
        for term, fuzzy in (
            ("a", False),
            ("of", False),
            (".", False),
            ("--- !", False),
            ("oil", True),
            ("a.", True),
            ("m²", True),
            ("é", True),
        ):
            with self.subTest(term=term):
                with CaptureQueriesContext(connection) as ran:
                    list(_apply_search(_catalogue_queryset(), term))
                sql = " ".join(query["sql"] for query in ran)
                self.assertEqual('"name" % ' in sql, fuzzy, sql)
                self.assertEqual(len(ran), 2 if fuzzy else 1, sql)

    @PG_ONLY
    def test_one_mistyped_word_of_a_long_name_still_matches(self):
        pk = self.make_product(
            name="Midnight Vanilla Eau de Parfum",
            category="Woody",
            description="Plain.",
        ).pk
        self.assertEqual(self._found("vanila"), [pk])

    def _fallback_products(self):
        return [
            self.make_product(
                name=name, category="Woody", description="Plain.", price=price
            ).pk
            for name, price in (
                ("Midnight Vanilla Eau de Parfum", "20.00"),
                ("Musk", "30.00"),
                ("Must Have Evening Cologne", "40.00"),
            )
        ]

    def _search(self, term, **params):
        response = self.client.get(
            "/api/v1/store/products/", {"search": term, "facets": "1", **params}
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.data

    @PG_ONLY
    def test_a_word_with_matches_does_not_pull_in_similar_words(self):
        _vanilla, musk, _must = self._fallback_products()
        self.assertEqual(self._found("musk"), [musk])

    @PG_ONLY
    def test_filters_do_not_turn_a_correct_word_into_the_fallback(self):
        self._fallback_products()
        self.assertEqual(self._search("musk", min_price="35")["count"], 0)

    @PG_ONLY
    def test_a_match_the_shopper_cannot_see_does_not_stop_the_fallback(self):
        vanilla, *_ = self._fallback_products()
        self.make_product(name="Vanila", category="Woody", is_active=False)
        self.assertEqual(self._found("vanila"), [vanilla])

    @PG_ONLY
    def test_page_count_and_facets_agree_in_the_fallback(self):
        vanilla, *_ = self._fallback_products()
        data = self._search("vanila")
        self.assertEqual([row["id"] for row in data["results"]], [vanilla])
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["facets"]["categories"], [{"value": "Woody", "count": 1}])

    @PG_ONLY
    def test_the_fallback_query_runs_only_without_a_match(self):
        self._fallback_products()
        for term, fallback in (("musk", False), ("vanila", True)):
            with self.subTest(term=term), CaptureQueriesContext(connection) as ran:
                list(_apply_search(_catalogue_queryset(), term))
            # The existence check and the page; the word match replaces the
            # union only in the fallback.
            self.assertEqual(len(ran), 2)
            self.assertEqual("%>" in ran[-1]["sql"], fallback, ran[-1]["sql"])

    @PG_ONLY
    def test_short_terms_with_characters_trigrams_drop_still_match(self):
        for name, term in (("M", "m²"), ("X", "x³"), ("1", "1¼"), ("5", "5½")):
            pk = self.make_product(name=name, category="Woody").pk
            with self.subTest(term=term):
                self.assertEqual(self._found(term), [pk])

    def test_facets_query_count(self):
        queryset = _apply_search(_catalogue_queryset(), "pure")
        with self.assertNumQueries(5):
            facets = _facets_for(queryset)
        self.assertEqual(facets["categories"], [{"value": "Woody", "count": 2}])


@tag("products")
class CatalogueSearchLengthTests(ApiTestCase):
    url = "/api/v1/store/products/"

    def _get(self, search, **params):
        return self.client.get(self.url, {"search": search, **params})

    def test_term_at_the_cap_is_searched(self):
        name = "n" * 100
        pk = self.make_product(name=name).pk
        response = self._get(name)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([row["id"] for row in response.data["results"]], [pk])

    def test_term_over_the_cap_is_refused_before_any_query(self):
        for params in ({}, {"facets": "1"}):
            with self.subTest(params=params), self.assertNumQueries(0):
                response = self._get("n" * 101, **params)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json(),
                {
                    "error": "Validation failed.",
                    "code": "validation_error",
                    "details": {"search": ["must be at most 100 characters"]},
                },
            )

    def test_cap_counts_characters_not_bytes(self):
        for character in ("é", "क", "🌹"):
            with self.subTest(character=character):
                self.assertEqual(self._get(character * 100).status_code, 200)
                self.assertEqual(self._get(character * 101).status_code, 400)


@tag("products")
class CatalogueTextParamTests(ApiTestCase):
    def test_a_null_byte_is_refused_before_any_query(self):
        for name in ("search", "category"):
            with self.subTest(name=name), self.assertNumQueries(0):
                response = self.client.get(
                    "/api/v1/store/products/", {name: "ro\x00se"}
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json()["details"],
                {name: ["must not contain null characters"]},
            )

    def test_any_other_data_error_stays_a_server_error(self):
        error = DataError("value too long for type character varying(3)")
        self.assertIsNone(error_envelope_exception_handler(error, {}))

    @PG_ONLY
    def test_a_null_byte_the_driver_refuses_is_a_400_elsewhere(self):
        for path, body in (
            ("account/login/", {"username": "a\x00b", "password": "x"}),
            ("account/forgot-username/", {"email": "a\x00b@example.com"}),
            ("account/password-reset/", {"email": "a\x00b@example.com"}),
        ):
            with self.subTest(path=path):
                response = self.client.post(f"/api/v1/{path}", body, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(
                    response.json(),
                    {
                        "error": "Text fields cannot contain null characters.",
                        "code": "validation_error",
                        "details": {},
                    },
                )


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

    def test_a_common_word_in_long_descriptions_is_served_by_the_indexes(self):
        long_text = "Top notes open bright then settle into a warm base on skin. " * 10
        Product.objects.update(description=long_text)
        Product.objects.filter(name__endswith="7").update(
            description=long_text + "sandalwood"
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT gin_clean_pending_list('products_description_trgm_idx')"
            )
            cursor.execute("ANALYZE products_products")
        plan = _apply_search(Product.objects.all(), "sandalwood").explain()
        # The aliased scans are the search's own; the outer join may scan.
        self.assertNotIn('Seq Scan on products_products "U', plan, plan)

    def test_selective_term_is_served_by_the_trigram_indexes(self):
        # A term with a match: without one the search is the name fallback.
        Product.objects.filter(name="Item 5").update(description="zzqxv")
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

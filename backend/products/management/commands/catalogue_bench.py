"""Measure the catalogue query's variant tuple reads on a seeded dataset.

The pre-#354 shape is reproduced here as a frozen reference so one run prints
before and after on the same rows: the legacy queryset is the exact expression
the base commit shipped, and ``_catalogue_queryset`` is the current one.

Run on a scratch PostgreSQL database (it seeds only when the product table is
empty)::

    manage.py catalogue_bench --products 10000 --variants-per-product 2

Each line reports the request's SQL query count plus the variant rows its
PostgreSQL plan actually reads (all scan nodes, and the seq-scan subset).
``--search`` adds ``search_case`` lines: the median execution time and
product-table scan nodes of each search shape, with ``--plans`` the full plans.
``products/test_catalogue_bench.py`` runs this in CI and pins the result.
"""

import hashlib
import statistics
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import (
    Case,
    Exists,
    F,
    Min,
    OuterRef,
    Prefetch,
    Q,
    When,
)
from django.test.utils import CaptureQueriesContext

from products.models import Product, ProductVariant
from products.views import (
    _apply_search,
    _catalogue_queryset,
    _facets_for,
    _order_by_relevance,
)

PAGE_SIZE = 20
EXPLAIN_RUNS = 5
ADJECTIVES = ("Silver", "Velvet", "Golden", "Quiet", "Wild", "Midnight", "Coastal")
NOUNS = ("Harbor", "Meadow", "Temple", "Orchard", "Voyage", "Lantern", "Canyon")
NOTES = (
    "rose",
    "oud",
    "saffron",
    "jasmine",
    "musk",
    "amber",
    "vanilla",
    "cedar",
    "bergamot",
    "neroli",
    "patchouli",
    "sandalwood",
    "iris",
    "lavender",
    "leather",
    "tobacco",
    "citrus",
    "pepper",
)
RARE_EVERY = 1000
SEARCH_CASES = (
    ("selective", "ambrette"),
    ("common", "rose"),
    ("sku", None),
    ("typo", "ambrete"),
    ("no_match", "zzqxv"),
    ("two_chars", "ro"),
    ("one_char", "q"),
)
CATEGORIES = ("Floral", "Oriental", "Woody", "Fresh", "Gourmand")


def legacy_catalogue_queryset():
    """The pre-#354 catalogue expression, frozen as the measurement reference."""
    variant_rows = ProductVariant.objects.filter(product=OuterRef("pk"))
    active_variant = variant_rows.filter(is_active=True)
    return (
        Product.objects.filter(is_active=True)
        .annotate(_has_variants=Exists(variant_rows))
        .filter(Q(_has_variants=False) | Q(Exists(active_variant)))
        .annotate(
            from_price=Case(
                When(_has_variants=False, then=F("price")),
                default=Min("variants__price", filter=Q(variants__is_active=True)),
            )
        )
    )


def _scan_rows(lines):
    """(all scan rows, seq-scan rows) read from products_productvariant."""
    total = seq = 0
    for line in lines:
        if "products_productvariant" not in line or "actual" not in line:
            continue
        marker = line.split("actual time=")[-1]
        rows = float(marker.split("rows=")[1].split(" ")[0])
        loops = float(marker.split("loops=")[1].split(")")[0])
        total += int(rows * loops)
        if "Seq Scan" in line:
            seq += int(rows * loops)
    return total, seq


def _explain(sql, params):
    with connection.cursor() as cursor:
        cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params or None)
        return [row[0] for row in cursor.fetchall()]


def _bench_sku(product_id, slot):
    return hashlib.sha256(f"{product_id}-{slot}".encode()).hexdigest()[:12].upper()


def _bench_description(index):
    notes = [NOTES[(index * step + step) % len(NOTES)] for step in (1, 5, 7)]
    if index % RARE_EVERY == 0:
        notes.append("ambrette")
    return f"A fragrance with {', '.join(notes)} notes."


def _execution_ms(lines):
    return float(lines[-1].split("Execution Time:")[1].split()[0])


def _product_scans(lines):
    return sorted(
        {
            line.split("->")[-1].split("  (")[0].strip()
            for line in lines
            if "Scan" in line
            and ("products_product" in line or "products_variant" in line)
        }
    )


def _bench_sku_in_db():
    skus = (
        ProductVariant.objects.filter(is_active=True)
        .order_by("id")
        .values_list("sku", flat=True)
    )
    active = skus.count()
    return skus[active // 3] if active else None


class Command(BaseCommand):
    help = "Report catalogue query count and variant rows read, legacy vs current."

    def add_arguments(self, parser):
        parser.add_argument("--products", type=int, default=10000)
        parser.add_argument("--variants-per-product", type=int, default=2)
        parser.add_argument("--search", action="store_true")
        parser.add_argument("--plans", action="store_true")

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("catalogue_bench needs PostgreSQL for EXPLAIN")
        self._seed(options["products"], options["variants_per_product"])
        for shape, queryset in (
            ("legacy", legacy_catalogue_queryset()),
            ("current", _catalogue_queryset()),
        ):
            for request_kind, filtered in (
                ("list", queryset),
                ("search", _apply_search(queryset, "rose")),
            ):
                # Same total order as the view's default branch (search's
                # relevance order is not the cost under test here).
                self._measure(
                    shape, request_kind, filtered.order_by("-created_at", "-id")
                )
        if options["search"]:
            for case, term in SEARCH_CASES:
                term = term or _bench_sku_in_db()
                if term is None:
                    self.stdout.write(f"search_case {case} skipped: no active SKU")
                    continue
                self._measure_search(case, term, options["plans"])

    def _measure_search(self, case, term, show_plans):
        filtered = _apply_search(_catalogue_queryset(), term)
        with CaptureQueriesContext(connection) as page_queries:
            paginator = Paginator(_order_by_relevance(filtered, term), PAGE_SIZE)
            list(paginator.get_page(1).object_list)
        with CaptureQueriesContext(connection) as facet_queries:
            _facets_for(filtered)
        for part, captured in (("page", page_queries), ("facets", facet_queries)):
            total = 0.0
            scans = set()
            plans = []
            for query in captured.captured_queries:
                runs = [_explain(query["sql"], None) for _ in range(EXPLAIN_RUNS)]
                total += statistics.median(_execution_ms(run) for run in runs)
                *_, plan = runs
                scans.update(_product_scans(plan))
                plans.append(plan)
            self.stdout.write(
                f"search_case {case} term={term!r} part={part} "
                f"count={paginator.count} queries={len(captured)} "
                f"ms={total:.2f} scans={sorted(scans)}"
            )
            if show_plans:
                for plan in plans:
                    self.stdout.write("\n".join(plan))

    def _seed(self, products, variants_per_product):
        if Product.objects.exists():
            self.stdout.write(
                f"catalogue_bench: reusing {Product.objects.count()} existing products"
            )
            return
        with transaction.atomic():
            Product.objects.bulk_create(
                [
                    Product(
                        name=(
                            f"{ADJECTIVES[index % len(ADJECTIVES)]} "
                            f"{NOUNS[(index // 7) % len(NOUNS)]} {index}"
                        ),
                        slug=f"bench-product-{index}",
                        description=_bench_description(index),
                        price=Decimal("999.00"),
                        size=50 + (index % 5) * 10,
                        stock=0,
                        category=CATEGORIES[index % len(CATEGORIES)],
                        is_active=True,
                    )
                    for index in range(products)
                ],
                batch_size=1000,
            )
            product_ids = list(
                Product.objects.order_by("id").values_list("id", flat=True)
            )
            ProductVariant.objects.bulk_create(
                [
                    ProductVariant(
                        product_id=product_id,
                        name=f"{slot + 1}00ml",
                        sku=_bench_sku(product_id, slot),
                        price=Decimal("100.00")
                        + Decimal((product_id * 7 + slot) % 500),
                        stock=(product_id + slot) % 9,
                        is_active=((product_id + slot) % 5 != 0),
                        position=slot,
                        size_value=Decimal(50 + slot * 50),
                        size_unit="ml",
                    )
                    for product_id in product_ids
                    for slot in range(variants_per_product)
                ],
                batch_size=1000,
            )
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE products_products")
            cursor.execute("ANALYZE products_productvariant")

    def _measure(self, shape, request_kind, queryset):
        paginator = Paginator(
            queryset.prefetch_related(
                Prefetch(
                    "variants",
                    queryset=ProductVariant.objects.order_by("position", "id"),
                )
            ),
            PAGE_SIZE,
        )
        with CaptureQueriesContext(connection) as captured:
            page = paginator.get_page(1)
            list(page.object_list)
            count = paginator.count
        per_query = []
        for query in captured.captured_queries:
            per_query.append(_scan_rows(_explain(query["sql"], query.get("params"))))
        total = sum(rows for rows, _seq in per_query)
        seq = sum(rows for _rows, rows in per_query)
        self.stdout.write(
            f"catalogue_bench {request_kind} {shape}: queries={len(captured)} "
            f"variant_rows={total} variant_seq_rows={seq} count={count} "
            f"per_query={[(rows, seq_rows) for rows, seq_rows in per_query]}"
        )

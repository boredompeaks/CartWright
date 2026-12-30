import re
from decimal import Decimal, InvalidOperation
from functools import reduce
from operator import or_
from string import punctuation, whitespace

from django.conf import settings
from django.contrib.admin.models import ADDITION, CHANGE, DELETION
from django.contrib.postgres.search import TrigramSimilarity
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import (
    Count,
    Exists,
    F,
    Max,
    Min,
    OuterRef,
    Prefetch,
    ProtectedError,
    Q,
    Sum,
    prefetch_related_objects,
)
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
)
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response

from accounts.api_key_auth import PUBLIC, accepts_api_key
from common.audit import (
    log_api_action,
    log_api_actions,
    log_api_mutations,
    log_mutation,
    model_field_changes,
)
from common.dry_run import (
    DRY_RUN_PARAMETER,
    dry_run_requested,
    supports_dry_run,
)
from common.idempotency import IDEMPOTENCY_PARAMETER, idempotent_write
from common.models import AuditEvent
from common.money import quantize_money
from common.parsers import ObjectJSONParser
from common.permissions import (
    HasInventoryAdjust,
    HasProductsWrite,
    HasProductsWriteOrReadOnly,
    user_has_capability,
)
from config.openapi import ERROR_ENVELOPE_REF, enum_ref_field

from . import lookups  # noqa: F401  (registers __substring)
from .catalogue import catalogue_get
from .models import (
    NON_NEGATIVE_PRICE,
    Product,
    ProductImage,
    ProductVariant,
    StockAdjustmentRefused,
    StockMovement,
    lock_catalogue_aggregates,
)
from .serializers import (
    BULK_ITEMS_LIMIT,
    BulkPriceRequestSerializer,
    BulkPriceResponseSerializer,
    BulkStockRequestSerializer,
    BulkStockResponseSerializer,
    ProductSerializer,
    _ProductWriteSerializer,
)


# task: T-20261206-001 — the catalogue is the on-sale products with an active
# variant, plus variant-less rows, which are listed unpriced and not sold.
# A product that does have variants needs an active one to stay visible.
# Membership and the variant minimum come from the product columns kept
# by ProductVariant writes, never from re-aggregating the variant table here.
def _catalogue_queryset():
    # Strict variant authority: the from-price is always the active-variant
    # minimum; the legacy product column is never a fallback.
    return (
        Product.objects.filter(is_active=True)
        .filter(Q(has_variants=False) | Q(has_active_variants=True))
        .annotate(from_price=F("variant_min_price"))
    )


def _is_postgres():
    return connection.vendor == "postgresql"


# Search cost grows with term length. Part of the API contract, mirrored by the
# storefront's search box; the value is Product.name's max_length.
_MAX_SEARCH_LENGTH = 100


def _check_text_params(params):
    errors = {
        name: ["must not contain null characters"]
        for name in ("search", "category")
        if "\x00" in params.get(name, "")
    }
    if len(params.get("search", "")) > _MAX_SEARCH_LENGTH:
        errors["search"] = [f"must be at most {_MAX_SEARCH_LENGTH} characters"]
    if errors:
        raise DRFValidationError(errors)


def _fuzzy_can_add_matches(search):
    """pg_trgm finds no trigram in ASCII punctuation or space, and a one- or
    two-character ASCII word cannot pass a threshold without also being a
    substring. It drops characters such as "²", so those stay fuzzy."""
    if not search.strip(punctuation + whitespace):
        return False
    return len(search) > 2 or not (search.isascii() and search.isalnum())


def _apply_search(queryset, search):
    """Substring match on name, description, category or active-variant SKU;
    PostgreSQL adds typo tolerance on all but description."""
    product_match = [
        Q(name__substring=search),
        Q(description__substring=search),
        Q(category__substring=search),
    ]
    sku_match = [Q(sku__substring=search)]
    fuzzy = _is_postgres() and _fuzzy_can_add_matches(search)
    if fuzzy:
        product_match += [
            Q(name__trigram_similar=search),
            Q(category__trigram_similar=search),
        ]
        sku_match.append(Q(sku__trigram_similar=search))
    else:
        # No index serves these, so one pass over the table beats one per column.
        product_match = [reduce(or_, product_match)]
    # One branch per predicate: OR-ed predicates make PostgreSQL seq-scan and
    # run every operator on every row instead of using the indexes.
    products = Product.objects.order_by().values("pk")
    skus = ProductVariant.objects.order_by().values("product_id")
    first, *rest = [products.filter(match) for match in product_match] + [
        skus.filter(match, is_active=True) for match in sku_match
    ]
    # Whole-string similarity misses one mistyped word of a long name, but word
    # similarity also matches other words ("musk"/"Must"): fallback only, decided
    # before the other filters so they never bring those in.
    if fuzzy and not _has_match(queryset, product_match, sku_match):
        return queryset.filter(
            pk__in=products.filter(name__trigram_word_similar=search)
        )
    return queryset.filter(pk__in=first.union(*rest))


def _has_match(queryset, product_match, sku_match):
    """One query that stops at the first visible match. UNION ALL with the
    visibility filter inside each branch: joining the catalogue to the union
    instead can go quadratic."""
    visible = queryset.order_by().values("pk")
    skus = ProductVariant.objects.filter(is_active=True).values("product_id")
    first, *rest = [visible.filter(match) for match in product_match] + [
        visible.filter(pk__in=skus.filter(match)) for match in sku_match
    ]
    return first.union(*rest, all=True).exists()


def _order_by_relevance(queryset, search):
    # Weights: name 3, category 1. Description is too long to score per row;
    # a SKU join would fan rows out.
    return queryset.annotate(
        _relevance=(
            3 * TrigramSimilarity(F("name"), search)
            + TrigramSimilarity(F("category"), search)
        )
    ).order_by("-_relevance", "id")


def _apply_in_stock(queryset):
    """Active-variant stock sum; a variant-less product has no sellable stock.
    No safety/hold subtraction — that is ``available_to_sell``, a different truth."""
    return queryset.annotate(
        _sellable=Sum(
            "variants__stock",
            filter=Q(variants__is_active=True),
            default=0,
        )
    ).filter(_sellable__gt=0)


# ``Product.size`` is a PositiveBigIntegerField, so its bound is the size bound.
_MAX_SIZE = 9223372036854775807


def _parse_size(raw):
    """Whole-number sizes only: ``size`` matches ``Product.size`` or an
    active variant's integral ``size_value``; fractional values are a 400."""
    # task: PR210-delta1 — list detail: common.errors only envelops
    # list-valued field errors, so a bare string bypassed the envelope.
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError):
        raise DRFValidationError({"size": ["must be a whole number"]}) from None
    if (
        not value.is_finite()
        or value != value.to_integral_value()
        or value < 0
        or value > _MAX_SIZE
    ):
        raise DRFValidationError({"size": ["must be a whole number"]})
    return int(value)


def _apply_size(queryset, size):
    # Variant size is the only size authority; the legacy Product.size column
    # is not a catalogue filter input any more.
    return queryset.filter(
        Exists(
            ProductVariant.objects.filter(
                product=OuterRef("pk"),
                is_active=True,
                size_value=size,
            )
        )
    )


def _money_or_none(value):
    return f"{quantize_money(value):f}" if value is not None else None


def _facets_for(queryset):
    """Facet counts over the filtered (pre-pagination) queryset.

    Rebuilt from the filtered pks on a clean catalogue queryset: a
    filter-only annotation (``_sellable``) otherwise leaks into the
    GROUP BY and splits one category into one bucket per stock level.
    """
    filtered_ids = list(queryset.values_list("pk", flat=True))
    queryset = _catalogue_queryset().filter(pk__in=filtered_ids)
    # Distinct pk: the catalogue variant join (from_price) would otherwise
    # count a multi-variant product once per variant row.
    categories = [
        {"value": row["category"], "count": row["count"]}
        for row in queryset.values("category")
        .annotate(count=Count("pk", distinct=True))
        .order_by("category")
    ]
    bounds = queryset.aggregate(
        min_price=Min("from_price"), max_price=Max("from_price")
    )
    variant_sizes = (
        queryset.filter(variants__is_active=True, variants__size_value__isnull=False)
        .values_list("variants__size_value", flat=True)
        .distinct()
    )
    sizes = {
        int(value) for value in variant_sizes if value == value.to_integral_value()
    }
    return {
        "categories": categories,
        "price_bounds": {
            "min": _money_or_none(bounds["min_price"]),
            "max": _money_or_none(bounds["max_price"]),
        },
        "sizes": sorted(sizes),
    }


# task: T-20261206-001 — a product with no variant rows at all is the legacy
# pre-V8 shape and stays publicly sellable; a product whose variants are all
# inactive remains a 404, as before. Staff see every row.
def _variants_visible_to(product, staff):
    variants = list(product.variants.all())
    return staff or not variants or any(variant.is_active for variant in variants)


# Writes are staff/capability-gated via permission_classes (never inline
# is_staff); catalogue reads stay public.
def _qparam(name, type_=str, required=False, **kwargs):
    return OpenApiParameter(
        name=name,
        type=type_,
        location=OpenApiParameter.QUERY,
        required=required,
        **kwargs,
    )


_PRODUCT_FACETS_SCHEMA = {
    "type": "object",
    "properties": {
        "categories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "value": {"type": "string"},
                    "count": {"type": "integer"},
                },
                "required": ["value", "count"],
            },
        },
        "price_bounds": {
            "type": "object",
            "properties": {
                "min": {"type": "string", "nullable": True},
                "max": {"type": "string", "nullable": True},
            },
        },
        "sizes": {"type": "array", "items": {"type": "integer"}},
    },
}


@extend_schema_field(_PRODUCT_FACETS_SCHEMA)
class _FacetsField(serializers.DictField):
    """``_facets_for``'s three fixed keys -- not an opaque ``DictField``."""


_PRODUCT_PAGE = inline_serializer(
    name="ProductPage",
    fields={
        "count": serializers.IntegerField(),
        "total_pages": serializers.IntegerField(),
        "current_page": serializers.IntegerField(),
        "next_page": serializers.BooleanField(),
        "previous_page": serializers.BooleanField(),
        "results": ProductSerializer(many=True, read_only=True),
        "facets": _FacetsField(required=False),
    },
)


def _catalogue_payload(request):
    """The catalogue GET work: filters, facets, ordering, page, serializer."""
    search = request.query_params.get("search")
    category = request.query_params.get("category")
    min_price = request.query_params.get("min_price")
    max_price = request.query_params.get("max_price")
    ordering = request.query_params.get("ordering")

    # A public product with no active variant is not sellable, so it is not
    # in the catalogue either.
    products_data = _catalogue_queryset()

    # Additive F7 params: only the documented truthy spellings filter;
    # anything else is ignored, keeping pre-F7 requests byte-compatible.
    in_stock = request.query_params.get("in_stock")
    size_param = request.query_params.get("size")
    facets_requested = request.query_params.get("facets") == "1"

    if search:
        products_data = _apply_search(products_data, search)

    if in_stock is not None and in_stock.lower() in ("true", "1"):
        products_data = _apply_in_stock(products_data)

    if size_param is not None:
        products_data = _apply_size(products_data, _parse_size(size_param))

    if category:
        products_data = products_data.filter(category__iexact=category)

    try:
        if min_price is not None:
            min_price = Decimal(min_price)
        if max_price is not None:
            max_price = Decimal(max_price)
    except (InvalidOperation, TypeError):
        return Response(
            {"error": "Price filters must be valid numbers"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Tested against None, not truthiness: "0" is a valid floor and is falsy.
    # Both bounds read the active-variant minimum, not the legacy column.
    if min_price is not None:
        products_data = products_data.filter(from_price__gte=min_price)

    if max_price is not None:
        products_data = products_data.filter(from_price__lte=max_price)

    allowed_ordering = [
        "price",
        "-price",
        "name",
        "-name",
        "created_at",
        "-created_at",
    ]
    # Unpriced rows sort last in both directions, on every backend.
    price_ordering = {
        "price": F("from_price").asc(nulls_last=True),
        "-price": F("from_price").desc(nulls_last=True),
    }

    # Facets read the filtered queryset before ordering/pagination.
    facets = _facets_for(products_data) if facets_requested else None

    if ordering in allowed_ordering:
        # Direction-matched pk tiebreaker makes explicit sorts total,
        # so paginated ties cannot repeat or skip rows across pages.
        # An explicit ordering always wins over relevance ranking.
        tiebreaker = "-id" if ordering.startswith("-") else "id"
        products_data = products_data.order_by(
            price_ordering.get(ordering, ordering), tiebreaker
        )
    elif search and _is_postgres():
        # Default (or explicit ``ordering=relevance``) when a search
        # term is present on PostgreSQL; pk tiebreaker keeps pages total.
        products_data = _order_by_relevance(products_data, search)
    else:
        # Paginator needs ordering: newest-first, with ``-id`` as the
        # tiebreaker so identical requests partition identically.
        products_data = products_data.order_by("-created_at", "-id")

    paginator = Paginator(
        products_data.prefetch_related(
            Prefetch(
                "variants",
                queryset=ProductVariant.objects.order_by("position", "id"),
            ),
            Prefetch(
                "images",
                queryset=ProductImage.objects.order_by("position", "id"),
            ),
        ),
        settings.PRODUCTS_PAGE_SIZE,
    )

    page = paginator.get_page(request.query_params.get("page", 1))

    serializer = ProductSerializer(
        page.object_list,
        many=True,
        context={"staff": user_has_capability(request.user, "products.read")},
    )

    payload = {
        "count": paginator.count,
        "total_pages": paginator.num_pages,
        "current_page": page.number,
        "next_page": page.has_next(),
        "previous_page": page.has_previous(),
        "results": serializer.data,
    }
    if facets is not None:
        payload["facets"] = facets
    return payload


@extend_schema_view(
    get=extend_schema(
        parameters=[
            _qparam(
                "search", type_={"type": "string", "maxLength": _MAX_SEARCH_LENGTH}
            ),
            _qparam("category"),
            _qparam("min_price", description="Decimal lower bound on the from-price."),
            _qparam("max_price", description="Decimal upper bound on the from-price."),
            _qparam(
                "ordering",
                description="One of price, -price, name, -name, created_at, -created_at.",
            ),
            _qparam(
                "in_stock", description="Only 'true'/'1' filters to sellable rows."
            ),
            _qparam("size", description="Whole-number size filter."),
            _qparam("facets", description="Only '1' adds category/price/size facets."),
            _qparam("page", type_=int),
        ],
        responses={200: _PRODUCT_PAGE, 400: ERROR_ENVELOPE_REF},
    ),
    post=extend_schema(
        description=(
            "JSON only. To add a photo, create the product and then PATCH it "
            "with multipart form data."
        ),
        request=_ProductWriteSerializer,
        parameters=[IDEMPOTENCY_PARAMETER],
        responses={
            201: ProductSerializer,
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
            409: ERROR_ENVELOPE_REF,
        },
    ),
)
@api_view(["GET", "POST"])
@accepts_api_key(GET=PUBLIC, POST="products.write")
@permission_classes([HasProductsWriteOrReadOnly])
# Form bodies cannot carry `variants`, which create requires.
@parser_classes([ObjectJSONParser])
@idempotent_write
def product_list(request):

    if request.method == "GET":
        _check_text_params(request.query_params)
        return catalogue_get(request, _catalogue_payload)

    # The GET branch above always returns, so a plain ``if`` is the
    # former ``elif`` minus the unreachable fall-through.
    if request.method == "POST":
        serializer = _ProductWriteSerializer(data=request.data)

        if serializer.is_valid():
            # [6.12.6] Write and LogEntry commit together, so the audit trail
            # can never lag the row it describes.
            with transaction.atomic():
                product = serializer.save()
                log_api_action(request, product, ADDITION, "Created via API.")
                # Structured mutation event: real before (None) -> after values
                # plus the surface the write arrived through. Variants are
                # child rows, not product columns: diff them separately.
                product_data = {
                    key: value
                    for key, value in serializer.validated_data.items()
                    if key != "variants"
                }
                changes = list(model_field_changes(product, product_data))
                changes.extend(_variant_audit_changes({}, product))
                log_mutation(
                    request,
                    product,
                    AuditEvent.EventType.CATALOGUE_CREATED,
                    "created",
                    AuditEvent.Source.API,
                    changes=changes,
                )

            return Response(
                ProductSerializer(product, context={"staff": True}).data,
                status=status.HTTP_201_CREATED,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


_VARIANT_AUDIT_FIELDS = (
    "name",
    "sku",
    "price",
    "stock",
    "size_value",
    "size_unit",
    "weight_grams",
    "is_active",
    "position",
)


def _variant_snapshot(variant):
    return {field: getattr(variant, field, None) for field in _VARIANT_AUDIT_FIELDS}


def _variant_audit_changes(before_by_name, product):
    """Field-level audit triples for the product's variants (name-keyed)."""
    changes = []
    after_by_name = {}
    for variant in product.variants.all():
        key = (variant.name or "").strip().lower()
        after_by_name[key] = variant
    for key in sorted(set(before_by_name) | set(after_by_name)):
        variant = after_by_name.get(key)
        label = (
            variant.name
            if variant is not None
            else before_by_name[key].get("name", key)
        )
        before = before_by_name.get(key) or {}
        if variant is None:
            changes.append((f"variant:{label}", "present", "removed"))
            continue
        current = _variant_snapshot(variant)
        if not before:
            for field in _VARIANT_AUDIT_FIELDS:
                changes.append((f"variant:{label}.{field}", None, current[field]))
        else:
            for field in _VARIANT_AUDIT_FIELDS:
                if before.get(field) != current[field]:
                    changes.append(
                        (
                            f"variant:{label}.{field}",
                            before.get(field),
                            current[field],
                        )
                    )
    return changes


def _save_product_update(request, serializer):
    """Apply a validated PUT/PATCH and record what actually changed.

    The pre-write snapshot is taken before ``save()`` because the old values
    are gone after it; both the LogEntry and the mutation event are written
    from this one place so PUT and PATCH cannot drift apart.
    """
    product = serializer.instance
    product_data = {
        key: value
        for key, value in serializer.validated_data.items()
        if key != "variants"
    }
    variant_before = {}
    if "variants" in serializer.validated_data:
        variant_before = {
            (variant.name or "").strip().lower(): _variant_snapshot(variant)
            for variant in product.variants.all()
        }
    before = {name: getattr(product, name, None) for name in product_data}
    product = serializer.save()
    # The detail prefetch predates the write; the response must read the rows
    # this transaction just committed, not the cached pre-write variants.
    product._prefetched_objects_cache = {}
    changes = list(model_field_changes(product, product_data, before=before))
    if "variants" in serializer.validated_data:
        changes.extend(_variant_audit_changes(variant_before, product))
    log_api_action(request, product, CHANGE, "Updated via API.")
    log_mutation(
        request,
        product,
        AuditEvent.EventType.CATALOGUE_UPDATED,
        "updated",
        AuditEvent.Source.API,
        changes=changes,
    )
    return product


@extend_schema_view(
    get=extend_schema(
        responses={
            200: ProductSerializer,
            404: ERROR_ENVELOPE_REF,
        }
    ),
    put=extend_schema(
        request=_ProductWriteSerializer,
        parameters=[IDEMPOTENCY_PARAMETER],
        responses={
            200: ProductSerializer,
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
            409: ERROR_ENVELOPE_REF,
        },
    ),
    patch=extend_schema(
        request=_ProductWriteSerializer,
        parameters=[IDEMPOTENCY_PARAMETER],
        responses={
            200: ProductSerializer,
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
            409: ERROR_ENVELOPE_REF,
        },
    ),
    delete=extend_schema(
        parameters=[IDEMPOTENCY_PARAMETER],
        responses={
            204: None,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
            409: ERROR_ENVELOPE_REF,
        },
    ),
)
@api_view(["GET", "PUT", "PATCH", "DELETE"])
@accepts_api_key(GET=PUBLIC, PUT="products.write", PATCH="products.write")
@permission_classes([HasProductsWriteOrReadOnly])
@idempotent_write
def product_detail(request, slug):

    try:
        product = Product.objects.prefetch_related(
            Prefetch(
                "variants",
                queryset=ProductVariant.objects.order_by("position", "id"),
            ),
            Prefetch(
                "images",
                queryset=ProductImage.objects.order_by("position", "id"),
            ),
        ).get(slug=slug)

    except Product.DoesNotExist:
        return Response(
            {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
        )

    if request.method == "GET":
        # Delisted rows 404 byte-identically here, so no existence oracle;
        # writes still address them (gated) for delist -> edit -> relist.
        if not product.is_active:
            return Response(
                {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
            )

        staff = user_has_capability(request.user, "products.read")
        if not _variants_visible_to(product, staff):
            return Response(
                {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
            )

        serializer = ProductSerializer(product, context={"staff": staff})

        return Response(serializer.data)

    elif request.method == "PUT":
        serializer = _ProductWriteSerializer(
            product, data=request.data, context={"request": request}
        )

        if serializer.is_valid():
            # [6.12.6] write + audit record commit together (see POST).
            with transaction.atomic():
                product = _save_product_update(request, serializer)

            return Response(ProductSerializer(product, context={"staff": True}).data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == "PATCH":
        serializer = _ProductWriteSerializer(
            product,
            data=request.data,
            partial=True,
            context={"request": request},
        )

        if serializer.is_valid():
            # [6.12.6] write + audit record commit together (see POST).
            with transaction.atomic():
                product = _save_product_update(request, serializer)

            return Response(ProductSerializer(product, context={"staff": True}).data)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == "DELETE":
        try:
            with transaction.atomic():
                # Logged before the delete: Django's collector clears the pk, and
                # the record stores repr + pk so it survives the row it names.
                log_api_action(request, product, DELETION, "Deleted via API.")
                # A deletion has no "after", but still records its surface and
                # target on a row that outlives the object.
                log_mutation(
                    request,
                    product,
                    AuditEvent.EventType.CATALOGUE_DELETED,
                    "deleted",
                    AuditEvent.Source.API,
                )
                # Inner savepoint: PROTECT raises here; outer rollback drops
                # the DELETION logs so a refused delete leaves no trail.
                with transaction.atomic():
                    product.delete()
        except ProtectedError:
            return Response(
                {
                    "error": (
                        "Product has stock movements and cannot be deleted; "
                        "delist it instead to preserve the inventory audit trail."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)


# Out-of-set reasons must be a 400 here, never a 500 at insert time.
_VALID_ADJUSTMENT_REASONS = frozenset(StockMovement.Reason.values)


def _object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object.

    A JSON array/scalar/null parses but has no ``.get``, which raised a 500;
    the empty object routes it into the normal missing-key 400. Duplicated
    from ``cart.views`` rather than importing that whole view stack for a
    one-liner.
    """
    return data if isinstance(data, dict) else {}


_INVENTORY_ADJUST_REQUEST = inline_serializer(
    name="InventoryAdjustRequest",
    fields={
        "product_id": serializers.IntegerField(),
        "variant_id": serializers.IntegerField(required=False, allow_null=True),
        "delta": serializers.IntegerField(),
        "reason": serializers.ChoiceField(choices=list(StockMovement.Reason.values)),
        "note": serializers.CharField(required=False, allow_blank=True),
    },
)
_INVENTORY_ADJUST_RESPONSE = inline_serializer(
    name="InventoryAdjustResponse",
    fields={
        "movement_id": serializers.IntegerField(),
        "product_id": serializers.IntegerField(),
        "delta": serializers.IntegerField(),
        "stock_after": serializers.IntegerField(),
        "reason": enum_ref_field("ReasonEnum"),
        "note": serializers.CharField(),
    },
)


@extend_schema(
    request=_INVENTORY_ADJUST_REQUEST,
    parameters=[IDEMPOTENCY_PARAMETER],
    responses={
        201: _INVENTORY_ADJUST_RESPONSE,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@accepts_api_key("inventory.adjust")
@permission_classes([HasInventoryAdjust])
@idempotent_write
def inventory_adjust(request):
    """POST /admin/inventory/adjustments: thin REST wrapper over ``adjust_stock``.

    The service owns the contract (atomic + select_for_update, below-zero
    guard, ledger row); this only maps HTTP onto it, and the movement row is
    the audit record.
    """
    body = _object_body(request.data)

    product_id = body.get("product_id")
    delta = body.get("delta")
    reason = body.get("reason")
    note = body.get("note", "")

    if product_id is None:
        return Response(
            {"error": "product_id is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    if delta is None:
        return Response(
            {"error": "delta is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # bool is an int subclass: True/False must not masquerade as ±1, and a
    # float/str delta would silently truncate or slip past the service.
    if not isinstance(delta, int) or isinstance(delta, bool):
        return Response(
            {"error": "delta must be an integer"}, status=status.HTTP_400_BAD_REQUEST
        )

    if reason is None:
        return Response(
            {"error": "reason is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    if reason not in _VALID_ADJUSTMENT_REASONS:
        return Response(
            {
                "error": "reason must be one of: "
                + ", ".join(StockMovement.Reason.values)
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        product = Product.objects.get(id=product_id)
    except Product.DoesNotExist:
        return Response(
            {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
        )

    # #108/#130 slice E: a multi-variant product names its variant; the
    # model resolves the sole variant when the key is omitted and refuses
    # an ambiguous (or foreign) target with the same ValueError channel.
    variant = None
    variant_id = body.get("variant_id")
    if variant_id is not None:
        try:
            variant = ProductVariant.objects.get(id=variant_id)
        except (ProductVariant.DoesNotExist, ValueError, TypeError):
            return Response(
                {"error": "Variant not found"}, status=status.HTTP_404_NOT_FOUND
            )

    try:
        movement = product.adjust_stock(
            request.user, delta, reason, note, variant=variant
        )
    except ValueError as error:
        # Below-zero guard rejects before any write, so the message is safe
        # to surface verbatim.
        return Response({"error": str(error)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(
        {
            "movement_id": movement.id,
            "product_id": product.id,
            "delta": movement.delta,
            "stock_after": movement.stock_after,
            "reason": movement.reason,
            "note": movement.note,
        },
        status=status.HTTP_201_CREATED,
    )


_BULK_PRICE_ITEM_FIELDS = frozenset({"product_id", "price"})
_BULK_STOCK_ITEM_FIELDS = frozenset(
    {"product_id", "variant_id", "delta", "reason", "note"}
)


# Neither NUL nor a lone surrogate can be written to a PostgreSQL text column.
_UNSTORABLE_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _bulk_items(body):
    unknown = sorted(set(body) - {"items"})
    if unknown:
        return None, f"body has unexpected fields: {', '.join(unknown)}"
    items = body.get("items")
    if not isinstance(items, list) or not items:
        return None, "items must be a non-empty list"
    if len(items) > BULK_ITEMS_LIMIT:
        return None, f"items must contain at most {BULK_ITEMS_LIMIT} entries"
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            return None, f"items[{index}] must be an object"
    return items, None


def _bulk_unknown_fields(item, index, allowed):
    unknown = sorted(set(item) - allowed)
    if unknown:
        return f"items[{index}] has unexpected fields: {', '.join(unknown)}"
    return None


def _sole_active(variants):
    return next(row for row in variants if row.is_active)


def _bulk_price_preview(prepared, variants_by_product):
    return [
        {
            "product_id": product.pk,
            "current_price": _money_or_none(
                _sole_active(variants_by_product[product.pk]).price
            ),
            "resulting_price": _money_or_none(price),
        }
        for product, price in prepared
    ]


def _dry_run_response(result_key, preview):
    """The real answer's shape with nothing in it, plus what would change."""
    return Response({result_key: [], "dry_run": True, "preview": preview})


def _apply_bulk_prices(request, prepared, variants_by_product):
    """Set-wise price update for validated, locked price-only items."""
    products, repriced, audit_rows = [], [], []
    for product, price in prepared:
        target = _sole_active(variants_by_product[product.pk])
        repriced.append(target)
        changes = [("price", target.price, price)] if target.price != price else []
        target.price = price
        products.append(product)
        audit_rows.append((product, changes))
    # Signals/slug upkeep for the product rows; no legacy price is written.
    Product.bulk_save_prices(products, [])
    ProductVariant.objects.bulk_reprice(repriced)
    log_api_actions(request, products, CHANGE, "Updated via API.")
    log_api_mutations(
        request, audit_rows, AuditEvent.EventType.CATALOGUE_UPDATED, "updated"
    )
    # One fresh read, so the response shows the committed variant rows.
    prefetch_related_objects(products, "variants")
    # Price only: serializing the whole product would read its gallery too.
    serializer = ProductSerializer(context={"staff": True})
    return [
        {"product_id": product.id, "price": serializer.get_price(product)}
        for product in products
    ]


@extend_schema(
    request=BulkPriceRequestSerializer,
    parameters=[IDEMPOTENCY_PARAMETER, DRY_RUN_PARAMETER],
    responses={
        200: BulkPriceResponseSerializer,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@accepts_api_key("products.write")
@permission_classes([HasProductsWrite])
@idempotent_write
@supports_dry_run
def bulk_price(request):
    """POST /admin/products/bulk-price: all-or-nothing price update.

    Targets are locked and validated as a set and written in bulk; an invalid
    item refuses the whole batch. ``?dry_run=true`` stops before the write.
    """
    dry_run = dry_run_requested(request)
    items, error = _bulk_items(_object_body(request.data))
    if error is not None:
        return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
    seen = set()
    for index, item in enumerate(items):
        error = _bulk_unknown_fields(item, index, _BULK_PRICE_ITEM_FIELDS)
        if error is not None:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
        product_id = item.get("product_id")
        if not _positive_int(product_id):
            return Response(
                {"error": f"items[{index}].product_id must be a positive integer"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if product_id in seen:
            return Response(
                {"error": f"items[{index}].product_id duplicates an earlier item"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        seen.add(product_id)
        if "price" not in item:
            return Response(
                {"error": f"items[{index}].price is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    with transaction.atomic():
        lock_catalogue_aggregates()
        product_ids = sorted(seen)
        locked = {
            product.pk: product
            for product in Product.objects.select_for_update(no_key=True)
            .filter(pk__in=product_ids)
            .order_by("id")
        }
        missing = sorted(seen - set(locked))
        if missing:
            return Response(
                {"error": f"Product not found: {missing[0]}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        variants_by_product = {}
        for variant in (
            ProductVariant.objects.select_for_update(no_key=True)
            .filter(product_id__in=product_ids)
            .order_by("id")
        ):
            variants_by_product.setdefault(variant.product_id, []).append(variant)
        prepared = []
        for index, item in enumerate(items):
            product = locked[item["product_id"]]
            price_field = serializers.DecimalField(
                max_digits=10,
                decimal_places=2,
                validators=[NON_NEGATIVE_PRICE],
            )
            try:
                price = price_field.run_validation(item["price"])
            except serializers.ValidationError as error:
                return Response(
                    {"error": f"items[{index}].price: {error.detail[0]}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            rows = variants_by_product.get(product.pk, [])
            if sum(row.is_active for row in rows) != 1:
                return Response(
                    {
                        "error": (
                            f"items[{index}].price: Price can only be set directly "
                            "when the product has exactly one active variant; set "
                            "variant prices instead."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            prepared.append((product, price))
        if dry_run:
            preview = _bulk_price_preview(prepared, variants_by_product)
            return _dry_run_response("updated", preview)
        updated = _apply_bulk_prices(request, prepared, variants_by_product)
    return Response({"updated": updated}, status=status.HTTP_200_OK)


@extend_schema(
    request=BulkStockRequestSerializer,
    parameters=[IDEMPOTENCY_PARAMETER, DRY_RUN_PARAMETER],
    responses={
        200: BulkStockResponseSerializer,
        201: BulkStockResponseSerializer,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@accepts_api_key("inventory.adjust")
@permission_classes([HasInventoryAdjust])
@idempotent_write
@supports_dry_run
def bulk_stock(request):
    """POST /admin/products/bulk-stock: all-or-nothing ledgered stock adjustment.

    Locks the catalogue aggregate advisory lock, then every selected product row
    ascending and every variant row ascending; targets and new levels are
    validated in memory and written in bulk, so a refusal writes nothing and a
    failure rolls the whole batch back. ``?dry_run=true`` stops before the write.
    """
    dry_run = dry_run_requested(request)
    items, error = _bulk_items(_object_body(request.data))
    if error is not None:
        return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
    parsed = []
    for index, item in enumerate(items):
        error = _bulk_unknown_fields(item, index, _BULK_STOCK_ITEM_FIELDS)
        if error is not None:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
        product_id = item.get("product_id")
        if not _positive_int(product_id):
            return Response(
                {"error": f"items[{index}].product_id must be a positive integer"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        variant_id = item.get("variant_id")
        if variant_id is not None and not _positive_int(variant_id):
            return Response(
                {
                    "error": (
                        f"items[{index}].variant_id must be a positive integer or null"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        delta = item.get("delta")
        if delta is None:
            return Response(
                {"error": f"items[{index}].delta is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(delta, int) or isinstance(delta, bool):
            return Response(
                {"error": f"items[{index}].delta must be an integer"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        reason = item.get("reason")
        if reason is None:
            return Response(
                {"error": f"items[{index}].reason is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(reason, str) or reason not in _VALID_ADJUSTMENT_REASONS:
            return Response(
                {
                    "error": f"items[{index}].reason must be one of: "
                    + ", ".join(StockMovement.Reason.values)
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        note = item.get("note", "")
        if not isinstance(note, str):
            return Response(
                {"error": f"items[{index}].note must be a string"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Refused here so a preview answers as the write would.
        if _UNSTORABLE_TEXT.search(note):
            return Response(
                {
                    "error": f"items[{index}].note cannot contain null or "
                    "surrogate characters"
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        note_limit = StockMovement._meta.get_field("note").max_length
        if len(note) > note_limit:
            return Response(
                {
                    "error": (
                        f"items[{index}].note must be at most {note_limit} characters"
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        parsed.append(
            {
                "index": index,
                "product_id": product_id,
                "variant_id": variant_id,
                "delta": delta,
                "reason": reason,
                "note": note,
            }
        )

    with transaction.atomic():
        lock_catalogue_aggregates()
        product_ids = sorted({row["product_id"] for row in parsed})
        products = {
            product.pk: product
            for product in Product.objects.select_for_update(no_key=True)
            .filter(pk__in=product_ids)
            .order_by("id")
        }
        missing = sorted(set(product_ids) - set(products))
        if missing:
            return Response(
                {"error": f"Product not found: {missing[0]}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        variants = list(
            ProductVariant.objects.select_for_update(no_key=True)
            .filter(product_id__in=product_ids)
            .order_by("id")
        )
        by_id = {variant.pk: variant for variant in variants}
        variants_by_product = {}
        for variant in variants:
            variants_by_product.setdefault(variant.product_id, []).append(variant)
        targets = set()
        resolved = []
        for row in parsed:
            index = row["index"]
            product_id = row["product_id"]
            variant_id = row["variant_id"]
            if variant_id is not None:
                variant = by_id.get(variant_id)
                if variant is None or variant.product_id != product_id:
                    return Response(
                        {"error": f"items[{index}]: Variant not found"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                key = ("variant", variant_id)
            else:
                rows = variants_by_product.get(product_id, [])
                if len(rows) == 1:
                    variant = rows[0]
                    key = ("variant", rows[0].pk)
                elif rows:
                    return Response(
                        {
                            "error": (
                                f"items[{index}]: adjustment requires an "
                                "explicit variant"
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                else:
                    variant = None
                    key = ("legacy", product_id)
            if key in targets:
                return Response(
                    {"error": f"items[{index}] duplicates an earlier target"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            targets.add(key)
            resolved.append(
                (
                    products[product_id],
                    variant,
                    row["delta"],
                    row["reason"],
                    row["note"],
                )
            )
        try:
            if dry_run:
                preview = Product.preview_bulk_adjust(resolved, variants_by_product)
                return _dry_run_response("adjusted", preview)
            movements = Product.bulk_adjust_stock(
                request.user, resolved, variants_by_product
            )
        except StockAdjustmentRefused as refused:
            return Response(
                {"error": f"items[{refused.index}]: stock adjustment refused"},
                status=status.HTTP_400_BAD_REQUEST,
            )
    return Response(
        {
            "adjusted": [
                {
                    "product_id": movement.product_id,
                    "variant_id": movement.variant_id,
                    "movement_id": movement.id,
                    "delta": movement.delta,
                    "stock_after": movement.stock_after,
                    "reason": movement.reason,
                    "note": movement.note,
                }
                for movement in movements
            ]
        },
        status=status.HTTP_201_CREATED,
    )

import copy

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.html import format_html, mark_safe

from backoffice.export import EXPORT_CHUNK_SIZE, export_csv_response_or_offload
from common.admin import DEFAULT_CONFIRM_WARNING, RoleAwareModelAdmin
from common.saved_filters import SavedFilterMixin
from tax.regimes import GSTRegime, get_regime, is_registered

from .catalogue import invalidate_catalogue
from .models import (
    NON_NEGATIVE_PRICE,
    Product,
    ProductImage,
    ProductVariant,
    StockAdjustmentRefused,
    StockMovement,
    lock_catalogue_aggregates,
    lock_products_for_delete,
)
from .serializers import BULK_ITEMS_LIMIT, ProductSerializer

INLINE_STOCK_FIELD = "stock"
INLINE_STOCK_REASON = StockMovement.Reason.CORRECTION
INLINE_STOCK_NOTE = "changelist inline stock edit"

# Tax fields that only a GST-type regime uses; hidden from the admin form
# under VAT regimes without touching the stored columns.
GST_ONLY_FIELDS = ("tax_code", "hsn_code")
HSN_LABEL = "HSN code (GST)"


def gst_regime_active():
    """Whether the configured tax regime is a GST-type (HSN-bearing) one."""
    code = getattr(settings, "TAX_REGIME", "")
    if not is_registered(code):
        return False
    return isinstance(get_regime(code), GSTRegime)


class _GstFieldsMixin:
    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if gst_regime_active():
            return fieldsets
        kept = []
        for title, options in fieldsets:
            fields = tuple(
                field for field in options["fields"] if field not in GST_ONLY_FIELDS
            )
            if fields:
                kept.append((title, {**options, "fields": fields}))
        return tuple(kept)


class ProductActiveFilter(admin.SimpleListFilter):
    """Merchant-titled active filter using Django's existing query parameter."""

    title = "Active?"
    parameter_name = "is_active__exact"

    def lookups(self, request, model_admin):
        return (("1", "Yes"), ("0", "No"))

    def queryset(self, request, queryset):
        value = self.value()
        if value in ("1", "0"):
            return queryset.filter(is_active=value == "1")
        return queryset


class _NonNegativePriceMixin:
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "price" and formfield is not None:
            formfield.validators.append(NON_NEGATIVE_PRICE)
        return formfield


class AdjustStockForm(forms.Form):
    delta = forms.IntegerField(
        label="Change in stock",
        help_text="Positive to add units, negative to remove (e.g. 20 or -3).",
    )
    reason = forms.ChoiceField(choices=StockMovement.Reason.choices)
    note = forms.CharField(
        max_length=200,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 0
    fields = ("image", "alt_text", "position", "is_primary")
    ordering = ("position", "id")


class StockMovementInline(admin.TabularInline):
    model = StockMovement
    extra = 0
    can_delete = False
    fields = ("delta", "stock_after", "reason", "note", "created_by", "created_at")
    readonly_fields = fields
    verbose_name = "Inventory adjustment"
    verbose_name_plural = "Inventory history (all mutations)"

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Product)
class ProductAdmin(
    _NonNegativePriceMixin, _GstFieldsMixin, SavedFilterMixin, RoleAwareModelAdmin
):
    # SavedFilterMixin rides first so the saved-filter merge precedes both
    # changelist_view branches. Delete rides ``products.publish``.
    capability_map = {
        "view": "products.read",
        "add": "products.write",
        "change": "products.write",
        "delete": "products.publish",
    }
    action_capabilities = {
        # adjust_stock is the sanctioned inventory mutation, so it needs
        # ``inventory.adjust``; the inline stock cell reads its gate here.
        "adjust_stock": "inventory.adjust",
        "export_csv": "products.read",
        # Delist/relist decide whether the store sells the row, so they ride
        # ``products.publish``, not ``products.write``.
        "delist_products": "products.publish",
        "relist_products": "products.publish",
    }
    # adjust_stock renders its own confirm form, so it stays off
    # confirmation_required_actions; delist/relist confirm as batch publishes.
    confirmation_required_actions = frozenset({"delist_products", "relist_products"})
    # The shared interstitial says "cannot be undone", false for a reversible
    # flip; ``render_confirmation`` takes the warning as a parameter for this.
    ACTION_WARNINGS = {
        "delist_products": (
            "takes the selected products off the public catalogue until "
            "they are put back on sale. Confirm to continue."
        ),
        "relist_products": (
            "puts the selected products back on the public catalogue. "
            "Confirm to continue."
        ),
    }

    def render_action_confirmation(self, request, action, queryset):
        return super().render_confirmation(
            request,
            action_name=action.name,
            description=action.description,
            objects=queryset,
            warning=self.ACTION_WARNINGS.get(action.name, DEFAULT_CONFIRM_WARNING),
        )

    list_display = (
        "thumb",
        "name",
        "category",
        "display_price",
        "size",
        "display_stock",
        "stock_flag",
        "on_sale_flag",
        "created_at",
    )
    # Post-flip (#108/#130) neither legacy column is inline-editable:
    # stock rides the ledger-keyed adjust_stock action and price the
    # variant rows (REST PATCH routes a sole-variant price, the variant
    # admin edits the rest).
    list_editable = ()
    list_filter = ("category", ProductActiveFilter, "created_at")
    search_fields = ("name", "slug", "description")
    ordering = ("-created_at",)
    readonly_fields = ("slug", "created_at", "image_preview")
    list_per_page = 25
    actions = ("adjust_stock", "export_csv", "delist_products", "relist_products")
    inlines = (ProductImageInline, StockMovementInline)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related(
                "variants",
                Prefetch(
                    "images",
                    queryset=ProductImage.objects.order_by("position", "id"),
                ),
            )
        )

    def get_formsets_with_inlines(self, request, obj=None):
        for formset, inline in super().get_formsets_with_inlines(request, obj):
            # A POST that predates the gallery inline carries no management
            # keys: treat it as "no gallery changes" instead of failing the form.
            if (
                isinstance(inline, ProductImageInline)
                and request.method == "POST"
                and "images-TOTAL_FORMS" not in request.POST
            ):
                continue
            yield formset, inline

    @property
    def inline_stock_capability(self):
        """Capability the inline stock cell rides, read off
        ``action_capabilities`` so the affordance and the sanctioned action
        cannot drift apart.
        """
        return self.action_capabilities["adjust_stock"]

    def get_readonly_fields(self, request, obj=None):
        # A change-page save must not bypass the ledger; stock is always
        # read-only on existing rows. Post-flip, price joins it once
        # variants exist (the frozen legacy column; the variant row is
        # edited instead). On the add form both are the opening balance.
        fields = super().get_readonly_fields(request, obj)
        if obj is None:
            return fields
        if obj.variants.exists():
            return fields + ("price", "stock")
        return fields + ("stock",)

    @admin.display(description="Price")
    def display_price(self, obj):
        return ProductSerializer(obj).get_price(obj) or "—"

    @admin.display(description="Stock")
    def display_stock(self, obj):
        return obj.sellable_stock()

    # slug stays out of prepopulated_fields: it is readonly (the model
    # generates it) and prepopulation on a readonly field crashes the template.
    fieldsets = (
        ("Product", {"fields": ("name", "slug", "category", "description")}),
        (
            "Pricing & inventory",
            {
                "fields": (
                    "price",
                    "size",
                    "stock",
                    "free_shipping",
                    # Parcel-booking weight; blank defers to the shipping
                    # fallback chain (variant, then the settings default).
                    "weight_grams",
                )
            },
        ),
        ("Tax", {"fields": ("tax_code", "hsn_code")}),
        ("Image", {"fields": ("image", "image_preview")}),
    )

    def get_form(self, request, obj=None, change=False, **kwargs):
        labels = dict(kwargs.pop("labels", None) or {})
        help_texts = dict(kwargs.pop("help_texts", None) or {})
        labels["slug"] = "URL handle"
        help_texts["slug"] = "Generated automatically from the name."
        if gst_regime_active():
            labels["hsn_code"] = HSN_LABEL
        return super().get_form(
            request, obj, change=change, labels=labels, help_texts=help_texts, **kwargs
        )

    def changelist_view(self, request, extra_context=None):
        if self._holds_capability(request, self.inline_stock_capability):
            return super().changelist_view(request, extra_context)
        # No adjust capability -> no inline stock cell. The admin is a
        # process-wide singleton: narrow list_editable on a shallow copy.
        view_only = copy.copy(self)
        view_only.list_editable = tuple(
            field for field in self.list_editable if field != INLINE_STOCK_FIELD
        )
        return super(ProductAdmin, view_only).changelist_view(request, extra_context)

    @admin.display(description="Image")
    def thumb(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="height:36px;width:auto;border-radius:3px;" />',
                obj.image.url,
            )
        return "—"

    @admin.display(description="Stock")
    def stock_flag(self, obj):
        stock = obj.sellable_stock()
        if stock == 0:
            # no interpolation -> mark_safe (format_html requires args/kwargs)
            return mark_safe('<strong style="color:#c62828;">out of stock</strong>')
        if stock <= 5:
            return format_html(
                '<strong style="color:#e6a700;">low ({})</strong>', stock
            )
        return stock

    @admin.display(description="On sale", ordering="is_active", boolean=True)
    def on_sale_flag(self, obj):
        # The one staff-visible marker of a delisted row: the public catalogue
        # 404s them, so this column and the is_active filter are how they are found.
        return obj.is_active

    @admin.display(description="Preview")
    def image_preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="max-height:200px;border-radius:6px;" />',
                obj.image.url,
            )
        return "No image uploaded."

    def delete_queryset(self, request, queryset):
        # The bulk action skips Product.delete(), which takes these locks.
        with transaction.atomic():
            lock_products_for_delete(queryset.values_list("pk", flat=True))
            super().delete_queryset(request, queryset)

    @admin.action(description="Adjust stock of selected products…")
    def adjust_stock(self, request, queryset):
        if queryset.count() > BULK_ITEMS_LIMIT:
            self.message_user(
                request,
                f"No stock was changed: select at most {BULK_ITEMS_LIMIT} "
                "products for a stock adjustment.",
                messages.ERROR,
            )
            return None
        if "apply" in request.POST:
            form = AdjustStockForm(request.POST)
            if form.is_valid():
                delta = form.cleaned_data["delta"]
                reason = form.cleaned_data["reason"]
                note = form.cleaned_data["note"]
                try:
                    with transaction.atomic():
                        # Advisory lock before any product row lock, then
                        # products and variants ascending: the same lock order
                        # the sale writer and catalogue writers hold.
                        lock_catalogue_aggregates()
                        adjusted = list(
                            queryset.select_for_update(no_key=True).order_by("id")
                        )
                        variants_by_product = {}
                        for variant in (
                            ProductVariant.objects.select_for_update(no_key=True)
                            .filter(product_id__in=[row.pk for row in adjusted])
                            .order_by("id")
                        ):
                            variants_by_product.setdefault(
                                variant.product_id, []
                            ).append(variant)
                        Product.bulk_adjust_stock(
                            request.user,
                            [(row, None, delta, reason, note) for row in adjusted],
                            variants_by_product,
                        )
                        if adjusted:
                            self.log_bulk_action_set(
                                request,
                                adjusted,
                                f"Bulk action: stock adjusted ({delta:+d}).",
                            )
                except StockAdjustmentRefused as error:
                    self.message_user(
                        request,
                        f"No stock was changed: {error}",
                        messages.ERROR,
                    )
                    return None
                if adjusted:
                    self.message_user(
                        request,
                        f"Stock adjusted ({delta:+d}) for {len(adjusted)} product(s).",
                        messages.SUCCESS,
                    )
                return None
        else:
            form = AdjustStockForm(
                initial={"delta": 10, "reason": StockMovement.Reason.RESTOCK}
            )

        return render(
            request,
            "admin/adjust_stock.html",
            {
                "title": "Adjust stock",
                "form": form,
                "products": queryset,
                "opts": self.model._meta,
            },
        )

    @admin.action(description="Export selected to CSV")
    def export_csv(self, request, queryset):
        def rows():
            products = queryset.prefetch_related("variants").iterator(
                chunk_size=EXPORT_CHUNK_SIZE
            )
            for product in products:
                yield [
                    product.id,
                    product.name,
                    product.slug,
                    product.category,
                    self.display_price(product),
                    product.size,
                    product.sellable_stock(),
                    product.created_at,
                ]

        return export_csv_response_or_offload(
            filename="products.csv",
            header=[
                "id",
                "name",
                "slug",
                "category",
                "price",
                "size",
                "stock",
                "created_at",
            ],
            rows=rows,
            row_count_hint=queryset.count(),
        )

    # One wording for both the LogEntry and the flash message.
    DELIST_LOG_MESSAGE = "Bulk action: taken off sale (delisted)."
    RELIST_LOG_MESSAGE = "Bulk action: put back on sale (relisted)."

    def _set_on_sale(self, request, queryset, on_sale):
        """MERCHANT-DELIST's one writer: flip ``is_active`` on the selected rows.

        Delist is a reversible state flip, not inventory: stock and the
        StockMovement ledger stay untouched. Targets are captured before the
        bulk ``update()`` so the LogEntry names exactly the rows that moved.
        """
        targets = list(queryset.filter(is_active=not on_sale))
        if not targets:
            # Idempotent rest state, not an error: a no-op writes no LogEntry,
            # which would claim a mutation that did not happen.
            self.message_user(
                request,
                "The selected products are already "
                + ("on sale." if on_sale else "off sale."),
                messages.INFO,
            )
            return None
        log_message = self.RELIST_LOG_MESSAGE if on_sale else self.DELIST_LOG_MESSAGE
        with transaction.atomic():
            Product.objects.filter(pk__in=[target.pk for target in targets]).update(
                is_active=on_sale
            )
            self.log_bulk_action(request, targets, log_message)
            # The bulk update skips the model's post_save invalidation.
            invalidate_catalogue()
            if on_sale:
                # Relist makes "you can buy it again" true: register the same
                # fan-out for in-stock rows (the claim machinery dedupes).
                for target in Product.objects.filter(
                    pk__in=[t.pk for t in targets], is_active=True
                ):
                    if target.sellable_stock() > 0:
                        Product.register_back_in_stock_release(target)
        self.message_user(
            request,
            f"{len(targets)} product(s) "
            + ("put back on sale." if on_sale else "taken off sale."),
            messages.SUCCESS,
        )
        return None

    @admin.action(description="Take selected products off sale")
    def delist_products(self, request, queryset):
        # Reversible and non-destructive, but it still confirms: the
        # interstitial is about a batch that changes what the storefront sells.
        return self._set_on_sale(request, queryset, on_sale=False)

    @admin.action(description="Put selected products back on sale")
    def relist_products(self, request, queryset):
        return self._set_on_sale(request, queryset, on_sale=True)


@admin.register(ProductVariant)
class ProductVariantAdmin(_NonNegativePriceMixin, _GstFieldsMixin, RoleAwareModelAdmin):
    """Role-gated like ProductAdmin; ``stock`` excluded so variant stock
    only moves through the ledger-keyed adjust_stock paths. The parent
    product is read-only on change (re-parenting would move sellable
    stock between products without the inventory ledger), and the last
    variant of a product cannot be deleted (retire it instead — a
    variant-less product would resurrect its frozen legacy columns)."""

    capability_map = {
        "view": "products.read",
        "add": "products.write",
        "change": "products.write",
        "delete": "products.publish",
    }

    exclude = ("stock",)

    def get_form(self, request, obj=None, change=False, **kwargs):
        labels = dict(kwargs.pop("labels", None) or {})
        if gst_regime_active():
            labels["hsn_code"] = HSN_LABEL
        return super().get_form(request, obj, change=change, labels=labels, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None:
            return fields + ("product",)
        return fields

    @staticmethod
    def _guard_not_last_variant(variant):
        if variant.product.variants.count() <= 1:
            raise ValidationError(
                "Cannot delete the last variant of a product; "
                "retire it (set active off) instead."
            )

    def delete_model(self, request, obj):
        self._guard_not_last_variant(obj)
        return super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        by_product = {}
        for variant in queryset:
            by_product.setdefault(variant.product_id, []).append(variant.id)
        for product_id, variant_ids in by_product.items():
            total = ProductVariant.objects.filter(product_id=product_id).count()
            if len(variant_ids) >= total:
                raise ValidationError(
                    "Cannot delete the last variant of a product; "
                    "retire it (set active off) instead."
                )
        # Bulk delete bypasses ProductVariant.delete(), so re-arm here.
        with transaction.atomic():
            # Before any product row lock: catalogue edits take the advisory
            # lock first, so the reverse order here deadlocks.
            lock_catalogue_aggregates()
            locked = {
                product.pk: product
                for product in Product.objects.select_for_update(no_key=True)
                .filter(pk__in=by_product)
                .order_by("id")
            }
            aggregate_before = {
                pid: product.sellable_stock() for pid, product in locked.items()
            }
            result = super().delete_queryset(request, queryset)
            for pid, product in locked.items():
                if aggregate_before[pid] and product.sellable_stock() == 0:
                    Product._rearm_restock_notifications(product)
            return result

    def delete_view(self, request, object_id, extra_context=None):
        # Surface the last-variant guard as an admin message + redirect
        # instead of an uncaught ValidationError 500 (single and bulk
        # deletes both confirm through this view).
        if request.method == "POST":
            obj = self.get_object(request, object_id) if object_id else None
            # No oracle: staff without delete permission get Django's
            # uniform denial from super().delete_view(), never the
            # last-variant redirect that would leak single-variant status.
            if not self.has_delete_permission(request, obj):
                return super().delete_view(request, object_id, extra_context)
            blocked = False
            if object_id:
                if obj is not None and obj.product.variants.count() <= 1:
                    blocked = True
            else:
                selected = request.POST.getlist("_selected_action")
                if selected:
                    doomed = ProductVariant.objects.filter(pk__in=selected)
                    by_product = {}
                    for variant in doomed:
                        by_product.setdefault(variant.product_id, []).append(variant.id)
                    for product_id, variant_ids in by_product.items():
                        total = ProductVariant.objects.filter(
                            product_id=product_id
                        ).count()
                        if len(variant_ids) >= total:
                            blocked = True
            if blocked:
                messages.error(
                    request,
                    "Cannot delete the last variant of a product; "
                    "retire it (set active off) instead.",
                )
                return HttpResponseRedirect(
                    reverse("admin:products_productvariant_changelist")
                )
        return super().delete_view(request, object_id, extra_context)

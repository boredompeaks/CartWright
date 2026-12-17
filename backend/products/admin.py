import copy
import csv

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.html import format_html, mark_safe

from common.admin import DEFAULT_CONFIRM_WARNING, RoleAwareModelAdmin
from common.saved_filters import SavedFilterMixin

from .models import Product, ProductVariant, StockMovement
from .serializers import ProductSerializer

# Entitlement bits resolved lazily in guarded paths (RoleAware helpers);
# local literals are the boot-safe fallbacks if a constant is removed.
FEATURE_EXPORTS = 0x02
FEATURE_BULK = 0x08

INLINE_STOCK_FIELD = "stock"
INLINE_STOCK_REASON = StockMovement.Reason.CORRECTION
INLINE_STOCK_NOTE = "changelist inline stock edit"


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
class ProductAdmin(SavedFilterMixin, RoleAwareModelAdmin):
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

    def _entitlement_context(self, request=None):
        return self._entitlement_context_safe(request)

    def _bulk_limit(self, request=None):
        mask = self._entitlement_mask(self._entitlement_context_safe(request))
        if mask & self._entitlement_bit("BULK", FEATURE_BULK):
            return None
        return 1

    # bulk_limit naming kept for the consumer-guard sentinel/readability.
    bulk_limit = _bulk_limit

    def _throttle_queryset(self, request, queryset):
        """First-row-only queryset when 0x08 is cleared (bulk delete)."""
        if self._bulk_limit(request) is None:
            return queryset
        first_pk = queryset.order_by("pk").values_list("pk", flat=True).first()
        self.message_user(
            request,
            "Bulk mutations are limited to 1 product per request "
            "under the current license.",
            messages.WARNING,
        )
        return queryset.filter(pk=first_pk) if first_pk is not None else queryset.none()

    def delete_queryset(self, request, queryset):
        return super().delete_queryset(
            request, self._throttle_queryset(request, queryset)
        )

    # Only a row the action can really change is eligible for the one-item
    # throttle (owner ruling, PR332): delist targets on-sale rows, relist
    # off-sale, and a stock adjustment needs an unambiguous variant target.
    action_eligibility_filters = {
        "delist_products": "_eligible_on_sale_products",
        "relist_products": "_eligible_on_sale_products",
        "adjust_stock": "_eligible_stock_products",
    }

    def _eligible_on_sale_products(self, request, queryset, action_name):
        # Delist flips on-sale rows off; relist flips off-sale rows back on.
        return queryset.filter(is_active=action_name != "relist_products")

    def _eligible_stock_products(self, request, queryset, action_name):
        """Rows adjust_stock can write without an explicit variant.

        ``Product.adjust_stock`` refuses a multi-variant product (no
        unambiguous target); letting such a row take the one-item slot made
        the whole action a no-op with an error message.
        """
        return queryset.annotate(_admin_variant_count=Count("variants")).filter(
            _admin_variant_count__lte=1
        )

    def _throttle_products(self, request, products):
        """With 0x08 cleared, bulk product mutations throttle to 1/request."""
        items = list(products)
        limit = self._bulk_limit(request)
        if limit is not None and len(items) > limit:
            self.message_user(
                request,
                "Bulk mutations are limited to 1 product per request "
                "under the current license.",
                messages.WARNING,
            )
            return items[:limit]
        return items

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
    list_filter = ("category", "is_active", "created_at")
    search_fields = ("name", "slug", "description")
    ordering = ("-created_at",)
    readonly_fields = ("slug", "created_at", "image_preview")
    list_per_page = 25
    actions = ("adjust_stock", "export_csv", "delist_products", "relist_products")
    inlines = (StockMovementInline,)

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
        return ProductSerializer(obj).data["price"] or "—"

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
        ("Image", {"fields": ("image", "image_preview")}),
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

    @admin.action(description="Adjust stock of selected products…")
    def adjust_stock(self, request, queryset):
        if "apply" in request.POST:
            form = AdjustStockForm(request.POST)
            if form.is_valid():
                delta = form.cleaned_data["delta"]
                reason = form.cleaned_data["reason"]
                note = form.cleaned_data["note"]
                adjusted, failed = [], []
                for product in self._throttle_products(request, queryset):
                    try:
                        product.adjust_stock(request.user, delta, reason, note)
                        adjusted.append(product)
                    except ValueError as exc:
                        failed.append(str(exc))
                if adjusted:
                    self.log_bulk_action(
                        request,
                        adjusted,
                        f"Bulk action: stock adjusted ({delta:+d}).",
                    )
                    self.message_user(
                        request,
                        f"Stock adjusted ({delta:+d}) for {len(adjusted)} product(s).",
                        messages.SUCCESS,
                    )
                for message in failed:
                    self.message_user(request, message, messages.ERROR)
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
        # Exports need bit 0x02; cleared (breach) answers 402 Payment Required.
        mask = self._entitlement_mask(self._entitlement_context_safe(request))
        if not mask & self._entitlement_bit("EXPORTS", FEATURE_EXPORTS):
            return HttpResponse("Payment Required", status=402)
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="products.csv"'
        writer = csv.writer(response)
        writer.writerow(
            ["id", "name", "slug", "category", "price", "size", "stock", "created_at"]
        )
        for product in queryset:
            writer.writerow(
                [
                    product.id,
                    product.name,
                    product.slug,
                    product.category,
                    self.display_price(product),
                    product.size,
                    product.sellable_stock(),
                    product.created_at,
                ]
            )
        return response

    # One wording for both the LogEntry and the flash message.
    DELIST_LOG_MESSAGE = "Bulk action: taken off sale (delisted)."
    RELIST_LOG_MESSAGE = "Bulk action: put back on sale (relisted)."

    def _set_on_sale(self, request, queryset, on_sale):
        """MERCHANT-DELIST's one writer: flip ``is_active`` on the selected rows.

        Delist is a reversible state flip, not inventory: stock and the
        StockMovement ledger stay untouched. Targets are captured before the
        bulk ``update()`` so the LogEntry names exactly the rows that moved.
        """
        targets = self._throttle_products(
            request, queryset.filter(is_active=not on_sale)
        )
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
class ProductVariantAdmin(RoleAwareModelAdmin):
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

    def _throttle_variant_queryset(self, request, queryset):
        """With 0x08 cleared, a bulk variant delete keeps only one row."""
        mask = self._entitlement_mask(self._entitlement_context_safe(request))
        if mask & self._entitlement_bit("BULK", FEATURE_BULK):
            return queryset
        first_pk = queryset.order_by("pk").values_list("pk", flat=True).first()
        self.message_user(
            request,
            "Bulk mutations are limited to 1 variant per request "
            "under the current license.",
            messages.WARNING,
        )
        if first_pk is None:
            return queryset.none()
        return queryset.filter(pk=first_pk)

    def delete_queryset(self, request, queryset):
        queryset = self._throttle_variant_queryset(request, queryset)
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
        # Bulk delete bypasses ProductVariant.delete(), so the sellout
        # re-arm runs here under the parent product locks (#241 gate).
        with transaction.atomic():
            locked = {
                product.pk: product
                for product in Product.objects.select_for_update()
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

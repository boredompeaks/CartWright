import copy

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.options import IncorrectLookupParameters
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.forms.models import BaseInlineFormSet
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.html import format_html, mark_safe

from backoffice.export import EXPORT_CHUNK_SIZE, csv_stream_response
from backoffice.timezones import format_export_datetime, fresh_site_timezone
from common.admin import DEFAULT_CONFIRM_WARNING, RoleAwareModelAdmin
from common.permissions import user_has_capability
from common.saved_filters import SavedFilterMixin

from .catalogue import invalidate_catalogue
from .models import (
    NON_NEGATIVE_PRICE,
    Product,
    ProductImage,
    ProductVariant,
    StockAdjustmentRefused,
    StockMovement,
    _adjusted_stock,
    _adjustment_target,
    lock_catalogue_aggregates,
    lock_products_for_delete,
)
from .serializers import BULK_ITEMS_LIMIT, ProductSerializer

INLINE_STOCK_FIELD = "stock"
INLINE_STOCK_REASON = StockMovement.Reason.CORRECTION
INLINE_STOCK_NOTE = "changelist inline stock edit"


class ProductActiveFilter(admin.SimpleListFilter):
    """Merchant-titled active filter using Django's existing query parameter."""

    title = "Active?"
    parameter_name = "is_active__exact"

    def lookups(self, request, model_admin):
        return (("1", "Yes"), ("0", "No"))

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        if value not in ("1", "0"):
            raise IncorrectLookupParameters
        return queryset.filter(is_active=value == "1")


class _NonNegativePriceMixin:
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "price" and formfield is not None:
            formfield.validators.append(NON_NEGATIVE_PRICE)
        return formfield


class AdjustStockForm(forms.Form):
    mode = forms.ChoiceField(
        label="Adjustment type",
        choices=(("add", "Add or remove"), ("set", "Set total to")),
        initial="add",
        required=False,
    )
    delta = forms.IntegerField(
        label="Quantity",
        help_text=(
            "Change in stock: positive to add units, negative to remove "
            "(e.g. 20 or -3). For 'Set total to', enter the new stock level."
        ),
    )
    reason = forms.ChoiceField(choices=StockMovement.Reason.choices)
    note = forms.CharField(
        max_length=200,
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("mode") or "add"
        cleaned["mode"] = mode
        quantity = cleaned.get("delta")
        if mode == "set" and quantity is not None and quantity < 0:
            self.add_error("delta", "Stock total cannot be negative.")
        return cleaned


class ProductImageForm(forms.ModelForm):
    def _get_validation_exclusions(self):
        # "One primary" spans the formset: a per-row check would compare against
        # the row being replaced. ``ProductImageInlineFormSet.clean`` owns it.
        return super()._get_validation_exclusions() | {"product"}


class ProductImageInlineFormSet(BaseInlineFormSet):
    MAX_IMAGES = ProductImage.MAX_PER_PRODUCT

    def clean(self):
        super().clean()
        submitted = self.total_form_count()
        if self.management_form.is_valid():
            submitted = self.management_form.cleaned_data.get("TOTAL_FORMS", submitted)
        # The variant migration can pool past the cap: keep those saveable.
        limit = max(self.MAX_IMAGES, self.initial_form_count())
        if submitted - len(self.deleted_forms) > limit:
            raise ValidationError(
                f"A product can have at most {self.MAX_IMAGES} images."
            )
        self._resolve_primary()

    def _resolve_primary(self):
        """A newly ticked primary replaces the old one in the same save."""
        deleted = self.deleted_forms
        ticked = [
            form
            for form in self.forms
            if form not in deleted and form.cleaned_data.get("is_primary")
        ]
        newly = [form for form in ticked if "is_primary" in form.changed_data]
        if len(newly) > 1:
            raise ValidationError("Choose only one primary image.")
        if newly:
            for form in ticked:
                if form is not newly[0]:
                    form.instance.is_primary = False


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    form = ProductImageForm
    formset = ProductImageInlineFormSet
    verbose_name = "Images"
    verbose_name_plural = "Images"
    extra = 0
    max_num = ProductImage.MAX_PER_PRODUCT
    fields = ("preview", "image", "alt_text", "position", "is_primary")
    readonly_fields = ("preview",)
    ordering = ("position", "id")

    def _holds(self, request, capability):
        user = request.user
        return user.is_superuser or user_has_capability(user, capability)

    def has_view_permission(self, request, obj=None):
        return self._holds(request, "products.read")

    def has_add_permission(self, request, obj=None):
        return self._holds(request, "products.write")

    def has_change_permission(self, request, obj=None):
        return self._holds(request, "products.write")

    def has_delete_permission(self, request, obj=None):
        return self._holds(request, "products.publish")

    @admin.display(description="Preview")
    def preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="height:40px;width:auto;'
                'border-radius:3px;" alt="" />',
                obj.image.url,
            )
        return "—"


class ProductVariantForm(forms.ModelForm):
    """Shared admin form: non-negative price and pool-scoped image."""

    class Meta:
        model = ProductVariant
        fields = (
            "name",
            "sku",
            "price",
            "size_value",
            "size_unit",
            "weight_grams",
            "image",
            "is_active",
            "position",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        price = self.fields.get("price")
        if price is not None:
            price.validators.append(NON_NEGATIVE_PRICE)
        image = self.fields.get("image")
        if image is not None and self.instance.pk is not None:
            image.queryset = ProductImage.objects.filter(
                product_id=self.instance.product_id
            )

    def clean(self):
        cleaned = super().clean()
        image = cleaned.get("image")
        if image is not None:
            product = cleaned.get("product")
            product_id = product.pk if product is not None else self.instance.product_id
            if product_id is None:
                product = getattr(self.instance, "product", None)
                product_id = getattr(product, "pk", None)
            if product_id is None or image.product_id != product_id:
                self.add_error(
                    "image",
                    "Variant image must belong to this variant's product.",
                )
        return cleaned


class ProductVariantAdminForm(ProductVariantForm):
    class Meta(ProductVariantForm.Meta):
        fields = ("product",) + ProductVariantForm.Meta.fields


class ProductVariantInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        deleted = set(self.deleted_forms)
        surviving = [
            form
            for form in self.forms
            if form not in deleted
            and not (form.empty_permitted and not form.has_changed())
        ]
        if self.instance.pk is None and len(surviving) < 1:
            raise ValidationError(
                "A product must have at least one variant (what the customer buys)."
            )
        if self.instance.pk is not None and self.initial_form_count() and not surviving:
            raise ValidationError(
                "A product must keep at least one variant; retire it instead."
            )


class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    form = ProductVariantForm
    formset = ProductVariantInlineFormSet
    verbose_name = "Variant"
    verbose_name_plural = "Variants — what customers buy"
    extra = 1
    fields = (
        "name",
        "sku",
        "price",
        "size_value",
        "size_unit",
        "weight_grams",
        "image",
        "is_active",
        "position",
    )
    ordering = ("position", "id")

    def _holds(self, request, capability):
        user = request.user
        return user.is_superuser or user_has_capability(user, capability)

    def has_view_permission(self, request, obj=None):
        return self._holds(request, "products.read")

    def has_add_permission(self, request, obj=None):
        return self._holds(request, "products.write")

    def has_change_permission(self, request, obj=None):
        return self._holds(request, "products.write")

    def has_delete_permission(self, request, obj=None):
        return self._holds(request, "products.publish")

    def get_formset(self, request, obj=None, **kwargs):
        self._parent_obj = obj
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "image" and field is not None:
            obj = getattr(self, "_parent_obj", None)
            field.queryset = (
                ProductImage.objects.filter(product_id=obj.pk)
                if obj is not None and obj.pk is not None
                else ProductImage.objects.none()
            )
        return field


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
class ProductAdmin(_NonNegativePriceMixin, SavedFilterMixin, RoleAwareModelAdmin):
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
    inlines = (ProductImageInline, ProductVariantInline, StockMovementInline)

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
            # Same compat shim for the variant inline, on change only: an add
            # must never skip it, or the product is saved with nothing to sell.
            if (
                isinstance(inline, ProductVariantInline)
                and obj is not None
                and request.method == "POST"
                and "variants-TOTAL_FORMS" not in request.POST
            ):
                continue
            yield formset, inline

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method != "POST":
            return super().changeform_view(request, object_id, form_url, extra_context)
        with transaction.atomic():
            # Saving locks the product before the variant inline asks for this;
            # taken here first to match every other catalogue writer.
            lock_catalogue_aggregates()
            return super().changeform_view(request, object_id, form_url, extra_context)

    @property
    def inline_stock_capability(self):
        """Capability the inline stock cell rides, read off
        ``action_capabilities`` so the affordance and the sanctioned action
        cannot drift apart.
        """
        return self.action_capabilities["adjust_stock"]

    def get_readonly_fields(self, request, obj=None):
        # Legacy price/stock columns are not on the product form any more;
        # stock moves only through the ledger-keyed adjust_stock paths.
        return super().get_readonly_fields(request, obj)

    @admin.display(description="Price")
    def display_price(self, obj):
        return ProductSerializer(obj).get_price(obj) or "—"

    @staticmethod
    def _variant_stock(obj):
        return sum(variant.stock for variant in obj.variants.all() if variant.is_active)

    @admin.display(description="Stock")
    def display_stock(self, obj):
        return self._variant_stock(obj)

    # slug stays out of prepopulated_fields: it is readonly (the model
    # generates it) and prepopulation on a readonly field crashes the template.
    fieldsets = (
        (
            "Product — what it is",
            {
                "fields": (
                    "name",
                    "slug",
                    "category",
                    "description",
                    "tax_code",
                    "hsn_code",
                    "free_shipping",
                ),
                "description": (
                    "What the product is: its name, category, tax classification "
                    "and photos. Variants below are what customers buy: each has "
                    "its own size, price, weight and photo."
                ),
            },
        ),
    )

    def save_related(self, request, form, formsets, change):
        if "images-TOTAL_FORMS" in request.POST:
            # An image with no gallery row would read as "removed" below.
            form.instance.adopt_image_into_gallery()
        super().save_related(request, form, formsets, change)
        if request.method != "POST" or "images-TOTAL_FORMS" not in request.POST:
            return
        if not any(formset.model is ProductImage for formset in formsets):
            return
        product = form.instance
        gallery = list(
            ProductImage.objects.filter(product_id=product.pk).order_by(
                "position", "id"
            )
        )
        chosen = next((row for row in gallery if row.is_primary), None)
        if chosen is None and gallery:
            chosen = gallery[0]
        new_image = chosen.image.name if chosen is not None else None
        if (product.image.name or None) == new_image:
            return
        product.image = new_image
        product.save(update_fields=["image"])

    def get_form(self, request, obj=None, change=False, **kwargs):
        labels = dict(kwargs.pop("labels", None) or {})
        help_texts = dict(kwargs.pop("help_texts", None) or {})
        labels["slug"] = "Web address"
        help_texts["slug"] = (
            "Preview generated from the product name; saved automatically."
        )
        labels["hsn_code"] = "HSN code"
        help_texts["hsn_code"] = (
            "HSN code classifies this product for tax; leave blank if unused."
        )
        help_texts["tax_code"] = (
            "Tax code classifies this product for tax; leave blank if unused."
        )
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
        stock = self._variant_stock(obj)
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
                mode = form.cleaned_data["mode"]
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
                        if mode == "set":
                            items = []
                            skipped = 0
                            for index, row in enumerate(adjusted):
                                variants = variants_by_product.get(row.pk, [])
                                try:
                                    target = _adjustment_target(
                                        row.name, variants, None
                                    )
                                    label = (
                                        row.name
                                        if target is None
                                        else f"{row.name} ({target.name})"
                                    )
                                    current = (
                                        row.stock if target is None else target.stock
                                    )
                                    _adjusted_stock(
                                        Product if target is None else ProductVariant,
                                        label,
                                        current,
                                        delta - current,
                                    )
                                except ValueError as error:
                                    raise StockAdjustmentRefused(
                                        index, str(error)
                                    ) from None
                                row_delta = delta - current
                                if row_delta == 0:
                                    skipped += 1
                                    continue
                                items.append((row, None, row_delta, reason, note))
                            if not items:
                                self.message_user(
                                    request,
                                    "No stock was changed: all selected products "
                                    f"are already at {delta}.",
                                    messages.INFO,
                                )
                                return None
                            Product.bulk_adjust_stock(
                                request.user, items, variants_by_product
                            )
                            changed = [item[0] for item in items]
                            self.log_bulk_action_set(
                                request,
                                changed,
                                f"Bulk action: stock set to {delta}.",
                            )
                            message = (
                                f"Stock set to {delta} for {len(changed)} product(s)."
                            )
                            if skipped:
                                message += f" {skipped} already at {delta}."
                            self.message_user(request, message, messages.SUCCESS)
                            return None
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
        # Snapshot the store timezone once per export, never per row.
        export_tz = fresh_site_timezone()

        def rows():
            products = (
                queryset.prefetch_related(None)
                .prefetch_related(
                    Prefetch(
                        "variants",
                        queryset=ProductVariant.objects.order_by("position", "id"),
                    )
                )
                .iterator(chunk_size=EXPORT_CHUNK_SIZE)
            )
            for product in products:
                for variant in product.variants.all():
                    yield [
                        product.id,
                        product.name,
                        product.slug,
                        product.category,
                        product.is_active,
                        variant.id,
                        variant.name,
                        variant.sku,
                        "" if variant.price is None else str(variant.price),
                        variant.stock,
                        "" if variant.size_value is None else str(variant.size_value),
                        variant.size_unit,
                        "" if variant.weight_grams is None else variant.weight_grams,
                        variant.is_active,
                        format_export_datetime(product.created_at, export_tz),
                    ]

        return csv_stream_response(
            filename="products.csv",
            header=[
                "product_id",
                "product_name",
                "product_slug",
                "product_category",
                "product_is_active",
                "variant_id",
                "variant_name",
                "variant_sku",
                "variant_price",
                "variant_stock",
                "variant_size_value",
                "variant_size_unit",
                "variant_weight_grams",
                "variant_is_active",
                "created_at",
            ],
            rows=rows(),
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
class ProductVariantAdmin(RoleAwareModelAdmin):
    """Role-gated like ProductAdmin; ``stock`` excluded so variant stock
    only moves through the ledger-keyed adjust_stock paths. Tax columns are
    not exposed — the product owns tax. The parent product is read-only on
    change (re-parenting would move sellable stock between products without
    the inventory ledger), and the last variant of a product cannot be
    deleted (retire it instead — a variant-less product would resurrect its
    frozen legacy columns)."""

    capability_map = {
        "view": "products.read",
        "add": "products.write",
        "change": "products.write",
        "delete": "products.publish",
    }

    form = ProductVariantAdminForm
    fields = (
        "product",
        "name",
        "sku",
        "price",
        "size_value",
        "size_unit",
        "weight_grams",
        "image",
        "is_active",
        "position",
    )

    def get_form(self, request, obj=None, change=False, **kwargs):
        self._form_obj = obj
        return super().get_form(request, obj, change=change, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "image" and field is not None:
            obj = getattr(self, "_form_obj", None)
            field.queryset = (
                ProductImage.objects.filter(product_id=obj.pk)
                if obj is not None and obj.pk is not None
                else ProductImage.objects.none()
            )
        return field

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

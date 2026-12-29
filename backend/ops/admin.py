from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils.html import format_html

from common.admin import RoleAwareModelAdmin
from common.audit import log_mutation, model_field_changes
from common.models import AuditEvent
from orders.invoice_pdf import example_invoice, invoice_response, printable

from .models import (
    CLOSED_RETURN_WINDOW_DAYS,
    DEFAULT_RETURN_WINDOW_DAYS,
    InvoiceSettings,
    SiteSettings,
)

admin.site.site_header = "Maison Aurel — store admin"
admin.site.site_title = "Maison Aurel admin"
admin.site.index_title = "Store operations"


@admin.register(SiteSettings)
class SiteSettingsAdmin(RoleAwareModelAdmin):
    """Singleton settings row — no add/delete, only edit."""

    # Settings are the sensitive surface ``settings.manage`` guards:
    # Admin and the superadmin tier above it, and no one else.
    capability_map = {
        "view": "settings.manage",
        "change": "settings.manage",
    }
    list_display = (
        "support_email",
        "support_phone",
        "whatsapp_number",
        "instagram_url",
        "return_window_days",
        "updated_at",
    )
    fieldsets = (
        (
            # ``fieldsets`` is explicit: a field not named here is unreachable
            # in the merchant's only editing surface.
            "Store identity",
            {
                "fields": ("name", "logo", "locale"),
                "description": (
                    "<p>The name and mark the storefront shows. A blank name is "
                    "published as blank, and the frontend falls back to its "
                    "configured name; a logo is published to "
                    "<code>/api/v1/store/config/</code> as an absolute URL.</p>"
                ),
            },
        ),
        (
            "Customer contact channels (blank = hidden on the storefront)",
            {
                "fields": (
                    "support_email",
                    "support_phone",
                    "whatsapp_number",
                    "whatsapp_message",
                    "instagram_url",
                )
            },
        ),
        (
            # Store POLICY the returns gate reads, not a storefront display
            # channel; without its own fieldset the column would be unreachable.
            "Store policy (read by the returns gate; blank = store default)",
            {
                "fields": ("return_window_days",),
                # The fieldset description, not the field's ``help_text``:
                # editing ``help_text`` would write a migration for prose.
                "description": (
                    "<p><strong>Return window.</strong> The days a customer has "
                    "to request a return, counted from delivery where the goods "
                    "have arrived and from the order date otherwise, with the "
                    "last day counted as inside the window. Leave blank to "
                    "publish the store default of "
                    f"{DEFAULT_RETURN_WINDOW_DAYS} days. <strong>Set it to "
                    f"{CLOSED_RETURN_WINDOW_DAYS} to close returns entirely:"
                    " every return request is then refused, whatever the age of "
                    "the order and including one made at the very moment of "
                    "delivery, and the customer is told returns are not "
                    "available rather than that the window expired.</p>"
                ),
            },
        ),
        (
            # Its own fieldset because it changes what every customer sees;
            # the gating that acts on the flag lives elsewhere.
            "Store availability",
            {
                "fields": ("maintenance_mode",),
                "description": (
                    "<p><strong>Maintenance mode</strong> publishes "
                    "<code>maintenance_mode</code> on <code>/api/v1/store/config/</code>. "
                    "The storefront's maintenance page and the gating that sends "
                    "customers to it are SPEC-3-06; this switch only publishes "
                    "the flag.</p>"
                ),
            },
        ),
    )

    def save_model(self, request, obj, form, change):
        """Audit the real before -> after of a settings save (coupon idiom).

        Snapshot from the DB; a save that moves nothing writes no event.
        Reuse CATALOGUE_UPDATED (no settings type exists), by action/model.
        """
        fields = tuple(
            f.name
            for f in obj._meta.concrete_fields
            if f.name not in ("id", "updated_at")
        )
        stored = type(obj).objects.filter(pk=obj.pk).values_list(*fields).first()
        before = dict(zip(fields, stored or (), strict=False))
        super().save_model(request, obj, form, change)
        # FieldFile.__eq__ compares by name, so stored path vs obj.logo diffs
        # only when the logo actually moved.
        changes = model_field_changes(obj, fields, before=before)
        # Retention forbids email/phone in log output, and record() mirrors
        # detail to the log: contact fields audit as moved-but-redacted.
        changes = [
            (name, "<redacted>", "<redacted>")
            if name in ("support_email", "support_phone", "whatsapp_number")
            else (name, before, after)
            for name, before, after in changes
        ]
        if changes:
            log_mutation(
                request,
                obj,
                AuditEvent.EventType.CATALOGUE_UPDATED,
                "site_settings_updated",
                AuditEvent.Source.ADMIN,
                changes=changes,
            )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).filter(pk=1)

    def changelist_view(self, request, extra_context=None):
        # Singleton: send editors straight to the change form.
        obj = self.get_queryset(request).first()
        if obj:
            return redirect("admin:ops_sitesettings_change", object_id=str(obj.pk))
        return super().changelist_view(request, extra_context)


_FROM_SITE_SETTINGS = ("name", "phone", "email")


class InvoiceSettingsForm(forms.ModelForm):
    """Shows the Site settings value in a blank field, ready to edit.

    A value left as shown is stored blank, so it keeps following Site settings.
    """

    class Meta:
        model = InvoiceSettings
        fields = (
            "name",
            "address",
            "gstin",
            "phone",
            "email",
            "footer_note",
            "issue_from",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inherited = InvoiceSettings().seller()
        for name in _FROM_SITE_SETTINGS:
            if name in self.fields and not self.initial.get(name):
                self.initial[name] = self.inherited[name]

    def clean(self):
        data = super().clean()
        for name in _FROM_SITE_SETTINGS:
            if data.get(name) == self.inherited[name]:
                data[name] = ""
        return data


@admin.register(InvoiceSettings)
class InvoiceSettingsAdmin(RoleAwareModelAdmin):
    """Seller details for GST invoices: one row, edit only."""

    capability_map = {
        "view": "settings.manage",
        "change": "settings.manage",
    }
    form = InvoiceSettingsForm
    list_display = ("__str__", "gstin", "updated_at")
    readonly_fields = ("example",)
    fieldsets = (
        (
            "Printed on every new invoice",
            {
                "fields": (
                    "name",
                    "address",
                    "gstin",
                    "phone",
                    "email",
                    "footer_note",
                    "example",
                ),
                "description": (
                    "<p>Address and GSTIN are required before any invoice can be "
                    "issued. Buyer, items and tax come from the order. Invoices "
                    "already issued never change.</p>"
                ),
            },
        ),
    )

    def get_queryset(self, request):
        InvoiceSettings.load()
        return super().get_queryset(request)

    @admin.display(description="Example invoice")
    def example(self, obj):
        return format_html(
            '<a class="button" href="{}" target="_blank">View example invoice</a>'
            " Uses the saved values, so save first.",
            reverse("admin:ops_invoicesettings_example"),
        )

    def get_urls(self):
        example = path(
            "example/",
            self.admin_site.admin_view(self.example_view),
            name="ops_invoicesettings_example",
        )
        return [example, *super().get_urls()]

    def example_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        seller = InvoiceSettings.load().seller()
        if not all(printable(value) for value in seller.values()):
            self.message_user(
                request, "The invoice fonts cannot print this text.", messages.ERROR
            )
            return HttpResponseRedirect(
                reverse("admin:ops_invoicesettings_change", args=[1])
            )
        return invoice_response(example_invoice(seller))

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

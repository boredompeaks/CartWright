from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils.html import format_html

from backoffice.timezones import is_valid_timezone
from backoffice.widgets import SearchableTimezoneWidget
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


class SiteSettingsForm(forms.ModelForm):
    """Merchant-facing labels and help text; model help_text stays untouched."""

    class Meta:
        model = SiteSettings
        fields = (
            "name",
            "logo",
            "locale",
            "timezone",
            "maintenance_mode",
            "support_email",
            "support_phone",
            "whatsapp_number",
            "whatsapp_message",
            "instagram_url",
            "return_window_days",
        )
        labels = {
            "name": "Store name",
            "logo": "Logo",
            "locale": "Language",
            "timezone": "Store time zone",
            "maintenance_mode": "Pause store",
            "support_email": "Support email",
            "support_phone": "Support phone",
            "whatsapp_number": "WhatsApp number",
            "whatsapp_message": "WhatsApp message",
            "instagram_url": "Instagram link",
            "return_window_days": "Return window (days)",
        }
        help_texts = {
            "name": (
                "Shown in your storefront and admin header. Leave blank to use "
                "the storefront's default name."
            ),
            "logo": "Shown beside the store name. Leave blank for no logo.",
            "locale": "Language for your storefront, e.g. en-us.",
            "timezone": (
                "Time zone used for dates, times and exports unless a staff "
                "member picks their own. Leave blank to use the server default."
            ),
            "maintenance_mode": "Turn on to pause the store for customers.",
            "whatsapp_number": (
                "Digits only, including country code, no '+'. Leave blank to "
                "hide WhatsApp."
            ),
            "whatsapp_message": "Message pre-filled when a customer taps WhatsApp.",
            "return_window_days": (
                "Days a customer has to ask for a return after delivery. Leave "
                f"blank for {DEFAULT_RETURN_WINDOW_DAYS} days; set to "
                f"{CLOSED_RETURN_WINDOW_DAYS} to stop accepting returns."
            ),
        }

    def clean_timezone(self):
        value = (self.cleaned_data.get("timezone") or "").strip()
        if value and not is_valid_timezone(value):
            raise forms.ValidationError("Unknown time zone.")
        return value

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["timezone"].widget = SearchableTimezoneWidget()


@admin.register(SiteSettings)
class SiteSettingsAdmin(RoleAwareModelAdmin):
    """Singleton settings row — no add/delete, only edit."""

    form = SiteSettingsForm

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
                "fields": ("name", "logo", "locale", "timezone"),
                "description": (
                    "<p>The store name and logo customers see. Leave the name "
                    "blank to use the storefront's default name; the logo shows "
                    "beside the name.</p>"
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
            "Store policy (blank = store default)",
            {
                "fields": ("return_window_days",),
                "description": (
                    "<p><strong>Return window.</strong> How many days a customer "
                    "has to ask for a return after delivery. Leave blank to use "
                    f"the store default of {DEFAULT_RETURN_WINDOW_DAYS} days. "
                    "Set it to "
                    f"{CLOSED_RETURN_WINDOW_DAYS} to close returns entirely: "
                    "every return request is then declined, whatever the age of "
                    "the order, and the customer is told returns are not "
                    "available rather than that the window expired.</p>"
                ),
            },
        ),
        (
            "Store availability",
            {
                "fields": ("maintenance_mode",),
                "description": (
                    "<p><strong>Pause store</strong> shows a maintenance page to "
                    "customers. Turn it off to reopen the store.</p>"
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

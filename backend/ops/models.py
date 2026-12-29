from zoneinfo import ZoneInfo

from django.core.validators import MaxValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from backoffice.timezones import invalidate_site_timezone_cache

# The return window published when ``return_window_days`` is unset: a POLICY
# constant a merchant edits in the admin, not deployment config.
DEFAULT_RETURN_WINDOW_DAYS = 30

# Policy ceiling on a publishable window, enforced on the FIELD with
# MaxValueValidator so the form refuses it identically on every backend.
MAX_RETURN_WINDOW_DAYS = 3650

# The published value that means RETURNS ARE CLOSED (0), named because the
# model, the returns gate and the admin text must agree on it.
CLOSED_RETURN_WINDOW_DAYS = 0

# The storefront language tag: a merchant-facing choice, mirrored from
# ``LANGUAGE_CODE`` but deliberately not imported from it.
DEFAULT_SITE_LOCALE = "en-us"


class SiteSettings(models.Model):
    """Singleton store configuration, edited in the admin and served to the frontend via GET /api/v1/store/config/."""

    # Blank is a real state ("no override"): the storefront keeps its env
    # fallback.
    name = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text=(
            "Store name shown by the storefront. Leave blank to use the "
            "frontend's configured name."
        ),
    )
    # Blank + null: no logo is valid, and NULL says so rather than an empty
    # string path needing special-casing on read.
    logo = models.ImageField(
        upload_to="branding/",
        blank=True,
        null=True,
        help_text="Store mark shown beside the name. Leave blank for none.",
    )
    locale = models.CharField(
        max_length=35,
        default=DEFAULT_SITE_LOCALE,
        help_text="BCP 47 language tag for the storefront, e.g. en-us.",
    )
    # Blank is a real state ("no override"): dates fall back to the server's
    # configured time zone.
    timezone = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "Time zone used for dates, times and exports unless a staff member "
            "picks their own. Leave blank to use the server default."
        ),
    )
    # Publishing the flag only; the storefront gating that acts on it lives
    # elsewhere.
    maintenance_mode = models.BooleanField(
        default=False,
        help_text="Publish the storefront maintenance flag.",
    )

    support_email = models.EmailField(blank=True, default="")
    support_phone = models.CharField(max_length=32, blank=True, default="")
    whatsapp_number = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="International digits only, no '+'. Leave blank to hide WhatsApp.",
    )
    whatsapp_message = models.CharField(
        max_length=200,
        blank=True,
        default="Hi! I have a question about a fragrance.",
        help_text="Pre-filled message for the WhatsApp deep link.",
    )
    instagram_url = models.URLField(blank=True, default="")
    # Three states: NULL = unset (resolves to ``DEFAULT_RETURN_WINDOW_DAYS``),
    # 0 = returns CLOSED, N > 0 = returns accepted for N days. NULL and 0 are
    # never folded together. The merchant text lives in the admin fieldset
    # description because editing ``help_text`` would write a migration.
    return_window_days = models.PositiveIntegerField(
        blank=True,
        null=True,
        default=None,
        validators=[MaxValueValidator(MAX_RETURN_WINDOW_DAYS)],
        help_text=(
            "Days a customer has to request a return, counted from delivery "
            "where the goods have arrived and from the order date otherwise. "
            f"Leave blank for the store default ({DEFAULT_RETURN_WINDOW_DAYS})."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Site settings"
        verbose_name_plural = "Site settings"

    def save(self, *args, **kwargs):
        self.pk = 1  # singleton
        super().save(*args, **kwargs)
        invalidate_site_timezone_cache()

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def resolved_return_window_days(self):
        """The window the eligibility gate enforces, in days.

        NULL resolves to :data:`DEFAULT_RETURN_WINDOW_DAYS`; a published 0 (``CLOSED_RETURN_WINDOW_DAYS``) is returned as 0 and deliberately not defaulted, so the gate's closed branch stays reachable and the storefront is told the truth.
        """
        if self.return_window_days is None:
            return DEFAULT_RETURN_WINDOW_DAYS
        return self.return_window_days

    def returns_closed(self):
        """Whether this store has published ``CLOSED_RETURN_WINDOW_DAYS`` (0), refusing every return request.

        Compares the raw column with ``==``, never truthiness: 0 is falsy, and a falsy check would also fire on NULL, which is the unset case.
        """
        return self.return_window_days == CLOSED_RETURN_WINDOW_DAYS

    def __str__(self):
        return "Site settings"


class InvoiceSettings(models.Model):
    """Singleton seller details printed on GST invoices, edited in the admin."""

    name = models.CharField(
        "Seller name",
        max_length=120,
        blank=True,
        default="",
        help_text="Blank uses the store name from Site settings.",
    )
    address = models.TextField("Seller address", max_length=500, blank=True, default="")
    gstin = models.CharField(
        "GSTIN",
        max_length=15,
        blank=True,
        default="",
        validators=[
            RegexValidator(
                r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]$",
                "Enter the 15-character GSTIN, in capitals.",
            )
        ],
    )
    phone = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Blank uses the support phone from Site settings.",
    )
    email = models.EmailField(
        blank=True,
        default="",
        help_text="Blank uses the support email from Site settings.",
    )
    footer_note = models.TextField(
        max_length=500,
        blank=True,
        default="",
        help_text="Printed under the totals, e.g. return terms or a thank-you.",
    )
    issue_from = models.DateField(
        "Invoice orders shipped from",
        blank=True,
        null=True,
        help_text="Set to the day the GSTIN is first saved. Orders shipped"
        " earlier are never invoiced automatically.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Invoice settings"
        verbose_name_plural = "Invoice settings"

    def __str__(self):
        return "Invoice settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        if self.address and self.gstin and self.issue_from is None:
            self.issue_from = timezone.localdate(timezone=ZoneInfo("Asia/Kolkata"))
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def seller(self):
        """What an invoice prints: blank fields fall back to Site settings."""
        store = SiteSettings.load()
        return {
            "name": self.name or store.name,
            "address": self.address,
            "gstin": self.gstin,
            "phone": self.phone or store.support_phone,
            "email": self.email or store.support_email,
            "footer": self.footer_note,
        }

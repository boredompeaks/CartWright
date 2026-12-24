"""Startup checks: tax turned on without the settings it needs."""

from django.conf import settings
from django.core import checks

REQUIRED = ("TAX_DEFAULT_COUNTRY", "TAX_SELLER_JURISDICTION")


@checks.register()
def tax_settings(app_configs, **kwargs):
    if not settings.TAX_POLICY_ENABLED:
        return []
    return [
        checks.Error(f"TAX_POLICY_ENABLED needs {name} to be set.", id="tax.E001")
        for name in REQUIRED
        if not getattr(settings, name)
    ]

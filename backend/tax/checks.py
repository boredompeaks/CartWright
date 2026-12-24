"""Startup checks: tax turned on without the settings it needs."""

from django.conf import settings
from django.core import checks

from .regimes import is_registered

REQUIRED = ("TAX_DEFAULT_COUNTRY", "TAX_SELLER_JURISDICTION")


@checks.register()
def tax_settings(app_configs, **kwargs):
    if not settings.TAX_POLICY_ENABLED:
        return []
    errors = [
        checks.Error(f"TAX_POLICY_ENABLED needs {name} to be set.", id="tax.E001")
        for name in REQUIRED
        if not getattr(settings, name)
    ]
    if not is_registered(settings.TAX_REGIME):
        errors.append(
            checks.Error(
                f"TAX_REGIME {settings.TAX_REGIME!r} is not a registered regime.",
                id="tax.E002",
            )
        )
    return errors

"""Boot checks for the shipping-provider seam, the shipping.E001 family.

Registered from ``ShippingConfig.ready`` (the orders.apps precedent): a boot
whose ``SHIPPING_PROVIDER_ADAPTERS`` lists a path that cannot be loaded, or
an adapter that does not conform to ``shipping.provider``'s method tuple,
must fail ``manage.py check`` instead of failing at the first booking. An
empty list (the default) is clean by definition: no adapter, no carrier, and
every existing shipping behaviour stays byte-identical.

Messages name the setting and the missing pieces only -- never a credential.
"""

from django.conf import settings
from django.core.checks import Error, register
from django.utils.module_loading import import_string

from .provider import SHIPPING_ADAPTER_METHODS


def _load_adapter(path):
    """One configured adapter instance, or raise whatever loading raised."""
    return import_string(path)()


@register()
def _shipping_adapter_check(app_configs, **kwargs):
    """Every listed adapter must load and conform to the method tuple."""
    errors = []
    paths = getattr(settings, "SHIPPING_PROVIDER_ADAPTERS", None) or ()
    for path in paths:
        try:
            adapter = _load_adapter(path)
        except Exception as exc:
            errors.append(
                Error(
                    f"SHIPPING_PROVIDER_ADAPTERS entry {path!r} could not be "
                    f"loaded ({type(exc).__name__}: {exc}); no parcel can be "
                    "booked through it until it resolves to a conforming "
                    "adapter class.",
                    hint=(
                        "Point each entry at a zero-argument class "
                        "implementing shipping.provider.ShippingAdapter, or "
                        "remove it (an empty list disables carrier booking)."
                    ),
                    id="shipping.E001",
                )
            )
            continue
        # Enabled-but-credential-less Shiprocket (F2) is a boot error, the
        # F1 pattern for a configured adapter that cannot work: messages
        # name the setting only, never a credential value.
        if getattr(adapter, "code", None) == "shiprocket":
            missing_creds = [
                name
                for name, setting_name in (
                    ("SHIPROCKET_EMAIL", "SHIPROCKET_EMAIL"),
                    ("SHIPROCKET_PASSWORD", "SHIPROCKET_PASSWORD"),
                )
                if not (getattr(settings, setting_name, "") or "").strip()
            ]
            if missing_creds:
                errors.append(
                    Error(
                        "SHIPPING_PROVIDER_ADAPTERS enables the Shiprocket "
                        "adapter but "
                        + ", ".join(missing_creds)
                        + " is not set; no Shiprocket call can authenticate "
                        "until the API-user credentials are configured.",
                        hint=(
                            "Set SHIPROCKET_EMAIL and SHIPROCKET_PASSWORD "
                            "(the Shiprocket API user, env-only), or disable "
                            "Shiprocket (SHIPROCKET_ENABLED=false)."
                        ),
                        id="shipping.E003",
                    )
                )
        # Enabled-but-credential-less Delhivery (F4) is a boot error, the
        # F2 pattern: messages name the settings only, never a credential.
        if getattr(adapter, "code", None) == "delhivery":
            missing_creds = [
                name
                for name in ("DELHIVERY_TOKEN", "DELHIVERY_CLIENT_NAME")
                if not (getattr(settings, name, "") or "").strip()
            ]
            if missing_creds:
                errors.append(
                    Error(
                        "SHIPPING_PROVIDER_ADAPTERS enables the Delhivery "
                        "adapter but "
                        + ", ".join(missing_creds)
                        + " is not set; no Delhivery call can authenticate "
                        "until the static partner token and registered "
                        "client name are configured.",
                        hint=(
                            "Set DELHIVERY_TOKEN and DELHIVERY_CLIENT_NAME "
                            "(env-only), or disable Delhivery "
                            "(DELHIVERY_ENABLED=false)."
                        ),
                        id="shipping.E004",
                    )
                )
            # Delhivery estimates are INR-denominated (domestic Indian
            # shipping); a non-INR store would bill rupees as its own
            # currency. Refuse that config at boot (F4 Devin round).
            if (
                getattr(settings, "DEFAULT_CURRENCY", "") or ""
            ).strip().upper() != "INR":
                errors.append(
                    Error(
                        "SHIPPING_PROVIDER_ADAPTERS enables the Delhivery "
                        "adapter but DEFAULT_CURRENCY is not INR; Delhivery "
                        "quotes are denominated in rupees and cannot price "
                        "a non-INR store.",
                        hint=(
                            "Set DEFAULT_CURRENCY=INR for a Delhivery-backed "
                            "store, or disable Delhivery "
                            "(DELHIVERY_ENABLED=false)."
                        ),
                        id="shipping.E005",
                    )
                )
        # task: PR212-delta1 -- `code` is a str attribute, so it is checked
        # for presence, not callability like the seven methods.
        missing = []
        for name in SHIPPING_ADAPTER_METHODS:
            value = getattr(adapter, name, None)
            if name == "code":
                if not isinstance(value, str) or not value:
                    missing.append(name)
            elif not callable(value):
                missing.append(name)
        if missing:
            errors.append(
                Error(
                    f"SHIPPING_PROVIDER_ADAPTERS entry {path!r} does not "
                    f"conform to ShippingAdapter; missing or non-callable: "
                    f"{', '.join(missing)}.",
                    hint=(
                        "Implement every method in "
                        "shipping.provider.SHIPPING_ADAPTER_METHODS, or "
                        "remove the entry."
                    ),
                    id="shipping.E002",
                )
            )
    return errors

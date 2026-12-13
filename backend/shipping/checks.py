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

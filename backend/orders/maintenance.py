"""Store-availability policy for the order and payment write paths.

Headless by design: this module knows nothing about HTTP, serializers or the
payment gateway. Each entry point asks :func:`maintenance_active` and chooses
its own protocol -- the interactive views answer the uniform 503, while the
signed webhook records the delivery and defers applying it. The payment/stock
event layer on the roadmap calls this same predicate instead of re-reading the
flag or importing the web layer.
"""

from django.apps import apps


def maintenance_active() -> bool:
    """Whether the operator has put the store into maintenance.

    Read on every call, never cached, so clearing the flag takes effect on the
    next request without a restart. The ops model is resolved through the app
    registry because the layer graph admits ``ops -> orders`` but not the
    reverse, and this read must not add a static edge. ``SiteSettings.load()``
    is deliberately not used: its ``get_or_create`` writes the singleton on a
    store that has never saved settings, and this gate runs before any write.
    """
    site_settings = apps.get_model("ops", "SiteSettings")
    return bool(
        site_settings.objects.filter(pk=1)
        .values_list("maintenance_mode", flat=True)
        .first()
    )

"""Shipping provider adapters and parcel defaults.

Imported after the cache guards: that is the order the boot refusals run in."""

import logging
import os

from .carriers import DELHIVERY_ENABLED, SHIPROCKET_ENABLED
from .env import (
    _env_dotted_path_list,
    _env_json_dict,
    _env_positive_int,
    settings_logger_name,
)

# Enabled shipping-provider adapters (shipping.provider.ShoppingAdapter),
# presence in the list = enabled; empty (the default) keeps every existing
# shipping behaviour byte-identical. Per-carrier env switches (e.g. a future
# SHIPROCKET_ENABLED) belong to that carrier's settings glue, not here.
SHIPROCKET_ADAPTER_PATH = "shipping.shiprocket.ShiprocketAdapter"

DELHIVERY_ADAPTER_PATH = "shipping.delhivery.DelhiveryAdapter"


def _shipping_adapters_with_shiprocket(
    paths, shiprocket_enabled, delhivery_enabled=False
):
    """Adapter list with carriers appended only when their switch is on."""
    adapters = list(paths)
    if shiprocket_enabled and SHIPROCKET_ADAPTER_PATH not in adapters:
        adapters.append(SHIPROCKET_ADAPTER_PATH)
    if delhivery_enabled and DELHIVERY_ADAPTER_PATH not in adapters:
        adapters.append(DELHIVERY_ADAPTER_PATH)
    return adapters


SHIPPING_PROVIDER_ADAPTERS = _shipping_adapters_with_shiprocket(
    _env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS"),
    SHIPROCKET_ENABLED,
    DELHIVERY_ENABLED,
)

# Parcel-weight fallback chain: variant weight, then product weight, then this.
SHIPPING_DEFAULT_WEIGHT_GRAMS = _env_positive_int("SHIPPING_DEFAULT_WEIGHT_GRAMS", 500)


def _env_dimensions_cm(name, default):
    """Resolve an ``LxWxH`` centimetre triple, falling back with a warning."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    parts = raw.split("x")
    try:
        values = tuple(int(part) for part in parts)
        if len(values) != 3 or any(value <= 0 for value in values):
            raise ValueError
    except ValueError:
        logging.getLogger(settings_logger_name).warning(
            "Ignoring %s value %r; using %s", name, raw, default
        )
        return default
    return values


# One parcel size for every booking v1: no per-product dimensions exist, so
# carriers that bill by dimensions all see this declared default.
SHIPPING_DEFAULT_DIMENSIONS_CM = _env_dimensions_cm(
    "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
)

# Seller pickup point, settings-only in v1 (no DB model): empty means unset,
# and a real carrier adapter refuses to book without it (F2 glue owns the
# refusal shape).
SHIPPING_PICKUP_ADDRESS = _env_json_dict("SHIPPING_PICKUP_ADDRESS")

SHIPPING_PICKUP_NAME = (os.getenv("SHIPPING_PICKUP_NAME") or "").strip()

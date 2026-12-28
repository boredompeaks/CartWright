"""Carriers, provider adapters and parcel defaults."""

import logging
import os

from .env import (
    SETTINGS_LOGGER,
    _env_bool,
    _env_dotted_path_list,
    _env_json_dict,
    _env_positive_int,
)

SHIPROCKET_ENABLED = _env_bool("SHIPROCKET_ENABLED", False)
SHIPROCKET_EMAIL = (os.getenv("SHIPROCKET_EMAIL") or "").strip()
SHIPROCKET_PASSWORD = os.getenv("SHIPROCKET_PASSWORD") or ""
SHIPROCKET_WEBHOOK_TOKEN = (os.getenv("SHIPROCKET_WEBHOOK_TOKEN") or "").strip()

SHIPROCKET_BASE_URL = (os.getenv("SHIPROCKET_BASE_URL") or "").strip().rstrip(
    "/"
) or "https://apiv2.shiprocket.in/v1/external"

SHIPROCKET_PICKUP_LOCATION = (os.getenv("SHIPROCKET_PICKUP_LOCATION") or "").strip()
SHIPROCKET_QUOTE_TTL_SECONDS = _env_positive_int("SHIPROCKET_QUOTE_TTL_SECONDS", 3600)
SHIPROCKET_TIMEOUT_SECONDS = _env_positive_int("SHIPROCKET_TIMEOUT_SECONDS", 10)

SHIPROCKET_TRACKING_POLL_SECONDS = _env_positive_int(
    "SHIPROCKET_TRACKING_POLL_SECONDS", 900
)

DELHIVERY_ENABLED = _env_bool("DELHIVERY_ENABLED", False)
DELHIVERY_TOKEN = (os.getenv("DELHIVERY_TOKEN") or "").strip()
DELHIVERY_CLIENT_NAME = (os.getenv("DELHIVERY_CLIENT_NAME") or "").strip()
DELHIVERY_WEBHOOK_TOKEN = (os.getenv("DELHIVERY_WEBHOOK_TOKEN") or "").strip()

DELHIVERY_BASE_URL = (os.getenv("DELHIVERY_BASE_URL") or "").strip().rstrip(
    "/"
) or "https://track.delhivery.com"

DELHIVERY_PICKUP_LOCATION = (os.getenv("DELHIVERY_PICKUP_LOCATION") or "").strip()
DELHIVERY_PICKUP_TIME = (os.getenv("DELHIVERY_PICKUP_TIME") or "").strip()
DELHIVERY_QUOTE_TTL_SECONDS = _env_positive_int("DELHIVERY_QUOTE_TTL_SECONDS", 3600)
DELHIVERY_TIMEOUT_SECONDS = _env_positive_int("DELHIVERY_TIMEOUT_SECONDS", 10)

DELHIVERY_TRACKING_POLL_SECONDS = _env_positive_int(
    "DELHIVERY_TRACKING_POLL_SECONDS", 900
)

SHIPROCKET_ADAPTER_PATH = "shipping.shiprocket.ShiprocketAdapter"
DELHIVERY_ADAPTER_PATH = "shipping.delhivery.DelhiveryAdapter"


def _shipping_adapters_with_shiprocket(
    paths, shiprocket_enabled, delhivery_enabled=False
):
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

SHIPPING_DEFAULT_WEIGHT_GRAMS = _env_positive_int("SHIPPING_DEFAULT_WEIGHT_GRAMS", 500)


def _env_dimensions_cm(name, default):
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    parts = raw.split("x")
    try:
        values = tuple(int(part) for part in parts)
        if len(values) != 3 or any(value <= 0 for value in values):
            raise ValueError
    except ValueError:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring %s value %r; using %s", name, raw, default
        )
        return default
    return values


SHIPPING_DEFAULT_DIMENSIONS_CM = _env_dimensions_cm(
    "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
)

SHIPPING_PICKUP_ADDRESS = _env_json_dict("SHIPPING_PICKUP_ADDRESS")
SHIPPING_PICKUP_NAME = (os.getenv("SHIPPING_PICKUP_NAME") or "").strip()

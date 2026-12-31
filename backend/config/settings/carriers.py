"""Carrier switches, credentials, endpoints and polling."""

import os

from .env import _env_bool, _env_positive_int

# Shiprocket (F2, mock-first): default OFF. Credentials are env-only API-user
# credentials (never the panel login); enabling without them fails the
# shipping boot check. Live sandbox verification is a PRE-ENABLE gate.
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

# Delhivery B2C (F4): default OFF. The partner token is static (Delhivery
# FAQ: it never expires) and env-only; enabling without the token or the
# registered client name fails the shipping boot check (shipping.E004).
# DELHIVERY_RATE_CARD is intentionally NOT a setting: quote() prices off
# Delhivery's live charge-estimate endpoint (approximate per its docs,
# cached), so no carrier prices are invented here.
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

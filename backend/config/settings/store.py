"""Catalogue, checkout, order, currency and tax settings."""

import logging
import os
import re
from decimal import Decimal

from django.core.exceptions import ImproperlyConfigured

from common.money import currency_exponent, is_supported_currency, quantize_money

from .env import SETTINGS_LOGGER, _env_bool, _env_int, _env_positive_int

LOW_STOCK_THRESHOLD = _env_int("LOW_STOCK_THRESHOLD", 5)
DASHBOARD_SALES_WINDOW_DAYS = _env_int("DASHBOARD_SALES_WINDOW_DAYS", 30)
PRODUCTS_PAGE_SIZE = _env_int("PRODUCTS_PAGE_SIZE", 12)

# Stale entries are served while the catalogue breaker is open.
CATALOGUE_CACHE_SECONDS = _env_int("CATALOGUE_CACHE_SECONDS", 10)
CATALOGUE_STALE_SECONDS = _env_positive_int("CATALOGUE_STALE_SECONDS", 60)

CATALOGUE_BREAKER_WINDOW_SECONDS = _env_positive_int(
    "CATALOGUE_BREAKER_WINDOW_SECONDS", 30
)

CATALOGUE_BREAKER_FAILURES = _env_positive_int("CATALOGUE_BREAKER_FAILURES", 5)
CATALOGUE_BREAKER_OPEN_SECONDS = _env_positive_int("CATALOGUE_BREAKER_OPEN_SECONDS", 30)
CATALOGUE_RETRY_AFTER_SECONDS = _env_positive_int("CATALOGUE_RETRY_AFTER_SECONDS", 5)
CATALOGUE_LIST_DEADLINE_MS = _env_positive_int("CATALOGUE_LIST_DEADLINE_MS", 800)
CATALOGUE_SEARCH_DEADLINE_MS = _env_positive_int("CATALOGUE_SEARCH_DEADLINE_MS", 1200)
CATALOGUE_FACETS_DEADLINE_MS = _env_positive_int("CATALOGUE_FACETS_DEADLINE_MS", 1500)
CHECKOUT_DEDUP_WINDOW_SECONDS = _env_int("CHECKOUT_DEDUP_WINDOW_SECONDS", 300)

# Keep below Postgres' deadlock_timeout so this work gives way first.
CART_LOCK_WAIT_MS = _env_positive_int("CART_LOCK_WAIT_MS", 150)
ORDER_HISTORY_PAGE_SIZE = _env_int("ORDER_HISTORY_PAGE_SIZE", 10)
ORDER_HISTORY_MAX_PAGE_SIZE = _env_int("ORDER_HISTORY_MAX_PAGE_SIZE", 100)
RETURNS_HISTORY_PAGE_SIZE = _env_int("RETURNS_HISTORY_PAGE_SIZE", 10)
RETURNS_HISTORY_MAX_PAGE_SIZE = _env_int("RETURNS_HISTORY_MAX_PAGE_SIZE", 100)

# Must comfortably exceed a payment session.
RESERVATION_TTL = _env_int("RESERVATION_TTL", 900)
_MONEY_MAX = Decimal("99999999.99")


def _env_money(name, default=None):
    """A non-negative Decimal within the money columns, else the default."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = quantize_money(Decimal(raw))
        usable = value.is_finite()
    except (ArithmeticError, ValueError):
        usable = False
        value = None

    if not usable:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring unparseable or non-finite %s value %r; the rule stays off",
            name,
            raw,
        )
        return default
    if value < Decimal("0.00"):
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring negative %s value %r; the rule stays off", name, raw
        )
        return default
    if value > _MONEY_MAX:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring %s value %r: above %s, the largest amount this store can "
            "hold, so no order could ever reach it; the rule stays off",
            name,
            raw,
            _MONEY_MAX,
        )
        return default
    return value


# Unset means free shipping is off.
SHIPPING_FREE_THRESHOLD = _env_money("SHIPPING_FREE_THRESHOLD")
COD_ENABLED = _env_bool("COD_ENABLED", False)
COD_MAX_ORDER_TOTAL = _env_money("COD_MAX_ORDER_TOTAL", Decimal("10000.00"))
_ISO_4217 = re.compile(r"^[A-Z]{3}$")


def _env_currency(name, default):
    """An ISO 4217 code; one without 2 decimals refuses the boot."""
    raw = os.getenv(name, "").strip().upper()
    if _ISO_4217.fullmatch(raw):
        if not is_supported_currency(raw):
            exponent = currency_exponent(raw)
            detail = (
                "it has no minor unit"
                if exponent is None
                else f"its minor-unit exponent is {exponent}, not 2"
            )
            raise ImproperlyConfigured(
                f"{name}={raw} is not a supported currency: {detail}. "
                "The store's money columns are 2-dp, so only 2-decimal "
                "ISO 4217 currencies can be configured."
            )
        return raw
    if raw:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring unsupported %s value %r; using %s", name, raw, default
        )
    return default


# Env-only: changing it would reprice historical rows.
DEFAULT_CURRENCY = _env_currency("DEFAULT_CURRENCY", "INR")

# Once on, an unresolvable rate refuses checkout.
TAX_POLICY_ENABLED = _env_bool("TAX_POLICY_ENABLED", False)
TAX_REGIME = (os.getenv("TAX_REGIME") or "IN-GST").strip().upper()
TAX_SELLER_JURISDICTION = (os.getenv("TAX_SELLER_JURISDICTION") or "").strip().upper()
TAX_DEFAULT_COUNTRY = (os.getenv("TAX_DEFAULT_COUNTRY") or "").strip().upper()

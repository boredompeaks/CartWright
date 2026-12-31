"""Catalogue, checkout and order settings."""

import logging
import os
from decimal import Decimal

# common.money is pure decimal, so importing it here cannot touch a model before
# the apps are ready.
from common.money import quantize_money

from .env import _env_bool, _env_int, _env_positive_int, settings_logger_name

# A product at or below this many units counts as low stock.
LOW_STOCK_THRESHOLD = _env_int("LOW_STOCK_THRESHOLD", 5)

# The sales-over-time chart covers this many calendar days, ending today.
DASHBOARD_SALES_WINDOW_DAYS = _env_int("DASHBOARD_SALES_WINDOW_DAYS", 30)

# Storefront rows per page; 12 is storefront-appropriate (the old 2 was a dev
# artifact).
PRODUCTS_PAGE_SIZE = _env_int("PRODUCTS_PAGE_SIZE", 12)

# Catalogue read degradation (backpressure slice 4): a short versioned cache
# and a breaker over the expensive catalogue GET. Entries stay readable for the
# stale window, so an open breaker answers from cache instead of 503. The
# defaults are the design's measured values and stay env-tunable for bench runs.
# A fresh window of 0 is meaningful (every entry rebuilds, still served stale);
# a stale window of 0 would disable the degradation answer itself, so it is
# refused.
CATALOGUE_CACHE_SECONDS = _env_int("CATALOGUE_CACHE_SECONDS", 10)

CATALOGUE_STALE_SECONDS = _env_positive_int("CATALOGUE_STALE_SECONDS", 60)

CATALOGUE_BREAKER_WINDOW_SECONDS = _env_positive_int(
    "CATALOGUE_BREAKER_WINDOW_SECONDS", 30
)

CATALOGUE_BREAKER_FAILURES = _env_positive_int("CATALOGUE_BREAKER_FAILURES", 5)
CATALOGUE_BREAKER_OPEN_SECONDS = _env_positive_int("CATALOGUE_BREAKER_OPEN_SECONDS", 30)
CATALOGUE_RETRY_AFTER_SECONDS = _env_positive_int("CATALOGUE_RETRY_AFTER_SECONDS", 5)

# Per-class budget for one catalogue GET (design 2.1): list 800 ms, search
# 1200 ms, facets 1500 ms. A build slower than its budget is a failure of its
# breaker: searches have their own, with the same thresholds.
CATALOGUE_LIST_DEADLINE_MS = _env_positive_int("CATALOGUE_LIST_DEADLINE_MS", 800)

CATALOGUE_SEARCH_DEADLINE_MS = _env_positive_int("CATALOGUE_SEARCH_DEADLINE_MS", 1200)
CATALOGUE_FACETS_DEADLINE_MS = _env_positive_int("CATALOGUE_FACETS_DEADLINE_MS", 1500)

# Duplicate checkout submissions collapse onto the still-payable pending order
# with the identical payload inside this window.
CHECKOUT_DEDUP_WINDOW_SECONDS = _env_int("CHECKOUT_DEDUP_WINDOW_SECONDS", 300)

# How long sign-in and after-capture cart work waits for a row before leaving it
# to a later request or the beat drain. Keep below Postgres' deadlock_timeout,
# so these always give way instead of picking a deadlock victim.
CART_LOCK_WAIT_MS = _env_positive_int("CART_LOCK_WAIT_MS", 150)

# Rows per page and the ceiling a ?page_size caller may request; deployment
# config, not hardcoded.
ORDER_HISTORY_PAGE_SIZE = _env_int("ORDER_HISTORY_PAGE_SIZE", 10)

ORDER_HISTORY_MAX_PAGE_SIZE = _env_int("ORDER_HISTORY_MAX_PAGE_SIZE", 100)

# Rows per page and the ?page_size ceiling for returns, its own pair so the
# store can choose a different density from order history. The return WINDOW is
# deliberately not here: it is merchant policy in ops.SiteSettings.
RETURNS_HISTORY_PAGE_SIZE = _env_int("RETURNS_HISTORY_PAGE_SIZE", 10)

RETURNS_HISTORY_MAX_PAGE_SIZE = _env_int("RETURNS_HISTORY_MAX_PAGE_SIZE", 100)

# Seconds a stock reservation holds units before the reconciler may release
# them; must comfortably exceed a payment session.
RESERVATION_TTL = _env_int("RESERVATION_TTL", 900)

# The largest amount a money column can hold (8 integer digits); a bigger
# threshold is a typo, and the safe reading keeps charging.
_MONEY_MAX = Decimal("99999999.99")


def _env_money(name, default=None):
    """Resolve a money threshold as a Decimal, falling back with a warning.

    NaN, infinity, negative and over-``_MONEY_MAX`` values are refused
    explicitly: ``quantize`` accepts NaN without raising, so the comparison
    would later crash the import.
    """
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
        logging.getLogger(settings_logger_name).warning(
            "Ignoring unparseable or non-finite %s value %r; the rule stays off",
            name,
            raw,
        )
        return default
    if value < Decimal("0.00"):
        logging.getLogger(settings_logger_name).warning(
            "Ignoring negative %s value %r; the rule stays off", name, raw
        )
        return default
    if value > _MONEY_MAX:
        logging.getLogger(settings_logger_name).warning(
            "Ignoring %s value %r: above %s, the largest amount this store can "
            "hold, so no order could ever reach it; the rule stays off",
            name,
            raw,
            _MONEY_MAX,
        )
        return default
    return value


# An order whose merchandise total reaches this amount ships free; unset means
# the rule is off. Rates themselves are staff-managed rows, not config.
SHIPPING_FREE_THRESHOLD = _env_money("SHIPPING_FREE_THRESHOLD")

# Off until the store can take cash: only an explicit true/1/yes/on turns it on.
COD_ENABLED = _env_bool("COD_ENABLED", False)

# Largest order total (Decimal rupees, the stored unit of Order.total_amount)
# a COD checkout may promise; at the cap is allowed, above it refused.
COD_MAX_ORDER_TOTAL = _env_money("COD_MAX_ORDER_TOTAL", Decimal("10000.00"))

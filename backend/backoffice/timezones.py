"""One decided timezone: the store's. Storage stays UTC; staff preferences are
a display correction only and exports always use the store timezone."""

from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

SITE_TIMEZONE_CACHE_KEY = "backoffice:site_timezone"
SITE_TIMEZONE_CACHE_TTL = 300


@lru_cache(maxsize=1)
def _available_timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def is_valid_timezone(name: object) -> bool:
    if not isinstance(name, str) or not name:
        return False
    return name in _available_timezones()


def invalidate_site_timezone_cache() -> None:
    cache.delete(SITE_TIMEZONE_CACHE_KEY)


def _stored_site_timezone_name() -> str:
    site_settings = apps.get_model("ops", "SiteSettings")
    stored = (
        site_settings.objects.filter(pk=1).values_list("timezone", flat=True).first()
    )
    stored_name = stored if isinstance(stored, str) else ""
    if is_valid_timezone(stored_name):
        return stored_name
    if is_valid_timezone(settings.TIME_ZONE):
        return str(settings.TIME_ZONE)
    return "UTC"


def site_timezone_name() -> str:
    """Resolve the store timezone name, cached; never writes to the DB."""
    cached: str | None = cache.get(SITE_TIMEZONE_CACHE_KEY)
    if cached:
        return cached
    name = _stored_site_timezone_name()
    cache.set(SITE_TIMEZONE_CACHE_KEY, name, SITE_TIMEZONE_CACHE_TTL)
    return name


def fresh_site_timezone() -> ZoneInfo:
    """A fresh DB read of the store timezone, snapshotted once per export."""
    return ZoneInfo(_stored_site_timezone_name())


def site_timezone() -> ZoneInfo:
    return ZoneInfo(site_timezone_name())


def resolve_display_timezone(user_pref: str | None = None) -> str:
    """A valid staff preference wins; blank/invalid falls to the store zone."""
    candidate = (user_pref or "").strip()
    if is_valid_timezone(candidate):
        return candidate
    return site_timezone_name()


def format_export_datetime(value: datetime | None, tz: ZoneInfo | None = None) -> str:
    """Localize a datetime into the store timezone as ISO 8601 (space separator,
    explicit UTC offset), e.g. ``2026-01-01 17:30:00+05:30``. None is empty; a
    naive value is treated as wall time in the target zone."""
    if value is None:
        return ""
    zone = tz or site_timezone()
    if timezone.is_naive(value):
        value = value.replace(tzinfo=zone)
    else:
        value = timezone.localtime(value, zone)
    return value.isoformat(sep=" ")

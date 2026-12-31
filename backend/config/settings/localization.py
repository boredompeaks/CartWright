"""Language and time zone."""

import logging
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf.locale import LANG_INFO

from .env import settings_logger_name

# BCP 47 shape: a 2-3 letter primary subtag plus optional alphanumeric subtags.
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*$")


def _env_time_zone(name, default):
    """Resolve an IANA time zone; an unknown value would raise on the first
    localized read, so it falls back with a warning."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError):
        logging.getLogger(settings_logger_name).warning(
            "Ignoring unknown %s value %r; using %s", name, raw, default
        )
        return default
    return raw


def _env_language_code(name, default):
    """Resolve a Django language tag; a value with no shipped translations
    (LANG_INFO) cannot change any string, so it falls back with a warning."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    parts = raw.lower().split("-")
    if _LANGUAGE_TAG.fullmatch(raw) and any(
        "-".join(parts[:i]) in LANG_INFO for i in range(len(parts), 0, -1)
    ):
        return raw
    logging.getLogger(settings_logger_name).warning(
        "Ignoring unsupported %s value %r; using %s", name, raw, default
    )
    return default


LANGUAGE_CODE = _env_language_code("LANGUAGE_CODE", "en-us")
# Languages a staff member may pick for the admin. Not Django's LANGUAGES, which
# also feeds the published ``lang`` enum of the schema endpoint.
ADMIN_LANGUAGES = [
    ("en-us", "English"),
    ("fr", "French"),
    ("sw", "Swahili"),
    ("rw", "Kinyarwanda"),
]

TIME_ZONE = _env_time_zone("TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True

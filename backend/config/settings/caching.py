"""The default and alert caches."""

import os
import stat
import tempfile
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

from .env import _env_dotted_path, _is_test_run

_REDIS_URL = (os.getenv("REDIS_URL") or "").strip()


def _test_redis_location(location):
    """Give tests their own Redis DB, because clear() is FLUSHDB."""
    db = (os.getenv("TEST_REDIS_DB") or "").strip()
    if not db.isdigit():
        db = "13"
    parsed = urlparse(location)
    if parsed.scheme not in ("redis", "rediss"):
        return location
    return parsed._replace(path=f"/{db}").geturl()


def _default_alert_cache_location():
    """A private per-user temp dir.

    FileBasedCache unpickles what it reads, so a directory another user could
    have created is refused.
    """
    uid = os.getuid() if hasattr(os, "getuid") else None
    name = "alert_cache" if uid is None else f"alert_cache-{uid}"
    location = os.path.join(tempfile.gettempdir(), name)
    try:
        os.makedirs(location, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise ImproperlyConfigured(
            f"cannot create the default alert cache at {location}: {exc}. "
            "Set ALERT_CACHE_LOCATION to a writable directory."
        ) from exc
    info = os.lstat(location)
    if not stat.S_ISDIR(info.st_mode) or (uid is not None and info.st_uid != uid):
        raise ImproperlyConfigured(
            f"refusing the default alert cache at {location}: it must be a "
            "real directory owned by this user. "
            "Set ALERT_CACHE_LOCATION to a safe directory."
        )
    os.chmod(location, 0o700)
    if not os.access(location, os.R_OK | os.W_OK | os.X_OK):
        raise ImproperlyConfigured(
            f"refusing the default alert cache at {location}: it is not "
            "readable, writable and searchable by this user. "
            "Set ALERT_CACHE_LOCATION to a writable directory."
        )
    return location


# A declared REDIS_URL shares throttle windows across workers.
_default_cache_backend = _env_dotted_path(
    "CACHE_BACKEND",
    "django.core.cache.backends.redis.RedisCache"
    if _REDIS_URL
    else "django.core.cache.backends.locmem.LocMemCache",
)

_default_cache_location = (os.getenv("CACHE_LOCATION") or "").strip() or (
    _REDIS_URL or "default"
)

if _is_test_run() and (
    _default_cache_backend == "django.core.cache.backends.redis.RedisCache"
):
    _default_cache_location = _test_redis_location(_default_cache_location)

CACHES = {
    "default": {
        "BACKEND": _default_cache_backend,
        "LOCATION": _default_cache_location,
    },
    "alerts": {
        "BACKEND": _env_dotted_path(
            "ALERT_CACHE_BACKEND",
            "django.core.cache.backends.filebased.FileBasedCache",
        ),
        "LOCATION": (os.getenv("ALERT_CACHE_LOCATION") or "").strip()
        or _default_alert_cache_location(),
    },
}

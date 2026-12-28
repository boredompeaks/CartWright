"""The default and alert caches."""

import os
import stat
import tempfile
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

from .env import _env_dotted_path, _is_test_run

# DRF throttles keep history on the default alias, and LocMemCache is
# per-process, so N workers kept N windows. A declared REDIS_URL switches the
# alias to Redis; the alerts alias keeps a shared file cache either way. Under
# the test runner the alias uses its own DB index, because clear() is FLUSHDB.
_REDIS_URL = (os.getenv("REDIS_URL") or "").strip()


def _test_redis_location(location):
    """Point a test run's Redis cache at its own DB index: RedisCache.clear()
    is FLUSHDB and ignores KEY_PREFIX, so only a separate index is a real
    namespace."""
    db = (os.getenv("TEST_REDIS_DB") or "").strip()
    if not db.isdigit():
        db = "13"
    parsed = urlparse(location)
    if parsed.scheme not in ("redis", "rediss"):
        return location
    return parsed._replace(path=f"/{db}").geturl()


def _default_alert_cache_location():
    """The implicit alerts cache dir, created privately or refused.

    A predictable path under the world-writable temp dir can be pre-claimed by
    another local user, and FileBasedCache unpickles whatever it reads there -
    code execution as this account. The name is per-uid so a root build step
    (collectstatic) cannot leave a directory the runtime user must own; create
    it 0700 and accept it only when it is a real directory we own, otherwise
    fail closed and name the env knob.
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
        # BASE_DIR is root-owned in the image, so a non-root worker cannot
        # create alert_cache under it; the temp dir is writable for every user
        # and _default_alert_cache_location refuses a pre-claimed directory.
        "LOCATION": (os.getenv("ALERT_CACHE_LOCATION") or "").strip()
        or _default_alert_cache_location(),
    },
}

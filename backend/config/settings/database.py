"""DATABASES from DATABASE_URL."""

import os
from pathlib import Path
from urllib.parse import unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

from common.db_timeouts import merge_session_options

from .core import DEBUG
from .env import BASE_DIR, _env_bool


def _query_options(query):
    """Forward DATABASE_URL query pairs, so sslmode is not dropped."""
    if not query:
        return {}
    options = {}
    for pair in query.split("&"):
        if not pair or "=" not in pair:
            continue
        key, _, value = pair.partition("=")
        key = unquote(key).strip()
        if key:
            options[key] = unquote(value)
    return options


def _parse_database_url(url):
    """Return (entry, resolved, reason). reason never contains the URL."""
    fallback = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
    if not url:
        return fallback, False, "is not set"
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return fallback, False, "is not a parseable URL (malformed host or port)"
    scheme = parsed.scheme.lower()
    if scheme in ("postgres", "postgresql"):
        name = parsed.path.lstrip("/")
        if not name:
            return fallback, False, "names no database"
        config = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": name,
        }
        if parsed.username:
            config["USER"] = unquote(parsed.username)
        if parsed.password is not None:
            config["PASSWORD"] = unquote(parsed.password)
        if parsed.hostname:
            config["HOST"] = parsed.hostname
        if port is not None:
            config["PORT"] = str(port)
        options = _query_options(parsed.query)
        if options:
            config["OPTIONS"] = options
        return config, True, ""
    if scheme == "sqlite":
        raw = parsed.path
        if raw.startswith("/"):
            raw = raw[1:]
        if not raw:
            return fallback, False, "names no sqlite file"
        name = Path(raw)
        is_absolute = raw.startswith("/") or (len(raw) > 1 and raw[1] == ":")
        return (
            {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": name if is_absolute else BASE_DIR / name,
            },
            True,
            "",
        )
    return (
        fallback,
        False,
        f"has unsupported scheme {scheme!r} (supported: postgres, postgresql, sqlite)",
    )


def _database_from_url(url):
    return _parse_database_url(url)[0]


def _databases_from_url(url, debug):
    """Outside DEBUG, refuse to fall back to the development sqlite file."""
    config, resolved, reason = _parse_database_url(url)
    if not resolved and not debug:
        raise ImproperlyConfigured(
            f"DATABASE_URL {reason}. With DJANGO_DEBUG=false the app refuses "
            f"to fall back to the local sqlite development database "
            f"({BASE_DIR / 'db.sqlite3'}): a production or staging host "
            f"serving developer data is worse than a failed boot. Set "
            f"DATABASE_URL (see backend/.env.example), or run with "
            f"DJANGO_DEBUG=true for local development."
        )
    try:
        config["CONN_MAX_AGE"] = int(os.getenv("DB_CONN_MAX_AGE", "60"))
    except ValueError:
        config["CONN_MAX_AGE"] = 60
    config["CONN_HEALTH_CHECKS"] = _env_bool("DB_CONN_HEALTH_CHECKS", True)
    if config["ENGINE"] == "django.db.backends.postgresql":
        options = config.setdefault("OPTIONS", {})
        options["options"] = merge_session_options(
            options.get("options"), os.getenv("PGOPTIONS", "")
        )
    return {"default": config}


DATABASES = _databases_from_url(os.getenv("DATABASE_URL"), DEBUG)

# One suite per test database, enforced by a file lock.
TEST_RUNNER = "common.test_isolation.LockedDiscoverRunner"

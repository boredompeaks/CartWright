"""DATABASES from DATABASE_URL."""

import os
from pathlib import Path
from urllib.parse import unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

from common.db_timeouts import merge_session_options

from .core import DEBUG
from .env import BASE_DIR, _env_bool


def _query_options(query):
    """Return DATABASES OPTIONS from a DATABASE_URL query string, forwarding bare
    key=value pairs (a repeated key takes its last value, matching libpq).

    Dropping these would leave a remote database connecting without ``sslmode``.
    """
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
    """Return ``(entry, resolved, reason)`` for a DATABASE_URL.

    ``reason`` never includes the URL itself, which carries credentials, and
    ``resolved`` is False for a missing, malformed or unsupported URL.
    """
    fallback = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
    if not url:
        return fallback, False, "is not set"
    try:
        parsed = urlparse(url)
        # Accessing .port validates it: a malformed port raises ValueError.
        port = parsed.port
    except ValueError:
        return fallback, False, "is not a parseable URL (malformed host or port)"
    scheme = parsed.scheme.lower()
    if scheme in ("postgres", "postgresql"):
        # The db name is never a filesystem path, so stripping all leading
        # slashes is safe here and accepts both /name and name forms.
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
        # libpq params (sslmode above all) are part of the URL, not noise: a
        # remote Postgres reached without sslmode carries traffic in the clear.
        options = _query_options(parsed.query)
        if options:
            config["OPTIONS"] = options
        return config, True, ""
    if scheme == "sqlite":
        # Strip one leading slash so sqlite:///db names a file relative to
        # BASE_DIR while four slashes or a drive prefix are absolute; the check
        # is on the raw string because Path.isabs is platform-dependent.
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
    # Unsupported scheme (mysql://, ...): reported, never silently accepted.
    return (
        fallback,
        False,
        f"has unsupported scheme {scheme!r} (supported: postgres, postgresql, sqlite)",
    )


def _database_from_url(url):
    """Return just the DATABASES entry; the boot decision lives in
    ``_databases_from_url``."""
    return _parse_database_url(url)[0]


def _databases_from_url(url, debug):
    """Resolve DATABASES, failing CLOSED outside development.

    A typo'd URL must not boot on developer data; an explicit sqlite URL is still
    honoured in any environment.
    """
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
    # #63: 60s recycles connections so a failover or restarted Postgres cannot
    # strand workers on a dead socket; health checks catch deaths inside that
    # window. 0 means close per request; a malformed int falls back to 60.
    try:
        config["CONN_MAX_AGE"] = int(os.getenv("DB_CONN_MAX_AGE", "60"))
    except ValueError:
        config["CONN_MAX_AGE"] = 60
    config["CONN_HEALTH_CHECKS"] = _env_bool("DB_CONN_HEALTH_CHECKS", True)
    # Bounded by default; a DATABASE_URL ?options=-c pair still wins.
    if config["ENGINE"] == "django.db.backends.postgresql":
        options = config.setdefault("OPTIONS", {})
        # Precedence: URL pair > PGOPTIONS > global default. libpq ignores
        # PGOPTIONS once an options parameter is set, so it is re-applied
        # here; the release scripts use it to lift the caps for migrate.
        options["options"] = merge_session_options(
            options.get("options"), os.getenv("PGOPTIONS", "")
        )
    return {"default": config}


DATABASES = _databases_from_url(os.getenv("DATABASE_URL"), DEBUG)

# Postgres session timeouts (#63): statement 5000 / lock 1000 /
# idle-in-transaction 60000 ms by default, overridable through DATABASE_URL
# options; DatabaseTimeoutMiddleware tightens them per path. The table and
# live verification are in docs/deploy-runbook.md.

# One suite per test database: the runner takes an exclusive file lock keyed on
# the resolved test DB and refuses while another run owns it
# (common/test_isolation.py). In-memory SQLite is process-private and not locked.
TEST_RUNNER = "common.test_isolation.LockedDiscoverRunner"

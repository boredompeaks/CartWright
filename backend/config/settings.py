"""Django settings for the config project.

Every deployment-shaped value is env-driven, and non-development boots fail closed
when a required value is missing.
"""

import base64
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from celery.schedules import crontab, schedule
from corsheaders.defaults import default_headers as _cors_default_headers
from cryptography.fernet import Fernet
from django.conf.locale import LANG_INFO
from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP
from dotenv import load_dotenv

# The repo's one money-rounding rule; common.money is pure decimal, so importing
# it here cannot touch a model before the apps are ready.
from common.capacity import detect_cpu_cores
from common.db_timeouts import merge_session_options
from common.money import currency_exponent, is_supported_currency, quantize_money

# common.sentry's module scope is stdlib-only, so importing it here cannot touch
# a model either; the SDK import stays inside init_sentry, so an unconfigured
# process still never loads it.
from common.sentry import init_sentry
from config.api_tags import TAGS

load_dotenv()
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
# Razorpay signs webhooks with this secret, a different credential from the key
# pair above; the endpoint fails closed (503) while it is unset.
RAZORPAY_WEBHOOK_SECRET = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()


BASE_DIR = Path(__file__).resolve().parent.parent


def _host_list(raw):
    """Split a comma-separated host/origin list, tolerating padding and blanks;
    an untrimmed entry would match nothing."""
    return [entry.strip() for entry in raw.split(",") if entry.strip()]


# Fails CLOSED: an absent DJANGO_DEBUG means DEBUG=False.
DEBUG = os.getenv("DJANGO_DEBUG", "false").lower() == "true"

# "testserver" is what the test runner appends to ALLOWED_HOSTS.
THIS_MACHINE_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]", "testserver"})

_DEVELOPMENT_SECRET_KEY = "unsafe-development-key-change-me"
# Example and test values this repository has published. A value containing a
# marker is refused; a word is too short to match inside a real value.
_PUBLISHED_MARKERS = (
    "change-me",
    "unsafe-development-key",
    "not-a-real-secret",
    "label-transition-test-secret",
    "test-only-dummy",
    "fake-adapter",
    "ci-dummy",
    "concurrency-secret",
    "canary-secret",
    "q-s3-challenge-secret",
    "TESTINGONLY",
    "uat-sink-only",
    "whsec-dlh",
    "whsec_matrix_secret",
    "rzp_test_CI_DUMMY",
    "rzp_test_CONCURRENCY",
)
_PUBLISHED_WORDS = frozenset(
    {"whsec", "secret", "token-1", "rzp_test_abc", "rzp_live_abc", "rzp_live_x"}
)


def _is_published(value):
    value = value.strip().strip("\"'")
    return value in _PUBLISHED_WORDS or any(m in value for m in _PUBLISHED_MARKERS)


def _allows_weak_secrets(debug, argv):
    """A test run, or a debug boot that declares local/ci and names only this
    machine. Nothing left unset grants it."""
    if argv[1:2] == ["test"]:
        return True
    declared = (os.getenv("DJANGO_ENV") or "").strip().lower()
    hosts = _host_list(os.getenv("DJANGO_ALLOWED_HOSTS") or "localhost")
    return debug and declared in {"local", "ci"} and set(hosts) <= THIS_MACHINE_HOSTS


def _is_weak_secret_key(key):
    key = key.strip()
    return (
        len(key) < 32
        or len(set(key)) < 5
        or _is_published(key)
        or "django-insecure-" in key
    )


_WEAK_SECRETS_ALLOWED = _allows_weak_secrets(DEBUG, sys.argv)

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY") or ""
if _WEAK_SECRETS_ALLOWED:
    SECRET_KEY = SECRET_KEY or _DEVELOPMENT_SECRET_KEY
elif _is_weak_secret_key(SECRET_KEY):
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is missing, shorter than 32 characters, or a "
        "placeholder. Set a unique key, for example the output of: "
        "openssl rand -hex 32"
    )


# The environment this deployment separates itself from; declared, validated and
# mandatory outside development.
_VALID_DEPLOY_ENVIRONMENTS = frozenset({"local", "ci", "staging", "production"})


def _deployment_environment(debug):
    """Return the declared deployment environment.

    Development may stay undeclared; every non-debug boot must name it, and an
    unknown value is refused rather than guessed at.
    """
    raw = (os.getenv("DJANGO_ENV") or "").strip().lower()
    if not raw:
        if debug:
            return "local"
        raise ImproperlyConfigured(
            "DJANGO_ENV must name the deployment environment ("
            + ", ".join(sorted(_VALID_DEPLOY_ENVIRONMENTS))
            + ") when DJANGO_DEBUG is false: an environment that cannot be "
            "named cannot be isolated from the others."
        )
    if raw not in _VALID_DEPLOY_ENVIRONMENTS:
        raise ImproperlyConfigured(
            f"Unsupported DJANGO_ENV {raw!r}; expected one of "
            + ", ".join(sorted(_VALID_DEPLOY_ENVIRONMENTS))
            + "."
        )
    return raw


DJANGO_ENV = _deployment_environment(DEBUG)
if DEBUG and DJANGO_ENV == "production":
    raise ImproperlyConfigured(
        "DJANGO_DEBUG=true with DJANGO_ENV=production would publish tracebacks "
        "and settings. Set DJANGO_DEBUG=false."
    )


def _env_hosts(name, default, debug):
    """Return a comma-separated host/origin list, refusing the development
    default outside development."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        if not debug:
            raise ImproperlyConfigured(
                f"{name} must be set explicitly when DJANGO_DEBUG is false "
                f"(comma-separated); the development default {default!r} is "
                f"never a deployed environment's configuration."
            )
        raw = default
    return _host_list(raw)


ALLOWED_HOSTS = _env_hosts("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1", DEBUG)


def _env_bool(name, default):
    """Resolve an env boolean, falling back to the documented default instead of
    raising."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


CSRF_COOKIE_SECURE = _env_bool("CSRF_COOKIE_SECURE", not DEBUG)

# Split-origin SPA: without a parent domain the csrftoken cookie is host-scoped
# to the API and the storefront cannot read it. Empty keeps Django's default.
SESSION_COOKIE_DOMAIN = (os.getenv("SESSION_COOKIE_DOMAIN") or "").strip() or None
CSRF_COOKIE_DOMAIN = (os.getenv("CSRF_COOKIE_DOMAIN") or "").strip() or None
# Must stay false: the SPA reads csrftoken from document.cookie.
CSRF_COOKIE_HTTPONLY = _env_bool("CSRF_COOKIE_HTTPONLY", False)


INSTALLED_APPS = [
    # Swaps the default admin site for one whose login form requires a TOTP code
    # from privileged staff.
    "config.apps.MFAAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Registers the pg_trgm similarity lookups catalogue search uses on PG.
    "django.contrib.postgres",
    "rest_framework",
    # The OpenAPI generator (S10) and its bundled UI assets: [sidecar] ships
    # the Swagger UI / Redoc files so no CDN dist is ever fetched (SECURE_CSP
    # below is self-only).
    "drf_spectacular",
    "drf_spectacular_sidecar",
    # Token tables behind refresh rotation, logout and session invalidation.
    "rest_framework_simplejwt.token_blacklist",
    "products",
    "cart",
    "orders",
    "accounts",
    # Shipping methods/rates and the server-side pricing both estimate and
    # checkout read.
    "shipping",
    # The policy-driven tax engine and its owner-maintained rate table.
    "tax",
    "ops",
    "backoffice",
    "common",
    "corsheaders",
]

MIDDLEWARE = [
    # First so X-Request-ID is on every response, including ones produced above
    # the view and the unhandled-exception 500.
    "common.middleware.RequestIDMiddleware",
    # Above admission, so shed requests are counted too.
    "common.metrics_http.MetricsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Above WhiteNoise, or static short-circuits would escape the policy. The
    # nonce reaches admin templates through the csp context processor below.
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    # Serves STATIC_ROOT from the app process so DEBUG=false still returns admin
    # assets; its documented slot is below SecurityMiddleware.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "common.middleware.ResilientSessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    # Bounded per-process admission (backpressure slice 2): sheds excess with
    # 503 + Retry-After before auth/DB work. After CORS so shed responses keep
    # their CORS headers; before the CSRF/auth stack so shedding is cheap.
    "common.admission.AdmissionControlMiddleware",
    "django.middleware.common.CommonMiddleware",
    "accounts.api_key_auth.RefuseStrayApiKeyMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.sessions.factor_session_middleware",
    # Staff preferences (timezone/language/theme) for /admin/, resolved from
    # the user's row and always deactivated before the next request.
    "backoffice.middleware.StaffPreferenceMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Rewrites ad-hoc {"error": ...} returns into the uniform envelope (or raises
    # under ERROR_ENVELOPE_STRICT, #71); DRF exceptions are enveloped at the
    # source, so each response is wrapped once.
    "common.errors.ErrorEnvelopeMiddleware",
    # Innermost so it sees every view's database error: tightens the thread's
    # Postgres session timeouts by path class and answers a timeout as
    # 503/409 + Retry-After instead of a 500 (backpressure slice 1).
    "common.middleware.DatabaseTimeoutMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                # Puts the request's CSP nonce in template context so admin
                # script/style tags render the same nonce the middleware sends.
                "django.template.context_processors.csp",
                "backoffice.context_processors.backoffice_theme",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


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
    # #63: persistent connections, bounded and health-checked. 60s recycles
    # a connection often enough that a failover, a restarted Postgres or a
    # pooler-side close cannot strand workers on a dead socket for long,
    # without paying a fresh connect per request; health checks then catch
    # a connection that died inside that window before it is handed out.
    # 0 (DB_CONN_MAX_AGE=0) is honoured as Django's close-per-request, and a
    # malformed int falls back to 60 rather than refusing the boot.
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


AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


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
        logging.getLogger(__name__).warning(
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
    logging.getLogger(__name__).warning(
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


STATIC_URL = "static/"

# collectstatic needs a destination; env-driven because container and host
# deployments differ, with the conventional in-backend default.
STATIC_ROOT = os.getenv("DJANGO_STATIC_ROOT") or str(BASE_DIR / "staticfiles")

# USE_FINDERS follows DEBUG so a dev server finds assets without collectstatic;
# production reads only STATIC_ROOT.
WHITENOISE_USE_FINDERS = DEBUG
WHITENOISE_AUTOREFRESH = DEBUG


# Env ints never take the app down at startup: a malformed value falls back.
def _env_int(name, default):
    # Declared before the Email block, which is the first consumer.
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_positive_int(name, default):
    """Resolve an env int the consumer cannot accept zero/negative for.

    ``_env_int`` refuses a value it cannot parse; this refuses one the consumer
    cannot use (``settimeout(0)`` is non-blocking), falling back with a warning.
    """
    value = _env_int(name, default)
    if value < 1:
        logging.getLogger(__name__).warning(
            "Ignoring non-positive %s value %r; using %s", name, value, default
        )
        return default
    return value


EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "true").lower() == "true"
# A local-trial .env must not start as a deployment. Refused here, not by a
# system check: web and worker processes never run checks.
if not DEBUG:
    if DJANGO_ENV == "local" and set(ALLOWED_HOSTS) - THIS_MACHINE_HOSTS:
        raise ImproperlyConfigured(
            "DJANGO_ENV=local is only for a store reached on this machine, but "
            "DJANGO_ALLOWED_HOSTS names other hosts. For a deployment set "
            "DJANGO_ENV=production and remove the local trial lines from .env."
        )
    if DJANGO_ENV == "production" and EMAIL_BACKEND.endswith(".console.EmailBackend"):
        raise ImproperlyConfigured(
            "EMAIL_BACKEND is the console backend in production: no mail is sent "
            "and reset links are written to the logs. Remove EMAIL_BACKEND from "
            ".env and set the EMAIL_* SMTP keys."
        )
# The SMTP socket wait is bounded: an unset value means no timeout, and an
# inline send holds select_for_update row locks for the whole stall, blocking
# checkouts. 10s is several times a healthy handshake and still a bounded failure.
EMAIL_TIMEOUT = _env_positive_int("EMAIL_TIMEOUT", 10)
# Same bounded-failure argument for the gateway: a stalled refund parks every
# other refund for the order behind its lock. The SDK takes it as a per-request
# kwarg, because a constructor timeout would be discarded.
RAZORPAY_TIMEOUT = _env_positive_int("RAZORPAY_TIMEOUT", 10)
# Outbox payloads deliberately keep one-time token material the audit scrubber
# would drop, so deletion on a clock is the control: three days outlives any
# queue backlog and is bounded independently by PASSWORD_RESET_TIMEOUT.
NOTIFICATION_OUTBOX_TTL_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_TTL_SECONDS", 3 * 24 * 60 * 60
)
# The five drain knobs are all deployment properties; see .env.reference.
# Batch size bounds one pass (a ceiling; the pass stops early when idle).
NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE = _env_positive_int(
    "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", 100
)
# MUST exceed EMAIL_TIMEOUT or a second worker can start the same send, and
# should not exceed the drain interval by much.
NOTIFICATION_OUTBOX_LEASE_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_LEASE_SECONDS", 60
)
# Attempts per row before dead-lettering; the only thing that stops a
# permanently failing notification consuming the batch.
NOTIFICATION_OUTBOX_MAX_ATTEMPTS = _env_positive_int(
    "NOTIFICATION_OUTBOX_MAX_ATTEMPTS", 5
)
# base * 2**(attempt-1), capped: base is the first-failure wait and cap the
# longest wait a row ever sits through.
NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS", 30
)
NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS", 3600
)
# PR194-delta1: replay attempts per durable intent before dead-lettering.
NOTIFICATION_INTENT_MAX_ATTEMPTS = _env_positive_int(
    "NOTIFICATION_INTENT_MAX_ATTEMPTS", 5
)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000").rstrip("/")
STOREFRONT_URL = (os.getenv("STOREFRONT_URL") or "").strip()
# Public API origin for signed email links that must land on the backend
# (restock unsubscribe, #241); defaults to FRONTEND_URL for single-origin
# deployments, set it to the API host when the storefront is served apart.
UNSUBSCRIBE_BASE_URL = (os.getenv("UNSUBSCRIBE_BASE_URL") or FRONTEND_URL).rstrip("/")

# REDIS_URL is the single knob for the broker and the result backend; each can be
# overridden. The localhost default carries no password, so a real deployment
# sets its own URL in the environment.
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0").strip()
CELERY_BROKER_URL = (os.getenv("CELERY_BROKER_URL") or REDIS_URL).strip()
CELERY_RESULT_BACKEND = (os.getenv("CELERY_RESULT_BACKEND") or REDIS_URL).strip()

# JSON on every serializer: pickle over a result backend is remote code
# execution. All three already default to json, so this pins the security
# property explicitly rather than inheriting it.
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
# One result write per task buys the queued-vs-stuck distinction.
CELERY_TASK_TRACK_STARTED = True
# The store's time zone, not the host's, so sweeps fire at the same hour
# everywhere.
CELERY_TIMEZONE = TIME_ZONE
# Timezone-aware, so beat's arithmetic does not drift across DST.
CELERY_ENABLE_UTC = True
# False: this project owns LOGGING, and celery must not replace it.
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
# Explicit queue so a shared Redis cannot mix another app's tasks in.
CELERY_TASK_DEFAULT_QUEUE = os.getenv("CELERY_TASK_DEFAULT_QUEUE", "cartwright_store")

# Eager mode is a documented single-host deployment option, not a test setting;
# off by default.
CELERY_TASK_ALWAYS_EAGER = _env_bool("CELERY_TASK_ALWAYS_EAGER", False)


# Cadence values are settings so an operator can read them and a test can
# override them.
CELERY_BEAT_EXPIRE_EVERY_MINUTES = _env_positive_int(
    "CELERY_BEAT_EXPIRE_EVERY_MINUTES", 5
)
CELERY_BEAT_DRAIN_OUTBOX_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_OUTBOX_SECONDS", 60
)
# A capture recorded during maintenance waits for the first tick after the
# store reopens; a minute keeps that backlog from sitting unnoticed.
CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS", 60
)
# Fresh-deploy grace for the drain heartbeat (#122 C4): before the first
# completed drain pass stamps liveness, health stays ok for this long after
# the heartbeat migration was applied, so a deploy judged before beat's
# first tick never flaps. Deliberately a day, not ticks: it only governs the
# never-stamped window (once a stamp exists the five-tick stale rule in
# ops.services governs, and queued mail degrades on the stale-row rule
# regardless), and deploy orderings that start web before beat get the
# grace they need. An idle store whose beat was never started degrades
# only when the grace lapses -- the documented tradeoff.
NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS = _env_positive_int(
    "NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS", 86400
)
# Actual drain cadence (seconds) behind the heartbeat/stale-row expiry in
# ops.services (PR280-devin): unset or non-positive follows
# CELERY_BEAT_DRAIN_OUTBOX_SECONDS, which is correct for Celery beat (the
# five-tick default). Cron deployments running the drain from
# `* * * * *` MUST set this to their cron period (60) when the Celery
# interval is shorter, or /health/ 503s between successful drains.
NOTIFICATION_DRAIN_INTERVAL_SECONDS = _env_int("NOTIFICATION_DRAIN_INTERVAL_SECONDS", 0)
if NOTIFICATION_DRAIN_INTERVAL_SECONDS < 1:
    NOTIFICATION_DRAIN_INTERVAL_SECONDS = None
CELERY_BEAT_PURGE_HOUR = _env_int("CELERY_BEAT_PURGE_HOUR", 3)
# Layer-D reconciliation and purge (#86/#115 residuals, alert-only) are anchored
# to wall-clock crontabs (below), reusing the daily purge precedent: an
# interval entry installed at beat_init would restart its timer on every
# beat recreation, so frequent releases could postpone a daily sweep
# indefinitely, while a crontab always fires at its next wall-clock slot.
# Reconciliation is hourly at :11 (its 24h default window covers a missed
# tick); the purge is daily at CELERY_BEAT_PURGE_HOUR.
# Retention passed to purge_payment_events by its beat task (the command
# itself takes --days with no default, so scheduling must name a window).
PAYMENT_EVENT_RETENTION_DAYS = _env_positive_int("PAYMENT_EVENT_RETENTION_DAYS", 30)
# Held-capture auto-refund writer (#86): OFF by default (alert-only); ON is
# the owner's separate activation call, not this setting's problem to make.
PAYMENT_HELD_CAPTURE_AUTO_REFUND = _env_bool("PAYMENT_HELD_CAPTURE_AUTO_REFUND", False)
# A recorded capture undrained past this age alerts: the drain ticks every
# minute, so 900s is fifteen missed ticks, not one maintenance pause.
RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS = _env_positive_int(
    "RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS", 900
)
# Stranded held-capture intents (crash between reserve and enqueue) are
# re-enqueued on this tick when the auto-refund flag's worker path is live.
CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS = _env_positive_int(
    "CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS", 60
)
# Refund deliveries recorded before their payment was bound wait for this
# durable retry when the post-commit reconcile could not book them; a minute
# matches the capture drain so both queues age alike.
CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS", 60
)

# Stranded-capture healer (D2, parent #86). It drives the same locked capture
# path as the webhook, so the cadence only decides how long captured money sits
# on a pending order when the webhook was missed.
CELERY_BEAT_STRAND_HEAL_SECONDS = _env_positive_int(
    "CELERY_BEAT_STRAND_HEAL_SECONDS", 60
)
# A just-paid order is still being handled by verify/webhook: judge nothing
# inside the reservation window's first minutes.
STRAND_HEAL_MIN_AGE_SECONDS = _env_positive_int("STRAND_HEAL_MIN_AGE_SECONDS", 300)
# Past this age the local-evidence path still heals, but the provider probe
# stops: reconcile_payments and an operator own older divergences.
STRAND_HEAL_MAX_AGE_SECONDS = _env_positive_int("STRAND_HEAL_MAX_AGE_SECONDS", 604800)
# Orders examined per pass (local evidence is then read per order).
STRAND_HEAL_SCAN_BATCH = _env_positive_int("STRAND_HEAL_SCAN_BATCH", 500)
# Gateway reads per pass: the hard bound on provider cost, shared by the
# order probe and every local-evidence path that confirms a payment.
STRAND_HEAL_PROBE_BATCH = _env_positive_int("STRAND_HEAL_PROBE_BATCH", 25)
# One gateway read per order per window; without it an abandoned payment page
# would be re-read on every tick.
STRAND_HEAL_PROBE_COOLDOWN_SECONDS = _env_positive_int(
    "STRAND_HEAL_PROBE_COOLDOWN_SECONDS", 3600
)
# One order can legitimately have several payment attempts; only this many
# captured ones are driven per pass.
STRAND_HEAL_MAX_PAYMENTS_PER_ORDER = _env_positive_int(
    "STRAND_HEAL_MAX_PAYMENTS_PER_ORDER", 3
)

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


def _interval_schedule(seconds):
    """Return a beat entry firing every ``seconds``; crontab cannot express a
    sub-minute cadence. Clamped at 1."""
    return schedule(run_every=max(1, seconds))


def _beat_schedule():
    """Return the beat schedule, keyed by management command name so an
    operator's vocabulary finds each tick.

    Every task calls its command, so the scheduled and manual runs are one
    implementation. The dict is frozen at import; tests override the settings.
    """
    return {
        # Must run well inside RESERVATION_TTL or a hold can sit past its own
        # expiry; 300s is a third of the default, leaving room for late ticks.
        "expire_reservations": {
            "task": "common.tasks.expire_reservations",
            "schedule": crontab(
                minute=f"*/{CELERY_BEAT_EXPIRE_EVERY_MINUTES}",
                hour="*",
                day_of_week="*",
                day_of_month="*",
                month_of_year="*",
            ),
        },
        # Every minute, the floor crontab can express: a retried row waits its
        # backoff plus up to one tick. In seconds because this cadence is the one
        # an operator may want to tune.
        "drain_notification_outbox": {
            "task": "common.tasks.drain_notification_outbox",
            "schedule": _interval_schedule(CELERY_BEAT_DRAIN_OUTBOX_SECONDS),
        },
        # Daily at an off-hour minute: a retention sweep needs no sub-daily
        # cadence, and the off-hour avoids the shared 00:00 spike.
        "purge_notification_outbox": {
            "task": "common.tasks.purge_notification_outbox",
            "schedule": crontab(
                minute="17",
                hour=CELERY_BEAT_PURGE_HOUR,
                day_of_week="*",
                day_of_month="*",
                month_of_year="*",
            ),
        },
        # Invoices are dated by the event, so a late tick costs nothing.
        "issue_gst_documents": {
            "task": "common.tasks.issue_gst_documents",
            "schedule": crontab(
                minute="*",
                hour="*",
                day_of_week="*",
                day_of_month="*",
                month_of_year="*",
            ),
        },
    }


CELERY_BEAT_SCHEDULE = _beat_schedule()

# Money-path sweeps are installed into the live schedule by the beat process
# at startup (config.celery.install_money_path_beat_schedule). Keeping them
# out of the base sweep set means a web/worker process never carries
# scheduling state it does not use; beat composes the complete schedule.
CELERY_BEAT_EXTRA_SCHEDULE = {
    # A signed capture recorded under maintenance is money already in; this
    # tick replays it through the idempotent handler once the store reopens.
    # task: T-20261206-005
    "drain_recorded_captures": {
        "task": "orders.tasks.drain_recorded_captures",
        "schedule": _interval_schedule(CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS),
    },
    # Durable retry for refund deliveries whose post-commit reconcile could
    # not book them (lock timeout, crash): the event row is the queue.
    "drain_recorded_refunds": {
        "task": "orders.tasks.drain_recorded_refunds",
        "schedule": _interval_schedule(CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS),
    },
    # Heal tick for held-capture auto-refund intents reserved but never
    # enqueued (crash window); re-enqueue is idempotent at the seam.
    "reconcile_held_capture_refunds": {
        "task": "orders.tasks.reconcile_held_capture_refunds",
        "schedule": _interval_schedule(CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS),
    },
    # D2 (#86): captured money on a pending order whose verify and webhook
    # both died. Drives the shared capture handler, never a second writer.
    "heal_stranded_captures": {
        "task": "orders.tasks.heal_stranded_captures",
        "schedule": _interval_schedule(CELERY_BEAT_STRAND_HEAL_SECONDS),
    },
    "drain_sale_cleanups": {
        "task": "cart.tasks.drain_sale_cleanups",
        "schedule": _interval_schedule(60),
    },
    # Read-only detector only (#86/#115 residual): no compensation writer is
    # scheduled or implied; divergences alert via ops.alerts as before.
    "reconcile_payments": {
        "task": "ops.tasks.reconcile_payments",
        "schedule": crontab(
            minute="11",
            hour="*",
            day_of_week="*",
            day_of_month="*",
            month_of_year="*",
        ),
    },
    # Frequent: a lapsed attempt refuses its own retry until this records it.
    "sweep_refund_reservations": {
        "task": "orders.tasks.sweep_refund_reservations",
        "schedule": _interval_schedule(300),
        "options": {"expires": 290},
    },
    "purge_payment_events": {
        "task": "orders.tasks.purge_payment_events",
        "schedule": crontab(
            minute="37",
            hour=CELERY_BEAT_PURGE_HOUR,
            day_of_week="*",
            day_of_month="*",
            month_of_year="*",
        ),
    },
}

# Gauges behind the load alerts; an unexecuted tick expires instead of piling up.
CELERY_BEAT_EXTRA_SCHEDULE["collect_load_metrics"] = {
    "task": "ops.tasks.collect_load_metrics",
    "schedule": _interval_schedule(60),
    "options": {"expires": 55},
}
CELERY_BEAT_EXTRA_SCHEDULE["collect_drift_metrics"] = {
    "task": "ops.tasks.collect_drift_metrics",
    "schedule": _interval_schedule(900),
    "options": {"expires": 850},
}

# Tracking poll (F2/F4): registered ONLY when a carrier adapter is enabled,
# so the disabled-by-default beat schedule is byte-identical to before F2.
# The poll task resolves adapters by provider code, so one entry serves both.
if SHIPROCKET_ENABLED or DELHIVERY_ENABLED:
    _poll_seconds = (
        SHIPROCKET_TRACKING_POLL_SECONDS
        if SHIPROCKET_ENABLED
        else DELHIVERY_TRACKING_POLL_SECONDS
    )
    CELERY_BEAT_EXTRA_SCHEDULE["poll_shipment_tracking"] = {
        "task": "shipping.tasks.poll_shipment_tracking",
        "schedule": _interval_schedule(_poll_seconds),
    }


# Mandatory MFA refuses an unenrolled privileged login, so the blocked account
# needs a reachable enrollment URL; the default suits a single-host deployment.
MFA_ENROLL_URL = os.getenv("MFA_ENROLL_URL", f"{FRONTEND_URL}/staff/mfa/enroll")
MEDIA_URL = "/media/"
# Uploads are MEDIA, not STATIC; MEDIA_ROOT is env-driven because a container
# volume and a host deployment differ.
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT") or (BASE_DIR / "media"))

# Importable dotted path only: a filesystem path, URL or trailing dot cannot import.
_DOTTED_PATH = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")


def _env_dotted_path(name, default):
    """Resolve an importable dotted path, refusing a malformed value at boot.

    Only the shape is checked: importing an operator-supplied module at
    settings-import time is out.
    """
    raw = (os.getenv(name) or "").strip() or default
    if not _DOTTED_PATH.fullmatch(raw):
        raise ImproperlyConfigured(
            f"{name} must be an importable dotted Python path (the default is "
            f"{default}); got {raw!r}."
        )
    return raw


# The payment provider adapter (orders.provider.ProviderAdapter). Only the
# shape is resolved here; the class itself is imported lazily by
# orders.provider.get_provider_adapter, never at settings import, and the
# orders boot check (orders.checks) proves it resolves and conforms before
# any money moves.
PAYMENT_PROVIDER_ADAPTER = _env_dotted_path(
    "PAYMENT_PROVIDER_ADAPTER", "orders.provider.RazorpayAdapter"
)

# STORAGES makes the media backend env-switchable with no code change. Defaults
# are Django's own; staticfiles deliberately stays StaticFilesStorage because
# whitenoise serves collectstatic's output.
MEDIA_BACKEND = _env_dotted_path(
    "DJANGO_MEDIA_BACKEND", "django.core.files.storage.FileSystemStorage"
)

# Object-storage options for the S3-compatible backend (R2 or S3). No bucket,
# credential or endpoint lives in the repo; selecting this backend without a
# bucket is refused at boot.
_S3_MEDIA_BACKEND = "storages.backends.s3.S3Storage"


def _env_media_storage_options(backend):
    """STORAGES options for the media backend.

    Only the S3 backend carries any; an unset endpoint means AWS itself, and
    ``file_overwrite=False`` matches FileSystemStorage's collision behaviour.
    """
    if backend != _S3_MEDIA_BACKEND:
        return {}
    bucket = (os.getenv("AWS_STORAGE_BUCKET_NAME") or "").strip()
    if not bucket:
        raise ImproperlyConfigured(
            "DJANGO_MEDIA_BACKEND selects the S3-compatible storage backend "
            "but AWS_STORAGE_BUCKET_NAME is unset or empty; set it (see "
            ".env.reference) or point DJANGO_MEDIA_BACKEND at another backend."
        )
    options = {
        "bucket_name": bucket,
        "file_overwrite": False,
    }
    for env_name, option_name in (
        ("AWS_S3_ENDPOINT_URL", "endpoint_url"),
        ("AWS_S3_REGION_NAME", "region_name"),
        ("AWS_ACCESS_KEY_ID", "access_key"),
        ("AWS_SECRET_ACCESS_KEY", "secret_key"),
        ("AWS_S3_CUSTOM_DOMAIN", "custom_domain"),
    ):
        value = (os.getenv(env_name) or "").strip()
        if value:
            options[option_name] = value
    return options


STORAGES = {
    "default": {
        "BACKEND": MEDIA_BACKEND,
        "OPTIONS": _env_media_storage_options(MEDIA_BACKEND),
    },
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


# A product at or below this many units counts as low stock.
LOW_STOCK_THRESHOLD = _env_int("LOW_STOCK_THRESHOLD", 5)

# The sales-over-time chart covers this many calendar days, ending today.
DASHBOARD_SALES_WINDOW_DAYS = _env_int("DASHBOARD_SALES_WINDOW_DAYS", 30)

# Trusted-device TTL; 0 is a kill switch that puts every privileged login back
# behind a code. Trust is opt-in per device, so this cannot grant one.
MFA_TRUST_DAYS = _env_int("MFA_TRUST_DAYS", 30)
# Signed marker binding a trusted device to the browser that asked (HttpOnly,
# SameSite=Strict), so a stolen password elsewhere still earns the challenge.
MFA_TRUST_COOKIE_NAME = os.getenv("MFA_TRUST_COOKIE_NAME", "mfa_trusted_device")
MFA_TRUST_COOKIE_SAMESITE = os.getenv("MFA_TRUST_COOKIE_SAMESITE", "Strict")

# Failed-attempt budget for the admin login form; DRF's throttles never see that
# plain Django view. An empty value disables the bound.
ADMIN_LOGIN_THROTTLE_RATE = os.getenv("THROTTLE_ADMIN_LOGIN_RATE", "10/min")


# Per-account login backoff (#61): delay doubles per failed login past the
# threshold, capped, and resets on success. Cache-only like every throttle.
ACCOUNT_LOGIN_BACKOFF_THRESHOLD = _env_positive_int(
    "ACCOUNT_LOGIN_BACKOFF_THRESHOLD", 5
)
ACCOUNT_LOGIN_BACKOFF_BASE_SECONDS = _env_positive_int(
    "ACCOUNT_LOGIN_BACKOFF_BASE_SECONDS", 60
)
ACCOUNT_LOGIN_BACKOFF_MAX_SECONDS = _env_positive_int(
    "ACCOUNT_LOGIN_BACKOFF_MAX_SECONDS", 3600
)
ACCOUNT_LOGIN_BACKOFF_WINDOW_SECONDS = _env_positive_int(
    "ACCOUNT_LOGIN_BACKOFF_WINDOW_SECONDS", 900
)

# Signed-challenge hook for the username-enumeration endpoints; unset disables
# it. The minting contract is on _enforce_access_challenge in accounts/views.py.
ACCOUNT_CHALLENGE_SECRET = os.getenv("ACCOUNT_CHALLENGE_SECRET", "")
# Freshness window for a signed challenge; below 1 disables the age check only,
# not the signature.
ACCOUNT_CHALLENGE_MAX_AGE = _env_int("ACCOUNT_CHALLENGE_MAX_AGE", 300)

# Comma-separated admin mailboxes; empty disables alerts.
ALERT_RECIPIENTS = os.getenv("ALERT_RECIPIENTS", "")

# Alert when the last recorded backup_db success is older than this; 0 disables.
BACKUP_ALERT_MAX_AGE_HOURS = _env_int("BACKUP_ALERT_MAX_AGE_HOURS", 26)

# DRF throttles keep history on the default alias, and LocMemCache is
# per-process, so N workers kept N windows. A declared REDIS_URL switches the
# alias to Redis; the alerts alias keeps a shared file cache either way. Under
# the test runner the alias uses its own DB index, because clear() is FLUSHDB.
_REDIS_URL = (os.getenv("REDIS_URL") or "").strip()


def _is_test_run():
    """True for a test-runner invocation; argv is the only signal available at
    settings-import time, before the runner object exists."""
    return "test" in sys.argv[1:]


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
# Per-type dedupe window for the pollable /health/ and dashboard triggers.
ALERT_COOLDOWN_SECONDS = _env_int("ALERT_COOLDOWN_SECONDS", 300)
# At least this many failed payments in the trailing window fires the spike
# alert (defaults: 3 in 300).
PAYMENT_FAILURE_SPIKE_COUNT = _env_int("PAYMENT_FAILURE_SPIKE_COUNT", 3)
PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS = _env_int(
    "PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS", 300
)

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
        logging.getLogger(__name__).warning(
            "Ignoring unparseable or non-finite %s value %r; the rule stays off",
            name,
            raw,
        )
        return default
    if value < Decimal("0.00"):
        logging.getLogger(__name__).warning(
            "Ignoring negative %s value %r; the rule stays off", name, raw
        )
        return default
    if value > _MONEY_MAX:
        logging.getLogger(__name__).warning(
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


def _env_dotted_path_list(name):
    """Resolve a comma-separated list of importable dotted paths, default [].

    Only the shape is checked here (see ``_env_dotted_path``): the classes are
    imported lazily by their loader and step by the boot check, never here.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return []
    paths = [entry.strip() for entry in raw.split(",") if entry.strip()]
    for path in paths:
        if not _DOTTED_PATH.fullmatch(path):
            raise ImproperlyConfigured(
                f"{name} entries must be importable dotted Python paths; got {path!r}."
            )
    return paths


# Enabled shipping-provider adapters (shipping.provider.ShoppingAdapter),
# presence in the list = enabled; empty (the default) keeps every existing
# shipping behaviour byte-identical. Per-carrier env switches (e.g. a future
# SHIPROCKET_ENABLED) belong to that carrier's settings glue, not here.
SHIPROCKET_ADAPTER_PATH = "shipping.shiprocket.ShiprocketAdapter"
DELHIVERY_ADAPTER_PATH = "shipping.delhivery.DelhiveryAdapter"


def _shipping_adapters_with_shiprocket(
    paths, shiprocket_enabled, delhivery_enabled=False
):
    """Adapter list with carriers appended only when their switch is on."""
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

# Parcel-weight fallback chain: variant weight, then product weight, then this.
SHIPPING_DEFAULT_WEIGHT_GRAMS = _env_positive_int("SHIPPING_DEFAULT_WEIGHT_GRAMS", 500)


def _env_dimensions_cm(name, default):
    """Resolve an ``LxWxH`` centimetre triple, falling back with a warning."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    parts = raw.split("x")
    try:
        values = tuple(int(part) for part in parts)
        if len(values) != 3 or any(value <= 0 for value in values):
            raise ValueError
    except ValueError:
        logging.getLogger(__name__).warning(
            "Ignoring %s value %r; using %s", name, raw, default
        )
        return default
    return values


# One parcel size for every booking v1: no per-product dimensions exist, so
# carriers that bill by dimensions all see this declared default.
SHIPPING_DEFAULT_DIMENSIONS_CM = _env_dimensions_cm(
    "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
)


def _env_json_dict(name):
    """Resolve a JSON-object env value, falling back to {} with a warning."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        logging.getLogger(__name__).warning(
            "Ignoring unparseable %s value; using {}", name
        )
        return {}
    return value


# Seller pickup point, settings-only in v1 (no DB model): empty means unset,
# and a real carrier adapter refuses to book without it (F2 glue owns the
# refusal shape).
SHIPPING_PICKUP_ADDRESS = _env_json_dict("SHIPPING_PICKUP_ADDRESS")
SHIPPING_PICKUP_NAME = (os.getenv("SHIPPING_PICKUP_NAME") or "").strip()


# ISO 4217 currency codes are exactly three uppercase letters.
_ISO_4217 = re.compile(r"^[A-Z]{3}$")


def _env_currency(name, default):
    """Resolve an ISO 4217 currency code.

    A malformed code falls back with a warning. A well-formed code whose
    minor-unit exponent the 2-dp money columns cannot represent is a
    deployment error: booting would silently mis-scale every charge, so the
    import fails with a message naming the currency and its exponent.
    """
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
        logging.getLogger(__name__).warning(
            "Ignoring unsupported %s value %r; using %s", name, raw, default
        )
    return default


# The store currency orders are minted and charged in. Env-driven, not
# merchant-editable, because changing it would reprice historical rows.
DEFAULT_CURRENCY = _env_currency("DEFAULT_CURRENCY", "INR")

# Off by default. Once on, an unresolvable rate refuses checkout.
TAX_POLICY_ENABLED = _env_bool("TAX_POLICY_ENABLED", False)
# The registered regime used when a policy row does not name one; GST is the
# launch regime, VAT the second shipped one, downstream registers more.
TAX_REGIME = (os.getenv("TAX_REGIME") or "IN-GST").strip().upper()
# Seller's own jurisdiction (e.g. IN-KA) and the destination country used when
# the checkout address has only a state; both feed place-of-supply resolution.
TAX_SELLER_JURISDICTION = (os.getenv("TAX_SELLER_JURISDICTION") or "").strip().upper()
TAX_DEFAULT_COUNTRY = (os.getenv("TAX_DEFAULT_COUNTRY") or "").strip().upper()

REST_FRAMEWORK = {
    # Fail closed: DRF's own default is AllowAny, so an endpoint that forgets
    # to declare `permission_classes` is open to anonymous callers. Inverting
    # it makes omission safe and forces every deliberately public view to say
    # so out loud (tests/test_permission_allowlist.py holds that registry
    # closed in both directions).
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        # After JWT, so bearer requests short-circuit and gain no CSRF friction;
        # session-cookie requests are CSRF-checked on unsafe methods.
        "common.authentication.SessionCartCSRFAuthentication",
    ),
    # Envelops DRF exceptions before rendering; the middleware above owns only
    # ad-hoc returns, so each response is wrapped once.
    "EXCEPTION_HANDLER": "common.errors.error_envelope_exception_handler",
    # The schema class drf-spectacular registers; without it the generator
    # behind /api/v1/schema/ falls back to DRF's empty default schema.
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # ObjectJSONParser is DRF's JSONParser plus the #72 central guard: a
    # non-object JSON body on a write reads as {} for every endpoint,
    # guarded or not. Form/multipart keep DRF's parsers untouched.
    "DEFAULT_PARSER_CLASSES": [
        "common.parsers.ObjectJSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    # Endpoints opt in with a ``throttle_scope``; views without one are
    # unthrottled.
    # ApiKeyThrottle does nothing unless an API key authenticated the request.
    "DEFAULT_THROTTLE_CLASSES": (
        "rest_framework.throttling.ScopedRateThrottle",
        "accounts.api_key_throttle.ApiKeyThrottle",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "coupon": os.getenv("THROTTLE_COUPON_RATE", "10/min"),
        "invoice": os.getenv("THROTTLE_INVOICE_RATE", "30/min"),
        "cart": os.getenv("THROTTLE_CART_RATE", "60/min"),
        # The guest checkout door gets its own budget, independent of the
        # session-cart funnel it terminates (task: T-20261120-006).
        "checkout_guest": os.getenv("THROTTLE_CHECKOUT_GUEST_RATE", "60/min"),
        "auth": os.getenv("THROTTLE_AUTH_RATE", "10/min"),
        # Dedicated scopes, each default tighter than the shared auth budget:
        # separate counters and knobs.
        "register": os.getenv("THROTTLE_REGISTER_RATE", "5/min"),
        "username-probe": os.getenv("THROTTLE_USERNAME_PROBE_RATE", "5/min"),
        # Tighter than auth: each accepted request sends an email.
        "recovery": os.getenv("THROTTLE_RECOVERY_RATE", "5/min"),
        # Guest claim-code recovery mails on a hit, so it carries the same
        # mail-shaped budget, keyed per (IP, email) by its throttle class.
        "guest_recovery": os.getenv("THROTTLE_GUEST_RECOVERY_RATE", "5/min"),
        # Claim presentations; the per-order attempt lockout on the code row
        # is the authority, this only bounds traffic per (IP, order).
        "guest_claim": os.getenv("THROTTLE_GUEST_CLAIM_RATE", "10/min"),
        # Bounds gateway spend and order-id guessing.
        "payment": os.getenv("PAYMENT_THROTTLE_RATE", "10/min"),
        # Guest payment is keyed by client IP plus the presented token, so one
        # credential cannot spend another caller's budget (task: T-20261120-008).
        "guest_payment": os.getenv("THROTTLE_GUEST_PAYMENT_RATE", "10/min"),
        # Verification also needs a token-independent budget: an anonymous
        # caller can vary or omit the guest token to mint a fresh
        # (IP, token) key, so the verify budget is keyed by IP alone
        # (task: T-20261206-002).
        "guest_verify": os.getenv("THROTTLE_GUEST_VERIFY_RATE", "10/min"),
        # Same outbound-mail shape as the recovery bound.
        "restock": os.getenv("THROTTLE_RESTOCK_RATE", "5/min"),
        # Per-(IP + email) budget for anonymous opt-ins; separate from
        # 'restock' so the mail-bomb shape can be tightened independently.
        "restock-guest": os.getenv("THROTTLE_RESTOCK_GUEST_RATE", "5/min"),
        # Signed-unsubscribe POSTs (#241): bounds repeated writes per IP;
        # the signature itself is the authorization.
        "restock-unsubscribe": os.getenv("THROTTLE_RESTOCK_UNSUBSCRIBE_RATE", "10/min"),
        # Server-to-server bursts, not brute force: signature verification is
        # the defence; this only bounds parsing work.
        "webhook": os.getenv("THROTTLE_WEBHOOK_RATE", "120/min"),
        # The anonymous tracking read carries parcel data and its order-number
        # half is enumerable; this bounds enumeration, not authorization.
        "tracking": os.getenv("THROTTLE_TRACKING_RATE", "60/min"),
    },
    # How many reverse proxies stand in front, deciding whose address an
    # anonymous throttle budget keys on. The default trusts nothing and uses
    # REMOTE_ADDR; set it only behind a proxy that appends the real address and
    # overwrites any client-supplied X-Forwarded-For. The deployed chain is
    # client -> Cloudflare edge -> nginx -> gunicorn, so compose sets 2 and
    # nginx resolves the client (backend/deploy/nginx/perfume-api.conf).
    "NUM_PROXIES": max(0, _env_int("NUM_PROXIES", 0)),
}


def _env_float(name, default):
    """Resolve an env float, falling back with a warning instead of raising."""
    raw = (os.getenv(name) or "").strip() or str(default)
    try:
        return float(raw)
    except ValueError:
        logging.getLogger(__name__).warning(
            "Ignoring unparseable %s value %r; using %s", name, raw, default
        )
        return default


# Admission control (#357): adaptive concurrency, not a fixed cap - AIMD on the
# window p99 and queue delay, so low CPU with low latency never sheds. Off under
# the test runner (its deliberate races would be shaped by the gate);
# tests/test_admission_control.py pins the mechanism and defaults.
# The gate must leave one gthread outside it (health and the shed path run
# there), so a one-thread pool defaults admission off and an explicit opt-in
# still fails the cap check below (PR364-r4).
GUNICORN_THREADS = _env_positive_int("GUNICORN_THREADS", 6)
ADMISSION_ENABLED = _env_bool(
    "ADMISSION_ENABLED", not _is_test_run() and GUNICORN_THREADS > 1
)
# Cores are detected, never hardcoded: the cgroup quota wins inside a
# container, the host count otherwise; the env override is for a wrong probe.
ADMISSION_CPU_CORES = _env_int("ADMISSION_CPU_CORES", 0) or detect_cpu_cores()
# Never below four where the pool allows: payment reserve, staff detail, cart
# and search each keep a slot when the limit shrinks.
ADMISSION_MIN_SLOTS = _env_positive_int(
    "ADMISSION_MIN_SLOTS",
    # An explicit initial limit below four lowers the floor with it.
    max(
        2,
        int(ADMISSION_CPU_CORES),
        min(4, _env_positive_int("ADMISSION_INITIAL_SLOTS", 4)),
    ),
)
_default_max_slots = max(
    ADMISSION_MIN_SLOTS,
    int(ADMISSION_CPU_CORES * 16),
    # Below one CPU, an explicit initial limit of up to 16 must still boot.
    min(16, _env_positive_int("ADMISSION_INITIAL_SLOTS", 4)),
)
if ADMISSION_ENABLED and GUNICORN_THREADS > 1:
    _default_max_slots = min(_default_max_slots, GUNICORN_THREADS - 1)
ADMISSION_MAX_SLOTS = _env_positive_int("ADMISSION_MAX_SLOTS", _default_max_slots)
if ADMISSION_MIN_SLOTS > ADMISSION_MAX_SLOTS:
    ADMISSION_MIN_SLOTS = ADMISSION_MAX_SLOTS
ADMISSION_INITIAL_SLOTS = _env_positive_int(
    "ADMISSION_INITIAL_SLOTS",
    min(ADMISSION_MAX_SLOTS, max(ADMISSION_MIN_SLOTS, int(ADMISSION_CPU_CORES * 4))),
)
if not ADMISSION_MIN_SLOTS <= ADMISSION_INITIAL_SLOTS <= ADMISSION_MAX_SLOTS:
    raise ImproperlyConfigured(
        f"ADMISSION_MIN_SLOTS ({ADMISSION_MIN_SLOTS}) <= "
        f"ADMISSION_INITIAL_SLOTS ({ADMISSION_INITIAL_SLOTS}) <= "
        f"ADMISSION_MAX_SLOTS ({ADMISSION_MAX_SLOTS}) must hold."
    )
# Only the live gate needs a thread outside it: with admission disabled no
# request enters the gate, but the staff health detail still snapshots it, so a
# disabled cap at or above the pool must boot and render instead of 500ing.
if ADMISSION_ENABLED and ADMISSION_MAX_SLOTS >= GUNICORN_THREADS:
    raise ImproperlyConfigured(
        f"ADMISSION_MAX_SLOTS ({ADMISSION_MAX_SLOTS}) must be smaller than "
        f"GUNICORN_THREADS ({GUNICORN_THREADS}); with no thread outside the gate "
        "excess requests queue in gunicorn instead of being shed and health "
        "cannot run. Lower ADMISSION_MAX_SLOTS or raise GUNICORN_THREADS."
    )
# Kept free for the protected class (money); a one-slot deployment has none.
ADMISSION_RESERVED_SLOTS = _env_int(
    "ADMISSION_RESERVED_SLOTS", min(1, ADMISSION_MIN_SLOTS - 1)
)
if ADMISSION_RESERVED_SLOTS >= ADMISSION_MIN_SLOTS:
    raise ImproperlyConfigured(
        f"ADMISSION_RESERVED_SLOTS ({ADMISSION_RESERVED_SLOTS}) must be smaller "
        f"than ADMISSION_MIN_SLOTS ({ADMISSION_MIN_SLOTS}); otherwise every "
        "ordinary request is shed even when idle."
    )
# AIMD control: p99 or queue delay over target multiplies the limit down by the
# factor; under target it adds a slot while Little's Law load uses half of it.
ADMISSION_TARGET_LATENCY_MS = _env_positive_int("ADMISSION_TARGET_LATENCY_MS", 250)
ADMISSION_TARGET_QUEUE_MS = _env_positive_int("ADMISSION_TARGET_QUEUE_MS", 50)
ADMISSION_DECREASE_FACTOR = _env_float("ADMISSION_DECREASE_FACTOR", 0.7)
ADMISSION_ADJUST_EVERY = _env_positive_int("ADMISSION_ADJUST_EVERY", 20)
ADMISSION_EWMA_ALPHA = _env_float("ADMISSION_EWMA_ALPHA", 0.2)
ADMISSION_QUEUE_DECAY = _env_float("ADMISSION_QUEUE_DECAY", 0.5)
ADMISSION_WAIT_MS = _env_int("ADMISSION_WAIT_MS", 50)
ADMISSION_PROTECTED_WAIT_MS = _env_int("ADMISSION_PROTECTED_WAIT_MS", 100)
ADMISSION_MAX_WAITERS = _env_int("ADMISSION_MAX_WAITERS", max(2, GUNICORN_THREADS))
# Emergency override; 0 turns search waiting off.
ADMISSION_SEARCH_WAIT_MS = min(max(_env_int("ADMISSION_SEARCH_WAIT_MS", 250), 0), 600)


def _admission_class_limits():
    """Shipped per-class budgets with ADMISSION_CLASS_LIMITS JSON on top.

    Every shed-able class is bounded so one burst cannot hold the whole
    ordinary pool; the staff detail keeps its single slot. An override is
    validated, not coerced: a typo or a JSON bool must not silently become a
    budget, and a budget above the adaptive ceiling is clamped because the
    global cap already bounds every class at grant time.
    """
    # Beside the thread outside the gate: money reserve, staff detail, and for
    # search also the cart's slot and a thread for a waiting cart.
    listing = max(2, GUNICORN_THREADS - 3)
    limits = {
        "catalogue_search": max(1, GUNICORN_THREADS - 5),
        "catalogue_list": listing,
        "cart": max(2, GUNICORN_THREADS - 1),
        "auth": 2,
        "admin": 1,
        "default": listing,
        "health_detail": 1,
    }
    limits = {cls: min(limit, ADMISSION_MAX_SLOTS) for cls, limit in limits.items()}
    for cls, raw in _env_json_dict("ADMISSION_CLASS_LIMITS").items():
        if cls not in limits:
            logging.getLogger(__name__).warning(
                "Ignoring unknown ADMISSION_CLASS_LIMITS[%s]=%r; classes are %s",
                cls,
                raw,
                ", ".join(sorted(limits)),
            )
            continue
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            logging.getLogger(__name__).warning(
                "Ignoring ADMISSION_CLASS_LIMITS[%s]=%r; budgets are positive ints",
                cls,
                raw,
            )
            continue
        if raw > ADMISSION_MAX_SLOTS:
            logging.getLogger(__name__).warning(
                "Clamping ADMISSION_CLASS_LIMITS[%s]=%r to ADMISSION_MAX_SLOTS=%s",
                cls,
                raw,
                ADMISSION_MAX_SLOTS,
            )
            raw = ADMISSION_MAX_SLOTS
        limits[cls] = raw
    return limits


ADMISSION_CLASS_LIMITS = _admission_class_limits()
ADMISSION_RETRY_AFTER_SECONDS = max(1, _env_int("ADMISSION_RETRY_AFTER_SECONDS", 2))
# A money lease returns its slot after this hold, so one stuck payment cannot
# pin capacity forever. The request itself keeps running (Python threads cannot
# be preempted); gunicorn's worker timeout stays the crash-stop. Exceeds the
# designed 10 s checkout/payment and 20 s webhook budgets.
ADMISSION_MONEY_HOLD_MS = _env_positive_int("ADMISSION_MONEY_HOLD_MS", 30000)


def _version_from(*candidates):
    """The first readable VERSION stamp among candidates, stripped.

    Loud by design: no stamp anywhere is a packaging error, and silently
    inventing a version is how a schema ships the wrong one. The
    Docker image carries backend/VERSION (copied with the sources); a
    checkout carries the repo-root VERSION."""
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    raise RuntimeError(
        "No VERSION stamp found (looked for: "
        + ", ".join(str(candidate) for candidate in candidates)
        + "); refusing to invent a schema version."
    )


def _repo_version():
    """The release VERSION stamp, so the schema version cannot drift from
    releases. Checkouts read the repo-root VERSION; the Docker image
    (backend/ build context, repo root outside it) carries the committed
    backend/VERSION stamp instead. tests/test_openapi_schema.py pins the
    stamp equal to the repo file, this setting equal to both, and the
    no-stamp case raising -- a bump that misses the stamp fails loudly."""
    return _version_from(BASE_DIR.parent / "VERSION", BASE_DIR / "VERSION")


# The OpenAPI contract (S10). Staff-only (owner-approved default D7): the
# schema enumerates the admin and webhook surface, so schema and both UIs
# require is_staff -- anonymous callers are challenged (401: JWT is the
# first authentication class, so it supplies the Bearer challenge) and
# non-staff authenticated callers are refused (403). V1-only:
# config.openapi.only_v1_endpoints keeps every generation (live endpoint and
# the `spectacular` CLI alike) on the /api/v1/ contract. The
# ErrorEnvelope component documents the one wire shape every error takes
# (common/errors.py); annotated operations reference it directly (S12).
SPECTACULAR_SETTINGS = {
    "TITLE": "Cartwright API",
    "DESCRIPTION": (
        "Store and staff API for Cartwright. All paths start with `/api/v1/` "
        "on your store's host.\n\n"
        "**Sign in**\n\n"
        "- Shoppers: `account/storefront/login/`. Staff: `account/login/`. "
        "Send the token as `Authorization: Bearer <access>`.\n"
        "- Integrations: `Authorization: Api-Key <key>`, on operations that "
        "list it. Operations name the scope a key needs; product list and "
        "detail reads take any key, and product delete refuses keys.\n"
        "- Guests: carts use cookies, so on writes send `X-CSRFToken` with the "
        "value of the `csrftoken` cookie; guest orders use "
        "`X-Guest-Order-Token`. A server-side client over HTTPS must also "
        "send `Origin` or `Referer` with the API's own origin on those writes."
        "\n\n"
        "**Idempotency-Key**: checkout and refunds require it. Staff order, "
        "product and stock writes accept it, and API keys must send it there; "
        "other operations ignore it. Use a new value for each action, and "
        "reuse it only to retry that action.\n\n"
        "**Errors** are `{error, code, details}`; carrier webhooks answer with "
        "no body.\n\n"
        "**Money** is usually a decimal string. Refund responses and "
        "`amount_in_rupees` are JSON numbers, and the payment `amount` and "
        "gateway events use minor units."
    ),
    "TAGS": TAGS,
    "VERSION": _repo_version(),
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
    # The schema/UIs are browser pages, so staff reach them with the Django
    # admin session cookie, not a bearer token: JWT stays first (it supplies
    # the 401 challenge for anonymous callers), plain SessionAuthentication
    # recognises the admin session. The DRF default chain cannot do this --
    # its session entry (SessionCartCSRFAuthentication) is a CSRF gate that
    # authenticates nobody. GET-only views, so SessionAuthentication's CSRF
    # enforcement on unsafe methods never engages here.
    "SERVE_AUTHENTICATION": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "PREPROCESSING_HOOKS": ["config.openapi.only_v1_endpoints"],
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "config.openapi.type_blank_string_alternatives",
        "config.openapi.deprecate_aliases",
        "config.openapi.apply_response_notes",
    ],
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    # Redoc search runs in a blob: Web Worker; SECURE_CSP has no worker-src,
    # so the policy blocks it and every search would silently return
    # nothing. Deliberate choice (Devin #251): disable the control rather
    # than ship it broken -- Swagger UI keeps its own filter/search.
    "REDOC_UI_SETTINGS": {"disableSearch": True},
    # Stable, semantic names for enum components that have no model serializer
    # to mint them: without an override the name depends on which serializer
    # happened to emit the choice set first. Existing components are not
    # listed, so their published names cannot change.
    "ENUM_NAME_OVERRIDES": {
        "RefundKindEnum": "orders.models.Refund.Kind",
        "RefundStatusEnum": "orders.models.Refund.Status",
        "PaymentEventOutcomeEnum": "orders.models.PaymentEvent.Outcome",
        "RazorpayWebhookStatusEnum": ["ok", "duplicate"],
    },
    "APPEND_COMPONENTS": {
        "schemas": {
            "ErrorEnvelope": {
                "type": "object",
                "required": ["error", "code", "details"],
                "properties": {
                    "error": {"type": "string"},
                    "code": {"type": "string"},
                    "details": {"type": "object", "additionalProperties": True},
                },
            },
        },
    },
}

# #71 step 1: strict error-envelope mode. When True, ErrorEnvelopeMiddleware
# raises NonEnvelopeErrorResponse instead of rewriting an ad-hoc (or unmatched-
# route) error body, so tests fail at the view site. Default False (rewrite)
# until every ad-hoc site raises a DRF exception; tests opt in per-case.
ERROR_ENVELOPE_STRICT = _env_bool("ERROR_ENVELOPE_STRICT", False)

# Short-lived access token, rotating refresh token: the presented refresh dies
# on rotation, and the blacklist tables make logout/reset revoke sessions.
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(
        seconds=_env_int("JWT_ACCESS_TOKEN_LIFETIME_SECONDS", 900)
    ),
    "REFRESH_TOKEN_LIFETIME": timedelta(
        seconds=_env_int("JWT_REFRESH_TOKEN_LIFETIME_SECONDS", 604800)
    ),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

# The refresh token rides an HttpOnly cookie instead of localStorage;
# SameSite=Lax blocks cross-site POST attachment. Path stays /api/ rather than
# the v1 account mount: setting a narrower path does not delete an
# already-issued /api/ cookie, which is still sent and sorts last (Django
# keeps the last duplicate), so the stale token would shadow the rotated one
# and log the user out. Before narrowing, either wait out the old cookie's
# lifetime or expire the /api/ cookie explicitly.
JWT_REFRESH_COOKIE_NAME = os.getenv("JWT_REFRESH_COOKIE_NAME", "refresh_token")
JWT_REFRESH_COOKIE_PATH = os.getenv("JWT_REFRESH_COOKIE_PATH", "/api/")
JWT_REFRESH_COOKIE_SAMESITE = os.getenv("JWT_REFRESH_COOKIE_SAMESITE", "Lax")


# Dual-accept window for the legacy body-borne refresh token, so an
# already-logged-in browser is not bricked mid-cutover; it never ISSUES one.
# The window closes START + DAYS after the anchor, and a malformed START falls
# back to the default rather than closing early.
def _env_iso_date(name, default):
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return default


JWT_REFRESH_BODY_ACCEPT_ENABLED = _env_bool("JWT_REFRESH_BODY_ACCEPT_ENABLED", True)
JWT_REFRESH_BODY_ACCEPT_START = _env_iso_date(
    "JWT_REFRESH_BODY_ACCEPT_START", date(2026, 10, 15)
)
JWT_REFRESH_BODY_ACCEPT_DAYS = _env_int("JWT_REFRESH_BODY_ACCEPT_DAYS", 90)

# The session cookie carries cart identity; Lax blocks cross-site POST
# attachment, with server-side CSRF enforcement as the actual gate.
SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")

# Session/cookie ages (#63) are deliberately NOT set here, so the values in
# force are Django's own defaults on the pinned Django -- SESSION_COOKIE_AGE
# 1209600 (two weeks, with SESSION_EXPIRE_AT_BROWSER_CLOSE False) and
# CSRF_COOKIE_AGE 31449600 (52 weeks) -- in every environment. Setting a
# SESSION_COOKIE_AGE/CSRF_COOKIE_AGE env var has no effect until a line
# here reads it; the JWT pair above (access 900s by default, refresh
# 604800s, env-overridable) is the sign-in lifetime that does read env.
# DatabaseConnectionContractTests pins these literals.

# Both loopback spellings of the dev storefront, so a 127.0.0.1 page talks to
# the API on the same host; refused outside development for CSRF.
DEV_FRONTEND_ORIGINS = "http://localhost:3000,http://127.0.0.1:3000"

CORS_ALLOWED_ORIGINS = _host_list(
    os.getenv("CORS_ALLOWED_ORIGINS", DEV_FRONTEND_ORIGINS)
)
CSRF_TRUSTED_ORIGINS = _env_hosts("CSRF_TRUSTED_ORIGINS", DEV_FRONTEND_ORIGINS, DEBUG)

# PRISTINE-13d2a (#52 P0 prerequisite): the key that encrypts secrets at rest
# (common.fields.EncryptedCharField; the first consumer is the TOTP device
# secret). Fernet wants exactly 32 random bytes in urlsafe base64, so an
# explicit value is validated HERE: a typo'd key must fail the boot, not the
# first staff login. With no key, development (DEBUG, or the test runner's
# argv) derives one deterministically from SECRET_KEY so a row written before
# a restart still decrypts, and every other boot is REFUSED - a missing key
# that silently downgraded the column to plaintext is the defect this avoids.
#
# Deliberately resolved AFTER the other SPEC-22-03 boot guards: a boot that is
# missing two keys must still name the one the operator was already looking
# at, and the deployment-contract pins assert that by name.
_TOTP_KEY_LABEL = b"cartwright-store/totp-encryption-key/v1:"


def _derive_development_totp_key(secret_key):
    """The deterministic development Fernet key, derived from SECRET_KEY.

    Deterministic on purpose: a test database or a long-lived dev database
    keeps rows written before this process started, and a random per-process
    key would make every one of them undecryptable. Derived rather than
    written down so no usable key exists in the repository; it is still only
    a development convenience, which is why the resolver admits it only where
    DEBUG or a test run already permits an unconfigured secret.
    """
    if not secret_key:
        raise ImproperlyConfigured(
            "SECRET_KEY is empty, so a development TOTP encryption key cannot "
            "be derived; set DJANGO_SECRET_KEY or TOTP_ENCRYPTION_KEY."
        )
    digest = hashlib.sha256(_TOTP_KEY_LABEL + secret_key.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def _totp_encryption_key(raw, secret_key, debug, test_run):
    """Resolve TOTP_ENCRYPTION_KEY, refusing a boot that cannot encrypt.

    A supplied key is shape-checked (Fernet, not merely "non-empty") because a
    malformed key accepted at boot would fail on the first encrypted write.
    Without one, DEBUG and the test runner get the derived development key and
    ONE warning; every other environment is refused by name. The refusal is
    the point: the field raises on a missing key at use time anyway, and this
    moves that failure to the boot where an operator can see it.
    """
    key = (raw or "").strip()
    if key:
        try:
            Fernet(key)
        except ValueError as exc:
            raise ImproperlyConfigured(
                "TOTP_ENCRYPTION_KEY is not a Fernet key: it must be exactly "
                "32 random bytes, urlsafe-base64 encoded (44 characters). "
                'Generate one with: python -c "from cryptography.fernet '
                'import Fernet; print(Fernet.generate_key().decode())"'
            ) from exc
        return key
    if not (debug or test_run):
        raise ImproperlyConfigured(
            "TOTP_ENCRYPTION_KEY must be set when DJANGO_DEBUG is false: "
            "without it TOTP secrets could only be stored in plaintext, and "
            "booting with encryption silently off is the defect this refuses. "
            "Set a Fernet key (see backend/.env.example)."
        )
    logging.getLogger(__name__).warning(
        "TOTP_ENCRYPTION_KEY is unset; deriving a development key from "
        "DJANGO_SECRET_KEY. Rows written this way cannot be read by a "
        "deployment with a different SECRET_KEY or a real TOTP_ENCRYPTION_KEY."
    )
    return _derive_development_totp_key(secret_key)


TOTP_ENCRYPTION_KEY = _totp_encryption_key(
    os.getenv("TOTP_ENCRYPTION_KEY"),
    SECRET_KEY,
    DEBUG,
    _is_test_run(),
)
# A key of near-identical bytes is a placeholder, never 32 random ones.
if (
    not _WEAK_SECRETS_ALLOWED
    and len(set(base64.urlsafe_b64decode(TOTP_ENCRYPTION_KEY))) < 5
):
    raise ImproperlyConfigured(
        "TOTP_ENCRYPTION_KEY is a placeholder. Set a unique key, for example "
        "the output of: openssl rand -base64 32 | tr '+/' '-_'"
    )

# Blank means "not configured" and stays allowed.
if not _WEAK_SECRETS_ALLOWED:
    for _name, _value in (
        ("RAZORPAY_KEY_ID", RAZORPAY_KEY_ID),
        ("RAZORPAY_KEY_SECRET", RAZORPAY_KEY_SECRET),
        ("RAZORPAY_WEBHOOK_SECRET", RAZORPAY_WEBHOOK_SECRET),
        ("SHIPROCKET_WEBHOOK_TOKEN", SHIPROCKET_WEBHOOK_TOKEN),
        ("DELHIVERY_WEBHOOK_TOKEN", DELHIVERY_WEBHOOK_TOKEN),
        ("ACCOUNT_CHALLENGE_SECRET", ACCOUNT_CHALLENGE_SECRET),
    ):
        if _is_published(_value or ""):
            raise ImproperlyConfigured(
                f"{_name} is an example or test value published in this "
                "repository. Set your own, or leave it empty."
            )

CORS_ALLOW_CREDENTIALS = True

# Browsers cannot read a cross-origin response header unless it is named here;
# a test pins this to the middleware's constant.
CORS_EXPOSE_HEADERS = ["X-Request-ID", "Retry-After"]

# The browser refuses to send a header missing from the preflight list, so
# extend the package defaults with the checkout/guest headers rather than
# retyping them; a test pins both names.
CORS_ALLOW_HEADERS = list(_cors_default_headers) + [
    "idempotency-key",
    "x-guest-order-token",
]


# Env-driven dictConfig baseline: only console and an optional rotating file, so
# an unconfigured deployment cannot reach the network from logging.

# NOTSET is absent: a root logger at NOTSET logs everything.
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _env_log_level(name, default):
    """Resolve a log level; an unknown value falls back with a warning instead
    of failing the import."""
    raw = os.getenv(name, "").strip().upper()
    if raw in _VALID_LOG_LEVELS:
        return raw
    if raw:
        logging.getLogger(__name__).warning(
            "Ignoring unsupported %s value %r; using %s", name, raw, default
        )
    return default


def _build_logging(app_level, file_path=None):
    """Return the LOGGING dict.

    Console is always wired; a rotating file joins only when LOG_FILE names a
    path, because no hardcoded path may assume a writable location.
    """
    handlers = {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "plain",
        },
    }
    root_handlers = ["console"]
    if file_path:
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "plain",
            "filename": file_path,
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 3,
        }
        root_handlers.append("file")
    return {
        "version": 1,
        # Loggers created before settings import keep working.
        "disable_existing_loggers": False,
        "formatters": {
            # Brace-style: audit details render dicts, which %-style templates
            # collide with. The correlation id is stamped by the formatter
            # itself, so a new call site cannot forget it.
            "plain": {
                "()": "common.middleware.RequestIDFormatter",
                "format": (
                    "{levelname} {asctime} {name} request_id={request_id} {message}"
                ),
                "style": "{",
            },
        },
        "handlers": handlers,
        "root": {"handlers": root_handlers, "level": app_level},
        "loggers": {
            "django.request": {"level": "ERROR"},
            # Pinned at INFO so AuditEvent.record lines survive a raised LOG_LEVEL.
            "common.audit": {"level": "INFO"},
        },
    }


APP_LOG_LEVEL = _env_log_level("LOG_LEVEL", "INFO")
LOGGING = _build_logging(APP_LOG_LEVEL, os.getenv("LOG_FILE"))


# Error tracking is optional and env-gated: with no SENTRY_DSN nothing is
# imported or initialised. The DSN lives in the environment, never the repo.


# The declared deployment environment is the default label, so a staging error
# can never be filed as production.
SENTRY_DSN = (os.getenv("SENTRY_DSN") or "").strip()
SENTRY_ENVIRONMENT = (os.getenv("SENTRY_ENVIRONMENT") or "").strip() or DJANGO_ENV
# 1.0 ships every event; lower it to bound spend during volume.
SENTRY_SAMPLE_RATE = _env_float("SENTRY_SAMPLE_RATE", 1.0)
# Tracing is off: this app instruments no transactions.
SENTRY_TRACES_SAMPLE_RATE = _env_float("SENTRY_TRACES_SAMPLE_RATE", 0.0)
# The deploy SHA labels a release; either name is accepted because the two CI
# systems export different ones, and neither defaults (a guess is worse).
SENTRY_RELEASE = (
    (os.getenv("RELEASE_SHA") or "").strip()
    or (os.getenv("GIT_SHA") or "").strip()
    or None
)


def _init_error_tracking(
    dsn,
    environment,
    sample_rate,
    traces_sample_rate,
    *,
    release=None,
):
    """Initialise the denylist-guarded tracker; inert without a DSN.

    The implementation lives in common.sentry, imported at module scope above:
    its module scope is stdlib-only and the SDK import stays inside
    init_sentry, so an unconfigured process never loads the SDK. Its logger is
    passed through so a refused DSN or missing package warns from
    config.settings.
    """
    return init_sentry(
        dsn=dsn,
        environment=environment,
        release=release,
        sample_rate=sample_rate,
        traces_sample_rate=traces_sample_rate,
        log=logging.getLogger(__name__),
    )


ERROR_TRACKING_ENABLED = _init_error_tracking(
    SENTRY_DSN,
    SENTRY_ENVIRONMENT,
    SENTRY_SAMPLE_RATE,
    SENTRY_TRACES_SAMPLE_RATE,
    release=SENTRY_RELEASE,
)


# Browser headers on Django's own responses (admin + API). The storefront's
# headers belong to Next; these are pinned explicitly because the Django
# defaults are implicit and may move between releases.
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

# Admin templates are nonce-aware in Django 6.1, but the admin chrome carries
# inline style attributes, which no nonce can cover; style-src-attr scopes that
# one allowance while script-src and style elements stay nonce-only.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, CSP.NONCE],
    "style-src": [CSP.SELF, CSP.NONCE],
    "style-src-attr": [CSP.UNSAFE_INLINE],
    "img-src": [CSP.SELF, "data:"],
    "font-src": [CSP.SELF],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "form-action": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
}

# Transport/cookie hardening, all env-gated with development-safe defaults that
# follow DEBUG.

# A non-debug boot pins HTTPS for one year. A plain-HTTP host must set
# SECURE_HSTS_SECONDS=0 (the development default) or browsers will refuse to
# reach it without TLS. includeSubDomains/preload stay opt-in: each is a
# separate promise and preload needs a submitted domain list.
SECURE_HSTS_SECONDS = _env_int("SECURE_HSTS_SECONDS", 0 if DEBUG else 31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", False)
SECURE_HSTS_PRELOAD = _env_bool("SECURE_HSTS_PRELOAD", False)

# Off so local dev and tests (no TLS) keep working.
SECURE_SSL_REDIRECT = _env_bool("SECURE_SSL_REDIRECT", False)

# A TLS-terminating proxy means Django sees plain HTTP, so the forwarded scheme
# must be trusted explicitly. Both parts must be set as a pair; never enable
# without the proxy actually overwriting the header.
_proxy_header_name = os.getenv("SECURE_PROXY_SSL_HEADER_NAME", "")
_proxy_header_value = os.getenv("SECURE_PROXY_SSL_HEADER_VALUE", "")
SECURE_PROXY_SSL_HEADER = (
    (_proxy_header_name, _proxy_header_value)
    if _proxy_header_name and _proxy_header_value
    else None
)

# Behind a proxy the Host header is the proxy's; this makes ``get_host()`` read
# X-Forwarded-Host. Enable only with a proxy that overwrites it, or a caller can
# dictate the host validated against ALLOWED_HOSTS.
USE_X_FORWARDED_HOST = _env_bool("USE_X_FORWARDED_HOST", False)

# Secure whenever DEBUG is off, mirroring the JWT refresh cookie, so the three
# auth cookies cannot disagree about transport security.
SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", not DEBUG)

# Product image size ceiling in MB, enforced on every upload surface; a
# deployment raising it should raise its web server body limit too.
MAX_UPLOAD_MB = _env_int("MAX_UPLOAD_MB", 5)

"""Passwords, MFA, login limits, JWT and session cookies."""

import os
from datetime import date, timedelta

from .email import FRONTEND_URL
from .env import _env_bool, _env_int, _env_positive_int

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

# Mandatory MFA refuses an unenrolled privileged login, so the blocked account
# needs a reachable enrollment URL; the default suits a single-host deployment.
MFA_ENROLL_URL = os.getenv("MFA_ENROLL_URL", f"{FRONTEND_URL}/staff/mfa/enroll")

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

# The refresh token is an HttpOnly cookie, not localStorage; SameSite=Lax blocks
# cross-site POSTs. Keep the path at /api/: a narrower one does not delete an
# already-issued /api/ cookie, which sorts last (Django keeps the last
# duplicate), shadows the rotated token and logs the user out. Before narrowing,
# wait out the old cookie's lifetime or expire it explicitly.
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

# #63: session and CSRF cookie ages are deliberately not set, so Django's
# defaults apply everywhere (SESSION_COOKIE_AGE two weeks, CSRF_COOKIE_AGE 52
# weeks). A SESSION_COOKIE_AGE/CSRF_COOKIE_AGE env var does nothing until a line
# here reads it; only the JWT lifetimes read env. Pinned by
# DatabaseConnectionContractTests.

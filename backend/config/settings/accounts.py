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

MFA_ENROLL_URL = os.getenv("MFA_ENROLL_URL", f"{FRONTEND_URL}/staff/mfa/enroll")

# 0 makes every privileged login ask for a code.
MFA_TRUST_DAYS = _env_int("MFA_TRUST_DAYS", 30)
MFA_TRUST_COOKIE_NAME = os.getenv("MFA_TRUST_COOKIE_NAME", "mfa_trusted_device")
MFA_TRUST_COOKIE_SAMESITE = os.getenv("MFA_TRUST_COOKIE_SAMESITE", "Strict")

# DRF throttles never see the Django admin login. Empty disables the bound.
ADMIN_LOGIN_THROTTLE_RATE = os.getenv("THROTTLE_ADMIN_LOGIN_RATE", "10/min")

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

# Signed challenge for the username-enumeration endpoints; unset disables it.
ACCOUNT_CHALLENGE_SECRET = os.getenv("ACCOUNT_CHALLENGE_SECRET", "")
ACCOUNT_CHALLENGE_MAX_AGE = _env_int("ACCOUNT_CHALLENGE_MAX_AGE", 300)

# Refresh tokens rotate and the old one is blacklisted.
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

# Keep the path at /api/: a narrower one leaves already-issued cookies to
# shadow the rotated token.
JWT_REFRESH_COOKIE_NAME = os.getenv("JWT_REFRESH_COOKIE_NAME", "refresh_token")
JWT_REFRESH_COOKIE_PATH = os.getenv("JWT_REFRESH_COOKIE_PATH", "/api/")
JWT_REFRESH_COOKIE_SAMESITE = os.getenv("JWT_REFRESH_COOKIE_SAMESITE", "Lax")


def _env_iso_date(name, default):
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return default


# Window for the legacy body-borne refresh token; it is accepted, never issued.
JWT_REFRESH_BODY_ACCEPT_ENABLED = _env_bool("JWT_REFRESH_BODY_ACCEPT_ENABLED", True)

JWT_REFRESH_BODY_ACCEPT_START = _env_iso_date(
    "JWT_REFRESH_BODY_ACCEPT_START", date(2026, 10, 15)
)

JWT_REFRESH_BODY_ACCEPT_DAYS = _env_int("JWT_REFRESH_BODY_ACCEPT_DAYS", 90)
SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")

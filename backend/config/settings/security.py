"""CORS, CSRF, browser headers, CSP and transport hardening."""

import os

from corsheaders.defaults import default_headers as _cors_default_headers
from django.utils.csp import CSP

from .core import DEBUG
from .env import _env_bool, _env_hosts, _env_int, _host_list

CSRF_COOKIE_SECURE = _env_bool("CSRF_COOKIE_SECURE", not DEBUG)

# A split-origin storefront needs a parent domain to read the csrftoken cookie.
SESSION_COOKIE_DOMAIN = (os.getenv("SESSION_COOKIE_DOMAIN") or "").strip() or None
CSRF_COOKIE_DOMAIN = (os.getenv("CSRF_COOKIE_DOMAIN") or "").strip() or None

# Must stay false: the storefront reads csrftoken from document.cookie.
CSRF_COOKIE_HTTPONLY = _env_bool("CSRF_COOKIE_HTTPONLY", False)
DEV_FRONTEND_ORIGINS = "http://localhost:3000,http://127.0.0.1:3000"

CORS_ALLOWED_ORIGINS = _host_list(
    os.getenv("CORS_ALLOWED_ORIGINS", DEV_FRONTEND_ORIGINS)
)

CSRF_TRUSTED_ORIGINS = _env_hosts("CSRF_TRUSTED_ORIGINS", DEV_FRONTEND_ORIGINS, DEBUG)
CORS_ALLOW_CREDENTIALS = True
CORS_EXPOSE_HEADERS = ["X-Request-ID", "Retry-After"]

CORS_ALLOW_HEADERS = list(_cors_default_headers) + [
    "idempotency-key",
    "x-guest-order-token",
]

SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

# style-src-attr covers the inline style attributes in the admin.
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

# A plain-HTTP host must set this to 0.
SECURE_HSTS_SECONDS = _env_int("SECURE_HSTS_SECONDS", 0 if DEBUG else 31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", False)
SECURE_HSTS_PRELOAD = _env_bool("SECURE_HSTS_PRELOAD", False)
SECURE_SSL_REDIRECT = _env_bool("SECURE_SSL_REDIRECT", False)
_proxy_header_name = os.getenv("SECURE_PROXY_SSL_HEADER_NAME", "")
_proxy_header_value = os.getenv("SECURE_PROXY_SSL_HEADER_VALUE", "")

# Only behind a proxy that overwrites the header.
SECURE_PROXY_SSL_HEADER = (
    (_proxy_header_name, _proxy_header_value)
    if _proxy_header_name and _proxy_header_value
    else None
)

# Only behind a proxy that overwrites X-Forwarded-Host.
USE_X_FORWARDED_HOST = _env_bool("USE_X_FORWARDED_HOST", False)
SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", not DEBUG)

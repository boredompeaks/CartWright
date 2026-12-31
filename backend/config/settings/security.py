"""CORS, CSRF, browser headers, CSP and transport hardening."""

import os

from corsheaders.defaults import default_headers as _cors_default_headers
from django.utils.csp import CSP

from .core import DEBUG
from .env import _env_bool, _env_hosts, _env_int, _host_list

CSRF_COOKIE_SECURE = _env_bool("CSRF_COOKIE_SECURE", not DEBUG)

# Split-origin SPA: without a parent domain the csrftoken cookie is host-scoped
# to the API and the storefront cannot read it. Empty keeps Django's default.
SESSION_COOKIE_DOMAIN = (os.getenv("SESSION_COOKIE_DOMAIN") or "").strip() or None

CSRF_COOKIE_DOMAIN = (os.getenv("CSRF_COOKIE_DOMAIN") or "").strip() or None

# Must stay false: the SPA reads csrftoken from document.cookie.
CSRF_COOKIE_HTTPONLY = _env_bool("CSRF_COOKIE_HTTPONLY", False)


# Both loopback spellings of the dev storefront, so a 127.0.0.1 page talks to
# the API on the same host; refused outside development for CSRF.
DEV_FRONTEND_ORIGINS = "http://localhost:3000,http://127.0.0.1:3000"

CORS_ALLOWED_ORIGINS = _host_list(
    os.getenv("CORS_ALLOWED_ORIGINS", DEV_FRONTEND_ORIGINS)
)

CSRF_TRUSTED_ORIGINS = _env_hosts("CSRF_TRUSTED_ORIGINS", DEV_FRONTEND_ORIGINS, DEBUG)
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

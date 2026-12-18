"""Postgres session timeouts: global defaults and per-path tightening.

``settings.py`` appends the global defaults to ``DATABASE_URL``'s
``?options=-c`` pairs (a URL pair wins); ``DatabaseTimeoutMiddleware``
tightens them per request class and restores them afterwards. Values are
milliseconds.
"""

import re

from django.http import JsonResponse

# Global session defaults; a DATABASE_URL -c pair overrides each.
GLOBAL_SESSION_TIMEOUTS = {
    "statement_timeout": 5000,
    "lock_timeout": 1000,
    # Leak catcher: must exceed the money deadline plus its lock wait.
    "idle_in_transaction_session_timeout": 60000,
}

# Per-path (statement_timeout, lock_timeout) overrides.
CATALOGUE_TIMEOUTS = (1500, 250)
CART_TIMEOUTS = (3000, 1000)
AUTH_TIMEOUTS = (3000, 1000)
MONEY_TIMEOUTS = (15000, 3000)

# Most specific first. Webhooks are money paths, checked before shipping.
PATH_TIMEOUTS = (
    ("/api/v1/webhooks/", MONEY_TIMEOUTS),
    ("/api/v1/store/shipping/webhooks/", MONEY_TIMEOUTS),
    ("/api/v1/store/orders/", MONEY_TIMEOUTS),
    ("/api/v1/store/shipping/", CART_TIMEOUTS),
    ("/api/v1/store/cart/", CART_TIMEOUTS),
    ("/api/v1/account/", AUTH_TIMEOUTS),
)

# Catalogue reads only; a write under the same prefix keeps the default.
CATALOGUE_PREFIX = "/api/v1/store/products/"
READ_METHODS = frozenset({"GET", "HEAD"})

SQLSTATE_QUERY_CANCELED = "57014"
SQLSTATE_LOCK_NOT_AVAILABLE = "55P03"

# sqlstate -> (status, envelope code, message, Retry-After seconds)
_TIMEOUT_RESPONSES = {
    SQLSTATE_QUERY_CANCELED: (
        503,
        "unavailable",
        "The request timed out. Retry shortly.",
        2,
    ),
    SQLSTATE_LOCK_NOT_AVAILABLE: (
        409,
        "conflict",
        "The resource is busy. Retry shortly.",
        1,
    ),
}

_PG_OPTION_PAIR = re.compile(r"(?:^|\s)-c\s+([A-Za-z_][A-Za-z0-9_]*)=(\S+)")


def option_settings(options_string):
    """``{name: value}`` from a libpq options string's ``-c name=value`` pairs."""
    return dict(_PG_OPTION_PAIR.findall(options_string or ""))


def with_session_timeout_defaults(options_string):
    """Append the global ``-c`` defaults the options string did not already set.

    A pair supplied by ``DATABASE_URL`` wins, so an environment can still raise
    or lower any of the three timeouts.
    """
    supplied = option_settings(options_string)
    missing = [
        f"-c {name}={value}"
        for name, value in GLOBAL_SESSION_TIMEOUTS.items()
        if name not in supplied
    ]
    if not missing:
        return options_string or ""
    return " ".join(filter(None, [options_string, *missing]))


def timeouts_for_request(path, method):
    """``(statement_ms, lock_ms)`` for this request, or None for the default.

    ``path`` is expected in its canonical ``/api/v1/`` form.
    """
    for prefix, timeouts in PATH_TIMEOUTS:
        if path.startswith(prefix):
            return timeouts
    if path.startswith(CATALOGUE_PREFIX) and method.upper() in READ_METHODS:
        return CATALOGUE_TIMEOUTS
    return None


def sqlstate_of(exc):
    """The Postgres SQLSTATE carried by ``exc`` or any exception it wraps."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if state:
            return state
        exc = exc.__cause__ or exc.__context__
    return None


def database_timeout_response(exc):
    """The retryable envelope for a DB timeout, or None for any other error."""
    state = sqlstate_of(exc)
    spec = _TIMEOUT_RESPONSES.get(state)
    if spec is None:
        return None
    status, code, message, retry_after = spec
    response = JsonResponse(
        {"error": message, "code": code, "details": {"sqlstate": state}},
        status=status,
    )
    response["Retry-After"] = str(retry_after)
    return response

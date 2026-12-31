"""Postgres session timeouts: global defaults and per-path tightening.

``config.settings`` appends the global defaults to ``DATABASE_URL``'s
``?options=-c`` pairs (a URL pair wins); ``DatabaseTimeoutMiddleware``
tightens them per request class and restores them afterwards. Values are
milliseconds.
"""

import functools
from contextlib import contextmanager

from django.db import connection
from django.http import JsonResponse

from common.error_codes import ErrorCode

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

# Most specific first. Webhooks are money paths, checked before shipping;
# admin order pages carry refund approve/reject, so they are money too.
PATH_TIMEOUTS = (
    ("/api/v1/webhooks/", MONEY_TIMEOUTS),
    ("/api/v1/store/shipping/webhooks/", MONEY_TIMEOUTS),
    ("/api/v1/store/orders/", MONEY_TIMEOUTS),
    ("/api/v1/admin/orders/", MONEY_TIMEOUTS),
    ("/admin/orders/", MONEY_TIMEOUTS),
    ("/api/v1/store/shipping/", CART_TIMEOUTS),
    ("/api/v1/store/cart/", CART_TIMEOUTS),
    ("/api/v1/account/", AUTH_TIMEOUTS),
)

# Catalogue reads only; a write under the same prefix keeps the default.
CATALOGUE_PREFIX = "/api/v1/store/products/"
READ_METHODS = frozenset({"GET", "HEAD"})

SQLSTATE_QUERY_CANCELED = "57014"
SQLSTATE_LOCK_NOT_AVAILABLE = "55P03"


def _matching_quote(options_string, start, quote):
    """Index of the quote closing the run opened at ``start``, or None."""
    escaped = False
    for index in range(start + 1, len(options_string)):
        char = options_string[index]
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            return index
    return None


def _option_tokens(options_string):
    """Split a libpq options string into tokens.

    Whitespace separates options, but a backslash escape or a quoted run
    keeps a value with spaces together -- ``PGOPTIONS`` commonly carries
    ``-c application_name=Cartwright\\ Worker`` -- and the raw spelling is
    preserved: the server, not this parser, interprets the escapes.

    The server's startup parser gives quotes no grouping power at all (only
    backslash escapes group; an apostrophe in ``O'Reilly`` is data), so a
    quote only opens a run when it is at the start of a value and something
    actually closes it. Grouping is a best-effort for dropping an overridden
    pair whole, never a reason to swallow the options that follow it.
    """
    options_string = options_string or ""
    tokens = []
    current = []
    quote = None
    escaped = False
    for index, char in enumerate(options_string):
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\" and quote != "'":
            current.append(char)
            escaped = True
        elif quote is not None:
            current.append(char)
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            if (not current or current[-1] == "=") and _matching_quote(
                options_string, index, char
            ) is not None:
                quote = char
            current.append(char)
        elif char.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def _option_pairs(tokens):
    """``(name, value, token indexes)`` for every ``-c`` pair, in order.

    Both libpq spellings are accepted: ``-c name=value`` (two tokens) and
    ``-cname=value`` (one). The value is returned verbatim, so an escaped or
    quoted space stays part of it.
    """
    pairs: list[tuple[str, str, tuple[int, ...]]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.lower() == "-c" and index + 1 < len(tokens):
            name, sep, value = tokens[index + 1].partition("=")
            if sep and name:
                pairs.append((name.lower(), value, (index, index + 1)))
                index += 2
                continue
        elif token[:2].lower() == "-c":
            name, sep, value = token[2:].partition("=")
            if sep and name:
                pairs.append((name.lower(), value, (index,)))
        index += 1
    return pairs


def option_settings(options_string):
    """``{name: value}`` from a libpq options string's ``-c name=value`` pairs.

    Names are lowercased: Postgres GUC names are case-insensitive, so a URL
    pair ``-c STATEMENT_TIMEOUT=...`` sets ``statement_timeout``. Values are
    the token text as written (escapes and quotes intact).
    """
    return {
        name: value
        for name, value, _indexes in _option_pairs(_option_tokens(options_string))
    }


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


def merge_session_options(url_options, pgoptions=""):
    """The final connection options: URL pairs, then PGOPTIONS, then defaults.

    Precedence is URL pair > PGOPTIONS > global default. libpq applies the
    last ``-c`` for a name, so PGOPTIONS stays appended after the defaults
    (``scripts/release.sh`` lifts the migrate caps with it), but a pair the
    URL already names is dropped whole from PGOPTIONS: an explicit
    DATABASE_URL setting is the deployment's value, not a value a one-off
    command may override. Pairs are matched as tokens, so an escaped or
    quoted space never splits a value.
    """
    url_supplied = option_settings(url_options)
    tokens = _option_tokens(pgoptions)
    if tokens and url_supplied:
        dropped = set()
        for name, _value, indexes in _option_pairs(tokens):
            if name in url_supplied:
                dropped.update(indexes)
        tokens = [token for index, token in enumerate(tokens) if index not in dropped]
    merged = with_session_timeout_defaults(url_options)
    return " ".join(filter(None, [merged, " ".join(tokens)]))


def timeouts_for_request(path, method):
    """``(statement_ms, lock_ms)`` for this request, or None for the default.

    Every prefix in PATH_TIMEOUTS is classified, the admin money paths
    included; the kept legacy restock-unsubscribe alias is not one, so it
    falls through to the session defaults.
    """
    for prefix, timeouts in PATH_TIMEOUTS:
        if path.startswith(prefix):
            return timeouts
    if path.startswith(CATALOGUE_PREFIX) and method.upper() in READ_METHODS:
        return CATALOGUE_TIMEOUTS
    return None


def is_money_request(path, method):
    return timeouts_for_request(path, method) == MONEY_TIMEOUTS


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


def database_timeout_response(exc, retryable=False):
    """The retryable envelope for a DB timeout, or None for any other error.

    ``retryable`` is true on money paths: a lock timeout there is contention on
    a payment, not a client conflict, so it answers 503 + Retry-After.
    """
    state = sqlstate_of(exc)
    if state == SQLSTATE_QUERY_CANCELED:
        status, code, message, retry_after = (
            503,
            ErrorCode.UNAVAILABLE,
            "The request timed out. Retry shortly.",
            2,
        )
    elif state == SQLSTATE_LOCK_NOT_AVAILABLE and retryable:
        status, code, message, retry_after = (
            503,
            ErrorCode.BUSY,
            "The payment is still being processed. Retry shortly.",
            2,
        )
    elif state == SQLSTATE_LOCK_NOT_AVAILABLE:
        status, code, message, retry_after = (
            409,
            ErrorCode.BUSY,
            "The resource is busy. Retry shortly.",
            1,
        )
    else:
        return None
    response = JsonResponse(
        {"error": message, "code": code, "details": {"sqlstate": state}},
        status=status,
    )
    response["Retry-After"] = str(retry_after)
    return response


def raw_session_sql(sql, params=None):
    """Run session-control SQL outside Django's query log.

    These are connection settings, not application queries; keeping them off
    the ORM cursor leaves query-count pins (and the debug log) about the view.
    """
    connection.ensure_connection()
    with connection.wrap_database_errors:
        with connection.connection.cursor() as cursor:
            cursor.execute(sql, params)


def set_session_timeouts(statement_ms, lock_ms):
    raw_session_sql(
        "SELECT set_config('statement_timeout', %s, false),"
        " set_config('lock_timeout', %s, false)",
        [str(statement_ms), str(lock_ms)],
    )


def reset_session_timeouts():
    raw_session_sql("RESET statement_timeout")
    raw_session_sql("RESET lock_timeout")


@contextmanager
def money_session_timeouts():
    """The money path's session budget, for work with no HTTP middleware."""
    if connection.vendor != "postgresql":
        yield
        return
    set_session_timeouts(*MONEY_TIMEOUTS)
    try:
        yield
    finally:
        reset_session_timeouts()


def money_path_budget(fn):
    """Run a Celery money task under the money session budget.

    Celery's Django fixup closes the worker's connection before the task body,
    so the budget is applied inside the task, not at worker boot.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with money_session_timeouts():
            return fn(*args, **kwargs)

    return wrapper

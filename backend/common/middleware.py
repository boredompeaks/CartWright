"""Per-request correlation IDs.

The inbound ``X-Request-ID`` is attacker-controlled, so only a bounded,
injection-free value is accepted; anything else is replaced with a fresh id.
"""

import logging
import re
import time
import uuid
from contextvars import ContextVar

from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.handlers.exception import response_for_exception
from django.db import DatabaseError, connection

from common.db_timeouts import (
    CATALOGUE_TIMEOUTS,
    database_timeout_response,
    is_money_request,
    reset_session_timeouts,
    set_session_timeouts,
    sqlstate_of,
    timeouts_for_request,
)
from common.redact import redact_api_keys

# Header name read inbound and echoed outbound.
REQUEST_ID_HEADER = "X-Request-ID"
# META key Django derives from the header.
REQUEST_ID_META_KEY = "HTTP_X_REQUEST_ID"

# Far beyond any real trace id (a W3C trace-id is 32 hex chars), and caps what a
# caller can push into every log line and audit column.
REQUEST_ID_MAX_LENGTH = 64

# Anchored with an identifier charset, so CR/LF or header-splitting characters
# are rejected rather than sanitized into something that looks safe.
_VALID_REQUEST_ID = re.compile(rf"\A[A-Za-z0-9._:-]{{1,{REQUEST_ID_MAX_LENGTH}}}\Z")

# Stand-in for records emitted outside a request, so the format never fails.
NO_REQUEST_ID = "-"

# ContextVar rather than threading.local: the formatter and audit writer never
# see the request, and it crosses async/thread boundaries.
_request_id = ContextVar("request_id", default="")


def current_request_id(default=""):
    """The correlation id of the request being served, or ``default``."""
    return _request_id.get() or default


# Server-side registry of structured admin AuditEvents (log_mutation twins)
# recorded earlier in this request, so the Django-admin mirror in
# common.admin can skip the parts they already covered. key = (actor_id,
# model label, object_id as str); value = (seen_at, frozenset of normalized
# covered field names). Deliberately NOT keyed on the request id:
# X-Request-ID is caller-supplied, so keying dedup on it would let a staff
# user suppress their own later audit rows by reusing a header.
_admin_audit_twins: ContextVar[dict[tuple, tuple] | None] = ContextVar(
    "admin_audit_twins", default=None
)
_ADMIN_TWIN_TTL_SECONDS = 120


def normalize_audit_field_name(name):
    """One comparison form for twin field names and change-message labels."""
    return "".join(
        char if char.isalnum() or char == "_" else "_" for char in str(name).lower()
    ).strip("_")


def register_admin_audit_twin(key, covered_fields=()):
    """Note a structured twin for ``key`` and the fields it covered."""
    twins = _admin_audit_twins.get()
    if twins is None:
        twins = {}
        _admin_audit_twins.set(twins)
    twins[key] = (
        time.monotonic(),
        frozenset(normalize_audit_field_name(name) for name in covered_fields),
    )


def admin_audit_twin_covered(key):
    """Covered field names of a fresh twin for ``key``, or None if absent."""
    twins = _admin_audit_twins.get()
    if not twins:
        return None
    entry = twins.get(key)
    if entry is None:
        return None
    seen_at, covered = entry
    if time.monotonic() - seen_at > _ADMIN_TWIN_TTL_SECONDS:
        del twins[key]
        return None
    return covered


def sanitize_request_id(value):
    """Return ``value`` when safe to propagate, else an empty string; callers
    fall back to a generated id."""
    if not value:
        return ""
    candidate = value.strip()
    if not _VALID_REQUEST_ID.match(candidate):
        return ""
    return candidate


def new_request_id():
    """A fresh opaque correlation id (32 hex chars, no dashes)."""
    return uuid.uuid4().hex


class RequestIDFormatter(logging.Formatter):
    """Stamp the current correlation id on every record.

    Injected via ``LOGGING`` so new call sites cannot forget it; records outside
    a request get :data:`NO_REQUEST_ID`.
    """

    def format(self, record):
        record.request_id = current_request_id(default=NO_REQUEST_ID)
        # The finished text, so arguments and tracebacks are covered too.
        return redact_api_keys(super().format(record))


class RequestIDMiddleware:
    """Attach a correlation id to every request and response.

    Registered first so it covers responses produced above the view (redirects,
    preflight, admin login bounce), not only view output.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = (
            sanitize_request_id(request.META.get(REQUEST_ID_META_KEY))
            or new_request_id()
        )
        # On the request for views and in a ContextVar for writers that never
        # see the request.
        request.request_id = request_id
        token = _request_id.set(request_id)
        twins_token = _admin_audit_twins.set({})
        try:
            try:
                response = self.get_response(request)
            except Exception as exc:
                # The outermost middleware sees an exception before Django
                # converts it; building the response here keeps the 500 path
                # (and its log line) carrying the id too.
                response = response_for_exception(request, exc)
        finally:
            # Reset so the id cannot leak into the next request on this thread.
            _admin_audit_twins.reset(twins_token)
            _request_id.reset(token)
        response[REQUEST_ID_HEADER] = request_id
        return response


logger = logging.getLogger(__name__)


def log_safe(value):
    """Escape non-printable characters so attacker-supplied text cannot
    forge or split a log record (CWE-117), mirroring ``sanitize_request_id``."""
    return "".join(
        char if char.isprintable() else f"\\x{ord(char):02x}" for char in value
    )


# --- Database session timeouts (backpressure slice 1) ---
class DatabaseTimeoutMiddleware:
    """Apply the request class's Postgres timeouts for one request.

    Unclassified paths keep the session defaults. A timeout is answered as
    the 503/409 envelope with ``Retry-After`` instead of a 500, and the
    defaults are restored in a ``finally`` even when the view raises.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if connection.vendor != "postgresql":
            return self.get_response(request)
        path = request.path
        timeouts = timeouts_for_request(path, request.method)
        if timeouts is None:
            return self.get_response(request)
        statement_ms, lock_ms = timeouts
        applied = False
        try:
            set_session_timeouts(statement_ms, lock_ms)
            applied = True
        except DatabaseError:
            # A pooled connection can be dead after a database restart; one
            # retry on a fresh connection is idempotent.
            connection.close()
            try:
                set_session_timeouts(statement_ms, lock_ms)
                applied = True
            except DatabaseError:
                # A catalogue read can still answer from its cache: let the
                # view run so the breaker counts the outage and serves the
                # page. Every other class keeps the loud failure rather than
                # run without its budget - a money path at the 5000/1000
                # session defaults could cancel a slow-but-valid payment.
                if timeouts != CATALOGUE_TIMEOUTS:
                    raise
                logger.warning(
                    "database_timeout_setup_failed path=%s",
                    log_safe(request.path),
                )
        try:
            return self.get_response(request)
        except Exception as exc:
            response = self._timeout_response(exc, request)
            if response is None:
                raise
            return response
        finally:
            if applied:
                try:
                    reset_session_timeouts()
                except Exception:
                    # The canceled statement may have left it unusable; the next
                    # request then reconnects with the session defaults.
                    connection.close()

    def process_exception(self, request, exception):
        """Django's view-exception hook: each middleware boundary converts
        exceptions to responses, so ``__call__`` alone never sees a view's
        database error in a real request."""
        return self._timeout_response(exception, request)

    @staticmethod
    def _timeout_response(exc, request):
        path = request.path
        response = database_timeout_response(
            exc, retryable=is_money_request(path, request.method)
        )
        if response is not None:
            logger.warning(
                "database_timeout sqlstate=%s path=%s",
                sqlstate_of(exc),
                log_safe(request.path),
            )
        return response


class ResilientSessionMiddleware(SessionMiddleware):
    """SessionMiddleware that never drops a guest checkout on a failed save.

    The order and its guest token commit before the response-time session
    write; Django would replace the token-bearing 201 with a 500 when that
    write hits a saturated database. The save is retried once on a fresh
    connection, and a response the checkout view marked as carrying the guest
    credential is returned even if the retry fails - the token is the
    credential. Other session writes keep Django's loud failure.
    """

    def process_response(self, request, response):
        try:
            return super().process_response(request, response)
        except (DatabaseError, SessionInterrupted):
            if not connection.in_atomic_block:
                connection.close()
            try:
                return super().process_response(request, response)
            except (DatabaseError, SessionInterrupted):
                if not getattr(response, "guest_credential", False):
                    raise
                logger.exception(
                    "session save failed; keeping the guest checkout response"
                )
                return response

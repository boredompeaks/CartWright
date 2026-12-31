"""The one JSON error envelope.

A DRF exception handler envelops exception responses at the source, and middleware
rewrites the ad-hoc ``Response({"error": ...})`` returns no handler sees.

Strict mode (``ERROR_ENVELOPE_STRICT``, #71 step 1): when enabled the middleware
raises instead of rewriting, so a test that exercises an ad-hoc error return
fails loudly at the view site rather than being silently repaired. Production
defaults to rewriting until every site raises a DRF exception (steps 2-3).
"""

import json
import logging

from django.conf import settings
from django.db import DataError
from django.urls import Resolver404, resolve
from rest_framework.exceptions import APIException, ErrorDetail, ParseError
from rest_framework.response import Response
from rest_framework.utils.encoders import JSONEncoder
from rest_framework.views import exception_handler as drf_exception_handler

from .error_codes import ErrorCode

logger = logging.getLogger(__name__)


class NonEnvelopeErrorResponse(RuntimeError):
    """Strict mode: a view returned a non-envelope error the middleware would
    have to rewrite. Raised instead of rewriting so the site gets fixed."""


# The fallback when a refusal names no cause of its own.
_STATUS_CODES = {
    400: ErrorCode.VALIDATION_ERROR,
    401: ErrorCode.NOT_AUTHENTICATED,
    403: ErrorCode.PERMISSION_DENIED,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    429: ErrorCode.THROTTLED,
    503: ErrorCode.UNAVAILABLE,
}


def error_response(code, message, status_code, details=None, headers=None):
    """An error response that names its cause in ``code``."""
    return Response(
        # A plain string: the YAML renderer cannot represent an enum member.
        {"error": message, "code": str(code), "details": details or {}},
        status=status_code,
        headers=headers,
    )


# DRF's own default codes share these names, so they say nothing extra.
_SPECIFIC_CODES = frozenset(ErrorCode) - frozenset(_STATUS_CODES.values())


def _raised_code(detail):
    """The cause a raised error carries: ``PermissionDenied(text, code=...)``."""
    if isinstance(detail, ErrorDetail):
        return detail.code if detail.code in _SPECIFIC_CODES else None
    if isinstance(detail, dict):
        detail = list(detail.values())
    if isinstance(detail, list):
        return next(filter(None, map(_raised_code, detail)), None)
    return None


def _is_error_payload(body):
    """True when the dict body identifies itself as an error payload."""
    if isinstance(body.get("error"), str) or isinstance(body.get("detail"), str):
        return True
    # Serializer field errors map names to message lists; scalar or plain-dict
    # context (the health probe's checks) is not an error payload.
    return any(isinstance(value, list) for value in body.values())


def _is_envelope(body):
    """True when the body is already the envelope, so neither producer wraps it
    twice."""
    return (
        isinstance(body.get("error"), str)
        and isinstance(body.get("code"), str)
        and isinstance(body.get("details"), dict)
    )


def error_envelope_exception_handler(exc, context):
    """``REST_FRAMEWORK["EXCEPTION_HANDLER"]``: envelop DRF errors before
    render. Only DRF-produced responses are reshaped; others stay 500s, except
    the driver's refusal of a NUL in text, which is the client's input."""
    if isinstance(exc, DataError) and "NUL (0x00)" in str(exc):
        exc = ParseError("Text fields cannot contain null characters.")
    response = drf_exception_handler(exc, context)
    if response is None:
        return None
    body = response.data
    if isinstance(body, dict) and _is_error_payload(body) and not _is_envelope(body):
        code = _raised_code(exc.detail) if isinstance(exc, APIException) else None
        response.data = _envelope(body, response.status_code, code)
    return response


def _envelope(body, status_code, code=None):
    """Wrap one recognised error payload; non-message context moves into
    ``details``."""
    if isinstance(body.get("error"), str):
        message = body["error"]
    elif isinstance(body.get("detail"), str):
        message = body["detail"]
    else:
        message = "Validation failed."
    details = {
        key: value for key, value in body.items() if key not in ("error", "detail")
    }
    return {
        "error": message,
        "code": str(
            code
            or _STATUS_CODES.get(
                status_code,
                ErrorCode.SERVER_ERROR if status_code >= 500 else ErrorCode.ERROR,
            )
        ),
        "details": details,
    }


def _would_redirect_with_slash(request):
    """True when CommonMiddleware (outside this one) will turn this 404 into
    an APPEND_SLASH redirect: enveloping or raising here would pre-empt it."""
    if not getattr(settings, "APPEND_SLASH", True):
        return False
    if request.path.endswith("/"):
        return False
    try:
        resolve(request.path + "/")
    except Resolver404:
        return False
    return True


def _json_dict_body(response):
    """The response's JSON-object payload, or None when the body is not one."""
    data = getattr(response, "data", None)
    if data is None:
        if "application/json" not in (response.get("Content-Type") or ""):
            return None
        try:
            data = json.loads(response.content)
        except (ValueError, UnicodeDecodeError):
            return None
    return data if isinstance(data, dict) else None


class ErrorEnvelopeMiddleware:
    """Rewrite ad-hoc JSON error bodies the handler cannot see; an existing
    envelope passes through untouched."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self._envelop(self.get_response(request), request)

    def _envelop(self, response, request=None):
        if response.status_code < 400:
            return response
        body = _json_dict_body(response)
        if body is not None and _is_envelope(body):
            return response
        if body is not None and _is_error_payload(body):
            enveloped = _envelope(body, response.status_code)
            return self._apply(response, enveloped, request, "ad-hoc error body")
        if (
            response.status_code == 404
            and request is not None
            and request.path.startswith("/api/")
            and not _would_redirect_with_slash(request)
        ):
            # Unmatched /api/ route: Django's HTML 404 never reaches a view or
            # the DRF handler, so synthesise the envelope here (cross-cutting,
            # kept even after the ad-hoc rewrite branch is deleted).
            enveloped = _envelope({"detail": "Not found."}, response.status_code)
            return self._apply(response, enveloped, request, "unmatched API route")
        return response

    def _apply(self, response, enveloped, request, reason):
        if getattr(settings, "ERROR_ENVELOPE_STRICT", False):
            where = (
                f"{request.method} {request.path}"
                if request is not None
                else "<no request>"
            )
            logger.error(
                "Strict error envelope: %s would rewrite %s (status %s)",
                reason,
                where,
                response.status_code,
            )
            raise NonEnvelopeErrorResponse(
                f"Non-envelope error response from {where}: {reason} "
                f"(status {response.status_code}); raise a DRF exception instead"
            )
        # Django rendered before this chain ran, so the wire is
        # ``response.content``; rewriting .data alone would leave it raw.
        # Compact separators match DRF's JSONRenderer.
        response.content = json.dumps(
            enveloped, cls=JSONEncoder, separators=(",", ":")
        ).encode(response.charset or "utf-8")
        response["Content-Type"] = "application/json"
        if getattr(response, "data", None) is not None:
            # Keep the DRF payload in step for in-process readers of .data.
            response.data = enveloped
        return response

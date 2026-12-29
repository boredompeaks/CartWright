"""Parsing and validating the submission; no database writes."""

import re
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from rest_framework import status
from rest_framework.response import Response

from common.idempotency import IDEMPOTENCY_KEY_HEADER  # noqa: F401 -- re-export

from ..models import Order
from ..state import PAYMENT_METHOD_COD, PAYMENT_METHOD_PREPAID

# No sign, exponent or special value: nothing Decimal() reads beyond plain money.
EXPECTED_TOTAL_PATTERN = re.compile(r"[0-9]{1,8}(\.[0-9]{1,2})?")


def expected_total(body):
    """``(total, rejection)`` for the optional expected_total."""
    if "expected_total" not in body:
        return None, None
    raw = body.get("expected_total")
    if not isinstance(raw, str) or not EXPECTED_TOTAL_PATTERN.fullmatch(raw):
        return None, Response(
            {"error": "expected_total must be a decimal amount string"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Decimal(raw), None


def requested_payment_method(body):
    """``(method, rejection)`` for payment_method; absent or blank is prepaid.

    An explicit JSON ``null`` is not absent: it is refused, instead of silently
    pricing prepaid."""
    if "payment_method" not in body:
        return PAYMENT_METHOD_PREPAID, None
    raw = body.get("payment_method")
    if isinstance(raw, str) and not raw.strip():
        return PAYMENT_METHOD_PREPAID, None
    normalized = raw.strip().lower() if isinstance(raw, str) else None
    if normalized not in (PAYMENT_METHOD_PREPAID, PAYMENT_METHOD_COD):
        return None, Response(
            {"error": "payment_method must be 'prepaid' or 'cod'"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return normalized, None


# Mirrors the Order.idempotency_key width: a 400 here, not a database error.
IDEMPOTENCY_KEY_MAX_LENGTH = 128


# The key is stored and matched by equality, so it must be printable and stable:
# no whitespace, commas, controls (Postgres refuses NUL) or non-ASCII
# confusables (zero-width, emoji).
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]+")


# Shared with the storefront's AddressForm. "000000" is not a pincode.
PHONE_PATTERN = re.compile(r"[0-9]{10,15}")


PINCODE_PATTERN = re.compile(r"[1-9][0-9]{5}")


def object_body(data):
    """The body if it is a JSON object, else ``{}``: a list has no ``.get`` and would
    500 a public write endpoint."""
    return data if isinstance(data, dict) else {}


def _field_length_rejection(field, value):
    """SQLite ignores ``varchar(n)`` while Postgres raises ``DataError``, so the limit
    is read off the model field."""
    max_length = Order._meta.get_field(field).max_length
    if max_length is None:
        return None
    if len(str(value)) <= max_length:
        return None
    return Response(
        {"error": f"{field} must be at most {max_length} characters"},
        status=status.HTTP_400_BAD_REQUEST,
    )


SHIPPING_FIELDS = ("full_name", "phone", "address", "city", "state", "pincode")


SHIPPING_METHOD_FIELD = "shipping_method"


def requested_shipping_code(payload):
    raw = payload.get(SHIPPING_METHOD_FIELD)
    if raw is None:
        return None
    return str(raw).strip() or None


def validate_checkout_payload(body):
    """Required fields, shapes and widths, refused before any row, hold or provider call.

    A non-string JSON value passes a truthiness test: ``["560001"]`` reaches
    ``.strip()`` in shipping (500), a list ``full_name`` is stringified into the
    INSERT, and a NUL byte is a psycopg ``DataError`` (500). All missing fields are
    answered before any shape or width, the order this endpoint has always used."""
    required_fields = [
        "full_name",
        "phone",
        "address",
        "city",
        "state",
        "pincode",
    ]

    for field in required_fields:
        if not body.get(field):
            return Response(
                {"error": f"{field} is required"}, status=status.HTTP_400_BAD_REQUEST
            )

    for field in SHIPPING_FIELDS:
        value = body[field]
        if not isinstance(value, str):
            return Response(
                {"error": f"{field} must be a string"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if "\x00" in value:
            return Response(
                {"error": f"{field} must not contain NUL bytes"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not value.strip():
            return Response(
                {"error": f"{field} is required"}, status=status.HTTP_400_BAD_REQUEST
            )

    # [R-1.13] SQLite does not enforce these widths, so an over-length value was a
    # 201 in the suite and a DataError on production Postgres.
    for field in SHIPPING_FIELDS:
        length_rejection = _field_length_rejection(field, body[field])

        if length_rejection is not None:
            return length_rejection

    phone_digits = body["phone"].strip().replace(" ", "").replace("-", "")
    if not PHONE_PATTERN.fullmatch(phone_digits):
        return Response(
            {"error": "phone must be 10 to 15 digits"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not PINCODE_PATTERN.fullmatch(body["pincode"]):
        return Response(
            {"error": "pincode must be a 6-digit pincode"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    coupon_code = body.get("coupon_code")
    if coupon_code is not None and not is_coupon_code(coupon_code):
        return Response(
            {"error": "coupon_code must be a string without NUL bytes"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return None


def is_coupon_code(value):
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def canonical_guest_email(body):
    """``(email, rejection)``. ``strip().lower()`` before validation, so one guest
    dedupes across sessions; the column width is refused here, not at insert."""
    raw = body.get("guest_email")
    email = str(raw).strip().lower() if raw is not None else ""

    if not email:
        return None, Response(
            {"error": "guest_email is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    length_rejection = _field_length_rejection("guest_email", email)
    if length_rejection is not None:
        return None, length_rejection

    try:
        validate_email(email)
    except ValidationError:
        return None, Response(
            {"error": "Enter a valid email address."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return email, None

"""Reading and validating the checkout submission; no database writes."""

import re
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from rest_framework import status
from rest_framework.response import Response

from ..models import Order
from ..state import PAYMENT_METHOD_COD, PAYMENT_METHOD_PREPAID

# No sign, exponent or special value: nothing Decimal() reads beyond plain money.
EXPECTED_TOTAL_PATTERN = re.compile(r"[0-9]{1,8}(\.[0-9]{1,2})?")


def expected_total(body):
    """``(total, rejection)`` for the body's optional expected_total."""
    if "expected_total" not in body:
        return None, None
    raw = body.get("expected_total")
    if not isinstance(raw, str) or not EXPECTED_TOTAL_PATTERN.fullmatch(raw):
        return None, Response(
            {"error": "expected_total must be a decimal amount string"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Decimal(raw), None


# The payment method the client names at checkout; absent means prepaid,
# exactly the model default the row carried before COD input existed.
def requested_payment_method(body):
    """``(method, rejection)`` for the body's payment_method, or a 400.

    Absent (or a blank string) still means prepaid, the pre-COD default. An
    explicit JSON ``null`` is NOT absent: it names no allowed choice, so it is
    refused like any other non-string value instead of silently pricing
    prepaid.
    """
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


# Cap mirrors the Order.idempotency_key column width, so an oversized value is a
# 400 here instead of a database error at insert time.
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"


IDEMPOTENCY_KEY_MAX_LENGTH = 128


# The key is an opaque client token: stored in a text column and compared by
# the replay query, so it must be a stable, printable identity. Whitespace
# (including the newline), commas, controls (Postgres refuses NUL outright)
# and non-ASCII confusables (zero-width, emoji) are refused; letters, digits
# and the punctuation real clients mint (UUIDs, slugs, dotted versions) stay.
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]+")


# The checkout address formats, shared with the storefront's client-side
# rules (frontend AddressForm): a phone is 10-15 digits, optionally separated
# by spaces or hyphens, and an Indian pincode is six digits whose first digit
# is 1-9 (so "000000" is not a pincode).
PHONE_PATTERN = re.compile(r"[0-9]{10,15}")


PINCODE_PATTERN = re.compile(r"[1-9][0-9]{5}")


def object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object. A
    non-object body has no ``.get``, so reading one would 500 a public write
    endpoint; inlined from ``cart.views`` to avoid an import cycle."""
    return data if isinstance(data, dict) else {}


def _field_length_rejection(field, value):
    """A 400 when ``value`` is wider than the column it is written to. SQLite
    ignores ``varchar(n)`` while Postgres raises ``DataError``, so the limit is
    read off the model field to keep refusal and column in step."""
    max_length = Order._meta.get_field(field).max_length
    if max_length is None:
        return None
    if len(str(value)) <= max_length:
        return None
    return Response(
        {"error": f"{field} must be at most {max_length} characters"},
        status=status.HTTP_400_BAD_REQUEST,
    )


# Must stay in step with create_order's required_fields (same payload).
SHIPPING_FIELDS = ("full_name", "phone", "address", "city", "state", "pincode")


# The client-supplied delivery OPTION is a method code, never an amount.
SHIPPING_METHOD_FIELD = "shipping_method"


def requested_shipping_code(payload):
    """The normalized delivery option this submission names, or None. An absent
    or blank value means the server priced the destination itself."""
    raw = payload.get(SHIPPING_METHOD_FIELD)
    if raw is None:
        return None
    return str(raw).strip() or None


def validate_checkout_payload(body):
    """The shipping payload's required fields, shapes and column widths, or a 400.

    Every check runs at the boundary, before the atomic block (and therefore
    before any order row, stock hold, coupon reservation or provider call).
    A non-string JSON value is the trap this closes: ``["560001"]`` survives a
    truthiness test and reaches ``.strip()`` in shipping pricing (AttributeError
    -> 500), a list ``full_name`` is stringified into the INSERT, and a NUL byte
    is the one character PostgreSQL text cannot store (psycopg DataError ->
    500). The loops stay separate on purpose: every missing field is answered
    before any shape or width is checked, which is the order this endpoint has
    always answered in.
    """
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

    # [R-1.13] The same varchar-width trap the guest email had, on the rest
    # of the shipping payload: SQLite does not enforce `full_name`'s 150 or
    # `phone`'s 15, so an over-length value is a 201 in the suite and a
    # DataError on the production Postgres. Refused here, before the atomic
    # block opens and therefore before any row exists.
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
    """Text the coupon lookup can bind: no NUL, no lone surrogate."""
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def canonical_guest_email(body):
    """The guest's canonical identity, or the 400 that refuses the submission.

    task: T-20261120-006
    The same whitespace/case shape must dedupe across sessions, so the identity
    is ``strip().lower()`` before validation. The 254-char column is refused
    here, otherwise SQLite accepts a value Postgres rejects at insert time.
    """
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

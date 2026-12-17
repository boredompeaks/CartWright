"""The one order-ownership rule for the customer payment seams and the guest
order read (task: T-20261120-008).

An account owns the orders stamped with its user id. A guest owns a NULL-user
order by presenting that row's one-time token; possession is the only
credential, so the comparison is constant-time. Every miss answers the same 404
body, so an unauthorized caller cannot tell an unknown order from one it does
not own.
"""

import secrets

from django.utils.crypto import salted_hmac
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from .models import Order

# The credential travels in a header, never a URL: access logs, history and
# Referer would otherwise record it. The width mirrors the Order column.
GUEST_TOKEN_HEADER = "X-Guest-Order-Token"
GUEST_TOKEN_MAX_LENGTH = 64


def is_lookup_safe(value: str) -> bool:
    """True when ``value`` can be compared against a stored text column.

    Order numbers and guest tokens are printable ASCII. PostgreSQL refuses NUL
    in text (the driver raises ``DataError``), and a control byte can never
    equal a stored value, so callers treat an unsafe value as absent: the
    uniform miss answer stands instead of a 500 that would distinguish it.
    (task: #82)
    """
    return value.isascii() and value.isprintable()


def guest_token(request: Request) -> str:
    """The presented guest credential, stripped, or ``""`` when absent.

    An over-width value can never match a stored token, so it is normalized to
    ``""`` before any comparison or index lookup. A non-ASCII or non-printable
    value is rejected the same way: ``secrets.compare_digest`` raises on
    non-ASCII ``str``, PostgreSQL refuses NUL, and an attacker-controlled
    header must not turn either into a 500 (or an existence oracle) on one
    order while unknown orders answer 404. (task: T-20261206-002, #82)
    """
    token: str = (request.headers.get(GUEST_TOKEN_HEADER) or "").strip()
    if len(token) > GUEST_TOKEN_MAX_LENGTH:
        return ""
    if not is_lookup_safe(token):
        return ""
    return token


def _tokens_match(stored: str, presented: str) -> bool:
    """Constant-time token comparison that cannot raise on bad input.

    ``compare_digest`` accepts ASCII ``str`` only; a stored legacy value may be
    non-ASCII even when the presented header is rejected above, so the
    comparison itself stays total and answers False. (task: T-20261206-002)
    """
    try:
        return secrets.compare_digest(stored, presented)
    except TypeError:
        return False


def owns_order(request: Request, order: Order) -> bool:
    """Whether ``request`` is the account or the token-holding guest on ``order``."""
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated and order.user_id == user.id:
        return True
    if order.user_id is not None or order.guest_token is None:
        return False
    return _tokens_match(order.guest_token, guest_token(request))


def resolve_owned_order(request: Request, order_id: int | str) -> Order:
    """The order ``request`` may act on; every miss raises ``Order.DoesNotExist``.

    A non-numeric id is a miss, not an error, so the caller's not-found branch
    keeps one uniform answer. The row is fetched by primary key and ownership
    is decided here, never by the queryset that fetched it.
    """
    try:
        order: Order = Order.objects.get(pk=order_id)
    except (TypeError, ValueError) as exc:
        raise Order.DoesNotExist("Order not found") from exc
    if not owns_order(request, order):
        raise Order.DoesNotExist("Order not found")
    return order


def order_not_found() -> Response:
    """The one answer an order-ownership miss gets, identical across surfaces."""
    return Response({"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND)


_GUEST_EMAIL_FINGERPRINT_SALT = "orders.guest_email_fingerprint"


def guest_email_fingerprint(order_id: int, email: str) -> str:
    """Opaque provenance digest for a converted guest order's email.

    Keyed with SECRET_KEY, so a log reader cannot confirm a suspected address,
    and scoped to the order id, so two orders for one mailbox never share a
    digest and cannot be linked by email either.
    """
    digest: str = salted_hmac(
        _GUEST_EMAIL_FINGERPRINT_SALT, f"{order_id}:{email}"
    ).hexdigest()
    return digest

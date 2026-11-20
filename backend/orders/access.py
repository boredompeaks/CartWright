"""The one order-ownership rule for the customer payment seams and the guest
order read (task: T-20261120-008).

An account owns the orders stamped with its user id. A guest owns a NULL-user
order by presenting that row's one-time token; possession is the only
credential, so the comparison is constant-time. Every miss answers the same 404
body, so an unauthorized caller cannot tell an unknown order from one it does
not own.
"""

import secrets

from rest_framework import status
from rest_framework.response import Response

from .models import Order

# The credential travels in a header, never a URL: access logs, history and
# Referer would otherwise record it. The width mirrors the Order column.
GUEST_TOKEN_HEADER = "X-Guest-Order-Token"
GUEST_TOKEN_MAX_LENGTH = 64


def guest_token(request):
    """The presented guest credential, stripped, or ``""`` when absent."""
    return (request.headers.get(GUEST_TOKEN_HEADER) or "").strip()


def owns_order(request, order):
    """Whether ``request`` is the account or the token-holding guest on ``order``."""
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated and order.user_id == user.id:
        return True
    token = guest_token(request)
    return (
        order.user_id is None
        and order.guest_token is not None
        and secrets.compare_digest(order.guest_token, token)
    )


def resolve_owned_order(request, order_id):
    """The order ``request`` may act on, or ``None`` on every ownership miss.

    ``order_id`` is client input, so a non-numeric value is a miss rather than
    an error; the row is fetched by primary key and ownership is decided here,
    never by the queryset that fetched it.
    """
    try:
        order = Order.objects.get(pk=order_id)
    except (Order.DoesNotExist, TypeError, ValueError):
        return None
    if not owns_order(request, order):
        return None
    return order


def order_not_found():
    """The one answer an order-ownership miss gets, identical across surfaces."""
    return Response({"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND)

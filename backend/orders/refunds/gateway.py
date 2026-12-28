"""Every call this seam makes to the payment provider."""

from django.conf import settings

from ..provider import (
    ProviderRefundRefused,
    ProviderUnavailable,
    get_provider_adapter,
)
from .amounts import minor_units
from .errors import RefundGatewayError, RefundGatewayRefused


def refund_payment(*, payment_id, amount, idempotency_key, currency=None):
    """Refund ``amount`` of a captured payment; return the refund id.

    ``idempotency_key`` stops a retry moving the same money twice. Raises
    ``RefundGatewayRefused`` for a definitive refusal, ``RefundGatewayError``
    for anything ambiguous.
    """
    if not payment_id:
        raise RefundGatewayError("no captured payment reference to refund")
    if currency is None:
        currency = settings.DEFAULT_CURRENCY

    try:
        return get_provider_adapter().create_refund(
            payment_id, minor_units(amount, currency), idempotency_key
        )
    except ProviderRefundRefused as exc:
        raise RefundGatewayRefused(str(exc)) from exc
    except ProviderUnavailable as exc:
        raise RefundGatewayError(str(exc)) from exc
    except Exception as exc:
        raise RefundGatewayError(f"{type(exc).__name__}: {exc}") from exc


def fetch_refund(payment_id, gateway_refund_id):
    """The provider's record of one refund; provider errors propagate."""
    return get_provider_adapter().fetch_refund(payment_id, gateway_refund_id)


def gateway_refund_key(refund):
    """The row's provider idempotency key, also sent as its attempt note.

    Razorpay needs at least 10 characters of ``[A-Za-z0-9_-]``.
    """
    return f"refund-{refund.pk}-order-{refund.order_id}"

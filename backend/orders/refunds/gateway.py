"""Every call this seam makes to the payment provider."""

from django.conf import settings

from ..provider import (
    ProviderRefundRefused,
    ProviderUnavailable,
    get_provider_adapter,
    list_refunds_for_payment,
    refund_record_from_raw,
)
from .amounts import minor_units
from .errors import RefundGatewayError, RefundGatewayRefused


def refund_payment(*, payment_id, amount, idempotency_key, currency=None):
    """Refund ``amount`` of a captured payment; return the gateway's record.

    The record says nothing about money having moved: read its ``status``.

    ``idempotency_key`` stops a retry moving the same money twice. Raises
    ``RefundGatewayRefused`` for a definitive refusal, ``RefundGatewayError``
    for anything ambiguous.

    ``amount`` is store money, scaled here with the order's ``currency``. The key
    rides as Razorpay's ``X-Refund-Idempotency`` header.
    """
    if not payment_id:
        raise RefundGatewayError("no captured payment reference to refund")
    if currency is None:
        currency = settings.DEFAULT_CURRENCY

    try:
        answer = get_provider_adapter().create_refund(
            payment_id, minor_units(amount, currency), idempotency_key
        )
    except ProviderRefundRefused as exc:
        # The provider explicitly said no and no money moved: release is safe.
        raise RefundGatewayRefused(str(exc)) from exc
    except ProviderUnavailable as exc:
        # AMBIGUOUS: the request may have reached the provider and money may have
        # moved, so the writer must not touch the reservation.
        raise RefundGatewayError(str(exc)) from exc
    except Exception as exc:
        # AMBIGUOUS (safe default): conversion failures and unexpected adapter errors
        # leave the reservation untouched rather than escaping raw.
        raise RefundGatewayError(f"{type(exc).__name__}: {exc}") from exc
    if isinstance(answer, str):
        answer = refund_record_from_raw({"id": answer})
    if not getattr(answer, "id", None):
        raise RefundGatewayError("the adapter returned no refund id")
    return answer


def fetch_refund(payment_id, gateway_refund_id):
    """The provider's record of one refund; provider errors propagate."""
    record = get_provider_adapter().fetch_refund(payment_id, gateway_refund_id)
    if record is None:
        # Absence is only ever ProviderRefundNotFound.
        raise ProviderUnavailable("adapter returned no refund record")
    return record


def list_refunds(payment_id):
    """The provider's complete refund list; raises rather than return a part."""
    return list_refunds_for_payment(get_provider_adapter(), payment_id)


def gateway_refund_key(refund):
    """The row's provider idempotency key, also sent as its attempt note.

    Razorpay needs at least 10 characters of ``[A-Za-z0-9_-]``.

    Derived from the row alone, so every retry presents the same key, and
    reconciliation correlates a provider refund to its attempt by it.
    """
    return f"refund-{refund.pk}-order-{refund.order_id}"

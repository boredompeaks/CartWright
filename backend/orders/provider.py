"""Provider-side payment confirmation for the verify path (#111).

A valid signature proves the gateway signed these ids; it does not prove the
payment it names exists, is captured, or is for this order's amount. The
verify view therefore re-reads the payment from the provider and binds every
field before any sale commits. Confirmation fails closed: a mismatch is a
:class:`ProviderMismatch`, a provider that cannot be read is
:class:`ProviderUnavailable`, and the caller writes nothing on either.

``ops.reconcile_payments._fetch`` is deliberately not reused: it returns
``None``/raises ``CommandError`` for a read-only report, while this seam must
distinguish "no such payment" (a claim mismatch) from "provider down"
(retryable) for a money-moving caller.
"""

import razorpay
from django.conf import settings

# Provider (Razorpay fetch) statuses proving the full fetched amount is
# currently held: only "captured". "partially_refunded"/"refunded" belong to
# the was-captured family (reconcile's GATEWAY_CAPTURED_STATUSES), but net
# held is below / no longer the fetched amount bound to the order, and the
# app machine's CAPTURED_MONEY describes post-sale rows, not this pre-sale
# confirmation. Explicit provider set, deliberately not a machine alias.
# task: #159 F1 (#111)
ACCEPTED_PAYMENT_STATUSES = frozenset({"captured"})

# PR162-delta1: statuses that can never present as captured again (the failed
# attempt is dead; refunded/partially_refunded already moved past capture),
# unlike created/authorized, which may still capture via the webhook.
TERMINAL_PAYMENT_STATUSES = frozenset({"failed", "refunded", "partially_refunded"})


class ProviderUnavailable(Exception):
    """The provider could not be read; the caller may retry later."""


class ProviderPaymentNotFound(Exception):
    """The provider has no payment with the claimed id."""


class ProviderMismatch(Exception):
    """The fetched payment does not bind to this order; ``reason`` names the field."""

    def __init__(self, reason, *, terminal=False):
        self.reason = reason
        self.terminal = terminal
        super().__init__(reason)


def fetch_payment(client, payment_id):
    """Fetch one payment by id; return the provider's raw object.

    Mirrors reconcile's read idiom: ``BadRequestError`` is the provider saying
    no such id (400), every other failure is an outage, and a non-object
    answer is unreadable rather than a payment.
    """
    try:
        fetched = client.payment.fetch(payment_id, timeout=settings.RAZORPAY_TIMEOUT)
    except razorpay.errors.BadRequestError as exc:
        raise ProviderPaymentNotFound(payment_id) from exc
    except Exception as exc:
        raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(fetched, dict):
        raise ProviderUnavailable(f"non-object payment response for {payment_id}")
    return fetched


def validate_payment(
    fetched,
    *,
    claimed_payment_id,
    expected_order_id,
    expected_minor_units,
    expected_currency,
):
    """Bind ``fetched`` to this order, or raise :class:`ProviderMismatch`.

    The amount must be the provider's integer minor units exactly — a float
    or string amount is a malformed claim, never a number to round into one.
    """
    if fetched.get("id") != claimed_payment_id:
        raise ProviderMismatch("payment_id_mismatch")
    if fetched.get("order_id") != expected_order_id:
        raise ProviderMismatch("order_id_mismatch")
    amount = fetched.get("amount")
    if (
        isinstance(amount, bool)
        or not isinstance(amount, int)
        or expected_minor_units is None
        or amount != expected_minor_units
    ):
        raise ProviderMismatch("amount_mismatch")
    currency = fetched.get("currency")
    if (
        not isinstance(currency, str)
        or currency.upper() != str(expected_currency or "").upper()
    ):
        raise ProviderMismatch("currency_mismatch")
    status = fetched.get("status")
    if status not in ACCEPTED_PAYMENT_STATUSES:
        raise ProviderMismatch(
            "status_not_captured", terminal=status in TERMINAL_PAYMENT_STATUSES
        )
    return fetched


def confirm_payment(client, payment_id, **expectations):
    """Fetch ``payment_id`` and bind it to the expectations, or raise."""
    return validate_payment(fetch_payment(client, payment_id), **expectations)

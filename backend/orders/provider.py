"""The payment-provider seam: core binding logic plus a swappable adapter.

A valid signature proves the gateway signed these ids; it does not prove the
payment it names exists, is captured, or is for this order's amount. The
verify view therefore re-reads the payment from the provider and binds every
field before any sale commits. Confirmation fails closed: a mismatch is a
:class:`ProviderMismatch`, a provider that cannot be read is
:class:`ProviderUnavailable`, and the caller writes nothing on either.

The provider-specific transport lives behind :class:`ProviderAdapter`
(P1). :class:`RazorpayAdapter` wraps today's SDK code and translates its
answers into the core shapes — :class:`PaymentRecord` for a fetched payment
and the ``Provider*`` exception taxonomy for the wire. Adapters translate
only: the binding rules in :func:`validate_payment` (exact integer minor
units, captured-only) stay here in the core, so a misbehaving adapter
cannot smuggle a float amount or an uncaptured status past them.

``ops.reconcile_payments._fetch`` is deliberately not reused: it returns
``None``/raises ``CommandError`` for a read-only report, while this seam must
distinguish "no such payment" (a claim mismatch) from "provider down"
(retryable) for a money-moving caller.
"""

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import razorpay
from django.conf import settings
from django.utils.module_loading import import_string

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

# A hex-encoded SHA-256 digest has a fixed length; anything else is refused
# before the comparison. (Moved here from orders.webhooks with the signature
# comparison itself, in the P1 adapter slice.)
WEBHOOK_SIGNATURE_HEX_LENGTH = hashlib.sha256().digest_size * 2

# The six methods every adapter must provide; the P5 boot check
# (orders.checks) proves a configured adapter conforms before boot.
PROVIDER_ADAPTER_METHODS = (
    "verify_payment_signature",
    "fetch_payment_record",
    "create_order_intent",
    "create_refund",
    "fetch_refund",
    "verify_webhook_signature",
)

# Bounded read for the optional refund-listing seam: a full page at the cap is
# refused, never truncated, because a partial list reads like "no refund".
_REFUND_PAGE_SIZE = 100
_REFUND_MAX_PAGES = 50

# Bounded read for the optional order-payments seam (strand healer): same rule
# as refunds - a listing that exceeds the cap raises, never truncates, because
# a shortened list reads exactly like "the gateway captured nothing".
_PAYMENT_PAGE_SIZE = 100
_PAYMENT_MAX_PAGES = 5

# The provider-visible note carrying a refund attempt's derived idempotency
# key: reconciliation attributes a listed refund to its local row by reading
# this back, never by amount alone.
REFUND_ATTEMPT_NOTE = "refund_attempt"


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


class ProviderSignatureRejected(Exception):
    """The provider rejected the payment signature as invalid."""


class ProviderRefundRefused(Exception):
    """The provider definitively refused a refund: no money moved."""


class ProviderRefundNotFound(Exception):
    """The provider has no refund with the claimed id."""


@dataclass(frozen=True)
class PaymentRecord:
    """One provider payment, translated by an adapter and bound by the core.

    ``amount_minor`` is typed ``int`` — the provider's minor units — but the
    value is carried verbatim from the wire: :func:`validate_payment` refuses
    a bool/float/str amount, so an adapter that coerces or rounds here would
    be hiding exactly the malformed claim the core exists to reject. ``raw``
    is the provider's own object, kept for reconciliation and debugging.
    """

    id: object
    gateway_order_id: object
    amount_minor: int
    currency: object
    status: object
    raw: dict


@dataclass(frozen=True)
class RefundRecord:
    """One provider refund, translated by an adapter for a reopen lookup.

    ``amount_minor`` is carried verbatim like :class:`PaymentRecord`'s: the
    caller binds it against the local row exactly, never rounding it.
    """

    id: object
    payment_id: object
    amount_minor: int
    currency: object
    status: object
    raw: dict


def refund_record_from_raw(raw):
    """Translate a provider's raw refund object into a :class:`RefundRecord`."""
    return RefundRecord(
        id=raw.get("id"),
        payment_id=raw.get("payment_id"),
        amount_minor=raw.get("amount"),
        currency=raw.get("currency"),
        status=raw.get("status"),
        raw=raw,
    )


@runtime_checkable
class ProviderAdapter(Protocol):
    """The seam every payment provider must implement (structural).

    ``fetch_payment_record`` raises :class:`ProviderPaymentNotFound` when the
    provider has no such payment and :class:`ProviderUnavailable` when it
    cannot be read; ``verify_payment_signature`` raises
    :class:`ProviderSignatureRejected` on a bad signature and returns
    ``None`` on a good one; ``create_refund`` raises
    :class:`ProviderRefundRefused` on a definitive refusal and
    :class:`ProviderUnavailable` on any ambiguous outcome, including a
    refund answered as failed (its id must never be returned as paid);
    ``fetch_refund`` raises :class:`ProviderRefundNotFound` when the
    provider has no such refund (a missing refund id is that answer
    verbatim: there is no refund to find — the caller's reopen safety for
    that shape is the row-derived ``X-Refund-Idempotency`` dedupe) and
    :class:`ProviderUnavailable` when it cannot be read.
    """

    def verify_payment_signature(self, payload: dict) -> None: ...

    def fetch_payment_record(self, payment_id) -> PaymentRecord: ...

    def create_order_intent(
        self, amount_minor: int, currency: str, receipt: str
    ) -> str: ...

    def create_refund(
        self, payment_id, amount_minor: int, idempotency_key: str
    ) -> str: ...

    def fetch_refund(self, payment_id, refund_id) -> RefundRecord: ...

    def verify_webhook_signature(self, raw_body: bytes, signature: str) -> bool: ...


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


def payment_record_from_raw(raw):
    """Translate a provider's raw payment object into a :class:`PaymentRecord`."""
    return PaymentRecord(
        id=raw.get("id"),
        gateway_order_id=raw.get("order_id"),
        amount_minor=raw.get("amount"),
        currency=raw.get("currency"),
        status=raw.get("status"),
        raw=raw,
    )


def validate_payment(
    record,
    *,
    claimed_payment_id,
    expected_order_id,
    expected_minor_units,
    expected_currency,
):
    """Bind ``record`` to this order, or raise :class:`ProviderMismatch`.

    ``record`` is a :class:`PaymentRecord` (a raw provider dict is accepted
    for callers that still hold one and translated verbatim). The amount must
    be the provider's integer minor units exactly — a float or string amount
    is a malformed claim, never a number to round into one.
    """
    if isinstance(record, dict):
        record = payment_record_from_raw(record)
    if record.id != claimed_payment_id:
        raise ProviderMismatch("payment_id_mismatch")
    if record.gateway_order_id != expected_order_id:
        raise ProviderMismatch("order_id_mismatch")
    amount = record.amount_minor
    if (
        isinstance(amount, bool)
        or not isinstance(amount, int)
        or expected_minor_units is None
        or amount != expected_minor_units
    ):
        raise ProviderMismatch("amount_mismatch")
    currency = record.currency
    if (
        not isinstance(currency, str)
        or not currency
        or not isinstance(expected_currency, str)
        or not expected_currency
        or currency.upper() != expected_currency.upper()
    ):
        raise ProviderMismatch("currency_mismatch")
    status = record.status
    if not isinstance(status, str) or status not in ACCEPTED_PAYMENT_STATUSES:
        raise ProviderMismatch(
            "status_not_captured",
            terminal=isinstance(status, str) and status in TERMINAL_PAYMENT_STATUSES,
        )
    return record


def confirm_payment(adapter, payment_id, **expectations):
    """Fetch ``payment_id`` through ``adapter`` and bind it, or raise."""
    return validate_payment(adapter.fetch_payment_record(payment_id), **expectations)


def fetch_order_intent_by_receipt(adapter, receipt, amount_minor, currency):
    """The gateway id for ``receipt``, ``None`` when absent, else unavailable.

    Optional seam (task: PR178-delta3): adapters without it fail closed as
    ProviderUnavailable rather than re-minting blind on a stuck sentinel.
    """
    method = getattr(adapter, "fetch_order_intent_by_receipt", None)
    if not callable(method):
        raise ProviderUnavailable("adapter cannot fetch orders by receipt")
    return method(receipt, amount_minor, currency)


def list_refunds_for_payment(adapter, payment_id):
    """Every provider refund for ``payment_id``, or ProviderUnavailable.

    Optional seam: an adapter that cannot list refunds fails closed instead of
    letting reconciliation read an empty answer as "no money moved".
    """
    method = getattr(adapter, "list_refunds_for_payment", None)
    if not callable(method):
        raise ProviderUnavailable("adapter cannot list refunds for a payment")
    return method(payment_id)


def list_payments_for_order(adapter, gateway_order_id):
    """Every provider payment for ``gateway_order_id``, translated.

    Optional seam (like ``fetch_order_intent_by_receipt``): the strand healer
    asks for it and fails closed when an adapter cannot answer. The listing is
    all-or-nothing - a page cap or malformed item raises rather than returning
    a partial list, because a truncated list reads exactly like "the gateway
    captured nothing".
    """
    method = getattr(adapter, "list_payments_for_order", None)
    if not callable(method):
        raise ProviderUnavailable("adapter cannot list payments for an order")
    return method(gateway_order_id)


class RazorpayAdapter:
    """The default adapter: today's Razorpay SDK calls, unchanged in shape.

    Instances are stateless on purpose: the SDK client is built per call from
    the current settings, so ``override_settings`` and the test suite's
    ``razorpay.Client`` patch both take effect on a cached instance, exactly
    as they did when each view built its own client.
    """

    def _client(self):
        return razorpay.Client(
            auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
        )

    def verify_payment_signature(self, payload):
        try:
            self._client().utility.verify_payment_signature(payload)
        except razorpay.errors.SignatureVerificationError as exc:
            raise ProviderSignatureRejected(str(exc)) from exc

    def fetch_payment_record(self, payment_id):
        return payment_record_from_raw(fetch_payment(self._client(), payment_id))

    def create_order_intent(self, amount_minor, currency, receipt):
        # The SDK forwards ``timeout=`` verbatim to ``requests`` (the same
        # per-request kwarg ``fetch_payment``/``create_refund`` use), a
        # per-socket-op bound only; the payment view mints unlocked behind
        # a sentinel, and the SDK documents no create idempotency dedupe.
        response = self._client().order.create(
            {
                "amount": amount_minor,
                "currency": currency,
                "receipt": receipt,
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )
        return response["id"]

    def fetch_order_intent_by_receipt(self, receipt, amount_minor, currency):
        # SDK 2.0.1 list-orders forwards params to GET /v1/orders, whose
        # receipt filter only substring-matches: exact-match client-side.
        try:
            response = self._client().order.all(
                {"receipt": receipt, "count": 100},
                timeout=settings.RAZORPAY_TIMEOUT,
            )
        except Exception as exc:
            raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if not isinstance(response, dict) or not isinstance(
            response.get("items"), list
        ):
            raise ProviderUnavailable("non-list gateway orders response")
        for item in response["items"]:
            if not isinstance(item, dict):
                continue
            if (
                item.get("receipt") == receipt
                and type(item.get("amount")) is int
                and item.get("amount") == amount_minor
                and str(item.get("currency") or "").upper()
                == str(currency or "").upper()
                and item.get("id")
            ):
                return item["id"]
        return None

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        try:
            # The header rides THIS call only. Razorpay dedupes refunds on
            # ``X-Refund-Idempotency`` (docs/changes.md NEW-P0-1a verified
            # this against the installed SDK, which forwards ``headers=``
            # verbatim to ``requests``); the generic ``Idempotency-Key`` the
            # seam sent before this slice is not a header Razorpay dedupes
            # on, so a retry after a lost response could pay twice. The
            # timeout is the SDK's per-request kwarg, never a Client option.
            response = self._client().refund.create(
                {
                    "payment_id": payment_id,
                    "amount": amount_minor,
                    # Attempt identity, readable back from the refund entity:
                    # a later reconciliation can bind this refund to its row
                    # without guessing from amount and currency.
                    "notes": {REFUND_ATTEMPT_NOTE: idempotency_key},
                },
                headers={"X-Refund-Idempotency": idempotency_key},
                timeout=settings.RAZORPAY_TIMEOUT,
            )
        except razorpay.errors.BadRequestError as exc:
            # A 409 about the key itself (still in progress, or already used)
            # says an earlier request may have paid: not a refusal.
            if "same idempotency key" in str(exc).lower():
                raise ProviderUnavailable(f"BadRequestError: {exc}") from exc
            # The provider's own business rejection: it explicitly said no
            # and no money moved — a definitive refusal, not an outage.
            raise ProviderRefundRefused(f"BadRequestError: {exc}") from exc
        except Exception as exc:
            # Everything else is AMBIGUOUS: the request may have reached the
            # provider and money may have moved.
            raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc

        refund_id = (response or {}).get("id")
        if not refund_id:
            # A success with no id is not a refund: nobody could look it up
            # at the provider, and its outcome is unknown.
            raise ProviderUnavailable("gateway refund response carried no id")
        if response.get("status") == "failed":
            # Not documented as final, so unknown rather than refused.
            raise ProviderUnavailable(f"gateway refund {refund_id} came back failed")
        return refund_id

    def fetch_refund(self, payment_id, refund_id):
        # `payment_id` rides the seam (the caller's binding context); the SDK
        # fetch is by refund id alone, the same shape reconcile uses.
        if not refund_id:
            # No id recorded: there is no refund to find. NotFound (not an
            # outage) so the caller may use its existing reopen path, whose
            # safety for this shape is the row-derived X-Refund-Idempotency
            # key the provider dedupes retries on.
            raise ProviderRefundNotFound(refund_id)
        try:
            fetched = self._client().refund.fetch(
                refund_id, timeout=settings.RAZORPAY_TIMEOUT
            )
        except razorpay.errors.BadRequestError as exc:
            raise ProviderRefundNotFound(refund_id) from exc
        except Exception as exc:
            raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if not isinstance(fetched, dict):
            raise ProviderUnavailable(f"non-object refund response for {refund_id}")
        return refund_record_from_raw(fetched)

    def list_refunds_for_payment(self, payment_id):
        """Every refund the provider has for ``payment_id``, translated.

        Optional seam (like ``fetch_order_intent_by_receipt``): the refund
        reconciliation command asks for it and fails closed when an adapter
        cannot answer. A listing is all-or-nothing - a page cap or a malformed
        item raises rather than returning a partial list, because a truncated
        list reads exactly like "the provider has no refund".
        """
        items = []
        skip = 0
        while True:
            try:
                response = self._client().payment.fetch_multiple_refund(
                    payment_id,
                    {"count": _REFUND_PAGE_SIZE, "skip": skip},
                    timeout=settings.RAZORPAY_TIMEOUT,
                )
            except Exception as exc:
                raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
            batch = response.get("items") if isinstance(response, dict) else None
            if not isinstance(batch, list):
                raise ProviderUnavailable("non-list gateway refunds response")
            for item in batch:
                if not isinstance(item, dict) or not item.get("id"):
                    raise ProviderUnavailable(
                        "gateway refund listing carried an item without an id"
                    )
                items.append(refund_record_from_raw(item))
            if len(batch) < _REFUND_PAGE_SIZE:
                return items
            skip += _REFUND_PAGE_SIZE
            if skip >= _REFUND_PAGE_SIZE * _REFUND_MAX_PAGES:
                raise ProviderUnavailable(
                    "gateway refund listing exceeded the page cap"
                )

    def list_payments_for_order(self, gateway_order_id):
        """Every payment the provider holds for one order intent.

        Optional seam for the strand healer: a capture whose webhook and
        verify both died has no local payment reference, so the gateway order
        is the only key left. Bounded and all-or-nothing like the refund
        listing: an unreadable page or a malformed item raises instead of
        returning a short list that would read as "nothing was captured".
        """
        items = []
        skip = 0
        while True:
            try:
                response = self._client().order.payments(
                    gateway_order_id,
                    {"count": _PAYMENT_PAGE_SIZE, "skip": skip},
                    timeout=settings.RAZORPAY_TIMEOUT,
                )
            except razorpay.errors.BadRequestError as exc:
                # 400 for an order id the gateway does not know: no payments,
                # which is an answer, not an outage.
                raise ProviderPaymentNotFound(gateway_order_id) from exc
            except Exception as exc:
                raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
            batch = response.get("items") if isinstance(response, dict) else None
            if not isinstance(batch, list):
                raise ProviderUnavailable("non-list gateway order payments response")
            for item in batch:
                if not isinstance(item, dict) or not item.get("id"):
                    raise ProviderUnavailable(
                        "gateway payment listing carried an item without an id"
                    )
                items.append(payment_record_from_raw(item))
            if len(batch) < _PAYMENT_PAGE_SIZE:
                return items
            skip += _PAYMENT_PAGE_SIZE
            if skip >= _PAYMENT_PAGE_SIZE * _PAYMENT_MAX_PAGES:
                raise ProviderUnavailable(
                    "gateway payment listing exceeded the page cap"
                )

    def verify_webhook_signature(self, raw_body, signature):
        """True when ``signature`` is the HMAC-SHA256 hex digest of the body.

        ``hmac.compare_digest`` is constant-time; the candidate is
        length-checked first because it raises ``TypeError`` on non-ASCII
        input, which on this unauthenticated endpoint would be an
        attacker-reachable 500. The value is compared verbatim, never
        stripped. (Byte-identical to the comparison this replaces in
        ``orders.webhooks._signature_matches``.)
        """
        try:
            candidate = signature.encode("ascii")
        except (UnicodeEncodeError, AttributeError):
            return False
        if len(candidate) != WEBHOOK_SIGNATURE_HEX_LENGTH:
            return False
        expected = hmac.new(
            settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected.encode("ascii"), candidate)


# Resolved lazily, never at settings import: PAYMENT_PROVIDER_ADAPTER is only
# shape-checked in settings, and importing an operator-supplied module there
# would run arbitrary code before Django's app registry exists. The cache is
# keyed by the dotted path so an override resolves its own adapter.
_adapter_cache: dict[str, Any] = {}


def get_provider_adapter():
    """The configured adapter instance, resolved from settings and cached."""
    path = settings.PAYMENT_PROVIDER_ADAPTER
    adapter = _adapter_cache.get(path)
    if adapter is None:
        adapter = import_string(path)()
        _adapter_cache[path] = adapter
    return adapter

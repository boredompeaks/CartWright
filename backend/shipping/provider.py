"""The shipping-provider seam: core binding rules plus a swappable adapter.

Carrier credentials are env-only (read by settings glue, F2): never DB rows,
never repo files, never logged -- a ``ShippingProvider`` row carries only the
tracking-link registry that existed before this seam.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from django.conf import settings
from django.utils.module_loading import import_string

from common.money import quantize_money

if TYPE_CHECKING:
    from orders.models import Order

# The code plus seven methods every adapter must provide; the boot check
# (shipping.checks) proves a configured adapter conforms before boot.
# task: PR212-delta1 -- `code` is conformance, not optional metadata.
SHIPPING_ADAPTER_METHODS = (
    "code",
    "check_serviceability",
    "quote",
    "book_shipment",
    "cancel_shipment",
    "fetch_tracking",
    "verify_webhook_signature",
    "parse_webhook",
)

# The core carrier-status vocabulary. Adapters translate their carrier's
# words into exactly these; the core never guesses at an unknown word.
CORE_CARRIER_STATUSES = frozenset(
    {
        "picked_up",
        "in_transit",
        "out_for_delivery",
        "delivered",
        "rto",
        "exception",
    }
)


class UnknownCarrierStatus(ValueError):
    """An adapter produced a status outside the core vocabulary."""


class ShippingProviderUnavailable(Exception):
    """The carrier could not be reached or read; the caller may retry.

    task: PR215-delta1 -- ``ambiguous`` defaults True (outcome unknown: the
    carrier may have booked); only a received error RESPONSE sets it False.
    """

    def __init__(self, *args: object, ambiguous: bool = True) -> None:
        super().__init__(*args)
        self.ambiguous = ambiguous


class ShippingProviderRefused(Exception):
    """The carrier definitively refused the booking: nothing was booked."""


class CodAmountMismatch(ValueError):
    """A COD collectable does not equal the order total it must bind to."""


def validate_carrier_status(status: str) -> str:
    """Return ``status`` when it is core vocabulary, else raise."""
    if status not in CORE_CARRIER_STATUSES:
        raise UnknownCarrierStatus(f"unknown carrier status: {status!r}")
    return status


@dataclass(frozen=True)
class ServiceabilityResult:
    serviceable: bool
    cod_available: bool = False
    eta_days: int | None = None


@dataclass(frozen=True)
class QuoteResult:
    price: Decimal
    currency: str
    eta_days: int | None = None


@dataclass(frozen=True)
class BookingRecord:
    """One carrier booking, translated by an adapter and bound by the core."""

    awb: str
    label_url: str | None = None
    provider_order_id: str | None = None

    def __post_init__(self) -> None:
        if not self.awb:
            raise ValueError("BookingRecord requires a non-empty awb")


@dataclass(frozen=True)
class CarrierScan:
    """One carrier tracking scan, already in core vocabulary."""

    status: str
    occurred_at: datetime | None = None
    location: str = ""

    def __post_init__(self) -> None:
        validate_carrier_status(self.status)


@dataclass(frozen=True)
class CarrierEvent:
    """One parsed carrier webhook event, already in core vocabulary."""

    awb: str
    status: str
    occurred_at: datetime | None = None
    location: str = ""

    def __post_init__(self) -> None:
        if not self.awb:
            raise ValueError("CarrierEvent requires a non-empty awb")
        validate_carrier_status(self.status)

    @property
    def scan(self) -> CarrierScan:
        return CarrierScan(
            status=self.status, occurred_at=self.occurred_at, location=self.location
        )


@dataclass(frozen=True)
class Parcel:
    """What the core hands an adapter to book: weight, size, COD snapshot."""

    weight_grams: int
    dimensions_cm: tuple[int, ...]
    cod_amount: Decimal | None = None


@runtime_checkable
class ShippingAdapter(Protocol):
    """The seam every shipping provider must implement (structural).

    ``code`` names the ``ShippingProvider`` row (``code`` column) a booking
    is filed under. ``book_shipment`` raises
    :class:`ShippingProviderRefused` on a definitive refusal and
    :class:`ShippingProviderUnavailable` on any ambiguous outcome;
    ``fetch_tracking`` raises :class:`ShippingProviderUnavailable` when the
    carrier cannot be read. Every status returned is core vocabulary
    (:data:`CORE_CARRIER_STATUSES`) -- translation lives in the adapter.
    """

    code: str

    def check_serviceability(
        self, pincode: str, weight_grams: int, cod: bool = False
    ) -> ServiceabilityResult: ...

    def quote(
        self, pincode: str, weight_grams: int, cod: bool = False
    ) -> QuoteResult: ...

    def book_shipment(self, *, order: "Order", parcel: Parcel) -> BookingRecord: ...

    def cancel_shipment(self, awb: str) -> bool: ...

    def fetch_tracking(self, awb: str) -> list[CarrierScan]: ...

    def verify_webhook_signature(
        self, raw_body: bytes, headers: Mapping[str, str]
    ) -> bool: ...

    def parse_webhook(self, payload: object) -> CarrierEvent: ...


def validate_cod_collectable(order: "Order", cod_amount: Decimal | None) -> Decimal:
    """Bind a COD collectable to its order total, or raise.

    The amount a COD parcel collects must be the order total exactly
    (quantized): a carrier told to collect anything else would settle a
    different debt from the one the customer agreed to.
    """
    expected: Decimal = quantize_money(order.total_amount)
    actual: Decimal | None = (
        quantize_money(cod_amount) if cod_amount is not None else None
    )
    if actual != expected:
        raise CodAmountMismatch(
            f"cod collectable {actual} does not equal order total {expected}"
        )
    return expected


# Instances are cached per configured path tuple, resolved lazily (never at
# settings import, mirroring orders.provider.get_provider_adapter): the class
# is instantiated zero-argument so override_settings resolves its own set and
# stateless adapters read current settings per call.
_adapter_cache: dict[tuple[str, ...], tuple[ShippingAdapter, ...]] = {}


def get_shipping_adapters() -> tuple[ShippingAdapter, ...]:
    """The configured adapter instances, in settings order ([] = disabled)."""
    paths: tuple[str, ...] = tuple(
        getattr(settings, "SHIPPING_PROVIDER_ADAPTERS", ()) or ()
    )
    if not paths:
        return ()
    cached: tuple[ShippingAdapter, ...] | None = _adapter_cache.get(paths)
    if cached is None:
        cached = tuple(import_string(path)() for path in paths)
        _adapter_cache[paths] = cached
    return cached


def get_adapter_for_code(code: str) -> ShippingAdapter | None:
    """The enabled adapter naming ``code``, or ``None`` when none does."""
    for adapter in get_shipping_adapters():
        if getattr(adapter, "code", None) == code:
            return adapter
    return None

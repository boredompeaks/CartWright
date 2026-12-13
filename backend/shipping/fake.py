"""The deterministic fake carrier: no network, no credentials, scripted scans.

Booking is idempotent per order (the AWB is derived from the order pk, so a
re-book returns the same AWB instead of minting a second parcel). Tracking
returns whatever script the test injected via the constructor or
:meth:`set_scans`; the default script walks picked_up -> in_transit ->
delivered. The webhook stub is honestly shaped: the signature header must be
exactly ``x-fake-sig: test`` and the payload is a plain dict the parser
translates into core vocabulary (unknown statuses raise).
"""

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from common.money import quantize_money

from .provider import (
    BookingRecord,
    CarrierEvent,
    CarrierScan,
    QuoteResult,
    ServiceabilityResult,
    ShippingProviderRefused,
    validate_cod_collectable,
)

FAKE_SIGNATURE_HEADER = "x-fake-sig"
FAKE_SIGNATURE_VALUE = "test"


def _default_scans():
    now = timezone.now()
    return [
        CarrierScan(status="picked_up", occurred_at=now, location="Fake Hub"),
        CarrierScan(
            status="in_transit",
            occurred_at=now + timedelta(days=1),
            location="Fake Hub",
        ),
        CarrierScan(
            status="delivered",
            occurred_at=now + timedelta(days=3),
            location="Fake Hub",
        ),
    ]


class FakeShippingAdapter:
    """A real-shaped stub tests drive; deterministic by construction."""

    code = "fake"

    def __init__(self, scans=None):
        self.scripted_scans = list(scans) if scans is not None else _default_scans()
        self.bookings = {}
        self.cancelled = set()
        self.last_parcel = None
        self.last_pickup = None
        self.last_pickup_name = None

    def set_scans(self, scans):
        self.scripted_scans = list(scans)

    def check_serviceability(self, pincode, weight_grams, cod=False):
        clean = str(pincode or "").strip()
        serviceable = len(clean) == 6 and clean.isdigit()
        return ServiceabilityResult(
            serviceable=serviceable,
            cod_available=serviceable,
            eta_days=3 if serviceable else None,
        )

    def quote(self, pincode, weight_grams, cod=False):
        # Fixed formula, documented so tests pin literals: a base charge plus
        # one paise per gram (500g -> 54.00, 1000g -> 59.00), always 3 days.
        price = quantize_money(Decimal("49.00") + Decimal("0.01") * weight_grams)
        return QuoteResult(price=price, currency=settings.DEFAULT_CURRENCY, eta_days=3)

    def book_shipment(self, *, order, parcel):
        if parcel.cod_amount is not None:
            validate_cod_collectable(order, parcel.cod_amount)
        self.last_parcel = parcel
        self.last_pickup = dict(settings.SHIPPING_PICKUP_ADDRESS)
        self.last_pickup_name = settings.SHIPPING_PICKUP_NAME
        existing = self.bookings.get(order.pk)
        if existing is not None:
            return existing
        awb = f"FAKE{order.pk:08d}"
        record = BookingRecord(
            awb=awb,
            label_url=f"https://fake.invalid/labels/{awb}.pdf",
            provider_order_id=f"FAKE-PORD-{order.pk:08d}",
        )
        self.bookings[order.pk] = record
        return record

    def cancel_shipment(self, awb):
        for order_pk, record in list(self.bookings.items()):
            if record.awb == awb:
                del self.bookings[order_pk]
                self.cancelled.add(awb)
                return True
        return False

    def fetch_tracking(self, awb):
        return list(self.scripted_scans)

    def verify_webhook_signature(self, raw_body, headers):
        normalized = {str(key).lower(): value for key, value in dict(headers).items()}
        return normalized.get(FAKE_SIGNATURE_HEADER) == FAKE_SIGNATURE_VALUE

    def parse_webhook(self, payload):
        if not isinstance(payload, dict):
            raise ShippingProviderRefused("fake webhook payload must be an object")
        occurred_at = payload.get("occurred_at")
        if isinstance(occurred_at, str):
            occurred_at = parse_datetime(occurred_at)
        return CarrierEvent(
            awb=payload.get("awb"),
            status=payload.get("status"),
            occurred_at=occurred_at,
            location=payload.get("location", ""),
        )

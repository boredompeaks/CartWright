"""Delhivery B2C adapter (F4): transport-injected, default OFF.

Docs verification (2026-12-14, one.delhivery.com developer portal + the
Delhivery readme reference via search/fetch; developers.delhivery.com itself
was unreachable):
CONFIRMED -- static partner token in ``Authorization: Token <token>`` (never
expires, per FAQ, so there is NO login/token-cache flow); bases
``https://track.delhivery.com`` (prod) / ``https://staging-express.delhivery.com``
(staging); create ``POST /api/cmu/create.json`` as form
``format=json&data=<manifest json>`` with ``shipments[...]`` +
``pickup_location{name}``; tracking ``GET /api/v1/packages/json/?waybill=``;
pincode serviceability ``GET /c/api/pin-codes/json/?filter_codes=`` returning
``delivery_codes[0].postal_code{pre_paid,cod,remarks}``; label
``GET /api/p/packing_slip?wbns=&pdf=True``; pickup ``POST /fm/request/new/``;
cancel ``POST /api/p/edit {waybill, cancellation:"true"}``; scan-push webhook
default payload ``{Shipment:{AWB, Status:{Status, StatusDateTime,
StatusLocation}}}``; a live charge-estimate endpoint exists
(``/api/kinko/v1/invoice/charges/.json`` md/cgm/o_pin/d_pin/ss/pt ->
total_amount) but Delhivery itself calls it approximate.
ASSUMED (isolated in the tables below for the UAT pass) -- create-response
waybill keys, label-response link keys, the ``client`` manifest key placement,
the charge-estimate response envelope, the webhook secret header name (docs:
the client-configured header; ``x-delhivery-token``), and that a duplicate
manifest ``order`` ref is rejected rather than deduped (docs only say the
order id must be unique). No live call is made by tests: FakeTransport only.

Reuse-vs-mirror: F2's transport/cache helpers live inside shiprocket.py with
Shiprocket prefixes and a bearer-login flow Delhivery does not have, so they
are mirrored here (one helper per seam) rather than coupled across carriers;
the shared F1 core (provider.py) is reused unchanged.
"""

import hashlib
import hmac
import json
import logging
import math
import urllib.parse
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache as default_cache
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
    ShippingProviderUnavailable,
    UnknownCarrierStatus,
    validate_cod_collectable,
)

logger = logging.getLogger("shipping.delhivery")

# Delhivery is a domestic-India carrier: its pickup slot is Indian wall time,
# regardless of the app's TIME_ZONE (a deployable setting), so the slot is
# resolved in the warehouse's zone explicitly.
WAREHOUSE_TIMEZONE = ZoneInfo("Asia/Kolkata")

# --- THE table: every endpoint path and payload key the UAT pass owns.
BASE_URL_DEFAULT = "https://track.delhivery.com"  # prod; staging host above
BASE_URL_STAGING = "https://staging-express.delhivery.com"

ENDPOINTS = {
    "create_shipment": ("POST", "/api/cmu/create.json"),
    "serviceability": ("GET", "/c/api/pin-codes/json/"),
    "quote": ("GET", "/api/kinko/v1/invoice/charges/.json"),
    "label": ("GET", "/api/p/packing_slip"),
    "pickup": ("POST", "/fm/request/new/"),
    "cancel_shipment": ("POST", "/api/p/edit"),
    "tracking": ("GET", "/api/v1/packages/json/"),
}

KEY_CLIENT = "client"  # ASSUMED placement (inside each shipment entry)
KEY_ORDER = "order"
KEY_PAYMENT_MODE = "payment_mode"
KEY_COD_AMOUNT = "cod_amount"  # CONFIRMED key; string amount
KEY_WAYBILL = "waybill"  # ASSUMED create-response key (packages[].waybill)
KEY_CREATE_PACKAGES = "packages"  # ASSUMED envelope
KEY_CREATE_SUCCESS = "success"  # ASSUMED flag
KEY_LABEL_LINKS = ("pdf_download_link", "pdf_url", "pdf_link", "url")  # ASSUMED
KEY_QUOTE_TOTAL = "total_amount"
KEY_SERVICE_CODES = "delivery_codes"
KEY_POSTAL_CODE = "postal_code"
KEY_REMARK = "remarks"  # CONFIRMED ("Embargo" = non-serviceable)
KEY_WEBHOOK_HEADER = "x-delhivery-token"  # ASSUMED header name (not a secret)
QUOTE_CACHE_PREFIX = "delhivery:quote:"
SCAN_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"

# Delhivery status word -> core carrier vocabulary. Unknown words raise
# (core rule: never guess); variants are folded by upper-casing. RTO-prefixed
# words map to rto (the carrier's return leg); NDR/lost/cancelled are
# exception, never rto.
# Pre-pickup words (manifest created, pickup merely scheduled) are NOT here:
# they must not advance the shipment/order to shipped (a staff member can
# still cancel an unpaid COD order until the carrier actually collects).
# Poll parsing skips them; a webhook carrying one raises UnknownCarrierStatus
# and the view answers 400 with no writes.
PRE_PICKUP_STATUSES = frozenset({"MANIFESTED", "PICKUP SCHEDULED"})

DELHIVERY_STATUS_MAP = {
    "PICKED UP": "picked_up",
    "SHIPPED": "picked_up",
    "DISPATCHED": "picked_up",
    "IN TRANSIT": "in_transit",
    "ARRIVED AT DESTINATION HUB": "in_transit",
    "REACHED AT DESTINATION HUB": "in_transit",
    "OUT FOR DELIVERY": "out_for_delivery",
    "OFD": "out_for_delivery",
    "DELIVERED": "delivered",
    # Only a COMPLETED return settles COD as rto. In-flight return progress
    # is non-settling in_transit, NEVER exception: exception flags a COD QC
    # hold that would suppress the restock owed when the return completes
    # (and in_transit cannot regress an already-exception parcel, rank 2 < 3).
    # The old RTO-prefix catch-all is deliberately gone: unknown RTO* raises.
    "RTO DELIVERED": "rto",
    "RETURNED": "rto",
    "RTO INITIATED": "in_transit",
    "RTO IN TRANSIT": "in_transit",
    "RTO": "in_transit",
    "RETURN TO ORIGIN": "in_transit",
    "NDR": "exception",
    "LOST": "exception",
    "EXCEPTION": "exception",
    "UNDELIVERED": "exception",
    "DELIVERY FAILED": "exception",
    "FAILED": "exception",
    "CANCELLED": "exception",
    "CANCELED": "exception",
    "UNABLE TO DELIVER": "exception",
}


class HttpTransport(Protocol):
    """Injectable wire: one request in, ``(status, parsed body)`` out."""

    def request(
        self, method, url, headers=None, payload=None, timeout=None, form=None
    ): ...  # pragma: no cover - protocol shape only


class RequestsTransport:
    """Default transport on ``requests`` (pinned transitively, as in F2).

    ``form`` sends a urlencoded body (the create-manifest shape); otherwise
    ``payload`` is JSON. HTTP statuses are returned, not raised; transport
    failures raise Unavailable (ambiguous: no response arrived).
    """

    def request(self, method, url, headers=None, payload=None, timeout=None, form=None):
        try:
            response = requests.request(
                method,
                url,
                headers=dict(headers or {}),
                json=payload if form is None else None,
                data=form,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise ShippingProviderUnavailable(
                f"delhivery transport failed: {type(exc).__name__}", ambiguous=True
            ) from exc
        return response.status_code, _parse_body(response)


def _warehouse_now():
    """Now in the warehouse's timezone (the clock Delhivery slots refer to)."""
    return timezone.now().astimezone(WAREHOUSE_TIMEZONE)


def _parse_body(response):
    """JSON when the body parses as JSON, else the decoded text."""
    try:
        return response.json()
    except ValueError:
        return response.text


def weight_slab_grams(weight_grams):
    """The 500g billing slab a quote is cached under: ceil to the next 500."""
    return int(math.ceil(int(weight_grams) / 500) * 500) if weight_grams else 0


def quote_cache_key(pincode, weight_grams, cod=False, origin=""):
    """sha1(origin|pincode|slab|cod) under the delhivery quote prefix.

    The origin rides the key: the live estimate prices o_pin->d_pin, so a
    cached quote warmed at the old warehouse must not survive a move.
    """
    slab = weight_slab_grams(weight_grams)
    raw = f"{str(origin or '').strip()}|{str(pincode or '').strip()}|{slab}|{1 if cod else 0}"
    digest = hashlib.sha1(  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- cache-key fingerprint only, never a security digest
        raw.encode("utf-8"), usedforsecurity=False
    ).hexdigest()
    return QUOTE_CACHE_PREFIX + digest


def _normalize_status_label(label):
    return " ".join(str(label or "").strip().upper().split())


def map_carrier_status(label):
    """One Delhivery status word -> core vocabulary, or raise."""
    normalized = _normalize_status_label(label)
    if normalized in DELHIVERY_STATUS_MAP:
        return DELHIVERY_STATUS_MAP[normalized]
    raise UnknownCarrierStatus(f"unknown delhivery status: label={label!r}")


def _parse_timestamp(value):
    """Parse a carrier timestamp (carrier-local, read as UTC) or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = parse_datetime(str(value))
        if parsed is None:
            try:
                parsed = datetime.strptime(str(value).strip(), SCAN_TIMESTAMP_FORMAT)
            except ValueError:
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def _decimal_or_none(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


class DelhiveryAdapter:
    """Delhivery B2C through the F1 seam; every wire shape lives in the table."""

    code = "delhivery"

    def __init__(
        self,
        transport=None,
        cache=None,
        token=None,
        client_name=None,
        pickup_location=None,
        base_url=None,
        webhook_token=None,
    ):
        self._transport = transport
        self._cache = cache
        self._token = token
        self._client_name = client_name
        self._pickup_location = pickup_location
        self._base_url = base_url
        self._webhook_token = webhook_token
        self._default_transport = None

    # -- settings-resolved knobs (read per call so override_settings works)
    @property
    def _cache_backend(self):
        return self._cache if self._cache is not None else default_cache

    def _transport_now(self):
        if self._transport is not None:
            return self._transport
        injected = getattr(settings, "DELHIVERY_TRANSPORT", None)
        if injected is not None:
            return injected
        if self._default_transport is None:
            self._default_transport = RequestsTransport()
        return self._default_transport

    def _base_url_now(self):
        if self._base_url is not None:
            url = self._base_url.rstrip("/")
        else:
            configured = (getattr(settings, "DELHIVERY_BASE_URL", "") or "").strip()
            url = (configured or BASE_URL_DEFAULT).rstrip("/")
        if urllib.parse.urlsplit(url).scheme != "https":
            raise ShippingProviderUnavailable("delhivery base URL must use https")
        return url

    def _token_now(self):
        token = self._token
        if token is None:
            token = (getattr(settings, "DELHIVERY_TOKEN", "") or "").strip()
        return token

    def _client_name_now(self):
        name = self._client_name
        if name is None:
            name = (getattr(settings, "DELHIVERY_CLIENT_NAME", "") or "").strip()
        return name

    def _timeout(self):
        return getattr(settings, "DELHIVERY_TIMEOUT_SECONDS", 10) or 10

    def _quote_ttl(self):
        return getattr(settings, "DELHIVERY_QUOTE_TTL_SECONDS", 3600) or 3600

    def _pickup_pincode(self):
        pickup = getattr(settings, "SHIPPING_PICKUP_ADDRESS", None) or {}
        return str(pickup.get("pincode") or "").strip()

    def _pickup_location_name(self):
        if self._pickup_location is not None:
            return str(self._pickup_location).strip()
        configured = (getattr(settings, "DELHIVERY_PICKUP_LOCATION", "") or "").strip()
        if configured:
            return configured
        if self._client_name_now():
            return self._client_name_now()
        name = (getattr(settings, "SHIPPING_PICKUP_NAME", "") or "").strip()
        if name:
            return name
        pickup = getattr(settings, "SHIPPING_PICKUP_ADDRESS", None) or {}
        return str(pickup.get("name") or pickup.get("pickup_location") or "").strip()

    # -- auth: static partner token, no login flow, no token cache ----------
    def _headers(self, form=None):
        token = self._token_now()
        if not token:
            raise ShippingProviderUnavailable(
                "delhivery credentials are not configured (DELHIVERY_TOKEN)",
                ambiguous=False,
            )
        return {
            "Authorization": f"Token {token}",
            "Accept": "application/json",
            "Content-Type": (
                "application/x-www-form-urlencoded"
                if form is not None
                else "application/json"
            ),
        }

    def _request(self, endpoint, payload=None, params=None, form=None):
        method, path = ENDPOINTS[endpoint]
        url = self._base_url_now() + path
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
        if form is not None:
            payload = None
        return self._transport_now().request(
            method,
            url,
            headers=self._headers(form=form),
            payload=payload,
            form=form,
            timeout=self._timeout(),
        )

    def _require_success(
        self, status, body, *, refused_statuses=(), ambiguous_5xx=False
    ):
        if status in refused_statuses:
            raise ShippingProviderRefused(
                f"delhivery refused the request (status {status})"
            )
        if status != 200:
            # Error RESPONSE received; this call booked nothing — except on
            # the create path, where a gateway 5xx may mask a committed
            # manifest (ambiguous_5xx parks the booking claim instead of
            # releasing it for a duplicate retry).
            raise ShippingProviderUnavailable(
                f"delhivery request failed (status {status})",
                ambiguous=bool(ambiguous_5xx and status >= 500),
            )
        return body if isinstance(body, (dict, list)) else {}

    # -- serviceability ------------------------------------------------------
    def check_serviceability(self, pincode, weight_grams, cod=False):
        params = {"filter_codes": str(pincode or "").strip()}
        status, body = self._request("serviceability", params=params)
        body = self._require_success(status, body)
        return _parse_serviceability(body, cod=cod)

    # -- quote: live charge estimate, cached (approximate per Delhivery) -----
    def _fetch_quote_price(self, pincode, weight_grams, cod=False):
        params = {
            "md": "S",
            "cgm": int(weight_grams or 0),
            "o_pin": self._pickup_pincode(),
            "d_pin": str(pincode or "").strip(),
            "ss": "Delivered",
            "pt": "COD" if cod else "Pre-paid",
        }
        status, body = self._request("quote", params=params)
        body = self._require_success(status, body)
        return _parse_quote_price(body)

    def _quote_price(self, pincode, weight_grams, cod=False):
        """Cached estimate price; only a priced (successful) fetch is cached."""
        key = quote_cache_key(pincode, weight_grams, cod, origin=self._pickup_pincode())
        try:
            cached = self._cache_backend.get(key)
        except Exception:
            logger.warning("delhivery quote cache read failed", exc_info=True)
            cached = None
        if cached:
            return _decimal_or_none(cached)
        price = self._fetch_quote_price(pincode, weight_grams, cod)
        if price is not None:
            try:
                self._cache_backend.set(key, str(price), self._quote_ttl())
            except Exception:
                logger.warning("delhivery quote cache write failed", exc_info=True)
        return price

    def quote(self, pincode, weight_grams, cod=False):
        # The estimate is denominated in INR (domestic Indian shipping);
        # relabelling it as the store currency would bill rupees as dollars.
        # The boot check (shipping.E005) refuses this config at startup; the
        # per-call guard keeps checkout on the static rate if it slips past.
        if (getattr(settings, "DEFAULT_CURRENCY", "") or "").strip().upper() != "INR":
            raise ShippingProviderUnavailable(
                "delhivery quotes are INR-only; DEFAULT_CURRENCY is not INR",
                ambiguous=False,
            )
        price = self._quote_price(pincode, weight_grams, cod)
        if price is None:
            raise ShippingProviderUnavailable(
                f"delhivery cannot price pincode {pincode!r}", ambiguous=False
            )
        return QuoteResult(
            price=quantize_money(price),
            currency="INR",
            eta_days=None,
        )

    # -- booking: create manifest -> label -> best-effort pickup -------------
    def _shipment_payload(self, order, parcel):
        total = quantize_money(order.total_amount)
        dimensions = tuple(parcel.dimensions_cm) + (0, 0, 0)
        cod = parcel.cod_amount is not None
        payload = {
            "name": order.full_name,
            "add": order.address,
            "pin": str(order.pincode),
            "city": order.city,
            "state": order.state,
            "country": "India",
            "phone": str(order.phone),
            "order": f"{self.code}-{order.pk}",
            "payment_mode": "COD" if cod else "Prepaid",
            "products_desc": ", ".join(
                str(item.product_name) for item in order.items.all()
            ),
            "weight": str(int(parcel.weight_grams)),
            "shipment_length": str(dimensions[0]),
            "shipment_width": str(dimensions[1]),
            "shipment_height": str(dimensions[2]),
            "quantity": str(sum(int(item.quantity) for item in order.items.all())),
            "total_amount": str(total),
            "waybill": "",
            "shipping_mode": "Surface",
        }
        if cod:
            payload[KEY_COD_AMOUNT] = str(quantize_money(parcel.cod_amount))
        if self._client_name_now():
            payload[KEY_CLIENT] = self._client_name_now()
        return payload

    def _manifest_form(self, order, parcel):
        manifest = {
            "shipments": [self._shipment_payload(order, parcel)],
            "pickup_location": {"name": self._pickup_location_name()},
        }
        return {"format": "json", "data": json.dumps(manifest)}

    def book_shipment(self, *, order, parcel):
        if parcel.cod_amount is not None:
            validate_cod_collectable(order, parcel.cod_amount)
        if not self._client_name_now():
            raise ShippingProviderUnavailable(
                "delhivery client name is not configured (DELHIVERY_CLIENT_NAME)",
                ambiguous=False,
            )
        status, body = self._request(
            "create_shipment", form=self._manifest_form(order, parcel)
        )
        body = self._require_success(
            status, body, refused_statuses=(400, 422), ambiguous_5xx=True
        )
        awb = _created_waybill(body)
        if awb is None:
            if isinstance(body, dict) and body.get(KEY_CREATE_SUCCESS) is False:
                raise ShippingProviderRefused("delhivery refused the shipment")
            raise ShippingProviderUnavailable(
                f"delhivery returned no waybill for order {self.code}-{order.pk}",
                ambiguous=True,
            )
        label_url = self._fetch_label_url(awb)
        self._generate_pickup_best_effort()
        return BookingRecord(
            awb=str(awb),
            label_url=label_url,
            provider_order_id=f"{self.code}-{order.pk}",
        )

    def _fetch_label_url(self, awb):
        try:
            status, body = self._request(
                "label", params={"wbns": str(awb), "pdf": "True"}
            )
            body = self._require_success(status, body)
        except Exception:
            logger.warning(
                "delhivery label fetch failed for awb=%s; booking keeps no label",
                awb,
                exc_info=True,
            )
            return None
        return _label_url(body)

    def _pickup_payload(self):
        # Date and time resolve together in local time: a slot that has
        # already elapsed today must roll to tomorrow, not be requested
        # in the past (Delhivery rejects it and the parcel strands).
        raw_time = (
            getattr(settings, "DELHIVERY_PICKUP_TIME", "") or "14:00:00"
        ).strip() or "14:00:00"
        try:
            slot = datetime.strptime(raw_time, "%H:%M:%S").time()
        except ValueError:
            slot = datetime.strptime("14:00:00", "%H:%M:%S").time()
            raw_time = "14:00:00"
        now = _warehouse_now()
        pickup_date = now.date()
        if slot <= now.time():
            pickup_date = pickup_date + timedelta(days=1)
        return {
            "pickup_location": self._pickup_location_name(),
            "pickup_date": pickup_date.isoformat(),
            "pickup_time": raw_time,
            "expected_package_count": 1,
        }

    def _generate_pickup_best_effort(self):
        """Pickup is per-warehouse, after booking: failure never rolls back."""
        try:
            self.generate_pickup()
        except Exception:
            logger.warning(
                "delhivery pickup generation failed; booking stands",
                exc_info=True,
            )

    def generate_pickup(self):
        """The pickup call on its own (the best-effort wrapper is the booking path)."""
        status, _body = self._request("pickup", payload=self._pickup_payload())
        if status not in (200, 201):
            raise ShippingProviderUnavailable(
                f"delhivery pickup failed (status {status})", ambiguous=False
            )
        return True

    # -- cancel / tracking ---------------------------------------------------
    def cancel_shipment(self, awb):
        status, body = self._request(
            "cancel_shipment",
            payload={"waybill": str(awb), "cancellation": "true"},
        )
        self._require_success(status, body)
        return True

    def fetch_tracking(self, awb):
        status, body = self._request(
            "tracking", params={"waybill": str(awb), "ref_ids": ""}
        )
        body = self._require_success(status, body)
        return _parse_tracking_scans(body)

    # -- webhook: ONE isolated verification function (ASSUMED header) -------
    def verify_webhook_signature(self, raw_body, headers):
        expected = self._webhook_token
        if expected is None:
            expected = (getattr(settings, "DELHIVERY_WEBHOOK_TOKEN", "") or "").strip()
        if not expected:
            return False
        normalized = {str(k).lower(): v for k, v in dict(headers or {}).items()}
        presented = normalized.get(KEY_WEBHOOK_HEADER) or ""
        return hmac.compare_digest(str(presented), str(expected))

    def parse_webhook(self, payload):
        if not isinstance(payload, dict):
            raise ShippingProviderRefused("delhivery webhook payload must be an object")
        shipment = (
            payload.get("Shipment") if isinstance(payload.get("Shipment"), dict) else {}
        )
        status_block = (
            shipment.get("Status") if isinstance(shipment.get("Status"), dict) else {}
        )
        awb = shipment.get("AWB") or payload.get("waybill") or payload.get("AWB")
        label = (
            status_block.get("Status") or payload.get("status") or payload.get("Scan")
        )
        occurred = status_block.get("StatusDateTime") or payload.get("Status DateTime")
        location = (
            status_block.get("StatusLocation")
            or payload.get("City")
            or payload.get("location")
            or ""
        )
        return CarrierEvent(
            awb=str(awb) if awb else awb,
            status=map_carrier_status(label),
            occurred_at=_parse_timestamp(occurred),
            location=str(location),
        )


def _parse_serviceability(body, cod=False):
    """Pincode body -> ServiceabilityResult (CONFIRMED delivery_codes shape)."""
    codes = body.get(KEY_SERVICE_CODES) if isinstance(body, dict) else None
    if not isinstance(codes, list):
        raise ShippingProviderUnavailable(
            "delhivery serviceability response malformed", ambiguous=False
        )
    if not codes:
        return ServiceabilityResult(serviceable=False, cod_available=False)
    entry = codes[0].get(KEY_POSTAL_CODE) if isinstance(codes[0], dict) else None
    if isinstance(entry, list):
        entry = entry[0] if entry else {}
    if not isinstance(entry, dict):
        entry = {}
    embargo = str(entry.get(KEY_REMARK) or "").strip().lower() == "embargo"
    prepaid_ok = str(entry.get("pre_paid") or "").strip().upper() == "Y"
    cod_ok = str(entry.get("cod") or "").strip().upper() == "Y"
    if embargo or not (prepaid_ok or cod_ok):
        return ServiceabilityResult(serviceable=False, cod_available=False)
    if cod and not cod_ok:
        return ServiceabilityResult(serviceable=False, cod_available=False)
    return ServiceabilityResult(serviceable=True, cod_available=cod_ok, eta_days=None)


def _parse_quote_price(body):
    """Charge-estimate body -> Decimal price or None (envelope ASSUMED)."""
    if isinstance(body, list):
        body = body[0] if body else {}
    if not isinstance(body, dict):
        return None
    return _decimal_or_none(body.get(KEY_QUOTE_TOTAL))


def _created_waybill(body):
    """Create-response body -> waybill or None (keys ASSUMED, see table)."""
    if not isinstance(body, dict):
        return None
    if body.get(KEY_WAYBILL):
        return str(body[KEY_WAYBILL])
    packages = body.get(KEY_CREATE_PACKAGES)
    if isinstance(packages, list):
        for package in packages:
            if isinstance(package, dict) and package.get(KEY_WAYBILL):
                return str(package[KEY_WAYBILL])
    return None


def _label_url(body):
    packages = body.get(KEY_CREATE_PACKAGES) if isinstance(body, dict) else None
    sources = [body] if isinstance(body, dict) else []
    if isinstance(packages, list) and packages and isinstance(packages[0], dict):
        sources.append(packages[0])
    for source in sources:
        for key in KEY_LABEL_LINKS:
            if source.get(key):
                return str(source[key])
    return None


def _parse_tracking_scans(body):
    """Tracking body -> CarrierScans, oldest first (sync walks forward-only)."""
    data = body.get("ShipmentData") or []
    shipment = {}
    if isinstance(data, list) and data and isinstance(data[0], dict):
        candidate = data[0].get("Shipment")
        shipment = candidate if isinstance(candidate, dict) else {}
    scans = []
    raw_scans = shipment.get("Scans") or []
    for raw in raw_scans:
        if not isinstance(raw, dict):
            continue
        detail = (
            raw.get("ScanDetail") if isinstance(raw.get("ScanDetail"), dict) else {}
        )
        # Pre-pickup scans carry no lifecycle move (see PRE_PICKUP_STATUSES):
        # skipping them here keeps a manifested parcel cancellable until
        # Delhivery actually collects it.
        if _normalize_status_label(detail.get("Scan")) in PRE_PICKUP_STATUSES:
            continue
        scans.append(
            CarrierScan(
                status=map_carrier_status(detail.get("Scan")),
                occurred_at=_parse_timestamp(detail.get("ScanDateTime")),
                location=str(detail.get("ScannedLocation") or ""),
            )
        )
    if not scans:
        status_block = (
            shipment.get("Status") if isinstance(shipment.get("Status"), dict) else {}
        )
        if (
            status_block.get("Status")
            and _normalize_status_label(status_block.get("Status"))
            not in PRE_PICKUP_STATUSES
        ):
            scans.append(
                CarrierScan(
                    status=map_carrier_status(status_block.get("Status")),
                    occurred_at=_parse_timestamp(status_block.get("StatusDateTime")),
                    location=str(status_block.get("StatusLocation") or ""),
                )
            )
    scans.sort(key=lambda scan: (scan.occurred_at is not None, scan.occurred_at))
    return scans

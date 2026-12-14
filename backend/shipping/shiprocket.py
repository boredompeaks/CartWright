"""Shiprocket adapter (F2, mock-first): transport-injected, default OFF.

Docs-verification note (2026-12-13): developer.shiprocket.in was unreachable
(transport error / 403 via every fetch tool tried). Endpoint *paths* and the
webhook ``x-api-key`` scheme below were confirmed through Shiprocket's own
support helpsheet and official Postman workspace (via search snippets); the
adhoc-order payload keys through a public SDK reference of the same docs.
Serviceability response keys, label/AWB-assign response keys, the cancel
payload key, and the status-label table remain ASSUMED shapes, isolated in
the ENDPOINTS / payload-key constants at the top of this module so the live
sandbox pass is a table edit, not a rewrite. No live call is made by tests:
every test injects a scripted FakeTransport.
"""

import hashlib
import hmac
import logging
import math
import urllib.parse
from datetime import datetime
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol

import requests
from django.conf import settings
from django.core.cache import cache as default_cache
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

logger = logging.getLogger("shipping.shiprocket")

# --- THE table: every endpoint path and payload key the creds+docs pass owns.
BASE_URL_DEFAULT = "https://apiv2.shiprocket.in/v1/external"

ENDPOINTS = {
    "auth_login": ("POST", "/auth/login"),
    "serviceability": ("GET", "/courier/serviceability/"),
    "create_order": ("POST", "/orders/create/adhoc"),
    "assign_awb": ("POST", "/courier/assign/awb"),
    "generate_pickup": ("POST", "/courier/generate/pickup"),
    "generate_label": ("POST", "/courier/generate/label"),
    "tracking": ("GET", "/courier/track/awb/{awb}"),
    "cancel_shipment": ("POST", "/orders/cancel/shipment/awbs"),
}

# Payload keys (UNVERIFIED where noted; confirmed via SDK reference of the
# official docs for the adhoc order keys).
KEY_AUTH_EMAIL = "email"
KEY_LOGIN_CREDENTIAL = "password"
KEY_BEARER_FIELD = "token"
KEY_BEARER_TTL_FIELD = "expires_in"
KEY_PICKUP_POSTCODE = "pickup_postcode"
KEY_DELIVERY_POSTCODE = "delivery_postcode"
KEY_WEIGHT_KG = "weight"
KEY_COD_FLAG = "cod"
KEY_COURIER_OPTIONS = "available_courier_companies"
KEY_FREIGHT_CHARGE = "freight_charge"
KEY_COURIER_COD = "cod"
KEY_COURIER_ETA_DAYS = "estimated_delivery_days"
KEY_ORDER_ID = "order_id"
KEY_SHIPMENT_ID = "shipment_id"
KEY_AWB_CODE = "awb_code"
KEY_LABEL_URL = "label_url"
KEY_COLLECTABLE_AMOUNT = "collectable_amount"  # UNVERIFIED key name
KEY_CANCEL_AWBS = "awb"  # UNVERIFIED key name for the cancel list
KEY_TRACKING_DATA = "tracking_data"
KEY_TRACK_ACTIVITIES = "shipment_track_activities"
KEY_SCAN_LABEL = "sr-status-label"
KEY_SCAN_CODE = "sr-status"
KEY_SCAN_DATE = "date"
KEY_SCAN_LOCATION = "location"
KEY_WEBHOOK_AWB = "awb"
KEY_WEBHOOK_STATUS = "current_status"
KEY_WEBHOOK_TIMESTAMP = "current_timestamp"

BEARER_CACHE_KEY = "shiprocket:token"
QUOTE_CACHE_PREFIX = "shiprocket:quote:"
BEARER_EXPIRY_BUFFER_SECONDS = 300
# Shiprocket tokens are valid 240 hours (verified in the support helpsheet);
# used only when a login response carries no expires_in.
BEARER_TTL_SECONDS_DEFAULT = 240 * 60 * 60
API_KEY_HEADER = "x-api-key"
WEBHOOK_TIMESTAMP_FORMAT = "%d %m %Y %H:%M:%S"  # verified sample shape
SCAN_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"  # verified tracking sample shape

# Shiprocket status label -> core carrier vocabulary. Unknown labels raise
# (core rule: never guess); recognised variants are folded by upper-casing.
SHIPROCKET_STATUS_MAP = {
    "PICKED UP": "picked_up",
    "SHIPPED": "picked_up",
    "IN TRANSIT": "in_transit",
    "REACHED AT DESTINATION HUB": "in_transit",
    "MANIFEST GENERATED": "in_transit",
    "OUT FOR DELIVERY": "out_for_delivery",
    "DELIVERED": "delivered",
    # Only a COMPLETED return settles as rto (task #237, mirroring the
    # Delhivery map): in-flight return progress is non-settling
    # in_transit, so a corrected DELIVERED update can still land and no
    # COD refusal/restock fires before the parcel is actually back.
    "RTO IN TRANSIT": "in_transit",
    "RTO INITIATED": "in_transit",
    "RTO": "rto",
    "RTO DELIVERED": "rto",
    "RETURNED": "rto",
    "EXCEPTION": "exception",
    "UNDELIVERED": "exception",
    "DELIVERY FAILED": "exception",
    "FAILED": "exception",
}

# Numeric sr-status codes seen in verified samples, used only when the label
# is absent. "NA" (unmapped) is deliberately absent: it must raise.
SHIPROCKET_STATUS_CODE_MAP = {
    "42": "picked_up",
    "6": "picked_up",
    "18": "in_transit",
    "38": "in_transit",
    "17": "out_for_delivery",
    "7": "delivered",
}


class HttpTransport(Protocol):
    """Injectable wire: one request in, ``(status, parsed body)`` out."""

    def request(
        self, method, url, headers=None, payload=None, timeout=None
    ): ...  # pragma: no cover - protocol shape only


class RequestsTransport:
    """Default transport on ``requests`` -- already pinned in the lockfile.

    ``requests`` reaches requirements.lock today only transitively (through
    razorpay, the same client the payment adapter's SDK rides); importing
    it here adds no new pin, but the direct use is flagged in the PR.
    HTTP error statuses are returned, not raised, so the adapter owns the
    status-to-exception mapping; transport failures raise Unavailable.
    """

    def request(self, method, url, headers=None, payload=None, timeout=None):
        try:
            response = requests.request(
                method,
                url,
                headers=dict(headers or {}),
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            # PR215-delta1: no response arrived; the carrier may have booked.
            raise ShippingProviderUnavailable(
                f"shiprocket transport failed: {type(exc).__name__}", ambiguous=True
            ) from exc
        return response.status_code, _parse_body(response)


def _parse_body(response):
    """JSON when the body parses as JSON, else the decoded text."""
    try:
        return response.json()
    except ValueError:
        return response.text


def weight_slab_grams(weight_grams):
    """The 500g billing slab a quote is cached under: ceil to the next 500."""
    return int(math.ceil(int(weight_grams) / 500) * 500) if weight_grams else 0


def quote_cache_key(pincode, weight_grams, cod=False):
    """sha1(pincode|slab|cod) under the shiprocket quote prefix."""
    slab = weight_slab_grams(weight_grams)
    raw = f"{str(pincode or '').strip()}|{slab}|{1 if cod else 0}"
    digest = hashlib.sha1(  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- cache-key fingerprint only, never a security digest
        raw.encode("utf-8"), usedforsecurity=False
    ).hexdigest()
    return QUOTE_CACHE_PREFIX + digest


def _normalize_status_label(label):
    return " ".join(str(label or "").strip().upper().split())


def map_carrier_status(label=None, code=None):
    """One Shiprocket status word/code -> core vocabulary, or raise."""
    normalized = _normalize_status_label(label)
    if normalized in SHIPROCKET_STATUS_MAP:
        return SHIPROCKET_STATUS_MAP[normalized]
    if normalized.startswith("RTO"):
        return "rto"
    code_key = str(code).strip() if code is not None else ""
    if code_key in SHIPROCKET_STATUS_CODE_MAP:
        return SHIPROCKET_STATUS_CODE_MAP[code_key]
    raise UnknownCarrierStatus(
        f"unknown shiprocket status: label={label!r} code={code!r}"
    )


def _parse_timestamp(value, fmt):
    """Parse a carrier timestamp (carrier-local, read as UTC) or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = parse_datetime(str(value))
        if parsed is None:
            try:
                parsed = datetime.strptime(str(value).strip(), fmt)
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


def _eta_days_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ShiprocketAdapter:
    """Shiprocket through the F1 seam; every wire shape lives in the table."""

    code = "shiprocket"

    def __init__(
        self,
        transport=None,
        cache=None,
        email=None,
        password=None,
        base_url=None,
        webhook_token=None,
    ):
        self._transport = transport
        self._cache = cache
        self._email = email
        self._password = password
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
        injected = getattr(settings, "SHIPROCKET_TRANSPORT", None)
        if injected is not None:
            return injected
        if self._default_transport is None:
            self._default_transport = RequestsTransport()
        return self._default_transport

    def _base_url_now(self):
        if self._base_url is not None:
            url = self._base_url.rstrip("/")
        else:
            configured = (getattr(settings, "SHIPROCKET_BASE_URL", "") or "").strip()
            url = (configured or BASE_URL_DEFAULT).rstrip("/")
        # Credentials ride this URL: a plaintext override would put the
        # API password (and buyer details) on the wire in the clear.
        if urllib.parse.urlsplit(url).scheme != "https":
            raise ShippingProviderUnavailable("shiprocket base URL must use https")
        return url

    def _credentials(self):
        email = self._email
        if email is None:
            email = (getattr(settings, "SHIPROCKET_EMAIL", "") or "").strip()
        password = self._password
        if password is None:
            password = getattr(settings, "SHIPROCKET_PASSWORD", "") or ""
        return email, password

    def _timeout(self):
        return getattr(settings, "SHIPROCKET_TIMEOUT_SECONDS", 10) or 10

    def _quote_ttl(self):
        return getattr(settings, "SHIPROCKET_QUOTE_TTL_SECONDS", 3600) or 3600

    def _pickup_pincode(self):
        pickup = getattr(settings, "SHIPPING_PICKUP_ADDRESS", None) or {}
        return str(pickup.get("pincode") or "").strip()

    def _pickup_location_name(self):
        configured = (getattr(settings, "SHIPROCKET_PICKUP_LOCATION", "") or "").strip()
        if configured:
            return configured
        name = (getattr(settings, "SHIPPING_PICKUP_NAME", "") or "").strip()
        if name:
            return name
        pickup = getattr(settings, "SHIPPING_PICKUP_ADDRESS", None) or {}
        return str(pickup.get("name") or pickup.get("pickup_location") or "").strip()

    # -- auth: login -> cached bearer, refreshed once on a 401 ----------------
    def _login(self):
        email, password = self._credentials()
        if not email or not password:
            raise ShippingProviderUnavailable(
                "shiprocket credentials are not configured "
                "(SHIPROCKET_EMAIL/SHIPROCKET_PASSWORD)",
                ambiguous=False,
            )
        method, path = ENDPOINTS["auth_login"]
        try:
            status, body = self._transport_now().request(
                method,
                self._base_url_now() + path,
                payload={KEY_AUTH_EMAIL: email, KEY_LOGIN_CREDENTIAL: password},
                timeout=self._timeout(),
            )
        except ShippingProviderUnavailable as exc:
            # task: PR215-delta2 -- login precedes any carrier order, so a
            # login transport failure booked nothing: safe to retry.
            raise ShippingProviderUnavailable(str(exc), ambiguous=False) from exc
        except requests.RequestException as exc:
            raise ShippingProviderUnavailable(
                f"shiprocket login transport failed: {type(exc).__name__}",
                ambiguous=False,
            ) from exc
        if (
            status != 200
            or not isinstance(body, dict)
            or not body.get(KEY_BEARER_FIELD)
        ):
            raise ShippingProviderUnavailable(
                f"shiprocket login refused (status {status})", ambiguous=False
            )
        expires_in = _eta_days_or_none(body.get(KEY_BEARER_TTL_FIELD))
        ttl = (
            max(expires_in - BEARER_EXPIRY_BUFFER_SECONDS, 1)
            if expires_in
            else BEARER_TTL_SECONDS_DEFAULT - BEARER_EXPIRY_BUFFER_SECONDS
        )
        token = str(body[KEY_BEARER_FIELD])
        try:
            self._cache_backend.set(BEARER_CACHE_KEY, token, ttl)
        except Exception:
            logger.warning("shiprocket token cache write failed", exc_info=True)
        return token

    def _token(self):
        try:
            cached = self._cache_backend.get(BEARER_CACHE_KEY)
        except Exception:
            logger.warning("shiprocket token cache read failed", exc_info=True)
            cached = None
        return str(cached) if cached else self._login()

    def _request(self, endpoint, payload=None, params=None, path_values=None):
        """One authenticated call; a 401 refreshes the token and retries once."""
        method, path_template = ENDPOINTS[endpoint]
        path = path_template
        if path_values:
            for key, value in path_values.items():
                path = path.replace("{" + key + "}", urllib.parse.quote(str(value)))
        url = self._base_url_now() + path
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
        status, body = self._call(method, url, self._token(), payload)
        if status == 401:
            self._forget_token()
            status, body = self._call(method, url, self._login(), payload)
        return status, body

    def _call(self, method, url, token, payload):
        return self._transport_now().request(
            method,
            url,
            headers={"Authorization": f"Bearer {token}"},
            payload=payload,
            timeout=self._timeout(),
        )

    def _forget_token(self):
        try:
            self._cache_backend.delete(BEARER_CACHE_KEY)
        except Exception:
            logger.warning("shiprocket token cache delete failed", exc_info=True)

    def _require_success(self, status, body, *, refused_statuses=()):
        if status in refused_statuses:
            raise ShippingProviderRefused(
                f"shiprocket refused the request (status {status})"
            )
        if status != 200:
            # PR215-delta1: error RESPONSE received; this call booked nothing.
            raise ShippingProviderUnavailable(
                f"shiprocket request failed (status {status})", ambiguous=False
            )
        return body if isinstance(body, dict) else {}

    # -- serviceability + quote (one carrier call, cached as one entry) -----
    def _fetch_courier_options(self, pincode, weight_grams, cod=False):
        params = {
            KEY_PICKUP_POSTCODE: self._pickup_pincode(),
            KEY_DELIVERY_POSTCODE: str(pincode or "").strip(),
            KEY_WEIGHT_KG: weight_grams / 1000,
            KEY_COD_FLAG: 1 if cod else 0,
        }
        status, body = self._request("serviceability", params=params)
        body = self._require_success(status, body)
        return _parse_courier_options(body)

    def _courier_options(self, pincode, weight_grams, cod=False):
        """Cached courier list; only a non-empty (successful) quote is cached."""
        key = quote_cache_key(pincode, weight_grams, cod)
        try:
            cached = self._cache_backend.get(key)
        except Exception:
            logger.warning("shiprocket quote cache read failed", exc_info=True)
            cached = None
        if cached:
            return cached
        options = self._fetch_courier_options(pincode, weight_grams, cod)
        if options:
            try:
                self._cache_backend.set(key, options, self._quote_ttl())
            except Exception:
                logger.warning("shiprocket quote cache write failed", exc_info=True)
        return options

    def _options_for(self, options, cod):
        """The couriers that can carry this payment method.

        A COD quote must never price off a prepaid-only courier: when COD
        is requested only cod-capable options count, for both the
        serviceability answer and the cheapest-pick.
        """
        if not cod:
            return options
        return [option for option in options if option["cod"]]

    def check_serviceability(self, pincode, weight_grams, cod=False):
        options = self._options_for(
            self._courier_options(pincode, weight_grams, cod), cod
        )
        if not options:
            return ServiceabilityResult(serviceable=False, cod_available=False)
        return ServiceabilityResult(
            serviceable=True,
            cod_available=any(option["cod"] for option in options),
            eta_days=min(
                (o["eta_days"] for o in options if o["eta_days"] is not None),
                default=None,
            ),
        )

    def quote(self, pincode, weight_grams, cod=False):
        options = self._options_for(
            self._courier_options(pincode, weight_grams, cod), cod
        )
        if not options:
            raise ShippingProviderUnavailable(
                f"shiprocket cannot service pincode {pincode!r}"
            )
        cheapest = min(options, key=lambda option: option["price"])
        return QuoteResult(
            price=quantize_money(cheapest["price"]),
            currency=settings.DEFAULT_CURRENCY,
            eta_days=cheapest["eta_days"],
        )

    # -- booking: create order -> AWB -> label -> best-effort pickup ---------
    def _order_payload(self, order, parcel):
        total = quantize_money(order.total_amount)
        dimensions = tuple(parcel.dimensions_cm) + (0, 0, 0)
        buyer_email = getattr(order, "guest_email", "") or ""
        if not buyer_email and getattr(order, "user", None) is not None:
            buyer_email = order.user.email
        # Deterministic client ref (F2 durable booking): a retried create
        # after an ambiguous timeout re-presents the SAME order_id, which
        # is the idempotency key the sandbox pass must confirm the carrier
        # honours (duplicate-order_id behaviour UNVERIFIED pre-enable).
        payload = {
            KEY_ORDER_ID: f"{self.code}-{order.pk}",
            "order_date": _order_date(order),
            "pickup_location": self._pickup_location_name(),
            "billing_customer_name": order.full_name,
            "billing_address": order.address,
            "billing_city": order.city,
            "billing_pincode": str(order.pincode),
            "billing_state": order.state,
            "billing_country": "India",
            "billing_email": buyer_email,
            "billing_phone": str(order.phone),
            "shipping_is_billing": True,
            "payment_method": "COD" if parcel.cod_amount is not None else "Prepaid",
            "order_items": [
                {
                    "name": item.product_name,
                    "sku": "",
                    "units": item.quantity,
                    "selling_price": float(quantize_money(item.price)),
                }
                for item in order.items.all()
            ],
            "sub_total": float(total),
            "length": dimensions[0],
            "breadth": dimensions[1],
            "height": dimensions[2],
            "weight": parcel.weight_grams / 1000,
        }
        if parcel.cod_amount is not None:
            payload[KEY_COLLECTABLE_AMOUNT] = float(quantize_money(parcel.cod_amount))
        return payload

    def book_shipment(self, *, order, parcel):
        if parcel.cod_amount is not None:
            validate_cod_collectable(order, parcel.cod_amount)
        status, body = self._request(
            "create_order", payload=self._order_payload(order, parcel)
        )
        body = self._require_success(status, body, refused_statuses=(400, 422))
        provider_order_id = body.get(KEY_ORDER_ID)
        shipment_id = body.get(KEY_SHIPMENT_ID)
        awb = body.get(KEY_AWB_CODE)
        if not awb and shipment_id is not None:
            try:
                awb = self._assign_awb(shipment_id)
            except Exception as exc:
                # task: PR215-delta2 -- create succeeded, so a carrier order
                # may exist: any assign failure is ambiguous, never released.
                raise ShippingProviderUnavailable(
                    f"shiprocket order created order_id={provider_order_id} "
                    f"shipment_id={shipment_id} but AWB assignment failed: "
                    f"{type(exc).__name__}: {exc}",
                    ambiguous=True,
                ) from exc
        if not awb:
            # PR215-delta1: create answered 200 but no AWB; booking may exist.
            raise ShippingProviderUnavailable(
                f"shiprocket returned no AWB order_id={provider_order_id} "
                f"shipment_id={shipment_id}",
                ambiguous=True,
            )
        label_url = self._fetch_label_url(shipment_id, awb)
        self._generate_pickup_best_effort(shipment_id)
        return BookingRecord(
            awb=str(awb),
            label_url=label_url,
            provider_order_id=(
                str(provider_order_id) if provider_order_id is not None else None
            ),
        )

    def _assign_awb(self, shipment_id):
        status, body = self._request(
            "assign_awb", payload={KEY_SHIPMENT_ID: shipment_id}
        )
        body = self._require_success(status, body, refused_statuses=(400, 422))
        return body.get(KEY_AWB_CODE)

    def _fetch_label_url(self, shipment_id, awb):
        if shipment_id is None:
            return None
        try:
            status, body = self._request(
                "generate_label", payload={KEY_SHIPMENT_ID: shipment_id}
            )
            body = self._require_success(status, body)
        except Exception:
            # task: PR215-delta2 -- AWB already landed; label is best-effort.
            logger.warning(
                "shiprocket label fetch failed for awb=%s; booking keeps no label",
                awb,
                exc_info=True,
            )
            return None
        for key in (KEY_LABEL_URL, "pdf_url", "url"):
            if body.get(key):
                return str(body[key])
        return None

    def _generate_pickup_best_effort(self, shipment_id):
        """Pickup after booking: failure is logged, never rolls the booking back."""
        if shipment_id is None:
            return
        try:
            status, body = self._request(
                "generate_pickup", payload={KEY_SHIPMENT_ID: shipment_id}
            )
            self._require_success(status, body)
        except Exception:
            # task: PR215-delta2 -- booking already landed; pickup is best-effort.
            logger.warning(
                "shiprocket pickup generation failed for shipment=%s",
                shipment_id,
                exc_info=True,
            )

    def generate_pickup(self, shipment_id):
        """The pickup call on its own (the best-effort wrapper is the booking path)."""
        status, body = self._request(
            "generate_pickup", payload={KEY_SHIPMENT_ID: shipment_id}
        )
        self._require_success(status, body)
        return True

    # -- cancel / tracking ---------------------------------------------------
    def cancel_shipment(self, awb):
        status, body = self._request(
            "cancel_shipment", payload={KEY_CANCEL_AWBS: [str(awb)]}
        )
        self._require_success(status, body)
        return True

    def fetch_tracking(self, awb):
        status, body = self._request("tracking", path_values={"awb": awb})
        body = self._require_success(status, body)
        return _parse_tracking_scans(body)

    # -- webhook: ONE isolated verification function (UNVERIFIED scheme) ----
    def verify_webhook_signature(self, raw_body, headers):
        """Header-token compare (UNVERIFIED): the ``x-api-key`` security token.

        Shiprocket's webhook spec names ``x-api-key`` as the security-token
        header, but the exact issuance/rotation contract is unconfirmed, so
        the whole scheme lives in this one function behind a constant-time
        compare, failing closed while no token is configured.
        """
        expected = self._webhook_token
        if expected is None:
            expected = (getattr(settings, "SHIPROCKET_WEBHOOK_TOKEN", "") or "").strip()
        if not expected:
            return False
        normalized = {str(k).lower(): v for k, v in dict(headers or {}).items()}
        presented = normalized.get(API_KEY_HEADER) or ""
        return hmac.compare_digest(str(presented), str(expected))

    def parse_webhook(self, payload):
        if not isinstance(payload, dict):
            raise ShippingProviderRefused(
                "shiprocket webhook payload must be an object"
            )
        awb = payload.get(KEY_WEBHOOK_AWB) or payload.get(KEY_AWB_CODE)
        status_label = (
            payload.get(KEY_WEBHOOK_STATUS)
            or payload.get("shipment_status")
            or payload.get("status")
        )
        occurred_at = _parse_timestamp(
            payload.get(KEY_WEBHOOK_TIMESTAMP) or payload.get(KEY_SCAN_DATE),
            WEBHOOK_TIMESTAMP_FORMAT,
        )
        return CarrierEvent(
            awb=str(awb) if awb else awb,
            status=map_carrier_status(status_label),
            occurred_at=occurred_at,
            location=str(payload.get(KEY_SCAN_LOCATION) or ""),
        )


def _order_date(order):
    created = getattr(order, "created_at", None)
    if created is None:
        return datetime.now(dt_timezone.utc).strftime(SCAN_TIMESTAMP_FORMAT)
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt_timezone.utc)
    return created.astimezone(dt_timezone.utc).strftime(SCAN_TIMESTAMP_FORMAT)


def _parse_courier_options(body):
    """Serviceability body -> [{price, cod, eta_days}], priced entries only."""
    data = body.get("data") if isinstance(body, dict) else None
    raw_options = None
    if isinstance(data, dict):
        raw_options = data.get(KEY_COURIER_OPTIONS)
    if raw_options is None and isinstance(body, dict):
        raw_options = body.get(KEY_COURIER_OPTIONS)
    if raw_options is None and isinstance(data, list):
        raw_options = data
    options = []
    for entry in raw_options or []:
        if not isinstance(entry, dict):
            continue
        price = _decimal_or_none(
            entry.get(KEY_FREIGHT_CHARGE, entry.get("rate", entry.get("cost")))
        )
        if price is None:
            continue
        options.append(
            {
                "price": str(price),
                "cod": bool(entry.get(KEY_COURIER_COD) in (1, "1", True)),
                "eta_days": _eta_days_or_none(
                    entry.get(KEY_COURIER_ETA_DAYS, entry.get("edd"))
                ),
            }
        )
    # Cache entries round-trip as plain dicts; normalise price back to Decimal
    # for the two readers above by keeping the string form and converting here.
    for option in options:
        option["price"] = _decimal_or_none(option["price"])
    return options


def _parse_tracking_scans(body):
    """Tracking body -> CarrierScans, oldest first (sync walks forward-only)."""
    tracking_data = body.get(KEY_TRACKING_DATA) or {}
    activities = tracking_data.get(KEY_TRACK_ACTIVITIES) or []
    scans = []
    for activity in activities:
        if not isinstance(activity, dict):
            continue
        scans.append(
            CarrierScan(
                status=map_carrier_status(
                    activity.get(KEY_SCAN_LABEL) or activity.get("activity"),
                    code=activity.get(KEY_SCAN_CODE),
                ),
                occurred_at=_parse_timestamp(
                    activity.get(KEY_SCAN_DATE), SCAN_TIMESTAMP_FORMAT
                ),
                location=str(activity.get(KEY_SCAN_LOCATION) or ""),
            )
        )
    scans.sort(key=lambda scan: (scan.occurred_at is not None, scan.occurred_at))
    return scans

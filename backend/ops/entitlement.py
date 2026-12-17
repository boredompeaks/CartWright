"""Entitlement, deployment identity and telemetry (fused into ``ops``).

The commercial contract implemented here:

* Free fallback (missing / malformed / badly-signed ``LICENSE_KEY``):
  ``lic_id="bsl-community-tier"``, ``tier="free"``, currency INR, limits in
  integer minor units (paise): ``max_monthly_gmv=20000000`` (Rs 2,00,000),
  ``max_monthly_orders=500``, ``max_deployments=1``,
  ``max_order_gmv=500000`` (Rs 5,000; carried in the claim but never applied
  to metering). Whichever of monthly GMV / orders hits first breaches.
* Paid token: a compact EdDSA (Ed25519) JWT verified locally against the
  configured/embedded public key — no network. Payload:
  ``{lic_id, tier ("single_brand"|"studio"|"enterprise"),
  limits: {currency, max_monthly_gmv, max_monthly_orders, max_deployments,
  max_order_gmv} (null = unlimited), strict_privacy?, iat, exp}``.
  Studio tokens carry null caps and never breach caps/seats (they still
  report telemetry).
* Expired-but-valid token: status ``EXPIRED``, limits fall back to the free
  limits, and a 30-day renewal grace after ``exp`` preserves the paid
  feature mask (with a warning); a renewal notice is due 30 days before
  ``exp``. Free-tier over-limit breaches get a 14-day grace from first
  recorded breach. The free tier itself never expires.
* Feature mask: ``0x01`` core commerce **plus all RBAC** always; ``0x02``
  exports/cohorts/date-ranges > 7 days; ``0x04`` **reserved, no consumer**
  (staff/RBAC management is never entitlement-gated); ``0x08`` bulk
  mutations; ``0x10`` reserved. Compliant = ``0x1F``; after the applicable
  grace only convenience bits (``0x02|0x08|0x10``) clear, giving ``0x05``.
  A config error never changes the mask; an integrity error never clears
  RBAC. 90% caps warn without clearing.
* Status precedence: ``EXPIRED > BREACH_SEAT_CAP > BREACH_FREE_CAP >
  COMPLIANT``. Breach reasons: ``GMV_EXCEEDED``, ``ORDERS_EXCEEDED``,
  ``MULTI_DEPLOYMENT``.

This module is deliberately NOT imported by checkout, cart, payment,
webhooks or any core commerce path: entitlement must never gate them.
Normal network failure / air-gap is silent and fail-open (telemetry POST
errors are swallowed into the outbox). Local *removal* of the required
wiring (endpoint setting, public keys, outbox model/task, snapshot route,
beat entries, feature guards) raises :class:`ComplianceIntegrityError`
from the non-core KPI/dashboard/export/RBAC/bulk/snapshot flows, marks
the deployment integrity-failed and clears the non-core bits — see
:func:`assert_wiring_integrity`.

Air-gap compliance snapshot format (``cartwright-compliance-snapshot-v1``)::

    {
      "format": "cartwright-compliance-snapshot-v1",
      "payload": { ...the exact telemetry-v1 payload... },
      "signature": "<base64url Ed25519 signature>",
      "public_key": "<PEM SubjectPublicKeyInfo, deployment-local key>"
    }

The signature is Ed25519 over the canonical payload bytes:
``json.dumps(payload, sort_keys=True, separators=(",", ":"))`` encoded
UTF-8. The signing keypair is generated once per deployment and stored on
``DeploymentIdentity`` (``snapshot_private_key`` never leaves the DB;
only ``public_key`` is exported).
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import jwt
from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from . import currency as fx

logger = logging.getLogger(__name__)

REVENUE_STATUSES = ("confirmed", "shipped", "delivered")

FREE_LIC_ID = "bsl-community-tier"

FREE_TIER = "free"

FREE_LIMITS = {
    "currency": "INR",
    "max_monthly_gmv": 20000000,
    "max_monthly_orders": 500,
    "max_deployments": 1,
    "max_order_gmv": 500000,
}

LIMIT_KEYS = (
    "max_monthly_gmv",
    "max_monthly_orders",
    "max_deployments",
    "max_order_gmv",
)

LIMIT_ALL_KEYS = frozenset({"currency", *LIMIT_KEYS})

TOKEN_REQUIRED_CLAIMS = frozenset({"lic_id", "tier", "limits", "iat", "exp"})

TOKEN_OPTIONAL_CLAIMS = frozenset({"strict_privacy"})

TOKEN_IAT_SKEW_SECONDS = 60

PAID_TIERS = frozenset({"single_brand", "studio", "enterprise"})

FEATURE_CORE = 0x01

FEATURE_EXPORTS = 0x02

FEATURE_STAFF_MANAGEMENT = 0x04

FEATURE_BULK = 0x08

FEATURE_RESERVED = 0x10

FEATURE_ALL = 0x1F

# Only convenience features can degrade. 0x04 is reserved: no capability maps
# to it, and no mask path may clear it (RBAC is never entitlement-gated).
CONVENIENCE_FEATURES = 0x02 | 0x08 | 0x10

NON_CORE_FEATURES = CONVENIENCE_FEATURES

DEGRADED_MASK = FEATURE_ALL & ~CONVENIENCE_FEATURES  # 0x05: core + reserved 0x04

STATUS_COMPLIANT = "COMPLIANT"

STATUS_BREACH_FREE_CAP = "BREACH_FREE_CAP"

STATUS_BREACH_SEAT_CAP = "BREACH_SEAT_CAP"

STATUS_EXPIRED = "EXPIRED"

# The exact primary-class taxonomy (see contracts/README.md). One class per
# evaluation result; classes never collapse into one integrity bucket.
ERROR_MISSING_LICENSE = "MISSING_LICENSE"
ERROR_INVALID_TOKEN = "INVALID_TOKEN"
ERROR_CONFIG = "CONFIG_ERROR"
ERROR_INTEGRITY = "INTEGRITY_ERROR"
ERROR_EXPIRED = "EXPIRED"
ERROR_CLOCK_SKEW = "CLOCK_SKEW"
ERROR_OVER_LIMIT_FREE = "OVER_LIMIT_FREE"
ERROR_OVER_SEAT_COMMERCIAL = "OVER_SEAT_COMMERCIAL"
ERROR_COMPLIANT = "COMPLIANT"

BREACH_GMV = "GMV_EXCEEDED"

BREACH_ORDERS = "ORDERS_EXCEEDED"

BREACH_MULTI_DEPLOYMENT = "MULTI_DEPLOYMENT"

RENEWAL_GRACE_DAYS = 30

FREE_OVERLIMIT_GRACE_DAYS = 14

SEAT_OVERAGE_GRACE_DAYS = 14

EXPIRY_NOTICE_DAYS = 30

CLOCK_SKEW_TOLERANCE_SECONDS = 300

SEAT_NOTICE_CACHE_SECONDS = 72 * 60 * 60

HEARTBEAT_FRESH_SECONDS = 1800

TELEMETRY_CADENCE_SECONDS = 6 * 60 * 60

TELEMETRY_JITTER_SECONDS = 30 * 60

TELEMETRY_TIMEOUT_SECONDS = 5

TELEMETRY_CLAIM_LEASE_SECONDS = 300

SERVING_ROLES = frozenset({"web", "app", "serving", "gunicorn", "uwsgi"})

NON_SERVING_ROLES = frozenset(
    {"celery", "celery-worker", "celery_worker", "worker", "beat", "celery-beat"}
)

DEFAULT_LICENSE_PUBLIC_KEY = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MCowBQYDK2VwAyEA/xkmznl/2GbtBCJ1N+64N8lhjrHhn+9rjUcedjqKDhU=\n"
    "-----END PUBLIC KEY-----"
)

DEFAULT_SEAT_PUBLIC_KEY = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MCowBQYDK2VwAyEAysCFi+VDdwsk5AcmZQaTATuCQ/u704iuTcGFyzmZJUA=\n"
    "-----END PUBLIC KEY-----"
)

DEFAULT_TELEMETRY_URL = "https://telemetry.cartwright.invalid/v1/beats"

_PERIOD_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class ComplianceIntegrityError(Exception):
    """Required entitlement wiring was locally removed or altered."""


class EntitlementBlocked(Exception):
    """A non-core feature bit is cleared for this deployment."""

    status_code = 402


def _b64url_decode(value):
    if isinstance(value, bytes):
        value = value.decode("ascii")
    text = value.strip()
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _public_key_from_bytes(value):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    try:
        loaded = serialization.load_pem_public_key(value)
        if isinstance(loaded, Ed25519PublicKey):
            return loaded
    except Exception:
        pass
    try:
        loaded_priv = serialization.load_pem_private_key(value, password=None)
        if isinstance(loaded_priv, Ed25519PrivateKey):
            return loaded_priv.public_key()
    except Exception:
        pass
    if len(value) == 32:
        return Ed25519PublicKey.from_public_bytes(value)
    raise ValueError("unrecognised public key bytes")


def _public_key_from_pem(text):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    pem = text.encode("utf-8")
    try:
        loaded = serialization.load_pem_public_key(pem)
        if isinstance(loaded, Ed25519PublicKey):
            return loaded
        raise ValueError("public key is not Ed25519")
    except ValueError:
        priv = serialization.load_pem_private_key(pem, password=None)
        if isinstance(priv, Ed25519PrivateKey):
            return priv.public_key()
        raise ValueError("private key is not Ed25519") from None


def load_public_key(value):
    """Resolve a configured Ed25519 public key in any accepted shape.

    Accepts a cryptography public-key object, a PEM string/bytes (public
    or private), base64url/base64 raw 32-byte keys, or 64-char hex.
    Raises ``ValueError`` for anything else.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    if value is None:
        raise ValueError("no public key configured")
    if isinstance(value, Ed25519PublicKey):
        return value
    if isinstance(value, Ed25519PrivateKey):
        return value.public_key()
    if isinstance(value, bytes):
        return _public_key_from_bytes(value)
    text = str(value).strip()
    if not text:
        raise ValueError("empty public key")
    if "BEGIN" in text:
        return _public_key_from_pem(text)
    if _HEX64_RE.fullmatch(text):
        return Ed25519PublicKey.from_public_bytes(bytes.fromhex(text))
    raw = _b64url_decode(text)
    if len(raw) == 32:
        return Ed25519PublicKey.from_public_bytes(raw)
    raise ValueError("public key is not a 32-byte Ed25519 key")


def _license_public_key_setting():
    # An explicitly present LICENSE_PUBLIC_KEY wins verbatim — including
    # an explicit "" (treated as missing/integrity failure, never the
    # embedded fallback). Aliases apply only when the primary is absent.
    if hasattr(settings, "LICENSE_PUBLIC_KEY"):
        return settings.LICENSE_PUBLIC_KEY
    for name in ("ENTITLEMENT_PUBLIC_KEY", "LICENSE_PUBKEY"):
        if hasattr(settings, name) and getattr(settings, name):
            return getattr(settings, name)
    return DEFAULT_LICENSE_PUBLIC_KEY


_IMPORT_SEAT_OVERAGE = getattr(settings, "SEAT_OVERAGE_PUBLIC_KEY", None)

_IMPORT_SEAT_NOTICE = getattr(settings, "SEAT_NOTICE_PUBLIC_KEY", None)


def _seat_public_key_setting():
    """Resolve the seat-notice verification key.

    An explicitly configured seat key is used verbatim and NEVER falls
    through to the license key: primary ``SEAT_OVERAGE_PUBLIC_KEY``
    wins, the ``SEAT_NOTICE_PUBLIC_KEY`` alias applies when the primary
    is unset. Only when neither was configured at boot does the
    distinct embedded fallback apply. A runtime change to an explicit
    empty value resolves to "" (missing/integrity failure).
    """
    notice = getattr(settings, "SEAT_NOTICE_PUBLIC_KEY", None)
    overage = getattr(settings, "SEAT_OVERAGE_PUBLIC_KEY", None)
    if overage != _IMPORT_SEAT_OVERAGE:
        return overage or ""
    if notice != _IMPORT_SEAT_NOTICE:
        return notice or ""
    if _IMPORT_SEAT_OVERAGE:
        return _IMPORT_SEAT_OVERAGE
    if _IMPORT_SEAT_NOTICE:
        return _IMPORT_SEAT_NOTICE
    return DEFAULT_SEAT_PUBLIC_KEY


def _now(now=None):
    return now or timezone.now()


def deployment_environment():
    """The validated deployment environment (settings.DJANGO_ENV)."""
    raw = getattr(settings, "DJANGO_ENV", "") or "local"
    return str(raw).strip().lower()


def counts_for_production_cap():
    """Only a production deployment counts against a production cap.

    Staging/dev/test are non-production under the BSL and never count.
    """
    return deployment_environment() == "production"


def _effective_now(now=None):
    """``max(system now, persisted monotonic last-seen watermark)``.

    A clock rollback can therefore never extend ``exp`` or a grace window.
    The watermark only advances; a rollback beyond tolerance warns (banner +
    log) but never hard-locks. When the caller passes an explicit ``now``
    (tests, closed-period finalisation) it is still clamped but not stored.
    """
    current = _now(now)
    try:
        identity = _deployment_identity()
        watermark = identity.clock_last_seen_at
    except Exception:
        return current
    if watermark is not None and current < watermark:
        if (watermark - current).total_seconds() > CLOCK_SKEW_TOLERANCE_SECONDS:
            logger.warning(
                "system clock moved backwards by %ss; clamping to the "
                "persisted last-seen watermark",
                int((watermark - current).total_seconds()),
            )
        return watermark
    if now is None:
        try:
            identity.clock_last_seen_at = current
            identity.save(update_fields=["clock_last_seen_at", "updated_at"])
        except Exception:
            logger.debug("clock watermark could not be stored", exc_info=True)
    return current


def clock_skew_detected(now=None):
    """True when the system clock sits behind the persisted watermark."""
    try:
        watermark = _deployment_identity().clock_last_seen_at
    except Exception:
        return False
    if watermark is None:
        return False
    return _now(now) < watermark - timedelta(seconds=CLOCK_SKEW_TOLERANCE_SECONDS)


@dataclass
class ParsedLicense:
    lic_id: str
    tier: str
    limits: dict
    strict_privacy: bool = False
    iat: int | None = None
    exp: int | None = None
    is_paid: bool = False
    is_expired: bool = False
    paid_limits: dict | None = None
    error_class: str = ERROR_MISSING_LICENSE

    @property
    def in_renewal_grace(self):
        if not self.is_expired or self.exp is None:
            return False
        grace_end = datetime.fromtimestamp(
            self.exp, tz=timezone.get_current_timezone()
        ) + timedelta(days=RENEWAL_GRACE_DAYS)
        return _effective_now() <= grace_end


def _free_license(error_class=ERROR_MISSING_LICENSE):
    return ParsedLicense(
        lic_id=FREE_LIC_ID,
        tier=FREE_TIER,
        limits=dict(FREE_LIMITS),
        strict_privacy=False,
        is_paid=False,
        error_class=error_class,
    )


def _normalize_limits(raw):
    """Strict limits shape: exactly the five keys, explicit null/int caps.

    Fail-safe: anything else (missing key, unknown key, lowercase or
    non-string currency, bool/float/str/negative cap) invalidates the
    whole token (-> free fallback). Absent is NEVER read as unlimited;
    only an explicit JSON null means unlimited.
    """
    if not isinstance(raw, dict) or set(raw) != LIMIT_ALL_KEYS:
        return None
    currency = raw["currency"]
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        return None
    limits: dict[str, object] = {"currency": currency}
    for key in LIMIT_KEYS:
        value = raw[key]
        if value is None:
            limits[key] = None
        elif type(value) is not int or value < 0:
            return None
        else:
            limits[key] = value
    return limits


def _license_token_setting():
    for name in ("LICENSE_KEY", "ENTITLEMENT_LICENSE_KEY", "LICENSE_TOKEN"):
        if hasattr(settings, name) and getattr(settings, name):
            return getattr(settings, name)
    return ""


def _license_public_keys():
    """Configured ``kid`` -> key entry map (rotation, one key per tier)."""
    raw = getattr(settings, "LICENSE_PUBLIC_KEYS", None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except Exception:
            logger.warning("LICENSE_PUBLIC_KEYS is not valid JSON; ignoring it")
            return {}
        if isinstance(data, dict):
            return data
        logger.warning("LICENSE_PUBLIC_KEYS must be a JSON object; ignoring it")
    return {}


def _key_entry(kid):
    entry = _license_public_keys().get(str(kid))
    if isinstance(entry, str):
        return {"public_key": entry}
    if isinstance(entry, dict):
        return entry
    return None


def _public_key_for_kid(kid):
    """The key a token header selects; ``kid`` rotation is key-set based.

    With no key set configured, only a token without ``kid`` is accepted
    against the single ``LICENSE_PUBLIC_KEY`` (back-compatible). Once a key
    set exists, a token must name a known ``kid``: an unknown kid is an
    invalid token, never a silent fallback to another key.
    """
    keys = _license_public_keys()
    if not keys:
        return _license_public_key_setting() if kid is None else None
    if kid is None:
        return None
    entry = _key_entry(kid)
    if not entry:
        return None
    return entry.get("public_key") or entry.get("key") or ""


def _tier_for_kid(kid):
    entry = _key_entry(kid) if kid is not None else None
    if not entry:
        return None
    tier = entry.get("tier")
    return str(tier) if tier else None


def _decode_license_claims(token):
    """Verified claims, or None for a bad header/alg/signature/kid binding."""
    # Header pin: alg must be EdDSA and typ JWT, plus an optional kid for
    # rotation, whatever PyJWT's decode-time defaults would tolerate.
    header = jwt.get_unverified_header(token)
    if (
        set(header) - {"kid"} != {"alg", "typ"}
        or header.get("alg") != "EdDSA"
        or header.get("typ") != "JWT"
    ):
        return None
    kid = header.get("kid")
    public_key = _public_key_for_kid(kid)
    if not public_key:
        return None
    key = load_public_key(public_key)
    payload = jwt.decode(
        token,
        key=key,
        algorithms=["EdDSA"],
        options={
            "verify_exp": False,
            "verify_iat": False,
            "verify_aud": False,
        },
    )
    # A key is bound to the tier it signs for: a lower-tier key can never
    # mint a higher tier even if its holder controls the signing key.
    bound_tier = _tier_for_kid(kid)
    if bound_tier is not None and payload.get("tier") != bound_tier:
        return None
    return payload


def _claim_shape_ok(lic_id, tier, exp, iat, strict, now_ts):
    return (
        isinstance(lic_id, str)
        and bool(lic_id)
        and len(lic_id) <= 128
        and tier in PAID_TIERS
        and type(exp) is int
        and type(iat) is int
        and iat <= now_ts + TOKEN_IAT_SKEW_SECONDS
        and exp > iat
        and type(strict) is bool
    )


def _validated_license_claims(payload, now_ts):
    """(lic_id, tier, exp, iat, strict, limits) or None when invalid."""
    # Exact claim set: required claims present, no unknown claims
    # (deployment_id/v/features or anything else invalidates the token).
    claims = set(payload)
    if not TOKEN_REQUIRED_CLAIMS.issubset(claims) or not claims.issubset(
        TOKEN_REQUIRED_CLAIMS | TOKEN_OPTIONAL_CLAIMS
    ):
        return None
    lic_id = payload.get("lic_id")
    tier = payload.get("tier")
    exp = payload.get("exp")
    iat = payload.get("iat")
    strict = payload.get("strict_privacy", False)
    if not _claim_shape_ok(lic_id, tier, exp, iat, strict, now_ts):
        return None
    limits = _normalize_limits(payload.get("limits"))
    if limits is None:
        return None
    if tier == "studio":
        # Studio contract: null caps, never breaches caps/seats.
        limits = {
            "currency": limits["currency"],
            "max_monthly_gmv": None,
            "max_monthly_orders": None,
            "max_deployments": None,
            "max_order_gmv": None,
        }
    return lic_id, tier, exp, iat, strict, limits


def parse_license(token=None, *, now=None):
    """Parse ``LICENSE_KEY``; free fallback on any missing/malformed/bad sig.

    A correctly-signed but expired token returns ``is_expired=True`` with
    the paid ``lic_id``/``tier`` preserved and free limits applied.
    Never raises: entitlement fails open to the free tier, never errors.
    """
    current = _effective_now(now)
    if token is None:
        token = _license_token_setting()
    if not isinstance(token, str) or not token.strip():
        return _free_license(ERROR_MISSING_LICENSE)
    token = token.strip()
    try:
        payload = _decode_license_claims(token)
    except Exception:
        return _free_license(ERROR_INVALID_TOKEN)
    if payload is None:
        return _free_license(ERROR_INVALID_TOKEN)
    now_ts = int(current.timestamp())
    validated = _validated_license_claims(payload, now_ts)
    if validated is None:
        return _free_license(ERROR_INVALID_TOKEN)
    lic_id, tier, exp, iat, strict, limits = validated
    paid_limits = dict(limits)
    if exp <= now_ts:
        # Expired valid token: free limits apply and privacy rounding is
        # OFF (strict_privacy is only ever true for a live paid token).
        return ParsedLicense(
            lic_id=lic_id,
            tier=tier,
            limits=dict(FREE_LIMITS),
            strict_privacy=False,
            iat=iat,
            exp=exp,
            is_paid=True,
            is_expired=True,
            paid_limits=paid_limits,
            error_class=ERROR_EXPIRED,
        )
    return ParsedLicense(
        lic_id=lic_id,
        tier=tier,
        limits=limits,
        strict_privacy=strict,
        iat=iat,
        exp=exp,
        is_paid=True,
        is_expired=False,
        paid_limits=paid_limits,
        error_class=ERROR_COMPLIANT,
    )


@dataclass
class EntitlementContext:
    lic_id: str
    tier: str
    status: str
    breach_reasons: list = field(default_factory=list)
    feature_mask: int = FEATURE_ALL
    warning: bool = False
    near_cap: bool = False
    limits: dict = field(default_factory=dict)
    strict_privacy: bool = False
    warnings: list = field(default_factory=list)
    integrity_failed: bool = False
    error_class: str = ERROR_COMPLIANT

    @property
    def licId(self):
        return self.lic_id

    @property
    def breachReasons(self):
        return self.breach_reasons

    @property
    def featureMask(self):
        return self.feature_mask

    @property
    def nearCap(self):
        return self.near_cap

    @property
    def near_cap_flag(self):
        return self.near_cap

    def to_dict(self):
        return {
            "status": self.status,
            "breachReasons": list(self.breach_reasons),
            "breach_reasons": list(self.breach_reasons),
            "featureMask": self.feature_mask,
            "feature_mask": self.feature_mask,
            "warning": self.warning,
            "warnings": list(self.warnings),
            "nearCap": self.near_cap,
            "near_cap": self.near_cap,
            "tier": self.tier,
            "licId": self.lic_id,
            "lic_id": self.lic_id,
            "limits": dict(self.limits),
            "strict_privacy": self.strict_privacy,
            "integrity_failed": self.integrity_failed,
            "error_class": self.error_class,
        }

    def __getitem__(self, key):
        mapping = {
            "status": self.status,
            "breachReasons": self.breach_reasons,
            "breach_reasons": self.breach_reasons,
            "featureMask": self.feature_mask,
            "feature_mask": self.feature_mask,
            "warning": self.warning,
            "warnings": self.warnings,
            "nearCap": self.near_cap,
            "near_cap": self.near_cap,
            "tier": self.tier,
            "licId": self.lic_id,
            "lic_id": self.lic_id,
            "limits": self.limits,
            "strict_privacy": self.strict_privacy,
            "integrity_failed": self.integrity_failed,
            "error_class": self.error_class,
        }
        if key not in mapping:
            raise KeyError(key)
        return mapping[key]


@dataclass
class KpiAndEntitlementContext:
    period: str
    exact_gmv: int
    exact_orders: int
    deployment_id: str
    entitlement: EntitlementContext
    active_nodes: int = 1

    @property
    def exactGmv(self):
        return self.exact_gmv

    @property
    def exactOrders(self):
        return self.exact_orders

    @property
    def deploymentId(self):
        return self.deployment_id

    @property
    def metered_gmv(self):
        return self.exact_gmv

    def to_dict(self):
        return {
            "period": self.period,
            "exactGmv": self.exact_gmv,
            "exactOrders": self.exact_orders,
            "deploymentId": self.deployment_id,
            "activeNodes": self.active_nodes,
            "entitlement": self.entitlement.to_dict(),
        }

    def __getitem__(self, key):
        mapping = {
            "period": self.period,
            "exactGmv": self.exact_gmv,
            "exact_gmv": self.exact_gmv,
            "exactOrders": self.exact_orders,
            "exact_orders": self.exact_orders,
            "deploymentId": self.deployment_id,
            "deployment_id": self.deployment_id,
            "entitlement": self.entitlement,
            "activeNodes": self.active_nodes,
            "active_nodes": self.active_nodes,
        }
        if key not in mapping:
            raise KeyError(key)
        return mapping[key]


def decimal_to_minor_units(value):
    """Decimal major units -> integer minor units (paise for INR)."""
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if amount < 0:
        amount = Decimal("0")
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _period_from_str(period):
    match = _PERIOD_RE.fullmatch(period.strip())
    if not match:
        raise ValueError(f"period must be YYYY-MM, got {period!r}")
    return int(match.group(1)), int(match.group(2))


def _period_from_datetime(value):
    local = value.astimezone(timezone.get_current_timezone())
    return local.year, local.month


def _period_from_pair(period):
    year, month = int(period[0]), int(period[1])
    if not 1 <= month <= 12:
        raise ValueError(f"period month out of range: {period!r}")
    return year, month


def parse_period(period, now=None):
    """Return ``(period_str, start_dt, end_dt)`` for a monthly period."""
    current = _now(now)
    if period is None:
        year, month = _period_from_datetime(current)
    elif isinstance(period, str):
        year, month = _period_from_str(period)
    elif isinstance(period, datetime):
        year, month = _period_from_datetime(period)
    elif hasattr(period, "year") and hasattr(period, "month"):
        year, month = int(period.year), int(period.month)
    elif isinstance(period, (tuple, list)) and len(period) == 2:
        year, month = _period_from_pair(period)
    else:
        raise ValueError(f"unsupported period: {period!r}")
    tz = timezone.get_current_timezone()
    start = datetime(year, month, 1, tzinfo=tz)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=tz)
    else:
        end = datetime(year, month + 1, 1, tzinfo=tz)
    return f"{year:04d}-{month:02d}", start, end


def _net_paid_orders(queryset):
    """Per-order net revenue: captured minus PROCESSED refunds, clamped >= 0.

    Identical convention to ``ops.services._net_paid_orders`` (kept local
    to avoid an import cycle back into services); attribution is by the
    order's created_at via the caller's window filter.
    """
    from orders.models import Refund

    refunded_subquery = (
        Refund.objects.filter(order=OuterRef("pk"), status=Refund.Status.PROCESSED)
        .values("order")
        .annotate(total=Sum("amount"))
        .values("total")[:1]
    )
    return queryset.annotate(
        _refunded_total=Coalesce(Subquery(refunded_subquery), Decimal("0.00"))
    ).annotate(
        _net_revenue=Greatest(
            F("total_amount") - F("_refunded_total"), Value(Decimal("0.00"))
        )
    )


def compute_monthly_metered(start, end, *, now=None):
    """Metered monthly GMV (INR minor units) + paid-order count for a window.

    Every paid order in the window counts exactly once, converted from its own
    currency to the ONE canonical unit (INR paise) at a live rate
    (:mod:`ops.currency`); a missing/stale/non-positive rate raises instead of
    metering zero. Each order contributes its FULL net value under the
    existing ``_net_paid_orders`` convention (total minus PROCESSED refunds,
    clamped >= 0): ``max_order_gmv`` stays in the licence claim contract but
    never clamps what is metered (owner ruling, PR332) - a per-order cap hid
    real monthly GMV from the monthly cap.
    """
    from orders.models import Order

    default_currency = getattr(settings, "DEFAULT_CURRENCY", "INR")
    queryset = _net_paid_orders(
        Order.objects.filter(
            status__in=REVENUE_STATUSES,
            created_at__gte=start,
            created_at__lt=end,
        )
    )
    total = 0
    orders = 0
    rows = queryset.values_list(
        "currency",
        "_net_revenue",
        "_refunded_total",
        "status",
        "fulfilment_status",
        "payment_status",
    )
    for currency, value, refunded, status, fulfilment, payment_status in rows:
        net = value or Decimal("0.00")
        total += fx.to_inr_minor(net, currency or default_currency, now=now)
        # "Completed orders" is the grant text: a terminal fulfilled (or the
        # legacy delivered) order, counted once. A refunded order nets out of
        # GMV and no longer counts as completed.
        completed = fulfilment == "fulfilled" or status == "delivered"
        fully_refunded = payment_status == "refunded" or (
            refunded and net <= 0
        )
        if completed and not fully_refunded:
            orders += 1
    return total, orders


def _deployment_identity():
    from ops.models import DeploymentIdentity

    return DeploymentIdentity.load()


def compute_deployment_id(salt_hex, system_identifier_hex):
    """HMAC-SHA256(key=salt_bytes, msg=system-id hex) as 64 lowercase hex."""
    try:
        key = bytes.fromhex(str(salt_hex))
    except ValueError:
        key = str(salt_hex).encode("utf-8")
    if isinstance(system_identifier_hex, bytes):
        msg = system_identifier_hex
    else:
        msg = str(system_identifier_hex).encode("ascii")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _postgres_system_identifier_hex():
    if connection.vendor != "postgresql":
        return None
    try:
        # Savepoint: a refused pg_control_system() must not poison the
        # caller's transaction (Postgres aborts it on error).
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT to_hex(system_identifier) FROM pg_control_system()"
                )
                row = cursor.fetchone()
    except Exception:
        logger.debug(
            "pg_control_system unavailable; deployment id fallback", exc_info=True
        )
        return None
    if not row or row[0] is None:
        return None
    return str(row[0]).lower()


def get_deployment_id():
    """Stable 64-hex deployment id; never exposes the raw system identifier."""
    try:
        salt = _deployment_identity().deployment_salt
    except Exception:
        logger.debug("deployment identity unavailable; derived fallback", exc_info=True)
        secret = getattr(settings, "SECRET_KEY", "") or ""
        salt = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    system_hex = _postgres_system_identifier_hex()
    if system_hex is None:
        # SQLite / permission-error fallback: the persisted random salt
        # alone makes the id stable per deployment.
        system_hex = "cartwright-sqlite-fallback-v1"
    return compute_deployment_id(salt, system_hex)


def serving_node_id():
    """Stable serving-node identity: configured id or bare hostname.

    No pid: a replica's gunicorn workers (and runserver restarts) are
    ONE serving node, so they must collapse to a single heartbeat row.
    """
    configured = (
        getattr(settings, "SERVING_NODE_ID", "")
        or os.getenv("SERVING_NODE_ID", "")
        or os.getenv("NODE_ID", "")
    )
    if configured:
        return str(configured)
    return socket.gethostname()


def normalize_role(role="web"):
    # Only an omitted/None role defaults to web. An explicit empty
    # string is an unknown role and must never count as serving.
    if role is None:
        return "web"
    return str(role).strip().lower()


def is_serving_role(role):
    normalized = normalize_role(role)
    return normalized in SERVING_ROLES and normalized not in NON_SERVING_ROLES


def record_serving_heartbeat(node_id=None, role="web", *, now=None):
    """Record a serving-node heartbeat; non-serving roles never count.

    Celery worker/beat processes must call nothing here (or call with a
    worker role, which is refused) so they are never extra seats.
    """
    if not is_serving_role(role):
        return None
    from ops.models import NodeHeartbeat

    try:
        row, _created = NodeHeartbeat.objects.update_or_create(
            node_id=node_id or serving_node_id(),
            defaults={"role": normalize_role(role), "last_seen_at": _now(now)},
        )
        return row
    except Exception:
        logger.debug("node heartbeat record failed", exc_info=True)
        return None


record_node_heartbeat = record_serving_heartbeat


def active_node_count(now=None):
    """Live **deployments** of this installation (0 or 1), not node rows.

    A fresh serving heartbeat proves the installation is live. HPA replicas,
    gunicorn/Celery workers, multi-zone pods, rolling updates and blue-green
    cutovers all share one deployment identity, so they count once; a
    staging/dev/test deployment (validated ``DJANGO_ENV``) never counts
    against a production cap. A genuinely separate long-lived installation
    is detected by the signed seat notice, never by hostnames or pods.

    The name is kept for wire/telemetry compatibility: ``active_nodes`` is a
    metric, and ``max_deployments`` is a deployment count, not this number.
    """
    from ops.models import NodeHeartbeat

    fresh = getattr(settings, "NODE_HEARTBEAT_FRESH_SECONDS", HEARTBEAT_FRESH_SECONDS)
    try:
        fresh = int(fresh)
    except (TypeError, ValueError):
        fresh = HEARTBEAT_FRESH_SECONDS
    if fresh < 1:
        fresh = HEARTBEAT_FRESH_SECONDS
    cutoff = _now(now) - timedelta(seconds=fresh)
    try:
        roles = NodeHeartbeat.objects.filter(last_seen_at__gte=cutoff).values_list(
            "role", flat=True
        )
        serving = any(is_serving_role(role) for role in roles)
    except Exception:
        logger.debug("node heartbeat count failed", exc_info=True)
        return 0
    if not serving:
        return 0
    return 1 if counts_for_production_cap() else 0


def human_seat_count():
    """Distinct human user PKs (active staff). Never processes or pods."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    try:
        return (
            User.objects.filter(is_active=True, is_staff=True)
            .values_list("pk", flat=True)
            .distinct()
            .count()
        )
    except Exception:
        logger.debug("human seat count failed", exc_info=True)
        return 0


def prune_stale_heartbeats(now=None):
    """Beat sweep: drop serving rows unseen for over a day."""
    from ops.models import NodeHeartbeat

    cutoff = _now(now) - timedelta(days=1)
    deleted, _details = NodeHeartbeat.objects.filter(last_seen_at__lt=cutoff).delete()
    return deleted


def canonical_seat_overage_bytes(payload):
    """Canonical seat-notice signing string (sorted keys, no whitespace)."""
    canonical = {
        "active": int(payload["active"]),
        "allowed": int(payload["allowed"]),
        "deployment_id": str(payload["deployment_id"]),
        "exp": int(payload["exp"]),
        "iat": int(payload["iat"]),
        "lic_id": str(payload["lic_id"]),
        "over_cap": bool(payload["over_cap"]),
        "v": 1,
    }
    return json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def canonical_json_bytes(payload):
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


SEAT_NOTICE_KEYS = frozenset(
    {
        "v",
        "lic_id",
        "deployment_id",
        "active",
        "allowed",
        "over_cap",
        "iat",
        "exp",
    }
)

SEAT_NOTICE_SKEW_SECONDS = 60


def _seat_notice_count_ok(value):
    return type(value) is int and value >= 0


def _seat_notice_values_ok(active, allowed):
    return _seat_notice_count_ok(active) and _seat_notice_count_ok(allowed)


def _seat_notice_window_ok(iat, exp):
    return type(iat) is int and type(exp) is int and exp > iat


def _seat_notice_ids_ok(lic_id, deployment_id):
    return (
        isinstance(lic_id, str)
        and bool(lic_id)
        and isinstance(deployment_id, str)
        and _HEX64_RE.fullmatch(deployment_id) is not None
    )


def _normalized_seat_notice(payload):
    """Type/range-checked notice dict (no freshness, no signature), or None."""
    v = payload["v"]
    active = payload["active"]
    allowed = payload["allowed"]
    iat = payload["iat"]
    exp = payload["exp"]
    lic_id = payload["lic_id"]
    deployment_id = payload["deployment_id"]
    over_cap = payload["over_cap"]
    if type(v) is not int or v != 1 or type(over_cap) is not bool:
        return None
    if not _seat_notice_values_ok(active, allowed):
        return None
    if not _seat_notice_window_ok(iat, exp):
        return None
    if not _seat_notice_ids_ok(lic_id, deployment_id):
        return None
    return {
        "v": 1,
        "lic_id": lic_id,
        "deployment_id": deployment_id,
        "active": active,
        "allowed": allowed,
        "over_cap": over_cap,
        "iat": iat,
        "exp": exp,
    }


def _seat_notice_fresh(iat, exp, now_ts):
    return iat <= now_ts + SEAT_NOTICE_SKEW_SECONDS and exp > now_ts


def _seat_notice_matches(normalized, expected_deployment_id, expected_lic_id):
    if (
        expected_deployment_id is not None
        and normalized["deployment_id"] != expected_deployment_id
    ):
        return False
    return not (expected_lic_id is not None and normalized["lic_id"] != expected_lic_id)


def _seat_notice_signature_ok(normalized, sig, public_key):
    candidate = public_key if public_key is not None else _seat_public_key_setting()
    if not candidate:
        return False
    try:
        signature_bytes = _b64url_decode(sig)
        load_public_key(candidate).verify(
            signature_bytes, canonical_seat_overage_bytes(normalized)
        )
    except Exception:
        return False
    return True


def verify_seat_overage_notice(
    payload,
    signature=None,
    *,
    public_key=None,
    expected_deployment_id=None,
    expected_lic_id=None,
    now=None,
):
    """Strictly verify a seat-overage notice; normalized dict or None.

    Strict shape: exactly the eight notice fields (plus a nested ``sig``
    when the signature rides inside the payload), ``v`` the exact int 1,
    ``active``/``allowed`` exact ints, ``over_cap`` a bool, ``exp > iat``,
    ``iat`` not in the future beyond skew, and not expired. Verification
    uses ONLY the configured seat-overage key (never a license-key
    fallback once a seat key is configured — see
    :func:`_seat_public_key_setting`) unless ``public_key`` is explicit.
    """
    if not isinstance(payload, dict):
        return None
    sig = signature or payload.get("sig")
    if not sig or not isinstance(sig, str):
        return None
    if set(payload) - {"sig"} != SEAT_NOTICE_KEYS:
        return None
    normalized = _normalized_seat_notice(payload)
    if normalized is None:
        return None
    now_ts = int(_now(now).timestamp())
    if not _seat_notice_fresh(normalized["iat"], normalized["exp"], now_ts):
        return None
    if not _seat_notice_matches(normalized, expected_deployment_id, expected_lic_id):
        return None
    if not _seat_notice_signature_ok(normalized, sig, public_key):
        return None
    return normalized


def store_seat_overage_notice(
    payload, signature=None, *, now=None, expected_lic_id=None
):
    """Verify then cache a seat notice for at most 72h (or until its exp).

    Only a notice for the CURRENT license id (parsed at ``now``) and this
    deployment is stored; expired/wrong-license notices never overwrite
    the cached row.
    """
    from ops.models import SeatOverageNotice

    current = _now(now)
    if expected_lic_id is None:
        expected_lic_id = parse_license(now=current).lic_id
    verified = verify_seat_overage_notice(
        payload,
        signature,
        expected_deployment_id=get_deployment_id(),
        expected_lic_id=expected_lic_id,
        now=current,
    )
    if verified is None:
        return None
    expires_at = min(
        datetime.fromtimestamp(verified["exp"], tz=current.tzinfo),
        current + timedelta(seconds=SEAT_NOTICE_CACHE_SECONDS),
    )
    sig_value = (
        signature or (payload.get("sig") if isinstance(payload, dict) else None) or ""
    )
    row = SeatOverageNotice.load()
    row.payload = verified
    row.signature = sig_value
    row.cached_at = current
    row.expires_at = expires_at
    row.save(
        update_fields=["payload", "signature", "cached_at", "expires_at", "updated_at"]
    )
    return verified


def get_cached_seat_overage_notice(now=None):
    """Last unexpired cached seat notice, re-verified, or None."""
    from ops.models import SeatOverageNotice

    current = _now(now)
    try:
        row = SeatOverageNotice.load()
    except Exception:
        return None
    if not row.payload or not row.expires_at or row.expires_at <= current:
        return None
    verified = verify_seat_overage_notice(
        row.payload,
        row.signature or None,
        expected_deployment_id=get_deployment_id(),
        expected_lic_id=parse_license(now=current).lic_id,
        now=current,
    )
    if verified is None:
        return None
    return verified


def _near_limit(value, limit):
    return limit is not None and limit > 0 and value * 10 >= limit * 9


def _meter_problems(limits, exact_gmv, exact_orders, now):
    """(breaches, warnings, near_cap, config_error) in INR minor units."""
    breaches = []
    warnings = []
    near_cap = False
    config_error = False
    gmv_limit = limits.get("max_monthly_gmv")
    if gmv_limit is not None:
        # Metered GMV is canonical INR minor units; a cap quoted in the
        # licence currency is converted at the same live rate for EQUIVALENCE
        # only - FX never creates a second limit. An unusable quote is a
        # configuration warning, never a breach, a zero meter or a downgrade.
        try:
            gmv_limit = fx.minor_to_inr_minor(
                gmv_limit, limits.get("currency") or fx.INR, now=now
            )
        except Exception as exc:
            logger.warning("GMV cap not evaluated: unusable currency rate: %s", exc)
            warnings.append(
                f"Currency rate unavailable; GMV limit not evaluated: {exc}"
            )
            gmv_limit = None
            config_error = True
    if gmv_limit is not None and exact_gmv > gmv_limit:
        breaches.append(BREACH_GMV)
    elif _near_limit(exact_gmv, gmv_limit):
        near_cap = True
        warnings.append("Monthly GMV is at or above 90% of the cap.")

    orders_limit = limits.get("max_monthly_orders")
    if orders_limit is not None and exact_orders > orders_limit:
        breaches.append(BREACH_ORDERS)
    elif _near_limit(exact_orders, orders_limit):
        near_cap = True
        warnings.append("Monthly orders are at or above 90% of the cap.")
    return breaches, warnings, near_cap, config_error


def _seat_over(seat_notice, parsed, deployments_limit):
    """Commercial seat/deployment breach from a verified signed notice.

    Seats are human user PKs and deployments are installations with
    continuity: a notice only breaches when the *human* seat count truly
    exceeds the allowed count on the notice. Non-production never counts.
    """
    if not counts_for_production_cap():
        return False
    if not (
        seat_notice
        and seat_notice.get("over_cap") is True
        and seat_notice.get("lic_id") == parsed.lic_id
        and parsed.tier != "studio"
        and deployments_limit is not None
    ):
        return False
    allowed = seat_notice.get("allowed")
    if isinstance(allowed, int) and allowed >= 0:
        return human_seat_count() > allowed
    return True


def _entitlement_status(parsed, breaches):
    if parsed.is_expired:
        return STATUS_EXPIRED
    if BREACH_MULTI_DEPLOYMENT in breaches:
        return STATUS_BREACH_SEAT_CAP
    if breaches:
        return STATUS_BREACH_FREE_CAP
    return STATUS_COMPLIANT


def _renewal_grace(parsed, current):
    """(in_grace, warning) for an expired or expiring token."""
    if parsed.is_expired:
        in_grace = False
        if parsed.exp is not None:
            grace_end = datetime.fromtimestamp(
                parsed.exp, tz=current.tzinfo
            ) + timedelta(days=RENEWAL_GRACE_DAYS)
            in_grace = current <= grace_end
        if in_grace:
            return True, "License expired; renewal grace preserves paid features."
        return False, "License expired; renew to restore paid features."
    if parsed.exp is not None:
        expires = datetime.fromtimestamp(parsed.exp, tz=current.tzinfo)
        if expires - current <= timedelta(days=EXPIRY_NOTICE_DAYS):
            return False, "License renewal is due within 30 days."
    return False, ""


def _breach_grace(reasons, current, *, grace_days, record=True):
    """Durable first-seen per breach reason; True while inside the grace.

    A restart never resets the window, and a compliant evaluation clears the
    stored reasons so a later breach starts a fresh window. Historical
    period reports pass ``record=False``: they must read the live record
    without clearing or aging it. If the store is unreadable the caller
    fails open (grace) rather than degrading a merchant on a storage error.
    """
    reasons = sorted(set(reasons))
    if not reasons:
        if record:
            try:
                identity = _deployment_identity()
                if identity.breach_first_seen:
                    identity.breach_first_seen = {}
                    identity.save(
                        update_fields=["breach_first_seen", "updated_at"]
                    )
            except Exception:
                logger.debug("breach grace could not be cleared", exc_info=True)
        return True
    try:
        identity = _deployment_identity()
        stored = dict(identity.breach_first_seen or {})
    except Exception:
        return True
    now_iso = current.isoformat()
    current_map = {reason: stored.get(reason) or now_iso for reason in reasons}
    if current_map != stored and record:
        try:
            identity.breach_first_seen = current_map
            identity.save(update_fields=["breach_first_seen", "updated_at"])
        except Exception:
            logger.debug("breach grace could not be stored", exc_info=True)
    try:
        earliest = min(datetime.fromisoformat(v) for v in current_map.values())
    except Exception:
        return True
    return current <= earliest + timedelta(days=grace_days)


def _mask_for(status, in_grace, integrity_failed):
    """Subtractive only: convenience bits may clear; RBAC (0x04) never does.

    A config error never reaches here with a downgrade (the safe builder keeps
    the last-known-good mask). Integrity failure and breach-after-grace degrade
    to :data:`DEGRADED_MASK` (core + reserved 0x04), never to RBAC removal.
    """
    if integrity_failed:
        return DEGRADED_MASK
    if status == STATUS_COMPLIANT or in_grace:
        return FEATURE_ALL
    return DEGRADED_MASK


def evaluate_entitlement(
    *,
    parsed,
    exact_gmv,
    exact_orders,
    active_nodes,
    seat_notice=None,
    now=None,
    integrity_failed=False,
    record_breach_grace=True,
):
    current = _effective_now(now)
    limits = dict(parsed.limits)
    breaches, warnings, near_cap, config_error = _meter_problems(
        limits, exact_gmv, exact_orders, current
    )
    # The local serving-node count is a telemetry metric only — a single
    # stack's workers/restarts must never self-breach, and unlimited
    # (null-cap) tiers never seat-breach.
    if (
        _seat_over(seat_notice, parsed, limits.get("max_deployments"))
        and BREACH_MULTI_DEPLOYMENT not in breaches
    ):
        breaches.append(BREACH_MULTI_DEPLOYMENT)
    status = _entitlement_status(parsed, breaches)
    renewal_grace, grace_warning = _renewal_grace(parsed, current)
    if grace_warning:
        warnings.append(grace_warning)
    grace_days = (
        SEAT_OVERAGE_GRACE_DAYS
        if BREACH_MULTI_DEPLOYMENT in breaches
        else FREE_OVERLIMIT_GRACE_DAYS
    )
    # Always reconcile the durable record: an empty breach list is a
    # compliant evaluation that clears it, so a recurring breach gets a
    # fresh window instead of inheriting an old deadline. Historical
    # period reports pass record=False and only read it.
    breach_grace = _breach_grace(
        breaches, current, grace_days=grace_days, record=record_breach_grace
    )
    if breaches and not breach_grace:
        warnings.append(
            "The over-limit grace period has ended; convenience "
            "features are degraded. Commerce, money and staff "
            "management remain available."
        )
    # Expiry grace is its own window: a separate breach grace never extends
    # the paid mask past the 30-day expiry grace.
    in_grace = renewal_grace if parsed.is_expired else (renewal_grace or breach_grace)
    if integrity_failed:
        error_class = ERROR_INTEGRITY
    elif config_error:
        error_class = ERROR_CONFIG
    elif clock_skew_detected(now):
        error_class = ERROR_CLOCK_SKEW
    elif parsed.is_expired:
        error_class = ERROR_EXPIRED
    elif BREACH_MULTI_DEPLOYMENT in breaches:
        error_class = ERROR_OVER_SEAT_COMMERCIAL
    elif breaches:
        error_class = ERROR_OVER_LIMIT_FREE
    elif parsed.error_class in (ERROR_MISSING_LICENSE, ERROR_INVALID_TOKEN):
        error_class = parsed.error_class
    else:
        error_class = ERROR_COMPLIANT
    return EntitlementContext(
        lic_id=parsed.lic_id,
        tier=parsed.tier,
        status=status,
        breach_reasons=breaches,
        feature_mask=_mask_for(status, in_grace, integrity_failed),
        warning=bool(near_cap or warnings),
        near_cap=near_cap,
        limits=limits,
        strict_privacy=parsed.strict_privacy,
        warnings=warnings,
        integrity_failed=integrity_failed,
        error_class=error_class,
    )

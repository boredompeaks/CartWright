"""Entitlement + telemetry tests (ops.entitlement, fused into ops).

Covers free/paid/studio/expired licensing, metering boundaries, feature
mask semantics, deployment identity, serving-node heartbeats, checkout
remaining untouched under breach, RBAC/export/bulk gating, telemetry
payload/privacy/outbox behaviour, snapshot signing, seat notices and
wiring-integrity failure side effects.
"""

import base64
import contextlib
import hashlib
import hmac
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import (
    RequestFactory,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.utils import timezone

from common.permissions import user_may_assign_role
from common.testing import ApiTestCase
from ops import entitlement as ent
from ops.models import (
    DeploymentIdentity,
    NodeHeartbeat,
    SeatOverageNotice,
    TelemetryOutbox,
)
from ops.services import get_monthly_kpi_summary
from orders.models import Coupon, Order, Refund, RefundRequest
from products.models import Product


def _keypair():
    private = Ed25519PrivateKey.generate()
    priv_pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    pub_pem = (
        private.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private, priv_pem, pub_pem


PRIVATE, PRIV_PEM, PUB_PEM = _keypair()
OTHER_PRIVATE, OTHER_PRIV_PEM, OTHER_PUB_PEM = _keypair()


def mint_token(priv_pem=PRIV_PEM, **overrides):
    now_ts = int(timezone.now().timestamp())
    payload = {
        "lic_id": "lic_test_1",
        "tier": "single_brand",
        "limits": {
            "currency": "INR",
            "max_monthly_gmv": 10**12,
            "max_monthly_orders": 10**6,
            "max_deployments": None,
            "max_order_gmv": None,
        },
        "iat": now_ts - 60,
        "exp": now_ts + 30 * 24 * 3600,
    }
    payload.update(overrides)
    return jwt.encode(payload, priv_pem, algorithm="EdDSA")


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def sign_seat_notice(private, notice):
    canonical = {
        "active": notice["active"],
        "allowed": notice["allowed"],
        "deployment_id": notice["deployment_id"],
        "exp": notice["exp"],
        "iat": notice["iat"],
        "lic_id": notice["lic_id"],
        "over_cap": notice["over_cap"],
        "v": 1,
    }
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return b64url(private.sign(text.encode()))


def make_notice(**overrides):
    now_ts = int(timezone.now().timestamp())
    notice = {
        "v": 1,
        "lic_id": "lic_test_1",
        "deployment_id": ent.get_deployment_id(),
        "active": 3,
        "allowed": 1,
        "over_cap": True,
        "iat": now_ts - 10,
        "exp": now_ts + 3600,
    }
    notice.update(overrides)
    return notice


class LicenseOverrideMixin:
    def use_license(self, token, pub=PUB_PEM):
        ctx = override_settings(
            LICENSE_KEY=token,
            LICENSE_PUBLIC_KEY=pub,
            SEAT_OVERAGE_PUBLIC_KEY=pub,
            SEAT_NOTICE_PUBLIC_KEY=pub,
        )
        ctx.enable()
        self.addCleanup(ctx.disable)
        return ctx


class LicenseParsingTests(SimpleTestCase, LicenseOverrideMixin):
    def test_missing_key_falls_back_to_free(self):
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license()
        self.assertEqual(parsed.lic_id, "bsl-community-tier")
        self.assertEqual(parsed.tier, "free")
        self.assertEqual(
            parsed.limits,
            {
                "currency": "INR",
                "max_monthly_gmv": 20000000,
                "max_monthly_orders": 500,
                "max_deployments": 1,
                "max_order_gmv": 500000,
            },
        )
        self.assertFalse(parsed.is_paid)

    def test_malformed_and_bad_signature_fall_back_to_free(self):
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            self.assertEqual(ent.parse_license("not-a-jwt").tier, "free")
            forged = mint_token(OTHER_PRIV_PEM)
            self.assertEqual(ent.parse_license(forged).lic_id, "bsl-community-tier")

    def test_valid_paid_token(self):
        token = mint_token()
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license(token)
        self.assertTrue(parsed.is_paid)
        self.assertEqual(parsed.lic_id, "lic_test_1")
        self.assertEqual(parsed.tier, "single_brand")
        self.assertEqual(parsed.limits["max_monthly_gmv"], 10**12)
        self.assertIsNone(parsed.limits["max_deployments"])

    def test_valid_token_with_raw_b64url_public_key(self):
        raw = PRIVATE.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        token = mint_token()
        with override_settings(LICENSE_PUBLIC_KEY=b64url(raw)):
            self.assertTrue(ent.parse_license(token).is_paid)

    def test_invalid_tier_falls_back(self):
        token = mint_token(tier="platinum")
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            self.assertEqual(ent.parse_license(token).tier, "free")

    def test_studio_limits_normalized_to_null(self):
        token = mint_token(
            tier="studio",
            limits={
                "currency": "INR",
                "max_monthly_gmv": 5,
                "max_monthly_orders": 5,
                "max_deployments": 5,
                "max_order_gmv": 5,
            },
        )
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license(token)
        self.assertEqual(parsed.tier, "studio")
        self.assertIsNone(parsed.limits["max_monthly_gmv"])
        self.assertIsNone(parsed.limits["max_order_gmv"])

    def test_expired_valid_token_keeps_identity_free_limits(self):
        past = int((timezone.now() - timedelta(days=1)).timestamp())
        token = mint_token(iat=past - 3600, exp=past)
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license(token)
        self.assertTrue(parsed.is_expired)
        self.assertEqual(parsed.lic_id, "lic_test_1")
        self.assertEqual(parsed.limits, ent.FREE_LIMITS)


class ParserStrictnessTests(SimpleTestCase):
    """Audit P0-1/C: fail-safe token shape — invalid NEVER becomes unlimited."""

    def parse(self, token):
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            return ent.parse_license(token)

    def limits(self, **overrides):
        base = {
            "currency": "INR",
            "max_monthly_gmv": 1000,
            "max_monthly_orders": 10,
            "max_deployments": 1,
            "max_order_gmv": 500,
        }
        base.update(overrides)
        return base

    def test_limits_exact_shape_required(self):
        missing = self.limits()
        del missing["max_deployments"]
        for bad_limits in (
            missing,
            self.limits(extra_cap=1),
            self.limits(currency="inr"),
            self.limits(currency="INR "),
            self.limits(currency=123),
            self.limits(max_monthly_gmv=True),
            self.limits(max_monthly_gmv=1.5),
            self.limits(max_monthly_gmv="1000"),
            self.limits(max_monthly_gmv=-1),
            "not-a-dict",
            None,
        ):
            parsed = self.parse(mint_token(limits=bad_limits))
            self.assertEqual(parsed.tier, "free", bad_limits)
            self.assertEqual(parsed.limits, ent.FREE_LIMITS)

    def test_explicit_null_is_the_only_unlimited(self):
        parsed = self.parse(mint_token(limits=self.limits(max_monthly_gmv=None)))
        self.assertTrue(parsed.is_paid)
        self.assertIsNone(parsed.limits["max_monthly_gmv"])

    def test_unknown_claims_rejected(self):
        for extra in (
            {"deployment_id": "a" * 64},
            {"v": 1},
            {"features": 31},
            {"sub": "someone"},
        ):
            parsed = self.parse(mint_token(**extra))
            self.assertEqual(parsed.tier, "free", extra)

    def test_iat_exp_strictness(self):
        now_ts = int(timezone.now().timestamp())
        # Future iat beyond skew -> invalid (free), never paid.
        self.assertEqual(self.parse(mint_token(iat=now_ts + 3600)).tier, "free")
        # Within 60s skew -> valid paid.
        self.assertEqual(self.parse(mint_token(iat=now_ts + 30)).tier, "single_brand")
        # Correctly-signed expired token (exp > iat) -> EXPIRED path.
        expired = self.parse(mint_token(iat=now_ts - 100, exp=now_ts - 50))
        self.assertTrue(expired.is_expired)
        self.assertEqual(expired.tier, "single_brand")
        # exp <= iat -> invalid (free), not the expired path.
        self.assertEqual(
            self.parse(mint_token(iat=now_ts - 10, exp=now_ts - 20)).tier, "free"
        )
        # Bool exp -> invalid.
        self.assertEqual(self.parse(mint_token(exp=True)).tier, "free")

    def test_missing_iat_rejected(self):
        now_ts = int(timezone.now().timestamp())
        payload = {
            "lic_id": "lic_test_1",
            "tier": "single_brand",
            "limits": self.limits(),
            "exp": now_ts + 3600,
        }
        token = jwt.encode(payload, PRIV_PEM, algorithm="EdDSA")
        self.assertEqual(self.parse(token).tier, "free")

    def test_header_exact_keys_only(self):
        base_payload = {
            "lic_id": "lic_test_1",
            "tier": "single_brand",
            "limits": self.limits(),
            "iat": int(timezone.now().timestamp()) - 10,
            "exp": int(timezone.now().timestamp()) + 3600,
        }
        for headers in ({"kid": "abc"}, {"jku": "https://evil.example"}, {"x": "y"}):
            token = jwt.encode(
                base_payload, PRIV_PEM, algorithm="EdDSA", headers=headers
            )
            self.assertEqual(self.parse(token).tier, "free", headers)
        good = jwt.encode(base_payload, PRIV_PEM, algorithm="EdDSA")
        self.assertEqual(self.parse(good).tier, "single_brand")

    def test_header_typ_and_alg_pinned(self):
        token = jwt.encode(
            {
                "lic_id": "lic_test_1",
                "tier": "single_brand",
                "limits": self.limits(),
                "iat": int(timezone.now().timestamp()) - 10,
                "exp": int(timezone.now().timestamp()) + 3600,
            },
            PRIV_PEM,
            algorithm="EdDSA",
            headers={"typ": "NOTJWT"},
        )
        self.assertEqual(self.parse(token).tier, "free")

    def test_expired_token_strict_privacy_off(self):
        past = int((timezone.now() - timedelta(days=1)).timestamp())
        parsed = self.parse(mint_token(iat=past - 3600, exp=past, strict_privacy=True))
        self.assertTrue(parsed.is_expired)
        self.assertFalse(parsed.strict_privacy)

    def test_explicit_empty_license_public_key_is_not_embedded_fallback(self):
        token = mint_token()
        with override_settings(LICENSE_PUBLIC_KEY=""):
            parsed = ent.parse_license(token)
        self.assertEqual(parsed.tier, "free")


class PureHelperTests(SimpleTestCase):
    def test_load_public_key_shapes(self):
        raw = PRIVATE.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        for candidate in (
            PRIVATE.public_key(),
            PRIV_PEM,
            PUB_PEM,
            PUB_PEM.encode(),
            raw,
            raw.hex(),
            b64url(raw),
        ):
            self.assertIsNotNone(ent.load_public_key(candidate))
        for bad in (None, "", "not-a-key", b"x" * 10, 12345):
            with self.assertRaises((ValueError, TypeError)):
                ent.load_public_key(bad)

    def test_parse_period_variants_and_errors(self):
        self.assertEqual(ent.parse_period("2026-12")[0], "2026-12")
        self.assertEqual(ent.parse_period("2026-12")[2].year, 2027)
        self.assertEqual(ent.parse_period((2026, 3))[0], "2026-03")
        self.assertEqual(
            ent.parse_period(
                datetime(2026, 5, 9, tzinfo=timezone.get_current_timezone())
            )[0],
            "2026-05",
        )
        from datetime import date

        self.assertEqual(ent.parse_period(date(2026, 6, 1))[0], "2026-06")
        for bad in ("2026-13", "nope", (2026, 13), 42):
            with self.assertRaises(ValueError):
                ent.parse_period(bad)

    def test_decimal_to_minor_units_clamps_and_rounds(self):
        self.assertEqual(ent.decimal_to_minor_units(Decimal("-5.00")), 0)
        self.assertEqual(ent.decimal_to_minor_units(Decimal("1.005")), 101)
        self.assertEqual(ent.decimal_to_minor_units("2.50"), 250)

    def test_compute_deployment_id_nonhex_salt_and_bytes_msg(self):
        digest = ent.compute_deployment_id("not-hex-salt", b"\x01\x02")
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_feature_helpers(self):
        compliant = ent.EntitlementContext(
            lic_id="x", tier="free", status="COMPLIANT", feature_mask=0x1F
        )
        breached = ent.EntitlementContext(
            lic_id="x", tier="free", status="BREACH_FREE_CAP", feature_mask=0x01
        )
        self.assertTrue(ent.feature_allowed(compliant, ent.FEATURE_EXPORTS))
        self.assertFalse(ent.feature_allowed(breached, ent.FEATURE_EXPORTS))
        self.assertIsNone(ent.bulk_limit(compliant))
        self.assertEqual(ent.bulk_limit(breached), 1)
        self.assertEqual(ent.throttle_pks(breached, [1, 2, 3]), ([1], True))
        self.assertEqual(ent.throttle_pks(compliant, [1, 2]), ([1, 2], False))
        self.assertTrue(
            ent.date_range_blocked(
                breached, datetime(2026, 1, 1), datetime(2026, 1, 20)
            )
        )
        self.assertFalse(
            ent.date_range_blocked(
                compliant, datetime(2026, 1, 1), datetime(2026, 1, 20)
            )
        )
        self.assertFalse(ent.date_range_blocked(breached, None, None))
        with override_settings(
            TELEMETRY_ENDPOINT_URL="https://telemetry.example.test/v1",
            TELEMETRY_URL="https://telemetry.example.test/v1",
        ):
            self.assertTrue(ent.require_feature(compliant, ent.FEATURE_EXPORTS))
            with self.assertRaises(ent.EntitlementBlocked):
                ent.require_feature(breached, ent.FEATURE_EXPORTS)
        response = ent.payment_required_response()
        self.assertEqual(response.status_code, 402)

    def test_seat_verify_rejects_bad_shapes(self):
        self.assertIsNone(ent.verify_seat_overage_notice("nope", "sig"))
        self.assertIsNone(ent.verify_seat_overage_notice({}, None))
        self.assertIsNone(ent.verify_seat_overage_notice({"v": 2}, "sig"))
        self.assertIsNone(
            ent.verify_seat_overage_notice(make_notice(), "!!!not-b64!!!")
        )
        notice = make_notice(lic_id="other")
        sig = sign_seat_notice(PRIVATE, notice)
        self.assertIsNone(
            ent.verify_seat_overage_notice(notice, sig, expected_lic_id="lic_test_1")
        )

    def test_snapshot_verify_rejects_bad_shapes(self):
        self.assertFalse(ent.verify_compliance_snapshot(None))
        self.assertFalse(ent.verify_compliance_snapshot({"payload": {}}))
        self.assertFalse(
            ent.verify_compliance_snapshot(
                {"payload": {"a": 1}, "signature": "x", "public_key": PUB_PEM}
            )
        )

    def test_revenue_statuses_mirror_services(self):
        from ops.services import REVENUE_STATUSES

        self.assertEqual(ent.REVENUE_STATUSES, REVENUE_STATUSES)

    def test_roles_are_classified(self):
        self.assertTrue(ent.is_serving_role("web"))
        self.assertTrue(ent.is_serving_role("GUNICORN"))
        self.assertFalse(ent.is_serving_role("celery"))
        self.assertFalse(ent.is_serving_role("beat"))


class OrderFactoryMixin:
    def make_order(
        self, total="100.00", status="delivered", refund=None, when=None, currency="INR"
    ):
        order = Order.objects.create(
            user=self.buyer,
            full_name="Buyer",
            phone="9876543210",
            address="1 Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status=status,
            total_amount=Decimal(total),
            currency=currency,
        )
        if when is not None:
            Order.objects.filter(pk=order.pk).update(created_at=when)
        if refund is not None:
            Refund.objects.create(
                order=order,
                amount=Decimal(refund),
                reason="test refund",
                kind="partial",
                status=Refund.Status.PROCESSED,
            )
        return order


class MeteringTests(OrderFactoryMixin, LicenseOverrideMixin, TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user("buyer-ent")
        NodeHeartbeat.objects.all().delete()
        identity = DeploymentIdentity.load()
        identity.integrity_failed = False
        identity.telemetry_next_due_at = None
        identity.save(
            update_fields=[
                "integrity_failed",
                "integrity_reason",
                "telemetry_next_due_at",
                "updated_at",
            ]
        )
        SeatOverageNotice.objects.all().delete()

    def test_free_compliant_empty(self):
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.exact_gmv, 0)
        self.assertEqual(ctx.exact_orders, 0)
        self.assertEqual(ctx.entitlement.status, "COMPLIANT")
        self.assertEqual(ctx.entitlement.featureMask, 0x1F)
        self.assertEqual(ctx.entitlement.licId, "bsl-community-tier")

    def test_refund_netting_and_uncapped_gmv(self):
        # PR332 owner ruling: the per-order GMV cap is NOT applied when
        # metering; a single order meters its full net value.
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            self.make_order("10000.00")  # 1,000,000 paise, uncapped
            self.make_order("100.00")  # 10,000 paise
            self.make_order("1000.00", refund="250.00")  # net 75,000
            self.make_order("100.00", refund="150.00")  # clamped to 0
            self.make_order("999.00", status="pending")  # excluded
            self.make_order("999.00", status="cancelled")  # excluded
            self.make_order("50.00", status="shipped")
            ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.exact_gmv, 1000000 + 10000 + 75000 + 0 + 5000)
        # Completed orders only: the fully refunded order no longer counts,
        # and a merely shipped order is not completed yet.
        self.assertEqual(ctx.exact_orders, 3)

    def test_currency_mixing_converts_to_one_inr_total(self):
        from ops.models import CurrencyRate

        CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.00"),
            as_of=timezone.now(),
            source="test",
        )
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 10**6,
                "max_deployments": None,
                "max_order_gmv": None,
            }
        )
        self.use_license(token)
        self.make_order("100.00", currency="INR")
        self.make_order("900.00", currency="USD")
        ctx = get_monthly_kpi_summary()
        # 100 INR + 900 USD * 83 = 74,800 INR -> 7,480,000 paise, both orders.
        self.assertEqual((ctx.exact_gmv, ctx.exact_orders), (10000 + 7470000, 2))

    def test_missing_stale_or_zero_rate_fails_loudly(self):
        from ops.currency import MeteringRateUnavailable
        from ops.models import CurrencyRate

        cases = {
            "missing": (None, None),
            "stale": (Decimal("83.00"), timezone.now() - timedelta(days=2)),
            "future": (Decimal("83.00"), timezone.now() + timedelta(days=365)),
            "zero": (Decimal("0"), timezone.now()),
        }
        for label, (rate, as_of) in cases.items():
            with self.subTest(label=label):
                CurrencyRate.objects.all().delete()
                if rate is not None:
                    CurrencyRate.objects.create(
                        currency="USD",
                        rate_to_inr=rate,
                        as_of=as_of,
                        source="test",
                    )
                with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
                    self.make_order("900.00", currency="USD")
                    with self.assertRaises(MeteringRateUnavailable):
                        get_monthly_kpi_summary()
                    # The admin surface classifies this as a CONFIG error:
                    # never a COMPLIANT zero, and never a downgrade.
                    safe = ent.build_monthly_kpi_context_safe()
                self.assertEqual(safe.entitlement.feature_mask, ent.FEATURE_ALL)
                self.assertFalse(safe.entitlement.integrity_failed)
                self.assertEqual(safe.entitlement.error_class, ent.ERROR_CONFIG)
                Order.objects.filter(currency="USD").delete()

    def test_order_gmv_is_not_capped_by_licence_currency_limit(self):
        # PR332 owner ruling: max_order_gmv stays in the claim contract but
        # never clamps metered GMV, whatever currency the licence names.
        from ops.models import CurrencyRate

        CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.00"),
            as_of=timezone.now(),
            source="test",
        )
        token = mint_token(
            limits={
                "currency": "USD",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 10**6,
                "max_deployments": None,
                "max_order_gmv": 10000,  # USD 100.00 - deliberately small
            }
        )
        self.use_license(token)
        self.make_order("200.00", currency="USD")  # USD 200 meters in full
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.exact_gmv, 1660000)

    def test_minor_unit_conversion_uses_iso_exponent(self):
        # PR332: a license cap quoted in a non-two-decimal currency must be
        # scaled by that currency's minor-unit exponent, not assumed /100.
        from ops import currency as fx
        from ops.models import CurrencyRate

        CurrencyRate.objects.create(
            currency="JPY",
            rate_to_inr=Decimal("0.55"),
            as_of=timezone.now(),
            source="test",
        )
        CurrencyRate.objects.create(
            currency="KWD",
            rate_to_inr=Decimal("270"),
            as_of=timezone.now(),
            source="test",
        )
        # 100000 JPY minor = 100000 yen (0 dp) = INR 55,000 = 5,500,000 paise.
        self.assertEqual(fx.minor_to_inr_minor(100000, "JPY"), 5500000)
        # 1000 KWD minor = 1 KWD (3 dp) = INR 270 = 27,000 paise.
        self.assertEqual(fx.minor_to_inr_minor(1000, "KWD"), 27000)
        # INR is the identity: minor in, minor out.
        self.assertEqual(fx.minor_to_inr_minor(500000, "INR"), 500000)

    def test_period_filter(self):
        tz = timezone.get_current_timezone()
        self.make_order("100.00", when=datetime(2026, 1, 15, 12, tzinfo=tz))
        self.make_order("200.00", when=datetime(2026, 2, 15, 12, tzinfo=tz))
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            jan = get_monthly_kpi_summary("2026-01")
            feb = get_monthly_kpi_summary("2026-02")
        self.assertEqual((jan.exact_gmv, jan.exact_orders), (10000, 1))
        self.assertEqual((feb.exact_gmv, feb.exact_orders), (20000, 1))
        self.assertEqual(jan.period, "2026-01")

    def test_gmv_boundary_exact_limit_compliant_then_breach(self):
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            for _ in range(40):
                self.make_order("5000.00")  # 500,000 paise each at cap
            ctx = get_monthly_kpi_summary()
            self.assertEqual(ctx.exact_gmv, 20000000)
            self.assertEqual(ctx.entitlement.status, "COMPLIANT")
            self.make_order("5000.00")
            ctx = get_monthly_kpi_summary()
            self.assertEqual(ctx.entitlement.status, "BREACH_FREE_CAP")
            self.assertIn("GMV_EXCEEDED", ctx.entitlement.breachReasons)
            self.assertEqual(ctx.entitlement.featureMask, ent.FEATURE_ALL)
            expire_breach_grace()
            self.assertEqual(
                get_monthly_kpi_summary().entitlement.featureMask, ent.DEGRADED_MASK
            )
            self.assertTrue(ent.DEGRADED_MASK & 0x04, "RBAC never clears")

    def test_orders_boundary_and_near_cap_warning_paid(self):
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 10,
                "max_deployments": None,
                "max_order_gmv": None,
            }
        )
        self.use_license(token)
        for _ in range(9):
            self.make_order("10.00")
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "COMPLIANT")
        self.assertTrue(ctx.entitlement.nearCap)
        self.assertTrue(ctx.entitlement.warning)
        self.assertEqual(ctx.entitlement.featureMask, 0x1F)
        self.make_order("10.00")
        self.assertEqual(get_monthly_kpi_summary().entitlement.status, "COMPLIANT")
        self.make_order("10.00")
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "BREACH_FREE_CAP")
        self.assertIn("ORDERS_EXCEEDED", ctx.entitlement.breachReasons)

    def test_studio_never_breaches(self):
        token = mint_token(tier="studio", lic_id="lic_studio")
        self.use_license(token)
        for _ in range(5):
            self.make_order("99999.99")
        ent.record_serving_heartbeat("node-a", role="web")
        ent.record_serving_heartbeat("node-b", role="web")
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "COMPLIANT")
        self.assertEqual(ctx.entitlement.breachReasons, [])
        self.assertEqual(ctx.entitlement.featureMask, 0x1F)

    def test_expired_within_grace_preserves_mask_after_grace_clears(self):
        within = mint_token(
            iat=int((timezone.now() - timedelta(days=2)).timestamp()),
            exp=int((timezone.now() - timedelta(days=1)).timestamp()),
        )
        self.use_license(within)
        self.make_order("10000.00")  # metered in full; no per-order cap
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "EXPIRED")
        self.assertEqual(ctx.entitlement.featureMask, 0x1F)
        self.assertTrue(ctx.entitlement.warning)
        self.assertEqual(ctx.exact_gmv, 1000000)

    def test_expired_after_grace_clears_and_wins_precedence(self):
        after = mint_token(
            iat=int((timezone.now() - timedelta(days=60)).timestamp()),
            exp=int((timezone.now() - timedelta(days=40)).timestamp()),
        )
        self.use_license(after)
        for _ in range(41):
            self.make_order("5000.00", status="delivered")
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "EXPIRED")
        self.assertIn("GMV_EXCEEDED", ctx.entitlement.breachReasons)
        self.assertEqual(ctx.entitlement.featureMask, ent.DEGRADED_MASK)

    @override_settings(DJANGO_ENV="production")
    def test_seat_breach_precedence_over_gmv(self):
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 100,
                "max_monthly_orders": 1000,
                "max_deployments": 1,
                "max_order_gmv": None,
            }
        )
        self.use_license(token)
        make_staff_user("seat-extra-1")
        make_staff_user("seat-extra-2")
        notice = make_notice(active=3, allowed=1, over_cap=True)
        ent.store_seat_overage_notice(notice, sign_seat_notice(PRIVATE, notice))
        self.make_order("10.00")  # 1000 paise > 100 limit
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "BREACH_SEAT_CAP")
        self.assertIn("MULTI_DEPLOYMENT", ctx.entitlement.breachReasons)
        self.assertIn("GMV_EXCEEDED", ctx.entitlement.breachReasons)
        self.assertEqual(ctx.entitlement.featureMask, ent.FEATURE_ALL)
        expire_breach_grace()
        self.assertEqual(
            get_monthly_kpi_summary().entitlement.featureMask, ent.DEGRADED_MASK
        )

    def test_deployment_id_stable_hex_and_hmac_vector(self):
        first = ent.get_deployment_id()
        self.assertRegex(first, r"^[0-9a-f]{64}$")
        self.assertEqual(first, ent.get_deployment_id())
        expected = hmac.new(
            bytes.fromhex("00" * 32), b"abcd", hashlib.sha256
        ).hexdigest()
        self.assertEqual(ent.compute_deployment_id("00" * 32, "abcd"), expected)
        identity = DeploymentIdentity.load()
        # get_deployment_id binds the persisted salt to the platform system
        # identifier: the PostgreSQL cluster id when available, else the
        # sqlite/permission fallback string. Read the platform value here
        # independently of the helper so the expectation is not the code.
        system_hex = "cartwright-sqlite-fallback-v1"
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT to_hex(system_identifier) FROM pg_control_system()"
                )
                system_hex = cursor.fetchone()[0].lower()
            self.assertNotEqual(
                first,
                ent.compute_deployment_id(
                    identity.deployment_salt, "cartwright-sqlite-fallback-v1"
                ),
            )
        self.assertEqual(
            first,
            ent.compute_deployment_id(identity.deployment_salt, system_hex),
        )


@override_settings(DJANGO_ENV="production")
class HeartbeatTests(TestCase):
    def setUp(self):
        NodeHeartbeat.objects.all().delete()

    def test_only_serving_roles_count(self):
        self.assertIsNotNone(ent.record_serving_heartbeat("web-1", role="web"))
        self.assertIsNone(ent.record_serving_heartbeat("w1", role="celery-worker"))
        self.assertIsNone(ent.record_serving_heartbeat("b1", role="beat"))
        self.assertIsNone(ent.record_serving_heartbeat("w2", role="worker"))
        self.assertEqual(ent.active_node_count(), 1)

    def test_multiple_nodes_never_self_breach_free_seat_cap(self):
        # Local node count is a telemetry metric only: even distinct
        # serving nodes must not produce BREACH_SEAT_CAP on free (the
        # compose false-breach audit finding).
        User.objects.create_user("hb-buyer")
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            ent.record_serving_heartbeat("node-a", role="web")
            ent.record_serving_heartbeat("node-b", role="gunicorn")
            ent.record_serving_heartbeat("node-c", role="web")
            ctx = get_monthly_kpi_summary()
        # HPA replicas/pods are ONE installation: active_nodes is a metric,
        # not a seat count.
        self.assertEqual(ctx.active_nodes, 1)
        self.assertEqual(ctx.entitlement.status, "COMPLIANT")
        self.assertEqual(ctx.entitlement.breachReasons, [])

    def test_default_serving_identity_collapses_workers_to_one_node(self):
        for _ in range(3):
            ent.record_serving_heartbeat()
        self.assertEqual(NodeHeartbeat.objects.count(), 1)
        self.assertEqual(ent.serving_node_id(), NodeHeartbeat.objects.get().node_id)
        self.assertNotIn(str(__import__("os").getpid()), ent.serving_node_id())

    def test_empty_role_never_counts_as_serving(self):
        self.assertIsNone(ent.record_serving_heartbeat("empty-role", role=""))
        self.assertIsNone(ent.record_serving_heartbeat("blank-role", role="   "))
        self.assertEqual(ent.normalize_role(""), "")
        self.assertEqual(ent.normalize_role(None), "web")
        self.assertFalse(ent.is_serving_role(""))
        self.assertIsNotNone(ent.record_serving_heartbeat("none-role", role=None))
        self.assertEqual(ent.active_node_count(), 1)

    def test_stale_nodes_expire_from_count_and_sweep_prunes(self):
        ent.record_serving_heartbeat("fresh", role="web")
        stale = NodeHeartbeat.objects.create(
            node_id="stale",
            role="web",
            last_seen_at=timezone.now() - timedelta(hours=2),
        )
        self.assertEqual(ent.active_node_count(), 1)
        NodeHeartbeat.objects.filter(pk=stale.pk).update(
            last_seen_at=timezone.now() - timedelta(days=2)
        )
        from ops.tasks import node_heartbeat_sweep

        node_heartbeat_sweep.run()
        self.assertFalse(NodeHeartbeat.objects.filter(node_id="stale").exists())
        self.assertEqual(NodeHeartbeat.objects.count(), 1)

    def test_beat_schedule_entries(self):
        from django.conf import settings

        self.assertIn("node_heartbeat_sweep", settings.CELERY_BEAT_EXTRA_SCHEDULE)
        self.assertIn("send_telemetry_beat", settings.CELERY_BEAT_EXTRA_SCHEDULE)
        self.assertEqual(
            settings.CELERY_BEAT_EXTRA_SCHEDULE["send_telemetry_beat"]["task"],
            "ops.tasks.send_telemetry_beat",
        )

    def test_sweep_task_is_registered_and_prunes_without_recording(self):
        # #335 thread: the beat schedules ops.tasks.node_heartbeat_sweep, so
        # the worker registry must actually have it and it must prune stale
        # rows without recording a serving node of its own.
        from ops.tasks import node_heartbeat_sweep

        stale = NodeHeartbeat.objects.create(
            node_id="stale-node",
            role="web",
            last_seen_at=timezone.now() - timedelta(days=2),
        )
        node_heartbeat_sweep()
        self.assertFalse(NodeHeartbeat.objects.filter(pk=stale.pk).exists())


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data or {}

    def json(self):
        return self._data


class TelemetryTests(OrderFactoryMixin, LicenseOverrideMixin, TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user("tel-buyer")
        NodeHeartbeat.objects.all().delete()
        TelemetryOutbox.objects.all().delete()
        identity = DeploymentIdentity.load()
        identity.telemetry_next_due_at = None
        identity.telemetry_last_sent_at = None
        identity.save(
            update_fields=[
                "telemetry_next_due_at",
                "telemetry_last_sent_at",
                "updated_at",
            ]
        )

    def _leaf_count(self, value):
        if isinstance(value, dict):
            return sum(self._leaf_count(v) for v in value.values())
        if isinstance(value, list):
            return 1
        return 1

    def test_payload_matches_contract_shape(self):
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            self.make_order("100.00")
            payload = ent.build_telemetry_payload()
        self.assertEqual(payload["schema_v"], 1)
        self.assertEqual(payload["lic_id"], "bsl-community-tier")
        self.assertRegex(payload["deployment_id"], r"^[0-9a-f]{64}$")
        self.assertRegex(payload["period"], r"^\d{4}-\d{2}$")
        self.assertEqual(payload["currency"], "INR")
        self.assertEqual(
            set(payload["metrics"]),
            {"gmv_exact_reported", "orders_exact_reported", "active_nodes"},
        )
        self.assertEqual(
            set(payload["state"]),
            {"status", "breaches", "app_version", "uptime_hours"},
        )
        self.assertEqual(self._leaf_count(payload), 12)
        self.assertEqual(payload["metrics"]["gmv_exact_reported"], 10000)
        self.assertEqual(payload["metrics"]["orders_exact_reported"], 1)
        self.assertGreaterEqual(payload["metrics"]["active_nodes"], 1)
        self.assertIsInstance(payload["state"]["uptime_hours"], int)

    def test_strict_privacy_rounding(self):
        self.assertEqual(ent.round_privacy_gmv(1234567), 1000000)
        self.assertEqual(ent.round_privacy_gmv(1500000), 2000000)
        self.assertEqual(ent.round_privacy_orders(149), 100)
        self.assertEqual(ent.round_privacy_orders(150), 200)
        token = mint_token(strict_privacy=True)
        self.use_license(token)
        self.make_order("12345.67")
        payload = ent.build_telemetry_payload()
        self.assertEqual(payload["metrics"]["gmv_exact_reported"], 1000000)

    def test_post_network_failure_silent_and_queued_with_5s_timeout(self):
        seen = {}

        def poster(url, payload, timeout=None):
            seen["timeout"] = timeout
            raise requests.ConnectionError("air-gapped")

        row = ent.enqueue_telemetry(payload={"schema_v": 1})
        sent = ent.flush_telemetry_outbox(poster=poster)
        self.assertEqual(sent, 0)
        self.assertEqual(seen["timeout"], 5)
        row.refresh_from_db()
        self.assertEqual(row.status, TelemetryOutbox.Status.PENDING)
        self.assertEqual(row.attempts, 1)
        self.assertTrue(row.last_error)
        self.assertGreater(row.next_attempt_at, timezone.now())

    def test_post_success_marks_sent_and_consumes_seat_notice(self):
        notice = make_notice(lic_id="bsl-community-tier", over_cap=True)
        sig = sign_seat_notice(PRIVATE, notice)

        def poster(url, payload, timeout=None):
            return FakeResponse(
                200, {"ack": True, "seat_overage": {**notice, "sig": sig}}
            )

        with override_settings(
            SEAT_OVERAGE_PUBLIC_KEY=PUB_PEM, SEAT_NOTICE_PUBLIC_KEY=PUB_PEM
        ):
            row = ent.enqueue_telemetry(payload={"schema_v": 1})
            sent = ent.flush_telemetry_outbox(poster=poster)
            cached = ent.get_cached_seat_overage_notice()
        self.assertEqual(sent, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, TelemetryOutbox.Status.SENT)
        self.assertIsNotNone(cached)
        self.assertTrue(cached["over_cap"])

    def test_flush_dead_letters_after_max_attempts(self):
        row = ent.enqueue_telemetry(payload={"schema_v": 1})
        row.attempts = 9
        row.save(update_fields=["attempts"])

        def poster(url, payload, timeout=None):
            raise requests.ConnectionError("still down")

        ent.flush_telemetry_outbox(poster=poster)
        row.refresh_from_db()
        self.assertEqual(row.status, TelemetryOutbox.Status.DEAD)

    def test_run_beat_cadence_randomized_six_hours(self):
        def poster(url, payload, timeout=None):
            return FakeResponse(200, {"ack": True})

        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            result = ent.run_telemetry_beat(poster=poster)
            self.assertTrue(result["queued"])
            identity = DeploymentIdentity.load()
            self.assertIsNotNone(identity.telemetry_next_due_at)
            delta = identity.telemetry_next_due_at - timezone.now()
            self.assertGreater(delta, timedelta(hours=5, minutes=29))
            self.assertLess(delta, timedelta(hours=6, minutes=31))
            rows_after_first = TelemetryOutbox.objects.count()
            result2 = ent.run_telemetry_beat(poster=poster)
            self.assertFalse(result2["queued"])
            self.assertEqual(TelemetryOutbox.objects.count(), rows_after_first)

    def test_month_rollover_finalizes_closed_period_once(self):
        def aware(*args):
            return timezone.make_aware(datetime(*args))

        def poster(url, payload, timeout=None):
            return FakeResponse(200, {"ack": True})

        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            # November's last beat queues + sends November's partial payload.
            ent.run_telemetry_beat(now=aware(2026, 11, 30, 21, 0), poster=poster)
            november = TelemetryOutbox.objects.get(period="2026-11")
            self.assertEqual(november.payload["metrics"]["gmv_exact_reported"], 0)
            # A sale after that beat, still inside November.
            self.make_order(
                "1234.00", when=timezone.make_aware(datetime(2026, 11, 30, 23, 59))
            )
            # First December beat: the closed month is finalised, then
            # December is queued.
            ent.run_telemetry_beat(now=aware(2026, 12, 1, 4, 0), poster=poster)
        november.refresh_from_db()
        self.assertEqual(november.payload["metrics"]["gmv_exact_reported"], 123400)
        self.assertEqual(november.status, TelemetryOutbox.Status.SENT)
        # A later December beat does not re-finalise November.
        identity = DeploymentIdentity.load()
        identity.telemetry_next_due_at = None
        identity.save(update_fields=["telemetry_next_due_at", "updated_at"])
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            ent.run_telemetry_beat(now=aware(2026, 12, 1, 7, 5), poster=poster)
        november.refresh_from_db()
        self.assertEqual(november.status, TelemetryOutbox.Status.SENT)

    def test_closed_period_rate_failure_does_not_stall_current_beat(self):
        # PR332: a closed month whose rate vanished must not raise out of the
        # beat (which would leave the period marker stuck forever); the
        # current month is still queued and the closed month is retried.
        from ops.models import CurrencyRate

        def aware(*args):
            return timezone.make_aware(datetime(*args))

        def poster(url, payload, timeout=None):
            return FakeResponse(200, {"ack": True})

        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            ent.run_telemetry_beat(now=aware(2026, 11, 30, 21, 0), poster=poster)
        CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.00"),
            as_of=timezone.now(),
            source="test",
        )
        self.make_order("100.00", currency="USD", when=aware(2026, 11, 30, 23, 0))
        CurrencyRate.objects.filter(currency="USD").delete()
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            result = ent.run_telemetry_beat(now=aware(2026, 12, 1, 4, 0), poster=poster)
        self.assertTrue(result["queued"])
        identity = DeploymentIdentity.load()
        # The failed closed period was NOT marked done: a later tick retries.
        self.assertEqual(identity.telemetry_enqueued_period, "2026-11")
        self.assertTrue(TelemetryOutbox.objects.filter(period="2026-12").exists())
        # Once the rate is back, the retry finalises November and advances.
        CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.00"),
            as_of=timezone.now(),
            source="test",
        )
        identity.telemetry_next_due_at = None
        identity.save(update_fields=["telemetry_next_due_at", "updated_at"])
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            ent.run_telemetry_beat(now=aware(2026, 12, 1, 7, 0), poster=poster)
        identity.refresh_from_db()
        self.assertEqual(identity.telemetry_enqueued_period, "2026-12")
        november = TelemetryOutbox.objects.get(period="2026-11")
        self.assertEqual(november.payload["metrics"]["gmv_exact_reported"], 830000)

    def test_closed_period_reports_under_the_license_of_that_period(self):
        # PR332: the final beat of a closed month is rebuilt at rollover; it
        # must use the license in force for THAT month (here: a paid token
        # that expires at midnight), not the expired/new one installed now.
        def aware(*args):
            return timezone.make_aware(datetime(*args))

        def poster(url, payload, timeout=None):
            return FakeResponse(200, {"ack": True})

        token = mint_token(
            strict_privacy=True,
            iat=int(aware(2026, 11, 1).timestamp()),
            exp=int(aware(2026, 12, 1).timestamp()),
        )
        self.use_license(token)
        ent.run_telemetry_beat(now=aware(2026, 11, 30, 21, 0), poster=poster)
        self.make_order("25000.00", when=aware(2026, 11, 30, 23, 0))
        # The rollover beat runs after expiry: on head the rebuild falls back
        # to the free limits (lic_id free, privacy off, exact GMV reported).
        ent.run_telemetry_beat(now=aware(2026, 12, 1, 4, 0), poster=poster)
        november = TelemetryOutbox.objects.get(period="2026-11")
        self.assertEqual(november.payload["lic_id"], "lic_test_1")
        self.assertEqual(
            november.payload["metrics"]["gmv_exact_reported"],
            ent.round_privacy_gmv(2500000),
        )

    def test_closed_period_never_falls_back_to_free_on_renewal(self):
        # PR332: a token ISSUED after the closed period is invisible when the
        # final report is evaluated at that period's end; the terms in force
        # now must win over a free fallback.
        def aware(*args):
            return timezone.make_aware(datetime(*args))

        def poster(url, payload, timeout=None):
            return FakeResponse(200, {"ack": True})

        token = mint_token(
            iat=int(aware(2026, 12, 1).timestamp()),
            exp=int(aware(2027, 1, 1).timestamp()),
        )
        self.use_license(token)
        ent.run_telemetry_beat(now=aware(2026, 11, 30, 21, 0), poster=poster)
        self.make_order("100.00", when=aware(2026, 11, 30, 23, 0))
        ent.run_telemetry_beat(now=aware(2026, 12, 1, 4, 0), poster=poster)
        november = TelemetryOutbox.objects.get(period="2026-11")
        self.assertEqual(november.payload["lic_id"], "lic_test_1")
        self.assertEqual(november.payload["state"]["status"], "COMPLIANT")

    def test_FH1cm_post_midnight_refresh_does_not_block_finalize(self):
        # delta3 P2: a rate refreshed AFTER the closed period must not make
        # the closed-period rebuild fail at closed_at and strand the marker
        # on the old period forever.
        from ops.models import CurrencyRate

        def aware(*args):
            return timezone.make_aware(datetime(*args))

        def poster(url, payload, timeout=None):
            return FakeResponse(200, {"ack": True})

        identity = DeploymentIdentity.load()
        identity.telemetry_enqueued_period = "2026-11"
        identity.telemetry_next_due_at = None
        identity.save(
            update_fields=[
                "telemetry_enqueued_period",
                "telemetry_next_due_at",
                "updated_at",
            ]
        )
        self.make_order("100.00", currency="USD", when=aware(2026, 11, 15, 12, 0))
        # The quote is from the month AFTER the closed one, fresh at the
        # wall clock (the reader's clock), so only closed_at-based evaluation
        # can reject it.
        CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.00"),
            as_of=timezone.now() - timedelta(hours=1),
            source="test",
        )
        # A USD-denominated licence makes the monthly-cap conversion itself
        # need the USD quote.
        token = mint_token(
            limits={
                "currency": "USD",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 10**6,
                "max_deployments": None,
                "max_order_gmv": None,
            },
            iat=int(aware(2026, 11, 1).timestamp()),
            exp=int(aware(2027, 1, 1).timestamp()),
        )
        self.use_license(token)
        ent.run_telemetry_beat(poster=poster)
        identity.refresh_from_db()
        self.assertEqual(identity.telemetry_enqueued_period, "2026-12")
        november = TelemetryOutbox.objects.get(period="2026-11")
        self.assertEqual(november.payload["metrics"]["gmv_exact_reported"], 830000)

    def test_next_delay_jitter(self):
        from unittest import mock

        with mock.patch.object(ent.random, "randint", return_value=1800):
            self.assertEqual(
                ent.next_telemetry_delay_seconds(),
                ent.TELEMETRY_CADENCE_SECONDS + 1800,
            )
        with mock.patch.object(ent.random, "randint", return_value=-1800):
            self.assertEqual(
                ent.next_telemetry_delay_seconds(),
                ent.TELEMETRY_CADENCE_SECONDS - 1800,
            )


class OutboxConcurrencyTests(TransactionTestCase):
    """Real-PostgreSQL contention proof for the outbox flush claim.

    ``TransactionTestCase`` is required: a ``TestCase`` wraps the test in a
    transaction the worker threads cannot see, so there would be no shared
    row to race on.
    """

    def test_concurrent_flush_posts_each_row_once(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL row locking")
        import threading

        TelemetryOutbox.objects.all().delete()
        row = TelemetryOutbox.objects.create(
            payload={"schema_v": 1, "period": "2026-12"},
            status=TelemetryOutbox.Status.PENDING,
            next_attempt_at=timezone.now(),
        )
        barrier = threading.Barrier(2)
        posts = []
        posts_lock = threading.Lock()

        def poster(url, payload, timeout=None):
            with posts_lock:
                posts.append(payload)
            with contextlib.suppress(threading.BrokenBarrierError):
                # Hold both posters until either both threads read the same
                # row (pristine head: duplicate POST) or the claim keeps the
                # second thread away and the barrier times out (fixed).
                barrier.wait(timeout=2)
            return FakeResponse(200, {"ack": True})

        errors = []

        def worker():
            try:
                ent.flush_telemetry_outbox(poster=poster)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        for thread in threads:
            self.assertFalse(thread.is_alive(), "flush thread hung")
        self.assertEqual(errors, [])
        self.assertEqual(len(posts), 1, "the same outbox row was POSTed twice")
        row.refresh_from_db()
        self.assertEqual(row.status, TelemetryOutbox.Status.SENT)
        self.assertEqual(row.attempts, 1, "attempt accounting was lost")

    def test_replaced_payload_is_not_marked_sent_by_the_old_ack(self):
        # PR332: the acknowledgement of a leased payload must never write
        # delivery state onto the generation that replaced it.
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL row locking")
        import threading

        TelemetryOutbox.objects.all().delete()
        row = TelemetryOutbox.objects.create(
            deployment_id="dep-gen",
            period="2026-11",
            payload={"schema_v": 1, "marker": "old"},
            status=TelemetryOutbox.Status.PENDING,
            next_attempt_at=timezone.now(),
        )
        started = threading.Event()
        release = threading.Event()

        def poster(url, payload, timeout=None):
            started.set()
            release.wait(timeout=10)
            return FakeResponse(200, {"ack": True})

        errors = []

        def worker():
            try:
                ent.flush_telemetry_outbox(poster=poster)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(started.wait(timeout=10), "POST never started")
        # Rollover replaces the payload while the POST is outstanding.
        ent.enqueue_telemetry(
            payload={
                "schema_v": 1,
                "marker": "new",
                "deployment_id": "dep-gen",
                "period": "2026-11",
            }
        )
        release.set()
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "flush thread hung")
        self.assertEqual(errors, [])
        row.refresh_from_db()
        self.assertEqual(row.payload["marker"], "new")
        self.assertEqual(
            row.status,
            TelemetryOutbox.Status.PENDING,
            "the stale acknowledgement marked the replacement sent",
        )
        self.assertEqual(row.attempts, 0, "the replacement's retries were consumed")


class CurrencyRateCommandTests(TestCase):
    URL = "https://rates.example/v1/latest"

    def _response(self, payload):
        body = json.dumps(payload).encode()

        def iter_content(chunk_size=None):
            return iter([body])

        return SimpleNamespace(
            raise_for_status=lambda: None,
            iter_content=iter_content,
            close=lambda: None,
            json=lambda: payload,
        )

    def _run(self, payload):
        from ops.management.commands import refresh_currency_rates as refresh

        with mock.patch.object(
            refresh.requests, "get", return_value=self._response(payload)
        ) as get:
            call_command("refresh_currency_rates", url=self.URL)
        return get

    def test_refresh_writes_rate_with_source_and_timestamp(self):
        from ops.models import CurrencyRate

        as_of = timezone.now().replace(microsecond=0)
        get = self._run(
            {
                "base": "INR",
                "as_of": as_of.isoformat(),
                "rates": {"INR": 1, "USD": "83.25"},
            }
        )
        get.assert_called_once()
        row = CurrencyRate.objects.get(currency="USD")
        self.assertEqual(row.rate_to_inr, Decimal("83.25"))
        self.assertEqual(row.source, self.URL)
        self.assertEqual(row.as_of, as_of)

    def test_bad_payload_writes_nothing(self):
        from ops.models import CurrencyRate

        payloads = (
            {"base": "USD", "as_of": "2026-12-16T00:00:00Z", "rates": {"USD": 83}},
            {"base": "INR", "rates": {"USD": 83}},
            {"base": "INR", "as_of": "2026-12-16T00:00:00Z", "rates": {"USD": 0}},
            {"base": "INR", "as_of": "2026-12-16T00:00:00Z", "rates": {"USD": -1}},
            {"base": "INR", "as_of": "2026-12-16T00:00:00Z", "rates": {"USD": "abc"}},
            {"base": "INR", "as_of": "2026-12-16T00:00:00Z", "rates": {}},
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(CommandError):
                    self._run(payload)
                self.assertFalse(CurrencyRate.objects.exists())

    def test_oversized_source_body_is_refused_before_parsing(self):
        # PR332: the source body is streamed with a hard byte cap, never read
        # whole into memory. A response that has already exceeded the cap is
        # refused even though its json() would parse.
        from ops.management.commands import refresh_currency_rates as refresh
        from ops.models import CurrencyRate

        class HugeResponse:
            def __init__(self):
                self.json_called = False

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size=8192):
                # Two megabytes: well past any sane cap for a handful of quotes.
                remaining = 2 * 1024 * 1024
                while remaining > 0:
                    chunk = b"x" * min(chunk_size, remaining)
                    remaining -= len(chunk)
                    yield chunk

            def json(self):
                self.json_called = True
                return {
                    "base": "INR",
                    "as_of": "2026-12-16T00:00:00Z",
                    "rates": {"USD": 83},
                }

            def close(self):
                pass

        huge = HugeResponse()
        with mock.patch.object(refresh.requests, "get", return_value=huge):
            with self.assertRaises(CommandError):
                call_command("refresh_currency_rates", url=self.URL)
        self.assertFalse(huge.json_called)
        self.assertFalse(CurrencyRate.objects.exists())

    def test_FH1fD_future_dated_source_never_disables_metering(self):
        # delta3 P2: a source timestamp far in the future must be refused,
        # never stored over a usable quote (the reader would then reject it
        # and metering would raise for every non-INR order).
        from ops.currency import rate_to_inr
        from ops.models import CurrencyRate

        usable = CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.25"),
            as_of=timezone.now(),
            source="old",
        )
        future = (timezone.now() + timedelta(days=365)).isoformat()
        with self.assertRaises(CommandError):
            self._run(
                {
                    "base": "INR",
                    "as_of": future,
                    "rates": {"USD": "84.00"},
                }
            )
        usable.refresh_from_db()
        self.assertEqual(usable.rate_to_inr, Decimal("83.25"))
        self.assertEqual(rate_to_inr("USD"), Decimal("83.25"))

    def test_unstorable_later_rate_leaves_every_row_untouched(self):
        # PR332: a payload that is valid until one rate overflows the column
        # must not leave a mix of old and new quotes behind.
        from ops.models import CurrencyRate

        existing = CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.25"),
            as_of=timezone.now(),
            source="old",
        )
        payload = {
            "base": "INR",
            "as_of": "2026-12-16T00:00:00Z",
            "rates": {"EUR": "90.10", "USD": "10000000000"},
        }
        with self.assertRaises(CommandError):
            self._run(payload)
        existing.refresh_from_db()
        self.assertEqual(existing.rate_to_inr, Decimal("83.25"))
        self.assertEqual(existing.source, "old")
        self.assertFalse(CurrencyRate.objects.filter(currency="EUR").exists())

    def test_unconfigured_source_is_a_command_error(self):
        with override_settings(CURRENCY_RATE_SOURCE_URL=""):
            with self.assertRaises(CommandError):
                call_command("refresh_currency_rates")

    def test_unusable_source_timestamps_never_overwrite_live_rates(self):
        # #336 thread: a stale or far-future batch must be refused before any
        # write - the reader would reject the replacement and metering would
        # be left with no usable quote.
        from ops.currency import rate_to_inr
        from ops.models import CurrencyRate

        existing = CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("83.25"),
            as_of=timezone.now(),
            source="old",
        )
        stamps = {
            "stale": (timezone.now() - timedelta(days=2)).isoformat(),
            "future": (timezone.now() + timedelta(days=365)).isoformat(),
        }
        for label, as_of in stamps.items():
            with self.subTest(label):
                with self.assertRaises(CommandError):
                    self._run(
                        {
                            "base": "INR",
                            "as_of": as_of,
                            "rates": {"USD": "84.00"},
                        }
                    )
                existing.refresh_from_db()
                self.assertEqual(existing.rate_to_inr, Decimal("83.25"))
                self.assertEqual(rate_to_inr("USD"), Decimal("83.25"))

    def test_plain_http_remote_source_is_refused(self):
        # #336 thread: quotes fetched over cleartext HTTP are tamperable by an
        # on-path party; a remote feed must be HTTPS. Loopback stays allowed
        # for local development.
        from ops.management.commands import refresh_currency_rates as refresh

        with mock.patch.object(refresh.requests, "get") as get:
            with self.assertRaises(CommandError):
                call_command("refresh_currency_rates", url="http://rates.example/v1")
        get.assert_not_called()
        payload = {
            "base": "INR",
            "as_of": timezone.now().isoformat(),
            "rates": {"USD": "83.25"},
        }
        with mock.patch.object(
            refresh.requests, "get", return_value=self._response(payload)
        ) as get:
            call_command("refresh_currency_rates", url="http://127.0.0.1:8000/rates")
        get.assert_called_once()


class SeatNoticeTests(LicenseOverrideMixin, TestCase):
    def setUp(self):
        SeatOverageNotice.objects.all().delete()
        # lic_test_1 is make_notice's default lic_id (store requires match).
        self.use_license(mint_token())

    def test_verify_valid_and_reject_tampered_and_wrong_key(self):
        notice = make_notice()
        sig = sign_seat_notice(PRIVATE, notice)
        verified = ent.verify_seat_overage_notice(notice, sig)
        self.assertIsNotNone(verified)
        self.assertEqual(verified["active"], 3)
        tampered = dict(notice, active=99)
        self.assertIsNone(ent.verify_seat_overage_notice(tampered, sig))
        wrong_sig = sign_seat_notice(OTHER_PRIVATE, notice)
        self.assertIsNone(ent.verify_seat_overage_notice(notice, wrong_sig))

    def test_store_and_cache_within_72h(self):
        notice = make_notice(exp=int((timezone.now() + timedelta(days=30)).timestamp()))
        sig = sign_seat_notice(PRIVATE, notice)
        stored = ent.store_seat_overage_notice(notice, sig)
        self.assertIsNotNone(stored)
        cached = ent.get_cached_seat_overage_notice()
        self.assertIsNotNone(cached)
        row = SeatOverageNotice.load()
        self.assertLessEqual(row.expires_at - row.cached_at, timedelta(hours=72))

    def test_expired_notice_not_replayed_offline(self):
        notice = make_notice(exp=int((timezone.now() - timedelta(hours=1)).timestamp()))
        sig = sign_seat_notice(PRIVATE, notice)
        ent.store_seat_overage_notice(notice, sig)
        self.assertIsNone(ent.get_cached_seat_overage_notice())

    def test_seat_key_separate_from_license_key(self):
        # With a seat key configured, a notice signed by the LICENSE
        # keypair must NOT verify (no license-key fallback); one signed
        # by the seat keypair must.
        notice = make_notice()
        license_sig = sign_seat_notice(PRIVATE, notice)
        seat_sig = sign_seat_notice(OTHER_PRIVATE, notice)
        with override_settings(
            LICENSE_PUBLIC_KEY=PUB_PEM,
            SEAT_OVERAGE_PUBLIC_KEY=OTHER_PUB_PEM,
            SEAT_NOTICE_PUBLIC_KEY=OTHER_PUB_PEM,
        ):
            self.assertIsNone(ent.verify_seat_overage_notice(notice, license_sig))
            self.assertIsNotNone(ent.verify_seat_overage_notice(notice, seat_sig))

    def test_seat_alias_only_override_uses_alias(self):
        notice = make_notice()
        seat_sig = sign_seat_notice(OTHER_PRIVATE, notice)
        # Restore the primary to its boot baseline so only the alias is
        # an explicit runtime configuration (alias must not be shadowed).
        with override_settings(
            SEAT_OVERAGE_PUBLIC_KEY=ent._IMPORT_SEAT_OVERAGE,
            SEAT_NOTICE_PUBLIC_KEY=OTHER_PUB_PEM,
        ):
            self.assertIsNotNone(ent.verify_seat_overage_notice(notice, seat_sig))

    def test_seat_primary_wins_over_alias_when_both_set(self):
        notice = make_notice()
        primary_sig = sign_seat_notice(PRIVATE, notice)
        alias_sig = sign_seat_notice(OTHER_PRIVATE, notice)
        with override_settings(
            SEAT_OVERAGE_PUBLIC_KEY=PUB_PEM,
            SEAT_NOTICE_PUBLIC_KEY=OTHER_PUB_PEM,
        ):
            self.assertIsNotNone(ent.verify_seat_overage_notice(notice, primary_sig))
            self.assertIsNone(ent.verify_seat_overage_notice(notice, alias_sig))

    def test_explicit_empty_seat_key_is_missing_not_licence_fallback(self):
        # Simulate a boot where a seat key WAS configured (baselines),
        # then both seat settings are explicitly emptied at runtime.
        from unittest import mock

        notice = make_notice()
        sig = sign_seat_notice(PRIVATE, notice)
        with (
            mock.patch.object(ent, "_IMPORT_SEAT_OVERAGE", PUB_PEM),
            mock.patch.object(ent, "_IMPORT_SEAT_NOTICE", PUB_PEM),
            override_settings(SEAT_OVERAGE_PUBLIC_KEY="", SEAT_NOTICE_PUBLIC_KEY=""),
        ):
            self.assertEqual(ent._seat_public_key_setting(), "")
            self.assertIsNone(ent.verify_seat_overage_notice(notice, sig))

    def test_fresh_process_env_seat_key_boot(self):
        # Regression (P1-1): both keys set in the environment BEFORE
        # django.setup() — the seat key must be used verbatim.
        import os
        import subprocess
        import sys

        script = """
import base64
import json
import os
import time

import django
from cryptography.hazmat.primitives import serialization

django.setup()
from django.conf import settings  # noqa: E402

from ops import entitlement as ent  # noqa: E402

now = int(time.time())
notice = {
    'v': 1,
    'lic_id': 'lic_test_1',
    'deployment_id': ent.get_deployment_id(),
    'active': 3,
    'allowed': 1,
    'over_cap': True,
    'iat': now - 10,
    'exp': now + 3600,
}
canon = json.dumps(notice, sort_keys=True, separators=(',', ':')).encode()


def sign(pem):
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    return base64.urlsafe_b64encode(key.sign(canon)).decode().rstrip('=')


print('SETTING_IS_SEAT', settings.SEAT_OVERAGE_PUBLIC_KEY == os.environ['SEAT_OVERAGE_PUBLIC_KEY'].strip())
print('RESOLVED_IS_SEAT', ent._seat_public_key_setting() == os.environ['SEAT_OVERAGE_PUBLIC_KEY'].strip())
print('SEAT_OK', ent.verify_seat_overage_notice(notice, sign(os.environ['SEAT_TEST_PRIV'])) is not None)
print('LIC_OK', ent.verify_seat_overage_notice(notice, sign(os.environ['LICENSE_TEST_PRIV'])) is not None)
"""
        env = {
            **os.environ,
            "DJANGO_DEBUG": "true",
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "LICENSE_KEY": "",
            "LICENSE_PUBLIC_KEY": PUB_PEM,
            "SEAT_OVERAGE_PUBLIC_KEY": OTHER_PUB_PEM,
            "SEAT_NOTICE_PUBLIC_KEY": OTHER_PUB_PEM,
            "SEAT_TEST_PRIV": OTHER_PRIV_PEM,
            "LICENSE_TEST_PRIV": PRIV_PEM,
        }
        out = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(Path(__file__).resolve().parent.parent),
            timeout=180,
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertIn("SETTING_IS_SEAT True", out.stdout)
        self.assertIn("RESOLVED_IS_SEAT True", out.stdout)
        self.assertIn("SEAT_OK True", out.stdout)
        self.assertIn("LIC_OK False", out.stdout)

    def test_deployment_mismatch_rejected_on_store(self):
        notice = make_notice(deployment_id="a" * 64)
        sig = sign_seat_notice(PRIVATE, notice)
        self.assertIsNone(ent.store_seat_overage_notice(notice, sig))


class SnapshotTests(TestCase):
    def setUp(self):
        DeploymentIdentity.load()

    def test_snapshot_signature_verifies_and_no_private_key_leaks(self):
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            snapshot = ent.build_compliance_snapshot()
        self.assertEqual(snapshot["format"], "cartwright-compliance-snapshot-v1")
        self.assertIn("BEGIN PUBLIC KEY", snapshot["public_key"])
        self.assertNotIn("PRIVATE KEY", json.dumps(snapshot))
        trusted = snapshot["public_key"]
        self.assertFalse(ent.verify_compliance_snapshot(snapshot))
        self.assertTrue(ent.verify_compliance_snapshot(snapshot, trusted))
        tampered = json.loads(json.dumps(snapshot))
        tampered["payload"]["metrics"]["gmv_exact_reported"] += 1
        self.assertFalse(ent.verify_compliance_snapshot(tampered, trusted))

    def test_snapshot_view_requires_reports_read(self):
        staff = User.objects.create_user("snap-staff", is_staff=True)
        staff.groups.add(Group.objects.get_or_create(name="admin")[0])
        self.assertEqual(
            self.client.get("/admin/compliance-snapshot/").status_code, 302
        )
        self.client.force_login(staff)
        response = self.client.get("/admin/compliance-snapshot/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(
            ent.verify_compliance_snapshot(data, public_key=data["public_key"])
        )

    def test_snapshot_admin_action_http_post_bypasses_singleton_redirect(self):
        from ops.models import SiteSettings

        SiteSettings.load()
        staff = User.objects.create_user("snap-http-staff", is_staff=True)
        staff.groups.add(Group.objects.get_or_create(name="admin")[0])
        self.client.force_login(staff)
        # Normal changelist GET still redirects to the singleton form.
        response = self.client.get("/admin/ops/sitesettings/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/ops/sitesettings/1/change/", response.url)
        # POST action reaches the action handler (not the redirect).
        response = self.client.post(
            "/admin/ops/sitesettings/",
            {"action": "download_compliance_snapshot", "_selected_action": ["1"]},
        )
        self.assertEqual(response.status_code, 200, response.content[:500])
        snapshot = response.json()
        self.assertEqual(snapshot["format"], "cartwright-compliance-snapshot-v1")
        self.assertTrue(
            ent.verify_compliance_snapshot(snapshot, public_key=snapshot["public_key"])
        )
        self.assertNotIn("PRIVATE KEY", response.content.decode())
        self.assertNotIn("snap-http-staff", response.content.decode())

    def test_snapshot_admin_action(self):
        from ops.admin import SiteSettingsAdmin
        from ops.models import SiteSettings

        staff = User.objects.create_user("snap-admin", is_staff=True)
        request = RequestFactory().get("/admin/ops/sitesettings/")
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)
        model_admin = SiteSettingsAdmin(SiteSettings, admin.site)
        self.assertNotIn("export_compliance_snapshot", model_admin.actions)
        self.assertIn("download_compliance_snapshot", model_admin.actions)
        response = model_admin.download_compliance_snapshot(
            request, SiteSettings.objects.all()
        )
        self.assertEqual(response.status_code, 200)
        snapshot = json.loads(response.content)
        self.assertTrue(
            ent.verify_compliance_snapshot(snapshot, public_key=snapshot["public_key"])
        )


def make_staff_user(username):
    user = User.objects.create_user(username, is_staff=True)
    user.groups.add(Group.objects.get_or_create(name="admin")[0])
    return user


def expire_breach_grace():
    """Backdate every recorded breach so the 14-day grace is over."""
    from ops.models import DeploymentIdentity

    identity = DeploymentIdentity.load()
    past = (timezone.now() - timedelta(days=30)).isoformat()
    identity.breach_first_seen = dict.fromkeys(identity.breach_first_seen or {}, past)
    identity.save(update_fields=["breach_first_seen", "updated_at"])


def admin_request(user):
    request = RequestFactory().get("/admin/")
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


class GatingTests(OrderFactoryMixin, LicenseOverrideMixin, TestCase):
    """Breach via a tiny paid token: 2 paid orders over a 1-order cap."""

    def setUp(self):
        self.buyer = User.objects.create_user("gate-buyer")
        self.staff = make_staff_user("gate-staff")
        NodeHeartbeat.objects.all().delete()
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 1,
                "max_deployments": 1,
                "max_order_gmv": None,
            }
        )
        self.use_license(token)
        self.make_order("10.00", status="delivered")
        self.make_order("10.00", status="delivered")
        self.assertEqual(
            get_monthly_kpi_summary().entitlement.status, "BREACH_FREE_CAP"
        )
        expire_breach_grace()

    def test_admin_still_logs_in_and_dashboard_loads(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/admin/").status_code, 200)
        response = self.client.get("/admin/dashboard/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "lic_test_1")

    def test_dashboard_long_date_range_blocked_402(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/admin/dashboard/?days=30").status_code, 402)
        self.assertEqual(self.client.get("/admin/dashboard/?days=7").status_code, 200)
        self.assertEqual(
            self.client.get(
                "/admin/dashboard/?start=2026-01-01&end=2026-01-20"
            ).status_code,
            402,
        )

    def test_dashboard_explicit_range_drives_the_series(self):
        self.client.force_login(self.staff)
        with override_settings(DASHBOARD_SALES_WINDOW_DAYS=30):
            response = self.client.get(
                "/admin/dashboard/?start=2026-11-01&end=2026-11-07"
            )
        self.assertEqual(response.status_code, 200)
        series = response.context["sales_series"]
        self.assertEqual(len(series), 7)
        self.assertEqual(series[0]["date"], date(2026, 11, 1))
        self.assertEqual(series[-1]["date"], date(2026, 11, 7))
        self.assertContains(response, "2026-11-01 to 2026-11-07")
        # The trailing-window default is unchanged without an explicit range.
        response = self.client.get("/admin/dashboard/")
        self.assertEqual(len(response.context["sales_series"]), 7)

    def test_dashboard_eight_day_range_blocked_without_exports(self):
        # PR332: the chart includes BOTH endpoints, so Nov 1..Nov 8 is eight
        # days; ?days=7 must not shrink what the explicit range renders.
        self.client.force_login(self.staff)
        response = self.client.get(
            "/admin/dashboard/?days=7&start=2026-11-01&end=2026-11-08"
        )
        self.assertEqual(response.status_code, 402)

    def test_dashboard_days_clamped_to_window_setting(self):
        # PR332 owner ruling: a staff-supplied ?days never exceeds the
        # configured sales window, even with the exports bit set.
        self.client.force_login(self.staff)
        with override_settings(LICENSE_KEY="", DASHBOARD_SALES_WINDOW_DAYS=7):
            response = self.client.get("/admin/dashboard/?days=1000")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["sales_series"]), 7)

    def test_dashboard_explicit_range_clamped_to_window_setting(self):
        self.client.force_login(self.staff)
        with override_settings(LICENSE_KEY="", DASHBOARD_SALES_WINDOW_DAYS=7):
            response = self.client.get(
                "/admin/dashboard/?start=2026-11-01&end=2026-11-20"
            )
        self.assertEqual(response.status_code, 200)
        series = response.context["sales_series"]
        self.assertEqual(len(series), 7)
        self.assertEqual(series[-1]["date"], date(2026, 11, 20))

    def test_FH1kR_default_and_explicit_windows_agree(self):
        # delta3 P2: the bare dashboard hard-coded 7 days while ?days=7 is
        # clamped to DASHBOARD_SALES_WINDOW_DAYS - inconsistent when the
        # setting is smaller than 7.
        self.client.force_login(self.staff)
        with override_settings(DASHBOARD_SALES_WINDOW_DAYS=3):
            default = self.client.get("/admin/dashboard/")
            explicit = self.client.get("/admin/dashboard/?days=3")
        self.assertEqual(len(default.context["sales_series"]), 3)
        self.assertEqual(len(explicit.context["sales_series"]), 3)

    def test_dashboard_exports_holder_gets_the_full_explicit_range(self):
        self.client.force_login(self.staff)
        with override_settings(LICENSE_KEY=""):
            response = self.client.get(
                "/admin/dashboard/?start=2026-11-01&end=2026-11-20"
            )
        self.assertEqual(response.status_code, 200)
        series = response.context["sales_series"]
        self.assertEqual(len(series), 20)
        self.assertEqual(series[0]["date"], date(2026, 11, 1))
        self.assertEqual(series[-1]["date"], date(2026, 11, 20))

    def test_FH1hU_no_negative_skipped_count_after_throttled_action(self):
        # delta3 P2: the throttle narrows the action queryset, so a post-write
        # queryset.count() can be smaller than the rows the action changed and
        # the flash message renders "-1 order(s) skipped".
        targets = [self.make_order("10.00", status="pending") for _ in range(2)]
        self.client.force_login(self.staff)
        response = self.client.post(
            "/admin/orders/order/",
            {
                "action": "cancel_pending",
                "_selected_action": [str(order.pk) for order in targets],
                "confirm": "yes",
                "confirmation_note": "delta3",
            },
            follow=True,
        )
        self.assertNotIn("-1 order(s) skipped", response.content.decode())

    def test_FH1hU_no_negative_skipped_count_after_throttled_status_update(self):
        target = self.make_order("10.00", status="pending")
        self.client.force_login(self.staff)
        response = self.client.post(
            "/admin/orders/order/",
            {
                "action": "mark_confirmed",
                "_selected_action": [str(target.pk)],
            },
            follow=True,
        )
        self.assertNotIn("-1 order(s) skipped", response.content.decode())

    def test_orders_export_402_under_breach(self):
        from orders.admin import OrderAdmin

        model_admin = OrderAdmin(Order, admin.site)
        response = model_admin.export_csv(
            admin_request(self.staff), Order.objects.all()
        )
        self.assertEqual(response.status_code, 402)

    def test_products_export_402_under_breach(self):
        from products.admin import ProductAdmin

        product = Product.objects.create(
            name="Gate Rose",
            price=Decimal("10.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        model_admin = ProductAdmin(Product, admin.site)
        response = model_admin.export_csv(
            admin_request(self.staff), Product.objects.all()
        )
        self.assertEqual(response.status_code, 402)
        self.assertIsNotNone(product.pk)

    def test_bulk_order_status_throttled_to_one(self):
        from orders.admin import OrderAdmin

        targets = [self.make_order("5.00", status="pending") for _ in range(3)]
        model_admin = OrderAdmin(Order, admin.site)
        model_admin.mark_confirmed(
            admin_request(self.staff),
            Order.objects.filter(pk__in=[t.pk for t in targets]),
        )
        confirmed = Order.objects.filter(
            pk__in=[t.pk for t in targets], status="confirmed"
        ).count()
        self.assertEqual(confirmed, 1)

    def test_bulk_product_delist_throttled_to_one(self):
        from products.admin import ProductAdmin

        products = [
            Product.objects.create(
                name=f"Gate Product {i}",
                price=Decimal("10.00"),
                size=50,
                stock=1,
                category="Floral",
                is_active=True,
            )
            for i in range(3)
        ]
        model_admin = ProductAdmin(Product, admin.site)
        model_admin.delist_products(
            admin_request(self.staff),
            Product.objects.filter(pk__in=[p.pk for p in products]),
        )
        remaining_active = Product.objects.filter(
            pk__in=[p.pk for p in products], is_active=True
        ).count()
        self.assertEqual(remaining_active, 2)

    def test_bulk_product_delete_throttled_to_one(self):
        from products.admin import ProductAdmin

        products = [
            Product.objects.create(
                name=f"Delete Gate {i}",
                price=Decimal("10.00"),
                size=50,
                stock=1,
                category="Floral",
            )
            for i in range(3)
        ]
        model_admin = ProductAdmin(Product, admin.site)
        model_admin.delete_queryset(
            admin_request(self.staff),
            Product.objects.filter(pk__in=[p.pk for p in products]),
        )
        remaining = Product.objects.filter(pk__in=[p.pk for p in products]).count()
        self.assertEqual(remaining, 2)

    def test_locked_profile_edit_saves_and_keeps_roles(self):
        target = make_staff_user("lock-target")
        target.groups.add(Group.objects.get_or_create(name="support")[0])
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/admin/auth/user/{target.pk}/change/",
            {
                "username": target.username,
                "first_name": "Renamed",
                "last_name": "Under Lock",
                "email": "lock@example.com",
                "is_active": "on",
                "_save": "Save",
                "confirm": "yes",
                "staff_roles": [str(Group.objects.get_or_create(name="support")[0].pk)],
                "date_joined_0": "2026-01-01",
                "date_joined_1": "00:00:00",
            },
        )
        self.assertEqual(response.status_code, 302, response.content[:4000])
        target.refresh_from_db()
        self.assertEqual(target.first_name, "Renamed")
        self.assertTrue(target.groups.filter(name="support").exists())

    def test_new_enrollment_paused_but_role_change_allowed(self):
        from accounts.admin import StoreUserAdmin

        model_admin = StoreUserAdmin(User, admin.site)
        # Only NEW enrollment is paused; existing RBAC stays available.
        self.assertFalse(model_admin.has_add_permission(admin_request(self.staff)))
        target = make_staff_user("gate-target")
        support_group = Group.objects.get_or_create(name="support")[0]
        form = SimpleNamespace(cleaned_data={"staff_roles": {support_group}})
        model_admin.save_model(admin_request(self.staff), target, form, change=True)
        self.assertTrue(target.groups.filter(name="support").exists())

    def test_user_may_assign_role_ignores_entitlement_context(self):
        # RBAC is never entitlement-gated: the context is accepted and ignored.
        ctx = get_monthly_kpi_summary()
        self.assertTrue(
            user_may_assign_role(
                self.staff, "admin", entitlement_context=ctx.entitlement
            )
        )
        with override_settings(LICENSE_KEY=""):
            compliant = get_monthly_kpi_summary()
        self.assertTrue(
            user_may_assign_role(
                self.staff, "admin", entitlement_context=compliant.entitlement
            )
        )

    def test_onboarding_shows_lock(self):
        self.client.force_login(self.staff)
        response = self.client.get("/admin/onboarding/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "New staff enrollment is paused")

    def test_new_enrollment_pause_also_blocks_customer_promotion(self):
        from django.core.exceptions import PermissionDenied

        from accounts.admin import StoreUserAdmin

        model_admin = StoreUserAdmin(User, admin.site)
        customer = User.objects.create_user("gate-promote")
        customer.is_staff = True
        form = SimpleNamespace(cleaned_data={})
        with self.assertRaises(PermissionDenied):
            model_admin.save_model(
                admin_request(self.staff), customer, form, change=True
            )
        customer.refresh_from_db()
        self.assertFalse(customer.is_staff)
        # A compliant licence allows the same promotion.
        customer.is_staff = True
        with override_settings(LICENSE_KEY=""):
            model_admin.save_model(
                admin_request(self.staff), customer, form, change=True
            )
        customer.refresh_from_db()
        self.assertTrue(customer.is_staff)

    def test_staff_bulk_delete_is_not_entitlement_throttled(self):
        from accounts.admin import StoreUserAdmin

        model_admin = StoreUserAdmin(User, admin.site)
        first = make_staff_user("gate-del-1")
        second = make_staff_user("gate-del-2")
        seen = {}

        def probe(admin_self, request, queryset):
            seen["pks"] = set(queryset.values_list("pk", flat=True))

        action = model_admin._entitlement_guard(
            SimpleNamespace(name="delete_selected", func=probe)
        )
        action(
            model_admin,
            admin_request(self.staff),
            User.objects.filter(pk__in=[first.pk, second.pk]),
        )
        self.assertEqual(seen["pks"], {first.pk, second.pk})


class IntegrityTests(TestCase):
    def setUp(self):
        identity = DeploymentIdentity.load()
        identity.integrity_failed = False
        identity.integrity_reason = ""
        identity.save(
            update_fields=["integrity_failed", "integrity_reason", "updated_at"]
        )

    def test_missing_endpoint_raises_marks_and_clears_bits(self):
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            with self.assertRaises(ent.ComplianceIntegrityError):
                get_monthly_kpi_summary()
            identity = DeploymentIdentity.load()
            self.assertTrue(identity.integrity_failed)
            internal = ent.build_monthly_kpi_context(_assert_integrity=False)
            self.assertEqual(internal.entitlement.featureMask, ent.DEGRADED_MASK)

    def test_missing_endpoint_single_override_raises(self):
        with override_settings(TELEMETRY_ENDPOINT_URL=""):
            with self.assertRaises(ent.ComplianceIntegrityError):
                get_monthly_kpi_summary()

    def test_missing_public_key_raises(self):
        with override_settings(LICENSE_PUBLIC_KEY=""):
            with self.assertRaises(ent.ComplianceIntegrityError):
                get_monthly_kpi_summary()

    def test_missing_beat_schedule_raises(self):
        with override_settings(CELERY_BEAT_EXTRA_SCHEDULE={}):
            with self.assertRaises(ent.ComplianceIntegrityError):
                get_monthly_kpi_summary()

    def test_integrity_failure_degrades_dashboard_and_fails_exports_closed(self):
        # Direct KPI helper still raises; the dashboard renders an alarm
        # (no 500) and exports fail closed with 402.
        staff = make_staff_user("int-staff")
        self.client.force_login(staff)
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            response = self.client.get("/admin/dashboard/")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Compliance integrity alarm")
            from orders.admin import OrderAdmin

            model_admin = OrderAdmin(Order, admin.site)
            response = model_admin.export_csv(admin_request(staff), Order.objects.all())
            self.assertEqual(response.status_code, 402)

    def test_integrity_heals_when_wiring_restored(self):
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            with self.assertRaises(ent.ComplianceIntegrityError):
                get_monthly_kpi_summary()
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.featureMask, 0x1F)
        self.assertFalse(DeploymentIdentity.load().integrity_failed)


class CheckoutUntouchedTests(ApiTestCase, LicenseOverrideMixin):
    def test_checkout_still_creates_order_under_breach(self):
        self.buyer = self.make_user("checkout-buyer")
        self.api_login("checkout-buyer")
        product = self.make_product(name="Breach Rose", price="500.00", stock=10)
        self.seed_session_cart([(product, 1)])
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 1,
                "max_deployments": 1,
                "max_order_gmv": None,
            }
        )
        with override_settings(
            LICENSE_KEY=token,
            LICENSE_PUBLIC_KEY=PUB_PEM,
            SEAT_OVERAGE_PUBLIC_KEY=PUB_PEM,
        ):
            for _ in range(2):
                Order.objects.create(
                    user=self.buyer,
                    full_name="B",
                    phone="1",
                    address="a",
                    city="c",
                    state="s",
                    pincode="1",
                    status="delivered",
                    total_amount=Decimal("10.00"),
                )
            self.assertEqual(
                get_monthly_kpi_summary().entitlement.status, "BREACH_FREE_CAP"
            )
            expire_breach_grace()
            self.assertEqual(
                get_monthly_kpi_summary().entitlement.featureMask, ent.DEGRADED_MASK
            )
            response = self.checkout()
        self.assertEqual(response.status_code, 201, response.data)

    def test_money_modules_do_not_import_entitlement_guard(self):
        # Money paths are never gated: checkout, payment capture, refund
        # request/issuance/execution, returns, recorded and held refunds.
        backend_root = Path(__file__).resolve().parent.parent
        money_modules = (
            "orders/views/checkout.py",
            "orders/views/payment.py",
            "orders/views/refund.py",
            "orders/returns.py",
            "orders/refunds.py",
            "orders/recorded_refunds.py",
            "orders/held_auto_refund.py",
        )
        for relative in money_modules:
            source = (backend_root / relative).read_text(encoding="utf-8")
            for forbidden in (
                "entitlement",
                "get_monthly_kpi_summary",
                "ComplianceIntegrityError",
                "feature_allowed",
                "require_feature",
            ):
                self.assertNotIn(forbidden, source, f"{relative} imports {forbidden}")

    def test_checkout_boots_and_posts_with_feature_constant_deleted(self):
        # Boot-safety: deleting FEATURE_EXPORTS/feature_allowed from the
        # entitlement module must not crash urls/admin/checkout.
        saved = {}
        for name in ("FEATURE_EXPORTS", "feature_allowed"):
            saved[name] = getattr(ent, name)
            delattr(ent, name)
        self.addCleanup(lambda: [setattr(ent, k, v) for k, v in saved.items()])
        self.buyer = self.make_user("boot-buyer")
        self.api_login("boot-buyer")
        product = self.make_product(name="Boot Rose", price="500.00", stock=10)
        self.seed_session_cart([(product, 1)])
        response = self.checkout()
        self.assertEqual(response.status_code, 201, response.data)


class MoneyPathMatrixTests(OrderFactoryMixin, ApiTestCase, LicenseOverrideMixin):
    """Owner constraint (PR332): the entitlement gate is UX/admin-only.

    Checkout, cart, payment webhooks, returns and refund decisions stay fully
    operational in EVERY licence state: valid, expired-in-grace, expired,
    integrity-failed and missing. A cleared feature mask may slow the admin,
    never the money.
    """

    WEBHOOK_SECRET = "whsec_matrix_secret"

    def setUp(self):
        super().setUp()
        self.buyer = self.make_user("matrix-buyer")

    def _states(self):
        now = timezone.now()
        return {
            "valid": {"LICENSE_KEY": mint_token(), "LICENSE_PUBLIC_KEY": PUB_PEM},
            "grace": {
                "LICENSE_KEY": mint_token(
                    iat=int((now - timedelta(days=2)).timestamp()),
                    exp=int((now - timedelta(days=1)).timestamp()),
                ),
                "LICENSE_PUBLIC_KEY": PUB_PEM,
            },
            "expired": {
                "LICENSE_KEY": mint_token(
                    iat=int((now - timedelta(days=30)).timestamp()),
                    exp=int((now - timedelta(days=20)).timestamp()),
                ),
                "LICENSE_PUBLIC_KEY": PUB_PEM,
            },
            "missing": {"LICENSE_KEY": ""},
            # Wiring removed: the admin context degrades to integrity_failed.
            "integrity": {
                "TELEMETRY_ENDPOINT_URL": "",
                "TELEMETRY_URL": "",
            },
        }

    def _cart_checkout_and_return(self, state):
        buyer = self.make_user(f"m-buyer-{state}")
        self.api_login(buyer.username)
        product = self.make_product(
            name=f"Matrix Rose {state}", price="500.00", stock=10
        )
        self.seed_session_cart([(product, 1)])
        response = self.checkout()
        self.assertEqual(response.status_code, 201, response.data)
        # A delivered order is the returnable one; the return request is filed
        # by the same buyer session that checked out.
        delivered = Order.objects.create(
            user=buyer,
            order_number=f"RET-M-{state}",
            full_name="Matrix Buyer",
            phone="9876500000",
            address="1 Return Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal("500.00"),
            payment_status="captured",
            fulfilment_status="fulfilled",
        )
        return_response = self.client.post(
            "/api/v1/store/orders/returns/",
            {
                "order_number": delivered.order_number,
                "reason_code": "damaged",
                "reason_note": "The seal was already broken.",
            },
            format="json",
        )
        self.assertEqual(return_response.status_code, 201, return_response.data)

    def _webhook_capture(self, state):
        from cart.models import Cart, CartItem
        from orders.models import OrderItem

        product = self.make_product(
            name=f"Matrix Webhook {state}", price="500.00", stock=10
        )
        order = Order.objects.create(
            user=self.buyer,
            full_name="Matrix Buyer",
            phone="9876500000",
            address="9 Gateway Road",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
            razorpay_order_id=f"order_M_{state.upper()}",
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        cart = Cart.objects.create(session_id=f"m-session-{state}")
        CartItem.objects.create(cart=cart, product=product, quantity=2)
        cart.order = order
        cart.save(update_fields=["order"])
        body = {
            "entity": "event",
            "account_id": "acc_TEST",
            "event": "payment.captured",
            "contains": ["payment"],
            "payload": {
                "payment": {
                    "entity": {
                        "entity": "payment",
                        "id": f"pay_M_{state.upper()}",
                        "amount": 100000,
                        "currency": "INR",
                        "order_id": order.razorpay_order_id,
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }
        payload = json.dumps(body).encode("utf-8")
        signature = hmac.new(
            self.WEBHOOK_SECRET.encode("utf-8"), payload, hashlib.sha256
        ).hexdigest()
        with override_settings(RAZORPAY_WEBHOOK_SECRET=self.WEBHOOK_SECRET):
            response = self.client.post(
                "/api/v1/webhooks/razorpay/",
                data=payload,
                content_type="application/json",
                HTTP_X_RAZORPAY_EVENT_ID=f"evt_M_{state.upper()}",
                HTTP_X_RAZORPAY_SIGNATURE=signature,
            )
        self.assertEqual(response.status_code, 200, response.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        cart.refresh_from_db()
        self.assertEqual(cart.items.count(), 0)

    def _refund_request(self, state):
        buyer = self.make_user(f"rf-matrix-{state}")
        self.api_login(buyer.username)
        order = Order.objects.create(
            user=buyer,
            full_name="Matrix Buyer",
            phone="9876500000",
            address="1 Refund Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="delivered",
            total_amount=Decimal("50.00"),
            payment_status="captured",
        )
        response = self.client.post(
            f"/api/v1/store/orders/{order.pk}/refund-request/",
            {"reason": "matrix refund ask"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)

    def _refund_decision(self, state):
        from orders.admin import RefundRequestAdmin

        order = self.make_order("20.00")
        request_row = RefundRequest.objects.create(
            order=order, requester=self.buyer, reason="matrix"
        )
        staff = self.make_staff(f"m-staff-{state}")
        request = RequestFactory().post(
            "/admin/orders/refundrequest/", {"confirmation_note": "matrix"}
        )
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)
        RefundRequestAdmin(RefundRequest, admin.site).reject_requests(
            request, RefundRequest.objects.filter(pk=request_row.pk)
        )
        request_row.refresh_from_db()
        self.assertEqual(request_row.status, RefundRequest.Status.REJECTED)

    def test_money_paths_run_in_every_license_state(self):
        for state, overrides in self._states().items():
            with self.subTest(state=state), override_settings(**overrides):
                self._cart_checkout_and_return(state)
                self._webhook_capture(state)
                self._refund_request(state)
                self._refund_decision(state)

    def test_rbac_stays_available_in_every_license_state(self):
        from accounts.admin import StoreUserAdmin
        from common.permissions import (
            entitlement_allows_capability,
            user_may_assign_role,
        )

        staff = self.make_staff("rbac-matrix-staff")
        target = self.make_staff("rbac-matrix-target")
        model_admin = StoreUserAdmin(User, admin.site)
        for state, overrides in self._states().items():
            with self.subTest(state=state), override_settings(**overrides):
                entitlement = ent.build_monthly_kpi_context_safe().entitlement
                for capability in ("staff.manage", "platform.configure"):
                    self.assertTrue(
                        entitlement_allows_capability(capability, entitlement),
                        f"{capability} gated in {state}",
                    )
                self.assertTrue(
                    user_may_assign_role(
                        staff, "admin", entitlement_context=entitlement
                    )
                )
                self.assertTrue(
                    model_admin.has_delete_permission(admin_request(staff), target)
                )


class AuditSeatAndTelemetryTests(OrderFactoryMixin, LicenseOverrideMixin, TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user("audit-buyer")
        TelemetryOutbox.objects.all().delete()
        SeatOverageNotice.objects.all().delete()
        NodeHeartbeat.objects.all().delete()

    def test_unlimited_deployments_never_seat_breach(self):
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 10**6,
                "max_deployments": None,
                "max_order_gmv": None,
            }
        )
        self.use_license(token)
        notice = make_notice(active=99, allowed=1, over_cap=True)
        self.assertIsNotNone(
            ent.store_seat_overage_notice(notice, sign_seat_notice(PRIVATE, notice))
        )
        ctx = get_monthly_kpi_summary()
        self.assertEqual(ctx.entitlement.status, "COMPLIANT")
        self.assertNotIn("MULTI_DEPLOYMENT", ctx.entitlement.breachReasons)

    def test_seat_strict_shapes(self):
        self.use_license(mint_token())
        base = make_notice()

        def signed(**kw):
            notice = {**base, **kw}
            return notice, sign_seat_notice(PRIVATE, notice)

        for kw in (
            {"v": True},
            {"v": "1"},
            {"active": "3"},
            {"active": True},
            {"allowed": 1.5},
            {"iat": base["exp"] + 10},  # exp <= iat
            {
                "iat": int(timezone.now().timestamp()) + 3600,
                "exp": int(timezone.now().timestamp()) + 7200,
            },
            {"extra": 1},
        ):
            notice, sig = signed(**kw)
            self.assertIsNone(ent.verify_seat_overage_notice(notice, sig), kw)

    def test_wrong_lic_and_expired_store_never_overwrite_cache(self):
        self.use_license(mint_token())
        good = make_notice(active=2)
        self.assertIsNotNone(
            ent.store_seat_overage_notice(good, sign_seat_notice(PRIVATE, good))
        )
        wrong = make_notice(lic_id="lic_other")
        self.assertIsNone(
            ent.store_seat_overage_notice(wrong, sign_seat_notice(PRIVATE, wrong))
        )
        expired = make_notice(
            iat=int(timezone.now().timestamp()) - 7200,
            exp=int(timezone.now().timestamp()) - 3600,
        )
        self.assertIsNone(
            ent.store_seat_overage_notice(expired, sign_seat_notice(PRIVATE, expired))
        )
        cached = ent.get_cached_seat_overage_notice()
        self.assertEqual(cached["active"], 2)
        self.assertEqual(cached["lic_id"], "lic_test_1")

    def test_envelope_level_sig_rejected_nested_accepted(self):
        self.use_license(mint_token())
        notice = make_notice()
        sig = sign_seat_notice(PRIVATE, notice)
        self.assertFalse(
            ent.process_telemetry_response(
                {"ack": True, "seat_overage": notice, "sig": sig}
            )
        )
        self.assertTrue(
            ent.process_telemetry_response(
                {"ack": True, "seat_overage": {**notice, "sig": sig}}
            )
        )

    def test_poster_ack_semantics_and_settings_timeout(self):
        seen = {}

        def make_poster(response):
            def poster(url, payload, timeout=None):
                seen["timeout"] = timeout
                return response

            return poster

        for response, label in (
            (FakeResponse(200, {"ack": False}), "ack false"),
            (FakeResponse(200, {}), "no ack"),
            (FakeResponse(200, "plain"), "non-json-bool"),
            (FakeResponse(500, True), "http 500"),
            (FakeResponse(None, True), "bad status"),
        ):
            row = ent.enqueue_telemetry(payload={"schema_v": 1})
            with override_settings(TELEMETRY_TIMEOUT_SECONDS=7):
                sent = ent.flush_telemetry_outbox(poster=make_poster(response))
            self.assertEqual(sent, 0, label)
            self.assertEqual(seen["timeout"], 7.0, label)
            row.refresh_from_db()
            self.assertEqual(row.status, TelemetryOutbox.Status.PENDING, label)
            row.delete()
        row = ent.enqueue_telemetry(payload={"schema_v": 1})
        sent = ent.flush_telemetry_outbox(poster=make_poster(FakeResponse(200, True)))
        self.assertEqual(sent, 1)
        row.refresh_from_db()
        self.assertEqual(row.status, TelemetryOutbox.Status.SENT)

    def test_outbox_dedupe_updates_one_row(self):
        payload1 = {"deployment_id": "a" * 64, "period": "2026-12", "v": 1}
        payload2 = {"deployment_id": "a" * 64, "period": "2026-12", "v": 2}
        row1 = ent.enqueue_telemetry(payload=payload1)
        row1.attempts = 3
        row1.save(update_fields=["attempts"])
        row2 = ent.enqueue_telemetry(payload=payload2)
        self.assertEqual(row1.pk, row2.pk)
        self.assertEqual(
            TelemetryOutbox.objects.filter(
                deployment_id="a" * 64, period="2026-12"
            ).count(),
            1,
        )
        row2.refresh_from_db()
        self.assertEqual(row2.payload["v"], 2)
        self.assertEqual(row2.attempts, 0)
        self.assertEqual(row2.status, TelemetryOutbox.Status.PENDING)

    def test_outbox_purge_old_terminal_rows_only(self):
        old_sent = TelemetryOutbox.objects.create(
            payload={}, status=TelemetryOutbox.Status.SENT
        )
        TelemetryOutbox.objects.filter(pk=old_sent.pk).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        fresh_sent = TelemetryOutbox.objects.create(
            payload={}, status=TelemetryOutbox.Status.SENT
        )
        old_pending = TelemetryOutbox.objects.create(
            payload={}, status=TelemetryOutbox.Status.PENDING
        )
        TelemetryOutbox.objects.filter(pk=old_pending.pk).update(
            created_at=timezone.now() - timedelta(days=40)
        )
        deleted = ent.purge_telemetry_outbox()
        self.assertEqual(deleted, 1)
        self.assertFalse(TelemetryOutbox.objects.filter(pk=old_sent.pk).exists())
        self.assertTrue(TelemetryOutbox.objects.filter(pk=fresh_sent.pk).exists())
        self.assertTrue(TelemetryOutbox.objects.filter(pk=old_pending.pk).exists())

    def test_snapshot_forged_self_asserted_key_fails(self):
        payload = {"schema_v": 1, "lic_id": "free"}
        forged_sig = b64url(OTHER_PRIVATE.sign(ent.canonical_json_bytes(payload)))
        forged = {
            "payload": payload,
            "signature": forged_sig,
            "public_key": OTHER_PUB_PEM,
        }
        self.assertFalse(ent.verify_compliance_snapshot(forged))
        self.assertFalse(ent.verify_compliance_snapshot(forged, PUB_PEM))
        self.assertTrue(
            ent.verify_compliance_snapshot(forged, public_key=OTHER_PUB_PEM)
        )

    def test_insecure_telemetry_endpoint_is_refused(self):
        # #337 thread: cleartext telemetry exposes monthly sales totals and
        # lets an on-path party forge the acknowledgement. A remote http
        # endpoint is an integrity problem, and nothing is posted to it.
        with override_settings(
            TELEMETRY_ENDPOINT_URL="http://telemetry.example.test/v1",
            TELEMETRY_URL="http://telemetry.example.test/v1",
        ):
            self.assertIn(
                "telemetry endpoint is invalid or must be https",
                ent._wiring_endpoint_problems(),
            )
            posted = []

            def poster(url, payload, timeout=None):
                posted.append(url)
                return FakeResponse(200, {"ack": True})

            ok, _error, _data = ent._post_telemetry({"schema_v": 1}, poster=poster)
        self.assertFalse(ok)
        self.assertEqual(posted, [])

    def test_malformed_collector_url_is_reported_not_raised(self):
        # #337 thread: urlparse raises ValueError on an unbalanced IPv6
        # bracket; both callers must keep their contracts instead.
        malformed = "https://[::1:8443/v1/beats"
        with override_settings(
            TELEMETRY_ENDPOINT_URL=malformed, TELEMETRY_URL=malformed
        ):
            self.assertIn(
                "telemetry endpoint is invalid or must be https",
                ent._wiring_endpoint_problems(),
            )
            posted = []

            def poster(url, payload, timeout=None):
                posted.append(url)
                return FakeResponse(200, {"ack": True})

            ok, error, data = ent._post_telemetry({"schema_v": 1}, poster=poster)
        self.assertFalse(ok)
        self.assertIn("endpoint", error)
        self.assertIsNone(data)
        self.assertEqual(posted, [])

    def test_metering_failure_does_not_erase_a_wiring_integrity_verdict(self):
        # #337 thread: the retry that skips the wiring assert can still fail
        # on a missing FX rate; that config error must not restore the full
        # mask over an already-detected integrity failure.
        from ops.models import CurrencyRate

        CurrencyRate.objects.filter(currency="USD").delete()
        self.make_order("900.00", currency="USD")
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            with self.assertRaises(ent.ComplianceIntegrityError):
                ent.build_monthly_kpi_context()
            safe = ent.build_monthly_kpi_context_safe()
        self.assertTrue(safe.entitlement.integrity_failed)
        self.assertEqual(safe.entitlement.error_class, ent.ERROR_INTEGRITY)
        self.assertEqual(safe.entitlement.feature_mask, ent.DEGRADED_MASK)
        self.assertTrue(safe.entitlement.feature_mask & 0x04, "RBAC preserved")


class AuditAdminSurfaceTests(OrderFactoryMixin, LicenseOverrideMixin, TestCase):
    """P1-3/4/5/6/7: inline edits, staff delete, refund-request throttle,
    tamper-resilient admin surfaces, central guard."""

    def setUp(self):
        self.buyer = User.objects.create_user("surf-buyer")
        self.staff = make_staff_user("surf-staff")
        NodeHeartbeat.objects.all().delete()
        token = mint_token(
            limits={
                "currency": "INR",
                "max_monthly_gmv": 10**12,
                "max_monthly_orders": 1,
                "max_deployments": 1,
                "max_order_gmv": None,
            }
        )
        self.use_license(token)
        self.make_order("10.00", status="delivered")
        self.make_order("10.00", status="delivered")
        self.assertEqual(
            get_monthly_kpi_summary().entitlement.status, "BREACH_FREE_CAP"
        )
        expire_breach_grace()
        self.assertEqual(
            get_monthly_kpi_summary().entitlement.featureMask, ent.DEGRADED_MASK
        )

    def test_inline_changed_count_never_queries_before_permission_check(self):
        from django.test.utils import CaptureQueriesContext

        no_perm = User.objects.create_user("surf-no-perm", is_staff=True)
        self.client.force_login(no_perm)
        payload = {
            "_save": "Save",
            "form-TOTAL_FORMS": "5",
            "form-INITIAL_FORMS": "5",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
        }
        for index in range(5):
            order = self.make_order("1.00", status="pending")
            payload[f"form-{index}-id"] = str(order.pk)
            payload[f"form-{index}-status"] = "confirmed"
        with CaptureQueriesContext(connection) as captured:
            response = self.client.post("/admin/orders/order/", payload)
        self.assertIn(response.status_code, (302, 403))
        order_selects = [
            query["sql"]
            for query in captured.captured_queries
            if 'FROM "orders_order"' in query["sql"]
        ]
        self.assertEqual(order_selects, [])

    def test_order_inline_multi_edit_blocked_single_allowed(self):
        targets = [self.make_order("5.00", status="pending") for _ in range(3)]
        self.client.force_login(self.staff)
        payload = {
            "_save": "Save",
            "form-TOTAL_FORMS": "3",
            "form-INITIAL_FORMS": "3",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
        }
        for i, order in enumerate(targets):
            payload[f"form-{i}-id"] = str(order.pk)
            payload[f"form-{i}-order_number"] = order.order_number or ""
            payload[f"form-{i}-status"] = "confirmed"
        self.client.post("/admin/orders/order/", payload)
        for order in targets:
            order.refresh_from_db()
            self.assertEqual(order.status, "pending")
        # Single-row inline edit still works under breach.
        order = targets[0]
        payload1 = {
            "_save": "Save",
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "form-0-id": str(order.pk),
            "form-0-order_number": order.order_number or "",
            "form-0-status": "confirmed",
        }
        self.client.post("/admin/orders/order/", payload1)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")

    def test_coupon_inline_multi_edit_blocked(self):
        coupons = [
            Coupon.objects.create(
                code=f"AUDIT{i}",
                discount_type="percentage",
                discount_value=Decimal("10"),
                valid_from=timezone.now() - timedelta(days=1),
                valid_until=timezone.now() + timedelta(days=1),
                active=True,
            )
            for i in range(3)
        ]
        self.client.force_login(self.staff)
        payload = {
            "_save": "Save",
            "form-TOTAL_FORMS": "3",
            "form-INITIAL_FORMS": "3",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
        }
        for i, coupon in enumerate(coupons):
            payload[f"form-{i}-id"] = str(coupon.pk)
            # active checkbox omitted = edit to False for every row
        self.client.post("/admin/orders/coupon/", payload)
        for coupon in coupons:
            coupon.refresh_from_db()
            self.assertTrue(coupon.active)

    def test_staff_delete_stays_available_under_breach(self):
        from accounts.admin import StoreUserAdmin

        model_admin = StoreUserAdmin(User, admin.site)
        target = make_staff_user("surf-target")
        # RBAC is never licence-gated, even after the grace window.
        self.assertTrue(
            model_admin.has_delete_permission(admin_request(self.staff), target)
        )
        self.client.force_login(self.staff)
        single = self.client.get(f"/admin/auth/user/{target.pk}/delete/")
        self.assertEqual(single.status_code, 200)
        with override_settings(LICENSE_KEY=""):
            self.assertTrue(
                model_admin.has_delete_permission(admin_request(self.staff), target)
            )

    def test_refund_decisions_exempt_from_entitlement_wrapper(self):
        from orders.admin import RefundRequestAdmin

        model_admin = RefundRequestAdmin(RefundRequest, admin.site)

        # Owner ruling: refund decisions are money ops, never throttled.
        probe = lambda admin_self, request, queryset: None  # noqa: E731
        for money_action in ("approve_requests", "reject_requests"):
            self.assertIs(
                model_admin._entitlement_guard(
                    SimpleNamespace(name=money_action, func=probe)
                ),
                probe,
            )

    def test_refund_decisions_never_throttled_in_any_license_state(self):
        from unittest import mock as umock

        from orders.admin import RefundRequestAdmin

        model_admin = RefundRequestAdmin(RefundRequest, admin.site)

        def decision_request():
            req = RequestFactory().post(
                "/admin/orders/refundrequest/", {"confirmation_note": "no"}
            )
            req.user = self.staff
            req.session = {}
            req._messages = FallbackStorage(req)
            return req

        def pending(count):
            rows = []
            for _ in range(count):
                order = self.make_order("20.00")
                rows.append(
                    RefundRequest.objects.create(
                        order=order, requester=self.buyer, reason="changed mind"
                    )
                )
            return rows

        # setUp's licence already breaches (2 orders over a 1-order cap) and
        # the grace window is over.
        self.assertEqual(
            get_monthly_kpi_summary().entitlement.featureMask, ent.DEGRADED_MASK
        )
        rejected = pending(3)
        model_admin.reject_requests(
            decision_request(),
            RefundRequest.objects.filter(pk__in=[r.pk for r in rejected]),
        )
        self.assertEqual(
            RefundRequest.objects.filter(
                pk__in=[r.pk for r in rejected],
                status=RefundRequest.Status.REJECTED,
            ).count(),
            3,
        )

        # EXPIRED state: every pending request is still decided.
        expired = mint_token(
            iat=int((timezone.now() - timedelta(days=30)).timestamp()),
            exp=int((timezone.now() - timedelta(days=20)).timestamp()),
        )
        with override_settings(LICENSE_KEY=expired):
            self.assertEqual(
                get_monthly_kpi_summary().entitlement.status, ent.STATUS_EXPIRED
            )
            approved = pending(2)
            with umock.patch.object(
                model_admin, "_approve_refund_request", return_value=None
            ) as approve_mock:
                model_admin.approve_requests(
                    decision_request(),
                    RefundRequest.objects.filter(pk__in=[r.pk for r in approved]),
                )
            self.assertEqual(approve_mock.call_count, 2)

        # INTEGRITY-FAILED state: wiring removed -> convenience degrades,
        # RBAC never does.
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            context = ent.build_monthly_kpi_context_safe()
            self.assertTrue(context.entitlement.integrity_failed)
            self.assertEqual(context.entitlement.feature_mask, ent.DEGRADED_MASK)
            self.assertTrue(context.entitlement.feature_mask & 0x04)
            approved = pending(2)
            with umock.patch.object(
                model_admin, "_approve_refund_request", return_value=None
            ) as approve_mock:
                model_admin.approve_requests(
                    decision_request(),
                    RefundRequest.objects.filter(pk__in=[r.pk for r in approved]),
                )
            self.assertEqual(approve_mock.call_count, 2)

    def test_bulk_eligibility_drives_cancel_preview_and_execution(self):
        # PR332 owner ruling: the action's eligibility filter runs BEFORE the
        # one-item throttle and drives the preview and the execution, so the
        # single slot is not consumed by an ineligible lowest-pk row.
        paid = self.make_order("10.00", status="confirmed")
        unpaid = self.make_order("10.00", status="pending")
        self.assertLess(paid.pk, unpaid.pk)
        self.client.force_login(self.staff)
        selection = {
            "action": "cancel_pending",
            "_selected_action": [str(paid.pk), str(unpaid.pk)],
        }
        preview = self.client.post("/admin/orders/order/", selection)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(
            [order.pk for order in preview.context["objects"]], [unpaid.pk]
        )
        response = self.client.post(
            "/admin/orders/order/",
            {**selection, "confirm": "yes", "confirmation_note": "test cancel"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        unpaid.refresh_from_db()
        paid.refresh_from_db()
        self.assertEqual(unpaid.status, "cancelled")
        self.assertEqual(paid.status, "confirmed")

    def test_bulk_eligibility_drives_status_action(self):
        confirmed = self.make_order("10.00", status="confirmed")
        pending = self.make_order("10.00", status="pending")
        self.assertLess(confirmed.pk, pending.pk)
        self.client.force_login(self.staff)
        self.client.post(
            "/admin/orders/order/",
            {
                "action": "mark_confirmed",
                "_selected_action": [str(confirmed.pk), str(pending.pk)],
            },
            follow=True,
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, "confirmed")

    def test_bulk_eligibility_drives_product_relist(self):
        products = [
            Product.objects.create(
                name=f"Eligible Product {i}",
                price=Decimal("10.00"),
                size=50,
                stock=1,
                category="Floral",
                is_active=active,
            )
            for i, active in enumerate((True, False))
        ]
        on_sale, off_sale = products
        self.assertLess(on_sale.pk, off_sale.pk)
        self.client.force_login(self.staff)
        self.client.post(
            "/admin/products/product/",
            {
                "action": "relist_products",
                "_selected_action": [str(on_sale.pk), str(off_sale.pk)],
                "confirm": "yes",
            },
            follow=True,
        )
        off_sale.refresh_from_db()
        self.assertTrue(off_sale.is_active)

    def test_bulk_eligibility_leaves_money_actions_unthrottled(self):
        # Refund decisions are exempt from the throttle, so the eligibility
        # mechanism never narrows them: every selected request stays in the
        # preview and the action (owner ruling: money ops run at full speed).
        from orders.admin import RefundRequestAdmin

        model_admin = RefundRequestAdmin(RefundRequest, admin.site)
        action = SimpleNamespace(name="reject_requests")
        self.assertFalse(model_admin._bulk_throttled(action, admin_request(self.staff)))

    def test_thread4_reactivation_stays_available(self):
        # RBAC is never licence-gated: deactivation and reactivation of an
        # EXISTING staff user stay available. Only NEW enrollment pauses.
        from accounts.admin import StoreUserAdmin

        target = make_staff_user("thread4-target")
        target.is_active = False
        target.save(update_fields=["is_active"])
        model_admin = StoreUserAdmin(User, admin.site)
        readonly = model_admin.get_readonly_fields(admin_request(self.staff), target)
        self.assertNotIn("is_active", readonly)
        for flag in ("is_staff", "user_permissions"):
            self.assertIn(flag, readonly)
        self.client.force_login(self.staff)
        role_group = Group.objects.get_or_create(name="admin")[0]
        response = self.client.post(
            f"/admin/auth/user/{target.pk}/change/",
            {
                "username": target.username,
                "first_name": "Reactivated",
                "last_name": "Target",
                "email": "thread4@example.com",
                "is_active": "on",
                "staff_roles": [str(role_group.pk)],
                "date_joined_0": "2026-01-01",
                "date_joined_1": "00:00:00",
            },
        )
        self.assertEqual(response.status_code, 302)
        target.refresh_from_db()
        self.assertTrue(target.is_active)

    def test_thread1_shippable_order_is_not_starved_by_a_failed_row(self):
        # PR338 F2 (P2): the single throttle slot must not be consumed by a
        # status-eligible row whose preconditions fail under the lock.
        from orders.admin import OrderAdmin
        from orders.models import OrderItem

        product = Product.objects.create(
            name="Thread1 Rose",
            price=Decimal("10.00"),
            size=50,
            stock=5,
            category="Floral",
        )
        unshippable = self.make_order("10.00", status="confirmed")
        shippable = Order.objects.create(
            user=self.buyer,
            full_name="Buyer",
            phone="9876543210",
            address="1 Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            total_amount=Decimal("10.00"),
            payment_status="captured",
        )
        OrderItem.objects.create(
            order=shippable,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=1,
            subtotal=Decimal("10.00"),
        )
        self.assertLess(unshippable.pk, shippable.pk)
        request = RequestFactory().post(
            "/admin/orders/order/",
            {
                "action": "mark_shipped",
                "_selected_action": [str(unshippable.pk), str(shippable.pk)],
            },
        )
        request.user = self.staff
        request.session = {}
        request._messages = FallbackStorage(request)
        model_admin = OrderAdmin(Order, admin.site)
        action = model_admin.get_actions(request)["mark_shipped"]
        action.func(
            model_admin,
            request,
            Order.objects.filter(pk__in=[unshippable.pk, shippable.pk]),
        )
        shippable.refresh_from_db()
        unshippable.refresh_from_db()
        self.assertEqual(shippable.status, "shipped")
        self.assertEqual(unshippable.status, "confirmed")

    def test_thread2_adjust_stock_throttle_targets_an_adjustable_product(self):
        # PR338 F3 (P2): the slot must go to a product adjust_stock can write
        # (at most one variant); a multi-variant row only raises.
        from products.admin import ProductAdmin
        from products.models import ProductVariant

        multi = Product.objects.create(
            name="Thread2 Multi",
            price=Decimal("10.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        ProductVariant.objects.create(product=multi, name="a", stock=5)
        ProductVariant.objects.create(product=multi, name="b", stock=5)
        single = Product.objects.create(
            name="Thread2 Single",
            price=Decimal("10.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        variant = ProductVariant.objects.create(product=single, name="only", stock=1)
        self.assertLess(multi.pk, single.pk)
        request = RequestFactory().post(
            "/admin/products/product/",
            {
                "apply": "1",
                "delta": "5",
                "reason": "restock",
                "note": "thread2",
            },
        )
        request.user = self.staff
        request.session = {}
        request._messages = FallbackStorage(request)
        model_admin = ProductAdmin(Product, admin.site)
        action = model_admin.get_actions(request)["adjust_stock"]
        action.func(
            model_admin, request, Product.objects.filter(pk__in=[multi.pk, single.pk])
        )
        variant.refresh_from_db()
        self.assertEqual(variant.stock, 6)
        self.assertEqual(
            ProductVariant.objects.filter(product=multi, stock=5).count(), 2
        )

    def test_thread3_confirmation_preview_matches_the_commit(self):
        # PR338 F4 (P2): the interstitial must preview exactly the selection
        # the throttled commit acts on.
        targets = [self.make_order("10.00", status="pending") for _ in range(2)]
        self.client.force_login(self.staff)
        selection = {
            "action": "cancel_pending",
            "_selected_action": [str(order.pk) for order in targets],
        }
        preview = self.client.post("/admin/orders/order/", selection)
        self.assertEqual(preview.status_code, 200)
        previewed = sorted(order.pk for order in preview.context["objects"])
        self.client.post(
            "/admin/orders/order/",
            {**selection, "confirm": "yes", "confirmation_note": "thread3"},
            follow=True,
        )
        committed = sorted(
            Order.objects.filter(
                pk__in=[order.pk for order in targets], status="cancelled"
            ).values_list("pk", flat=True)
        )
        self.assertEqual(previewed, committed)

    def test_tamper_admin_surfaces_stay_reachable(self):
        order = self.make_order("5.00", status="pending")
        self.client.force_login(self.staff)
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            for url in (
                "/admin/",
                "/admin/orders/order/",
                "/admin/auth/user/",
                "/admin/products/product/",
            ):
                self.assertEqual(self.client.get(url).status_code, 200, url)
            self.assertIn(self.client.get("/health/").status_code, (200, 503))
            dash = self.client.get("/admin/dashboard/")
            self.assertEqual(dash.status_code, 200)
            self.assertContains(dash, "Compliance integrity alarm")
            self.assertEqual(
                self.client.get("/admin/compliance-snapshot/").status_code, 402
            )
            self.assertEqual(
                self.client.get(f"/admin/orders/order/{order.pk}/change/").status_code,
                200,
            )
            # Single-order fulfilment via save_model still works.
            from orders.admin import OrderAdmin

            locked = Order.objects.get(pk=order.pk)
            locked.status = "confirmed"
            OrderAdmin(Order, admin.site).save_model(
                admin_request(self.staff),
                locked,
                SimpleNamespace(cleaned_data={}),
                change=True,
            )
            locked.refresh_from_db()
            self.assertEqual(locked.status, "confirmed")
            # Exports fail closed.
            from products.admin import ProductAdmin

            self.assertEqual(
                ProductAdmin(Product, admin.site)
                .export_csv(admin_request(self.staff), Product.objects.all())
                .status_code,
                402,
            )

    def test_password_flows_stay_available_under_breach(self):
        target = make_staff_user("surf-pw-target")
        self.client.force_login(self.staff)
        other_url = f"/admin/auth/user/{target.pk}/password/"
        self.assertEqual(self.client.get(other_url).status_code, 200)
        response = self.client.post(
            other_url,
            {"password1": "S3cure-Passphrase!", "password2": "S3cure-Passphrase!"},
        )
        self.assertIn(response.status_code, (200, 302))
        target.refresh_from_db()
        self.assertTrue(target.check_password("S3cure-Passphrase!"))
        self_url = f"/admin/auth/user/{self.staff.pk}/password/"
        self.assertEqual(self.client.get(self_url).status_code, 200)
        response = self.client.post(
            self_url,
            {"password1": "S3cure-Passphrase!", "password2": "S3cure-Passphrase!"},
        )
        form = response.context.get("form") if response.context else None
        self.assertEqual(
            response.status_code,
            302,
            getattr(form, "errors", response.content[:2000]),
        )
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.check_password("S3cure-Passphrase!"))

    def test_compliance_snapshot_available_under_breach_both_surfaces(self):
        # Snapshot is compliance evidence (true-up), not an analytics
        # export: available under breach on the route AND the renamed
        # admin action, while CSV export stays 402.
        from ops.models import SiteSettings

        SiteSettings.load()
        self.client.force_login(self.staff)
        route = self.client.get("/admin/compliance-snapshot/")
        self.assertEqual(route.status_code, 200, route.content[:300])
        snapshot = route.json()
        self.assertTrue(
            ent.verify_compliance_snapshot(snapshot, public_key=snapshot["public_key"])
        )
        action = self.client.post(
            "/admin/ops/sitesettings/",
            {"action": "download_compliance_snapshot", "_selected_action": ["1"]},
        )
        self.assertEqual(action.status_code, 200, action.content[:300])
        snapshot = action.json()
        self.assertTrue(
            ent.verify_compliance_snapshot(snapshot, public_key=snapshot["public_key"])
        )
        from orders.admin import OrderAdmin

        csv_response = OrderAdmin(Order, admin.site).export_csv(
            admin_request(self.staff), Order.objects.all()
        )
        self.assertEqual(csv_response.status_code, 402)

    def test_central_guard_blocks_unguarded_export_subclass(self):
        from django.http import HttpResponse as _HR

        from orders.admin import OrderAdmin

        class UnguardedOrderAdmin(OrderAdmin):
            def export_csv(self, request, queryset):
                return _HR("unguarded-ok", status=200)

        model_admin = UnguardedOrderAdmin(Order, admin.site)
        request = admin_request(self.staff)
        actions = model_admin.get_actions(request)
        response = actions["export_csv"].func(model_admin, request, Order.objects.all())
        self.assertEqual(response.status_code, 402)

    def test_consumer_guard_tamper_copy_detected(self):
        import tempfile

        backend_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative in ent.CONSUMER_GUARD_SENTINELS:
                source_path = backend_root / relative
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                text = source_path.read_text(encoding="utf-8")
                if relative == "orders/admin.py":
                    text = text.replace("FEATURE_EXPORTS", "FEATURE_REMOVED")
                target.write_text(text, encoding="utf-8")
            problems = ent.wiring_problems(consumer_root=root)
        self.assertTrue(any("orders/admin.py" in p for p in problems), problems)

    def test_ast_guard_surgical_deletions_detected(self):
        # P1-2: deleting ONLY the guard lines (sentinel tokens elsewhere
        # in the file remain) must still be detected by AST checks.
        import tempfile

        backend_root = Path(__file__).resolve().parent.parent

        def drop_export_guard(text):
            return "\n".join(
                line
                for line in text.splitlines()
                if 'self._entitlement_bit("EXPORTS", FEATURE_EXPORTS)' not in line
                and 'return HttpResponse("Payment Required", status=402)' not in line
            )

        def drop_central_wrap(text):
            return "\n".join(
                line
                for line in text.splitlines()
                if "self._entitlement_guard(action)" not in line
            )

        def drop_enrollment_guard(text):
            lines = text.splitlines()
            start = next(
                i for i, line in enumerate(lines) if "def has_add_permission" in line
            )
            for j in range(start + 1, len(lines)):
                if "return not self._new_enrollment_blocked(request)" in lines[j]:
                    del lines[j]
                    break
            return "\n".join(lines)

        mutations = {
            "orders/admin.py": drop_export_guard,
            "products/admin.py": drop_export_guard,
            "common/admin.py": drop_central_wrap,
            "accounts/admin.py": drop_enrollment_guard,
        }
        for relative, mutate in mutations.items():
            with self.subTest(mutation=relative):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    for rel in ent.CONSUMER_GUARD_SENTINELS:
                        target = root / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        text = (backend_root / rel).read_text(encoding="utf-8")
                        if rel == relative:
                            text = mutate(text)
                        target.write_text(text, encoding="utf-8")
                    problems = ent.wiring_problems(consumer_root=root)
                self.assertTrue(
                    any(relative in p for p in problems),
                    (relative, problems),
                )


class WiringCouplingTests(LicenseOverrideMixin, TestCase):
    """#337 thread: the wiring guard and its consumers are one unit.

    On a clean deployment the guard passes and the snapshot signs; deleting a
    required route or endpoint makes it FAIL loudly instead of no-op.
    """

    def test_clean_install_wiring_passes_and_snapshot_verifies(self):
        self.assertEqual(ent.wiring_problems(), [])
        snapshot = ent.build_compliance_snapshot()
        self.assertTrue(
            ent.verify_compliance_snapshot(snapshot, public_key=snapshot["public_key"])
        )

    def test_snapshot_view_serves_json_on_a_clean_install(self):
        from django.contrib.auth.models import Group

        staff = User.objects.create_user("snap-clean", is_staff=True)
        staff.groups.add(Group.objects.get_or_create(name="admin")[0])
        self.client.force_login(staff)
        response = self.client.get("/admin/compliance-snapshot/")
        self.assertEqual(response.status_code, 200, response.content[:300])
        data = response.json()
        self.assertTrue(
            ent.verify_compliance_snapshot(data, public_key=data["public_key"])
        )

    def test_compliance_snapshot_route_is_required_by_the_wiring_guard(self):
        # The coupling is deliberate: no route, no clean wiring. This pins
        # the check; the scratch-copy deletion proof lives in the slice report.
        import django.urls

        with mock.patch.object(
            django.urls, "reverse", side_effect=Exception("deleted")
        ):
            self.assertIn(
                "compliance snapshot route is missing",
                ent._wiring_service_problems(),
            )

    def test_missing_telemetry_endpoint_is_a_loud_integrity_alarm(self):
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            with self.assertRaises(ent.ComplianceIntegrityError):
                ent.build_monthly_kpi_context()
            safe = ent.build_monthly_kpi_context_safe()
        self.assertEqual(safe.entitlement.feature_mask, ent.DEGRADED_MASK)
        self.assertTrue(safe.entitlement.feature_mask & 0x04, "RBAC preserved")
        self.assertTrue(safe.entitlement.integrity_failed)
        # The alarm clears once the wiring is back - never a silent no-op.
        self.assertEqual(ent.wiring_problems(), [])


class AdminLicenseBannerTests(LicenseOverrideMixin, TestCase):
    """Non-blocking admin banner: present, dismissible per session, and
    distinct config vs integrity wording. Never modal, never storefront."""

    def setUp(self):
        self.staff = make_staff_user("banner-staff")

    def test_banner_renders_and_dismisses_per_session(self):
        self.client.force_login(self.staff)
        response = self.client.get("/admin/")
        self.assertContains(response, 'id="entitlement-banner"')
        self.assertContains(response, "bsl-community-tier")
        # A cross-site GET is not consent: only the same-site POST form
        # (CSRF-protected) may dismiss the banner.
        self.client.get("/admin/?dismiss_entitlement_banner=1")
        response = self.client.get("/admin/")
        self.assertContains(response, 'id="entitlement-banner"')
        from django.urls import reverse

        self.client.post(reverse("dismiss-entitlement-banner"))
        response = self.client.get("/admin/")
        self.assertNotContains(response, 'id="entitlement-banner"')

    def test_banner_dismissal_from_a_delete_preview_never_deletes(self):
        from django.urls import reverse

        self.client.force_login(self.staff)
        product = Product.objects.create(
            name="Banner Delete Target",
            price=Decimal("10.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        delete_url = reverse("admin:products_product_delete", args=[product.pk])
        preview = self.client.get(delete_url)
        self.assertEqual(preview.status_code, 200)
        # The form targets the dismissal endpoint, never the page it sits
        # on: a nonempty POST to the delete view is a confirmation.
        dismiss_url = reverse("dismiss-entitlement-banner")
        self.assertContains(preview, f'action="{dismiss_url}"')
        response = self.client.post(dismiss_url, {"next": delete_url})
        self.assertRedirects(response, delete_url)
        self.assertTrue(Product.objects.filter(pk=product.pk).exists())
        self.assertNotContains(self.client.get("/admin/"), 'id="entitlement-banner"')

    def test_dismissal_endpoint_is_post_only_and_stays_local(self):
        from django.urls import reverse

        self.client.force_login(self.staff)
        url = reverse("dismiss-entitlement-banner")
        self.assertEqual(self.client.get(url).status_code, 405)
        response = self.client.post(url, {"next": "https://evil.example/"})
        self.assertRedirects(response, "/admin/")

    def test_integrity_wording_differs_from_config(self):
        self.client.force_login(self.staff)
        with override_settings(TELEMETRY_ENDPOINT_URL="", TELEMETRY_URL=""):
            response = self.client.get("/admin/")
        self.assertContains(response, "Integrity problem")
        from ops.currency import MeteringRateUnavailable

        with mock.patch.object(
            ent,
            "build_monthly_kpi_context",
            side_effect=MeteringRateUnavailable("no rate"),
        ):
            response = self.client.get("/admin/")
        self.assertContains(response, "Configuration problem")
        self.assertNotContains(response, "Integrity problem")


@override_settings(DJANGO_ENV="production")
class RestackS2APolicyTests(LicenseOverrideMixin, TestCase):
    """DRM policy: seats are humans, deployments are installations, the
    clock is monotonic, and 0x04 is never in a degrading mask."""

    def setUp(self):
        NodeHeartbeat.objects.all().delete()
        from ops.models import DeploymentIdentity

        identity = DeploymentIdentity.load()
        identity.clock_last_seen_at = None
        identity.breach_first_seen = {}
        identity.save()

    def test_free_tier_never_expires_and_has_no_exp(self):
        with override_settings(LICENSE_KEY="", LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license()
        self.assertIsNone(parsed.exp)
        self.assertFalse(parsed.is_expired)
        self.assertFalse(parsed.in_renewal_grace)
        self.assertEqual(parsed.lic_id, "bsl-community-tier")

    def test_renewal_grace_is_thirty_days(self):
        exp = int(timezone.now().timestamp()) - 20 * 24 * 3600
        token = mint_token(iat=exp - 120, exp=exp)
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license(token)
        self.assertTrue(parsed.is_expired)
        self.assertTrue(parsed.in_renewal_grace)

    def test_expired_past_thirty_days_is_out_of_grace(self):
        exp = int(timezone.now().timestamp()) - 31 * 24 * 3600
        token = mint_token(iat=exp - 120, exp=exp)
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license(token)
        self.assertFalse(parsed.in_renewal_grace)

    def test_clock_rollback_never_extends_expiry(self):
        from ops.models import DeploymentIdentity

        identity = DeploymentIdentity.load()
        exp = int(timezone.now().timestamp()) + 3600
        token = mint_token(iat=exp - 7200, exp=exp)
        identity.clock_last_seen_at = timezone.now() + timedelta(days=2)
        identity.save()
        with override_settings(LICENSE_PUBLIC_KEY=PUB_PEM):
            parsed = ent.parse_license(token)
        self.assertTrue(parsed.is_expired, "rollback must not extend exp")
        self.assertTrue(ent.clock_skew_detected())

    def test_hpa_replicas_and_workers_collapse_to_one_deployment(self):
        for name in ("web-a", "web-b", "web-c", "worker", "beat"):
            role = "web" if name.startswith("web") else "worker"
            ent.record_serving_heartbeat(name, role=role)
        with override_settings(DJANGO_ENV="production"):
            self.assertEqual(ent.active_node_count(), 1)

    def test_staging_never_counts_against_a_production_cap(self):
        ent.record_serving_heartbeat("staging-web", role="web")
        with override_settings(DJANGO_ENV="staging"):
            self.assertEqual(ent.active_node_count(), 0)

    def test_human_seats_are_distinct_user_pks(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        before = ent.human_seat_count()
        User.objects.create_user("seat-new-staff", is_staff=True)
        User.objects.create_user("seat-new-customer")
        self.assertEqual(ent.human_seat_count(), before + 1)

    def test_rbac_bit_is_not_in_the_degrading_feature_set(self):
        self.assertFalse(ent.NON_CORE_FEATURES & 0x04)
        self.assertTrue(ent.DEGRADED_MASK & 0x04, "no mask path may clear 0x04")
        self.assertTrue(ent.DEGRADED_MASK & ent.FEATURE_CORE)

    def test_kid_selects_a_tier_bound_key(self):
        other_private, _other_priv_pem, other_pub_pem = _keypair()
        token = jwt.encode(
            {
                "lic_id": "lic_kid",
                "tier": "studio",
                "limits": {
                    "currency": "INR",
                    "max_monthly_gmv": None,
                    "max_monthly_orders": None,
                    "max_deployments": None,
                    "max_order_gmv": None,
                },
                "iat": int(timezone.now().timestamp()) - 60,
                "exp": int(timezone.now().timestamp()) + 3600,
            },
            other_private,
            algorithm="EdDSA",
            headers={"kid": "studio-2026"},
        )
        keys = {"studio-2026": {"tier": "studio", "public_key": other_pub_pem}}
        with override_settings(LICENSE_PUBLIC_KEYS=keys, LICENSE_KEY=token):
            self.assertEqual(ent.parse_license().tier, "studio")
        # The same key may never mint a higher tier.
        wrong = jwt.encode(
            jwt.decode(token, options={"verify_signature": False})
            | {"tier": "enterprise"},
            other_private,
            algorithm="EdDSA",
            headers={"kid": "studio-2026"},
        )
        with override_settings(LICENSE_PUBLIC_KEYS=keys, LICENSE_KEY=wrong):
            self.assertEqual(ent.parse_license().tier, "free")
        # An unknown kid never falls back to another key.
        with override_settings(
            LICENSE_PUBLIC_KEYS=keys, LICENSE_KEY=token, LICENSE_PUBLIC_KEY=PUB_PEM
        ):
            self.assertEqual(ent.parse_license().tier, "studio")
        unknown = jwt.encode(
            jwt.decode(token, options={"verify_signature": False}),
            other_private,
            algorithm="EdDSA",
            headers={"kid": "nope"},
        )
        with override_settings(LICENSE_PUBLIC_KEYS=keys, LICENSE_KEY=unknown):
            self.assertEqual(ent.parse_license().tier, "free")

    def test_stale_nodes_expire_from_count_and_sweep_prunes(self):
        ent.record_serving_heartbeat("fresh", role="web")
        stale = NodeHeartbeat.objects.create(
            node_id="stale",
            role="web",
            last_seen_at=timezone.now() - timedelta(hours=2),
        )
        self.assertEqual(ent.active_node_count(), 1)
        NodeHeartbeat.objects.filter(pk=stale.pk).update(
            last_seen_at=timezone.now() - timedelta(days=2)
        )
        from ops.tasks import node_heartbeat_sweep

        node_heartbeat_sweep.run()
        self.assertFalse(NodeHeartbeat.objects.filter(node_id="stale").exists())
        self.assertEqual(NodeHeartbeat.objects.count(), 1)

    def test_beat_schedule_entries(self):
        from django.conf import settings

        self.assertIn("node_heartbeat_sweep", settings.CELERY_BEAT_EXTRA_SCHEDULE)
        self.assertIn("send_telemetry_beat", settings.CELERY_BEAT_EXTRA_SCHEDULE)
        self.assertEqual(
            settings.CELERY_BEAT_EXTRA_SCHEDULE["send_telemetry_beat"]["task"],
            "ops.tasks.send_telemetry_beat",
        )

    def test_kid_key_set_accepts_the_environment_json_string(self):
        # The deployment setting is a JSON string (config.settings reads
        # LICENSE_PUBLIC_KEYS from the environment); parsing it must select
        # the rotated key exactly like the dict form above.
        other_private, _other_priv_pem, other_pub_pem = _keypair()
        token = jwt.encode(
            {
                "lic_id": "lic_kid_env",
                "tier": "studio",
                "limits": {
                    "currency": "INR",
                    "max_monthly_gmv": None,
                    "max_monthly_orders": None,
                    "max_deployments": None,
                    "max_order_gmv": None,
                },
                "iat": int(timezone.now().timestamp()) - 60,
                "exp": int(timezone.now().timestamp()) + 3600,
            },
            other_private,
            algorithm="EdDSA",
            headers={"kid": "studio-env"},
        )
        raw = json.dumps(
            {"studio-env": {"tier": "studio", "public_key": other_pub_pem}}
        )
        with override_settings(LICENSE_PUBLIC_KEYS=raw, LICENSE_KEY=token):
            self.assertEqual(ent.parse_license().tier, "studio")
        # Without the key set, a kid token is invalid, never a silent
        # fallback to another key (fail open to free, not to a wrong tier).
        with override_settings(
            LICENSE_PUBLIC_KEYS="", LICENSE_KEY=token, LICENSE_PUBLIC_KEY=PUB_PEM
        ):
            self.assertEqual(ent.parse_license().tier, "free")

    def test_environment_key_set_reaches_the_settings_module(self):
        # Deployment boot path: the env var must land on the Django setting,
        # not only in an override_settings call. Import in a subprocess so
        # this module's settings are untouched.
        import os
        import subprocess
        import sys

        from django.conf import settings as django_settings

        raw = '{"studio-env": "pem"}'
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import config.settings as s; print(s.LICENSE_PUBLIC_KEYS)",
            ],
            cwd=django_settings.BASE_DIR,
            env={
                **os.environ,
                "DJANGO_DEBUG": "true",
                "LICENSE_PUBLIC_KEYS": raw,
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], raw)


class RestackS2BMeteringTests(TestCase):
    """DRM policy: one currency-independent limit, live rates only, and
    "completed orders" is the grant text."""

    def setUp(self):
        from django.contrib.auth import get_user_model

        from ops.models import CurrencyRate

        CurrencyRate.objects.all().delete()
        self.user = get_user_model().objects.create_user("meter-buyer")

    def _order(self, total, currency="INR", **overrides):
        from decimal import Decimal

        from orders.models import Order

        fields = {
            "user": self.user,
            "full_name": "Meter Buyer",
            "phone": "1",
            "address": "a",
            "city": "c",
            "state": "s",
            "pincode": "1",
            "total_amount": Decimal(str(total)),
            "currency": currency,
            "status": "delivered",
            "fulfilment_status": "fulfilled",
        }
        fields.update(overrides)
        return Order.objects.create(**fields)

    def _window(self):
        now = timezone.now()
        return now - timedelta(days=1), now + timedelta(days=1)

    def _limits(self, currency, gmv):
        return {
            "currency": currency,
            "max_monthly_gmv": gmv,
            "max_monthly_orders": 500,
            "max_deployments": 1,
            "max_order_gmv": None,
        }

    def test_one_threshold_shared_by_inr_and_usd_denominations(self):
        from decimal import Decimal

        from ops.models import CurrencyRate

        # USD 2,500 at the equivalence rate is INR 2,00,000: the same threshold.
        CurrencyRate.objects.create(
            currency="USD",
            rate_to_inr=Decimal("80"),
            as_of=timezone.now(),
            source="test",
        )
        now = timezone.now()
        at_limit = 20000000
        for limits in (self._limits("INR", at_limit), self._limits("USD", 250000)):
            breaches, _warn, _near, config = ent._meter_problems(
                limits, at_limit, 0, now
            )
            self.assertEqual(breaches, [], limits["currency"])
            self.assertFalse(config, limits["currency"])
            breaches, _warn, _near, _config = ent._meter_problems(
                limits, at_limit + 1, 0, now
            )
            self.assertEqual(breaches, ["GMV_EXCEEDED"], limits["currency"])

    def test_missing_rate_is_a_config_warning_not_a_breach(self):
        now = timezone.now()
        breaches, warnings, _near, config = ent._meter_problems(
            self._limits("USD", 250000), 10**12, 0, now
        )
        self.assertEqual(breaches, [])
        self.assertTrue(config)
        self.assertTrue(any("Currency rate unavailable" in w for w in warnings))

    def test_missing_rate_keeps_the_mask_and_marks_config_error(self):
        from dataclasses import replace

        parsed = replace(ent._free_license(), limits=self._limits("USD", 250000))
        context = ent.evaluate_entitlement(
            parsed=parsed, exact_gmv=10**12, exact_orders=0, active_nodes=0
        )
        self.assertEqual(context.error_class, ent.ERROR_CONFIG)
        self.assertEqual(context.feature_mask, ent.FEATURE_ALL)
        self.assertFalse(context.integrity_failed)

    def test_refunded_order_nets_out_and_is_not_completed(self):
        self._order("100.00", payment_status="refunded")
        start, end = self._window()
        _gmv, orders = ent.compute_monthly_metered(start, end)
        self.assertEqual(orders, 0)

    def test_non_terminal_order_does_not_count_as_completed(self):
        self._order("100.00", status="shipped", fulfilment_status="unfulfilled")
        start, end = self._window()
        _gmv, orders = ent.compute_monthly_metered(start, end)
        self.assertEqual(orders, 0)

    def test_expired_past_renewal_grace_degrades_even_without_breaches(self):
        # Expiry grace is its own window: no breach list may keep the paid
        # mask alive after the 30 days.
        now = timezone.now()
        token = mint_token(
            iat=int((now - timedelta(days=60)).timestamp()),
            exp=int((now - timedelta(days=31)).timestamp()),
        )
        with override_settings(LICENSE_KEY=token, LICENSE_PUBLIC_KEY=PUB_PEM):
            context = ent.evaluate_entitlement(
                parsed=ent.parse_license(),
                exact_gmv=0,
                exact_orders=0,
                active_nodes=0,
            )
        self.assertEqual(context.status, ent.STATUS_EXPIRED)
        self.assertEqual(context.feature_mask, ent.DEGRADED_MASK)

    def test_recurring_breach_starts_a_fresh_grace_window(self):
        from dataclasses import replace

        from ops.models import DeploymentIdentity

        identity = DeploymentIdentity.load()
        identity.breach_first_seen = {}
        identity.save(update_fields=["breach_first_seen", "updated_at"])
        parsed = replace(ent._free_license(), limits=self._limits("INR", 100))

        first = ent.evaluate_entitlement(
            parsed=parsed, exact_gmv=1000, exact_orders=0, active_nodes=0
        )
        self.assertIn("GMV_EXCEEDED", first.breach_reasons)
        self.assertTrue(first.feature_mask & ent.FEATURE_EXPORTS)
        # Age the durable first-seen past the 14-day breach grace.
        identity.refresh_from_db()
        past = (timezone.now() - timedelta(days=15)).isoformat()
        identity.breach_first_seen = dict.fromkeys(identity.breach_first_seen, past)
        identity.save(update_fields=["breach_first_seen", "updated_at"])
        self.assertEqual(
            ent.evaluate_entitlement(
                parsed=parsed, exact_gmv=1000, exact_orders=0, active_nodes=0
            ).feature_mask,
            ent.DEGRADED_MASK,
        )
        # A compliant evaluation clears the record...
        ent.evaluate_entitlement(
            parsed=parsed, exact_gmv=0, exact_orders=0, active_nodes=0
        )
        identity.refresh_from_db()
        self.assertEqual(identity.breach_first_seen, {})
        # ...so the next breach gets its own full window.
        again = ent.evaluate_entitlement(
            parsed=parsed, exact_gmv=1000, exact_orders=0, active_nodes=0
        )
        self.assertIn("GMV_EXCEEDED", again.breach_reasons)
        self.assertTrue(again.feature_mask & ent.FEATURE_EXPORTS)

    def test_historical_evaluation_reads_but_never_clears_the_live_record(self):
        from dataclasses import replace

        from ops.models import DeploymentIdentity

        identity = DeploymentIdentity.load()
        stamp = (timezone.now() - timedelta(days=3)).isoformat()
        identity.breach_first_seen = {"GMV_EXCEEDED": stamp}
        identity.save(update_fields=["breach_first_seen", "updated_at"])
        parsed = replace(ent._free_license(), limits=self._limits("INR", 100))
        ent.evaluate_entitlement(
            parsed=parsed,
            exact_gmv=0,
            exact_orders=0,
            active_nodes=0,
            record_breach_grace=False,
        )
        identity.refresh_from_db()
        self.assertEqual(identity.breach_first_seen, {"GMV_EXCEEDED": stamp})

    def test_historical_kpi_build_reads_but_never_clears_the_live_record(self):
        from ops.models import DeploymentIdentity

        identity = DeploymentIdentity.load()
        stamp = (timezone.now() - timedelta(days=3)).isoformat()
        identity.breach_first_seen = {"GMV_EXCEEDED": stamp}
        identity.save(update_fields=["breach_first_seen", "updated_at"])
        ent.build_monthly_kpi_context(
            "2000-01", now=timezone.now(), _assert_integrity=False
        )
        identity.refresh_from_db()
        self.assertEqual(identity.breach_first_seen, {"GMV_EXCEEDED": stamp})

    def test_closed_month_snapshot_never_clears_grace_at_a_timezone_rollover(self):
        # #337 thread: at 00:30 on Feb 1 in Kolkata it is still Jan 31 UTC.
        # A breach-free January snapshot must not be mistaken for the live
        # period (the guard must use the same local calendar as metering).
        from datetime import datetime

        from ops.models import DeploymentIdentity

        identity = DeploymentIdentity.load()
        stamp = (timezone.now() - timedelta(days=3)).isoformat()
        identity.breach_first_seen = {"GMV_EXCEEDED": stamp}
        identity.save(update_fields=["breach_first_seen", "updated_at"])
        moment = datetime(2026, 1, 31, 19, 0, tzinfo=timezone.UTC)  # Feb 1 IST
        with timezone.override("Asia/Kolkata"):
            ent.build_monthly_kpi_context(
                "2026-01", now=moment, _assert_integrity=False
            )
        identity.refresh_from_db()
        self.assertEqual(identity.breach_first_seen, {"GMV_EXCEEDED": stamp})


class RestackS2CDPolicyTests(TestCase):
    """DRM policy: errors are classified, never converted to a full lock."""

    def _usd_order(self):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user("cfg-buyer")
        return Order.objects.create(
            user=user,
            full_name="Cfg Buyer",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
            currency="USD",
            status="delivered",
            fulfilment_status="fulfilled",
        )

    def test_missing_rate_is_a_config_error_not_a_downgrade(self):
        from ops.models import CurrencyRate

        CurrencyRate.objects.all().delete()
        self._usd_order()
        context = ent.build_monthly_kpi_context_safe()
        self.assertEqual(context.entitlement.error_class, ent.ERROR_CONFIG)
        self.assertEqual(context.entitlement.feature_mask, ent.FEATURE_ALL)
        self.assertFalse(context.entitlement.integrity_failed)

    def test_integrity_error_never_clears_rbac_or_money(self):
        with mock.patch.object(
            ent,
            "assert_wiring_integrity",
            side_effect=ent.ComplianceIntegrityError("wiring removed"),
        ):
            context = ent.build_monthly_kpi_context_safe()
        self.assertEqual(context.entitlement.error_class, ent.ERROR_INTEGRITY)
        self.assertTrue(context.entitlement.integrity_failed)
        self.assertTrue(context.entitlement.feature_mask & 0x04, "RBAC preserved")
        self.assertFalse(context.entitlement.feature_mask & 0x02)
        self.assertFalse(context.entitlement.feature_mask & 0x08)

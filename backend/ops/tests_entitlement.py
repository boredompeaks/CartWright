"""Entitlement + telemetry tests (ops.entitlement, fused into ops).

Covers free/paid/studio/expired licensing, metering boundaries, feature
mask semantics, deployment identity, serving-node heartbeats, checkout
remaining untouched under breach, RBAC/export/bulk gating, telemetry
payload/privacy/outbox behaviour, snapshot signing, seat notices and
wiring-integrity failure side effects.
"""

import base64
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import (
    SimpleTestCase,
    TestCase,
    override_settings,
)
from django.utils import timezone

from ops import entitlement as ent
from ops.models import (
    NodeHeartbeat,
    SeatOverageNotice,
)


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

    def test_revenue_statuses_mirror_services(self):
        from ops.services import REVENUE_STATUSES

        self.assertEqual(ent.REVENUE_STATUSES, REVENUE_STATUSES)

    def test_roles_are_classified(self):
        self.assertTrue(ent.is_serving_role("web"))
        self.assertTrue(ent.is_serving_role("GUNICORN"))
        self.assertFalse(ent.is_serving_role("celery"))
        self.assertFalse(ent.is_serving_role("beat"))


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

    def test_unconfigured_source_is_a_command_error(self):
        with override_settings(CURRENCY_RATE_SOURCE_URL=""):
            with self.assertRaises(CommandError):
                call_command("refresh_currency_rates")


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

"""Staff API keys: authority, lifetime, where they work, and retry safety."""

import threading
from contextlib import suppress
from datetime import timedelta
from decimal import Decimal
from functools import partial
from io import BytesIO
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, transaction
from django.db.models.signals import pre_save
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import URLResolver, get_resolver
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode
from django.views.debug import SafeExceptionReporterFilter
from PIL import Image
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from accounts import api_keys
from accounts.api_key_auth import (
    ApiKeyAuthentication,
    ApiKeyFailureThrottle,
    KeyScopePermission,
)
from accounts.api_key_throttle import ApiKeyThrottle
from accounts.api_keys import KeyRefused, revoke_key
from accounts.models import ApiKey, PendingEmailVerification, TOTPDevice
from accounts.services import erase_account
from accounts.tokens import (
    email_verification_token_generator,
    password_reset_token_generator,
)
from common import idempotency, totp
from common.idempotency import IDEMPOTENCY_RETENTION
from common.locking import lock_user
from common.models import AuditEvent, IdempotencyRecord
from common.permissions import user_has_capability
from common.roles import KEY_SCOPES, ROLE_ADMIN, ROLE_INVENTORY, ROLE_SUPPORT
from common.sentry import build_before_send
from common.testing import TEST_TOTP_SECRET, ApiSettings, ApiTestCase
from orders.models import Order, OrderStatusEvent, Refund
from products.models import Product, ProductVariant, StockMovement

ORDERS = "/api/v1/admin/orders/"
ADJUST = "/api/v1/admin/inventory/adjustments/"
IN_MEMORY_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


def enrol(user):
    TOTPDevice.objects.update_or_create(
        user=user,
        defaults={
            "secret": TEST_TOTP_SECRET,
            "enabled": True,
            "confirmed_at": timezone.now(),
        },
    )


def staff_user(username="operator", role=ROLE_ADMIN, mfa=True, **flags):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="S3cure-Passphrase!",
        is_staff=True,
        **flags,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    if mfa:
        enrol(user)
    return user


def key_client(secret, **defaults):
    client = APIClient(**defaults)
    client.credentials(HTTP_AUTHORIZATION=f"Api-Key {secret}")
    return client


def make_key(user, name="plugin", *days, **grant):
    """A key with every scope ``user`` may give it, unless ``grant`` says less."""
    held = [scope for scope in KEY_SCOPES if user_has_capability(user, scope)]
    grant.setdefault("scopes", held)
    if "refunds.create" in grant["scopes"]:
        grant.setdefault("refund_limit", Decimal("100.00"))
        grant.setdefault("refund_daily_limit", Decimal("500.00"))
    return api_keys.create_key(user, name, *days, **grant)


def make_stock(stock=10):
    product = Product.objects.create(
        name="Rose Aurum",
        description="Rose.",
        price=Decimal("499.99"),
        size=50,
        stock=0,
        category="Floral",
    )
    variant = ProductVariant.objects.create(product=product, name="50ml", stock=stock)
    return product, variant


class KeyAuthorityTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.key, self.secret = make_key(self.user, "plugin")
        self.api = key_client(self.secret)

    def test_the_secret_is_not_stored(self):
        self.assertTrue(self.secret.startswith("cw_test_"))
        self.assertEqual(self.key.prefix, self.secret[:16])
        stored = ApiKey.objects.values().get(pk=self.key.pk)
        self.assertNotIn(self.secret, [str(value) for value in stored.values()])

    def test_a_key_reads_with_its_users_roles(self):
        self.assertEqual(self.api.get(ORDERS).status_code, 200)

    def test_a_role_change_applies_to_the_next_request(self):
        self.user.groups.clear()
        self.assertEqual(self.api.get(ORDERS).status_code, 403)
        self.user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        self.assertEqual(self.api.get(ORDERS).status_code, 200)

    def test_every_dead_key_gets_the_same_answer(self):
        unknown = key_client("cwk_" + "x" * 43).get(ORDERS)
        self.assertEqual(unknown.status_code, 401)
        kills = {
            "deactivated": lambda: User.objects.filter(pk=self.user.pk).update(
                is_active=False
            ),
            "not staff": lambda: User.objects.filter(pk=self.user.pk).update(
                is_staff=False
            ),
            "superuser": lambda: User.objects.filter(pk=self.user.pk).update(
                is_superuser=True
            ),
            "expired": lambda: ApiKey.objects.update(expires_at=timezone.now()),
            "revoked": lambda: revoke_key(self.key, self.user),
            "other mode": lambda: ApiKey.objects.update(mode="live"),
        }
        for name, kill in kills.items():
            with self.subTest(name), transaction.atomic():
                kill()
                response = self.api.get(ORDERS)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), unknown.json())
                transaction.set_rollback(True)
        self.assertEqual(self.api.get(ORDERS).status_code, 200)

    def test_account_and_customer_routes_do_not_know_the_key(self):
        for method, path in [
            ("get", "/api/v1/account/mfa/status/"),
            ("post", "/api/v1/account/mfa/disable/"),
            ("post", "/api/v1/account/mfa/trust/"),
            ("get", "/api/v1/account/account/export/"),
            ("post", "/api/v1/account/account/erase/"),
            ("post", "/api/v1/account/logout/"),
            ("get", "/api/v1/account/addresses/"),
            ("get", "/api/v1/store/orders/"),
        ]:
            with self.subTest(path):
                response = getattr(self.api, method)(path, {}, format="json")
                self.assertEqual(response.status_code, 401)

    def test_a_route_that_has_not_opted_in_refuses_rather_than_ignores(self):
        public = "/api/v1/store/cart/"
        for client in (self.api, key_client("cwk_wrong")):
            for path in (public, "/api/v1/schema/", "/admin/api-keys/"):
                with self.subTest(path):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.json()["code"], "not_authenticated")
        self.assertNotEqual(self.client.get(public).status_code, 401)

    def test_a_key_does_not_make_keys(self):
        response = self.api.post("/admin/api-keys/", {"name": "another"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(ApiKey.objects.count(), 1)

    def test_hostile_headers_are_refused_not_a_crash(self):
        for header in ("Api-Key cwk_\x00", "Api-Key " + "x" * 100_000, "Api-Key"):
            with self.subTest(header[:20]):
                client = APIClient(HTTP_AUTHORIZATION=header)
                self.assertEqual(client.get(ORDERS).status_code, 401)

    def test_use_is_recorded_coarsely(self):
        self.api.get(ORDERS)
        first = ApiKey.objects.get().last_used_at
        self.assertIsNotNone(first)
        self.api.get(ORDERS)
        self.assertEqual(ApiKey.objects.get().last_used_at, first)
        ApiKey.objects.update(last_used_at=first - timedelta(hours=1))
        self.api.get(ORDERS)
        self.assertGreater(ApiKey.objects.get().last_used_at, first)

    def test_writes_are_audited_by_key_prefix_and_never_by_secret(self):
        _, variant = make_stock()
        self.api.get(ORDERS)
        self.assertFalse(AuditEvent.objects.filter(event_type="auth.api_key_used"))
        self.api.post(
            ADJUST,
            {"product_id": variant.product_id, "delta": 1, "reason": "restock"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="audit-1",
        )
        event = AuditEvent.objects.get(event_type="auth.api_key_used")
        self.assertEqual(event.actor, self.user)
        self.assertEqual(
            event.detail,
            {
                "key_id": self.key.pk,
                "key_prefix": self.secret[:16],
                "key_name": "plugin",
                "method": "POST",
                "path": ADJUST,
            },
        )
        for detail in AuditEvent.objects.values_list("detail", flat=True):
            self.assertNotIn(self.secret, str(detail))

    def test_the_error_tracker_never_receives_a_key(self):
        event = {
            "exception": {
                "values": [{"stacktrace": {"frames": [{"vars": {"x": self.secret}}]}}]
            },
            "breadcrumbs": [("note", f"Api-Key {self.secret}")],
        }
        sent = build_before_send()(event, {})
        self.assertNotIn(self.secret, repr(sent))
        self.assertIn("[api key]", repr(sent))


class KeyLimitTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        _, self.secret = make_key(self.user, "plugin")

    def test_each_key_has_its_own_budget(self):
        _, other = make_key(self.user, "second")
        with patch.object(ApiKeyThrottle, "rate", "2/min"):
            codes = [key_client(self.secret).get(ORDERS).status_code for _ in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            self.assertEqual(key_client(other).get(ORDERS).status_code, 200)

    def test_no_rate_setting_can_break_a_request(self):
        rates = {"api_key": "not-a-rate"}
        with patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates):
            self.assertEqual(
                self.client.get("/api/v1/store/products/").status_code, 200
            )

    @patch.object(ApiKeyFailureThrottle, "rate", "2/min")
    def test_refused_keys_spend_a_budget_that_good_keys_never_feel(self):
        guesser = key_client("cwk_wrong", REMOTE_ADDR="203.0.113.7")
        codes = [guesser.get(ORDERS).status_code for _ in range(3)]
        self.assertEqual(codes, [401, 401, 429])
        same_ip = key_client(self.secret, REMOTE_ADDR="203.0.113.7")
        self.assertEqual(same_ip.get(ORDERS).status_code, 200)


class KeyLifecycleTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.key, self.secret = make_key(self.user, "plugin")

    def revoked(self):
        self.key.refresh_from_db()
        return self.key.revoked_at is not None

    def test_default_and_maximum_lifetime(self):
        lifetime = self.key.expires_at - self.key.created_at
        self.assertEqual(round(lifetime.total_seconds() / 86400), 90)
        make_key(self.user, "year", 365)
        for days in (0, 366):
            with self.subTest(days), self.assertRaises(KeyRefused):
                make_key(self.user, "bad", days)

    def test_superusers_and_non_staff_get_no_key(self):
        root = User.objects.create_superuser("root", "root@example.com", "x" * 12)
        shopper = self.make_user()
        for user in (root, shopper):
            with self.subTest(user.username), self.assertRaises(KeyRefused):
                make_key(user, "no")

    def test_changing_the_password_revokes(self):
        self.user.set_password("An0ther-Passphrase!")
        self.user.save()
        self.assertTrue(self.revoked())
        event = AuditEvent.objects.get(event_type="auth.api_key_revoked")
        self.assertEqual(event.detail["key_id"], self.key.pk)

    def test_a_password_change_is_blocked_when_the_revoke_fails(self):
        before = self.user.password
        self.user.set_password("An0ther-Passphrase!")
        with patch.object(api_keys, "_record", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.user.save()
        self.assertEqual(User.objects.get(pk=self.user.pk).password, before)
        self.assertFalse(self.revoked())

    def test_losing_eligibility_revokes_for_good(self):
        for field, value in [
            ("is_active", False),
            ("is_staff", False),
            ("is_superuser", True),
        ]:
            for update_fields in (None, [field]):
                with self.subTest(field, update_fields=update_fields):
                    user = staff_user(f"{field}{update_fields is None}")
                    key, secret = make_key(user, "plugin")
                    setattr(user, field, value)
                    user.save(update_fields=update_fields)
                    setattr(user, field, not value)
                    user.save()
                    key.refresh_from_db()
                    self.assertIsNotNone(key.revoked_at)
                    self.assertEqual(key_client(secret).get(ORDERS).status_code, 401)

    def test_email_verification_neither_reactivates_nor_revives(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        PendingEmailVerification.objects.create(user=self.user)
        response = self.client.post(
            "/api/v1/account/verify-email/",
            {
                "uid": urlsafe_base64_encode(str(self.user.pk).encode()),
                "token": email_verification_token_generator.make_token(self.user),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        self.assertTrue(self.revoked())
        self.assertEqual(key_client(self.secret).get(ORDERS).status_code, 401)

    def test_an_unusable_password_revokes_once_not_on_every_save(self):
        self.user.set_unusable_password()
        self.user.save()
        self.assertTrue(self.revoked())
        key, _ = make_key(self.user, "sso")
        self.user.first_name = "Asha"
        self.user.save()
        key.refresh_from_db()
        self.assertIsNone(key.revoked_at)

    def test_disabling_mfa_revokes(self):
        self.api_login(self.user.username)
        response = self.client.post(
            "/api/v1/account/mfa/disable/",
            {"code": totp.totp(TEST_TOTP_SECRET, totp.now() + 30)},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.revoked())
        with self.assertRaises(KeyRefused):
            make_key(self.user, "without a factor")

    def test_re_enrolling_or_removing_mfa_revokes(self):
        def re_enrol():
            device = TOTPDevice.objects.get(user=self.user)
            device.secret = totp.generate_secret()
            device.enabled = False
            device.save(update_fields=["secret", "enabled"])

        for reset in (re_enrol, TOTPDevice.objects.filter(user=self.user).delete):
            with self.subTest(reset), transaction.atomic():
                reset()
                self.assertTrue(self.revoked())
                transaction.set_rollback(True)

    def test_revoking_twice_records_once(self):
        revoke_key(self.key, self.user)
        first = ApiKey.objects.get().revoked_at
        revoke_key(self.key, self.user)
        self.assertEqual(ApiKey.objects.get().revoked_at, first)
        events = AuditEvent.objects.filter(event_type="auth.api_key_revoked")
        self.assertEqual(events.count(), 1)

    def test_error_reports_from_issuing_hide_the_key(self):
        with patch.object(api_keys, "_record", side_effect=RuntimeError):
            try:
                make_key(self.user, "boom")
            except RuntimeError as error:
                trace = error.__traceback__
        while trace.tb_frame.f_code.co_name != "create_key":
            trace = trace.tb_next
        with override_settings(DEBUG=False):
            shown = SafeExceptionReporterFilter().get_traceback_frame_variables(
                None, trace.tb_frame
            )
        self.assertNotIn("cw_test_", str(dict(shown)["token"]))

    def test_error_reports_hide_the_code_that_was_typed(self):
        code = totp.totp(TEST_TOTP_SECRET, totp.now())
        with patch.object(api_keys, "create_key", side_effect=RuntimeError):
            try:
                api_keys.create_key_with_code(
                    self.user, code, "boom", scopes=["orders.read"]
                )
            except RuntimeError as error:
                trace = error.__traceback__
        while trace.tb_frame.f_code.co_name != "create_key_with_code":
            trace = trace.tb_next
        with override_settings(DEBUG=False):
            shown = SafeExceptionReporterFilter().get_traceback_frame_variables(
                None, trace.tb_frame
            )
        self.assertNotIn(code, str(dict(shown)["code"]))

    def test_resetting_the_password_revokes(self):
        response = self.client.post(
            "/api/v1/account/password-reset/confirm/",
            {
                "uid": urlsafe_base64_encode(str(self.user.pk).encode()),
                "token": password_reset_token_generator.make_token(self.user),
                "password": "An0ther-Passphrase!",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.revoked())

    def test_erasing_the_account_revokes(self):
        erase_account(self.user)
        self.assertTrue(self.revoked())

    def test_other_saves_and_a_login_rehash_do_not_revoke(self):
        self.user.first_name = "Asha"
        self.user.save()
        with override_settings(
            PASSWORD_HASHERS=[
                "django.contrib.auth.hashers.PBKDF2PasswordHasher",
                "django.contrib.auth.hashers.MD5PasswordHasher",
            ]
        ):
            before = self.user.password
            user = User.objects.get(pk=self.user.pk)
            self.assertTrue(user.check_password("S3cure-Passphrase!"))
            self.assertNotEqual(User.objects.get(pk=user.pk).password, before)
        self.assertFalse(self.revoked())

    def test_a_stale_session_cannot_mint_after_a_password_change(self):
        stale = User.objects.get(pk=self.user.pk)
        self.user.set_password("An0ther-Passphrase!")
        self.user.save()
        with self.assertRaises(KeyRefused):
            make_key(stale, "late")

    def test_a_key_minted_while_the_password_is_being_saved_dies_too(self):
        # The window between the first revoke and the row being written:
        # a receiver connected now runs after the app's own, before the write.
        stale = User.objects.get(pk=self.user.pk)

        def mint(**kwargs):
            make_key(stale, "slipped-in")

        self.user.set_password("An0ther-Passphrase!")
        pre_save.connect(mint, sender=User)
        try:
            self.user.save()
        finally:
            pre_save.disconnect(mint, sender=User)
        self.assertEqual(ApiKey.objects.count(), 2)
        self.assertFalse(ApiKey.objects.filter(revoked_at__isnull=True))


class KeyPageTests(ApiTestCase):
    URL = "/admin/api-keys/"

    def setUp(self):
        self.user = staff_user("catalogue", role=ROLE_INVENTORY, mfa=False)
        self.client.force_login(self.user)

    def create(self, code=None, **fields):
        data = {"name": "laptop", "days": 30, "scopes": ["inventory.adjust"], **fields}
        data["code"] = code or totp.totp(TEST_TOTP_SECRET, totp.now())
        return self.client.post(self.URL, data, format="multipart")

    def test_creating_needs_mfa_set_up(self):
        self.assertContains(self.client.get(self.URL), "Set up multi-factor")
        self.assertEqual(self.create().status_code, 403)
        self.assertFalse(ApiKey.objects.exists())

    def test_creating_needs_a_fresh_code_and_shows_the_key_once(self):
        enrol(self.user)
        self.assertContains(self.create(code="000000x"), "not valid")
        self.assertFalse(ApiKey.objects.exists())

        code = totp.totp(TEST_TOTP_SECRET, totp.now())
        response = self.create(code=code)
        secret = response.context["secret"]
        self.assertContains(response, secret)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(self.client.get(self.URL), secret)
        # A re-sent form reuses a spent code, so it cannot mint a second key.
        self.assertContains(self.create(code=code), "not valid")
        self.assertEqual(ApiKey.objects.count(), 1)

    def test_staff_see_and_revoke_only_their_own(self):
        other, _ = make_key(staff_user("boss"), "bosses-key")
        self.assertNotContains(self.client.get(self.URL), "bosses-key")
        response = self.client.post(f"{self.URL}{other.pk}/revoke/")
        self.assertEqual(response.status_code, 404)
        other.refresh_from_db()
        self.assertIsNone(other.revoked_at)

    def test_revoking_needs_a_post(self):
        enrol(self.user)
        key, _ = make_key(self.user, "mine")
        response = self.client.get(f"{self.URL}{key.pk}/revoke/")
        self.assertEqual(response.status_code, 405)
        key.refresh_from_db()
        self.assertIsNone(key.revoked_at)

    def test_the_code_and_the_new_key_stay_out_of_error_reports(self):
        enrol(self.user)
        response = self.create()
        request = response.wsgi_request
        with override_settings(DEBUG=False):
            posted = SafeExceptionReporterFilter().get_post_parameters(request)
        self.assertNotEqual(posted["code"], request.POST["code"])

    def test_staff_managers_may_list_and_revoke_others(self):
        enrol(self.user)
        key, secret = make_key(self.user, "theirs")
        self.client.force_login(staff_user("boss"))
        page = self.client.get(self.URL)
        self.assertContains(page, "theirs")
        self.assertNotContains(page, secret)
        self.client.post(f"{self.URL}{key.pk}/revoke/")
        key.refresh_from_db()
        self.assertIsNotNone(key.revoked_at)

    def test_superusers_are_told_they_cannot_have_one(self):
        root = User.objects.create_superuser("root", "root@example.com", "x" * 12)
        self.client.force_login(root)
        self.assertContains(self.client.get(self.URL), "cannot have API keys")
        self.assertEqual(self.create().status_code, 403)


def _views(resolver, prefix=""):
    for pattern in resolver.url_patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _views(pattern, route)
        else:
            yield route, getattr(pattern.callback, "cls", None)


class OptInTests(ApiTestCase):
    def test_exactly_these_views_accept_a_key(self):
        opted = {
            route: cls
            for route, cls in _views(get_resolver())
            if cls and ApiKeyAuthentication in cls.authentication_classes
        }
        self.assertEqual(
            sorted(opted),
            [
                "api/v1/admin/health/",
                "api/v1/admin/inventory/adjustments/",
                "api/v1/admin/orders/",
                "api/v1/admin/orders/<int:order_id>/",
                "api/v1/admin/orders/<int:order_id>/cancel/",
                "api/v1/admin/orders/<int:order_id>/fulfill/",
                "api/v1/admin/orders/<int:order_id>/refund/",
                "api/v1/admin/products/bulk-price/",
                "api/v1/admin/products/bulk-stock/",
                "api/v1/store/products/",
                "api/v1/store/products/<slug:slug>/",
                "api/v1/store/products/inventory/adjustments/",
            ],
        )
        for route, cls in opted.items():
            with self.subTest(route):
                self.assertIn(ApiKeyThrottle, cls.throttle_classes)
                self.assertTrue(
                    issubclass(cls.permission_classes[0], KeyScopePermission)
                )


class RetrySafetyTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        _, self.secret = make_key(self.user, "plugin")
        self.api = key_client(self.secret)
        self.product, self.variant = make_stock(10)

    def adjust(self, key, delta=3, client=None):
        headers = {} if key is None else {"HTTP_IDEMPOTENCY_KEY": key}
        return (client or self.api).post(
            ADJUST,
            {"product_id": self.product.pk, "delta": delta, "reason": "restock"},
            format="json",
            **headers,
        )

    def stock(self):
        self.variant.refresh_from_db()
        return self.variant.stock

    def test_every_write_a_key_can_make_must_name_the_action(self):
        writes = 0
        for route, cls in _views(get_resolver()):
            if not cls or ApiKeyAuthentication not in cls.authentication_classes:
                continue
            path = "/" + route.replace("<int:order_id>", "1").replace(
                "<slug:slug>", self.product.slug
            )
            for method in ("post", "put", "patch", "delete"):
                scopes = cls.permission_classes[0].scopes
                if method not in cls.http_method_names or not scopes.get(
                    method.upper()
                ):
                    continue
                with self.subTest(method=method, path=path):
                    response = getattr(self.api, method)(path, {}, format="json")
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("Idempotency-Key", response.json()["error"])
                    writes += 1
        self.assertEqual(writes, 10)

    def test_no_other_key_write_accepts_a_preview_flag(self):
        refused = []
        for route, cls in _views(get_resolver()):
            if not cls or ApiKeyAuthentication not in cls.authentication_classes:
                continue
            if "bulk-" in route:
                continue
            path = "/" + route.replace("<int:order_id>", "1").replace(
                "<slug:slug>", self.product.slug
            )
            for method in ("post", "put", "patch", "delete"):
                scopes = cls.permission_classes[0].scopes
                if method not in cls.http_method_names or not scopes.get(
                    method.upper()
                ):
                    continue
                with self.subTest(method=method, path=path):
                    response = getattr(self.api, method)(
                        f"{path}?dry_run=true",
                        {},
                        format="json",
                        HTTP_IDEMPOTENCY_KEY="preview",
                    )
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertIn("not supported here", response.json()["error"])
                    refused.append(path)
        self.assertEqual(len(refused), 8)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_a_keyed_body_that_is_not_an_object_is_refused_every_time(self):
        order = Order.objects.create(
            user=self.make_user(), status="pending", total_amount=Decimal("10.00")
        )
        self.api_login(self.user.username)
        for attempt in range(2):
            with self.subTest(attempt):
                response = self.client.post(
                    f"/api/v1/admin/orders/{order.pk}/cancel/",
                    [1],
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="list-body",
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("JSON object", response.json()["error"])
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    def test_every_keyed_route_states_the_same_key_rule(self):
        order = self.order()
        order.razorpay_payment_id = "pay_1"
        order.save(update_fields=["razorpay_payment_id"])
        client = self.razorpay_mock()
        for name in ("a b", "a/b", " padded", "padded\xa0", "x" * 129):
            with self.subTest(name[:8]):
                answers = [
                    self.adjust(name),
                    self.api.post(
                        f"/api/v1/admin/orders/{order.pk}/refund/",
                        {"reason": "damaged"},
                        format="json",
                        HTTP_IDEMPOTENCY_KEY=name,
                    ),
                ]
                for response in answers:
                    self.assertEqual(response.status_code, 400, response.content)
                    self.assertIn("1 to 128 characters", response.json()["error"])
        client.refund.create.assert_not_called()
        self.assertFalse(Refund.objects.exists())

    def test_a_blank_name_from_a_signed_in_caller_is_refused_not_ignored(self):
        self.api_login(self.user.username)
        response = self.adjust("\xa0", client=self.client)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.stock(), 10)

    def test_an_unstorable_action_name_is_refused(self):
        for name in ("a\x00b", "x" * 129, "a b", "a/b", "é"):
            with self.subTest(name[:5]):
                self.assertEqual(self.adjust(name).status_code, 400)
        self.assertEqual(self.stock(), 10)
        self.assertEqual(self.adjust("x" * 128).status_code, 201)

    def order(self):
        order = Order.objects.create(
            user=self.make_user(username=f"buyer{Order.objects.count()}"),
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("10.00"),
        )
        order.items.create(
            product=self.product,
            variant=self.variant,
            quantity=1,
            price=Decimal("10.00"),
        )
        return order

    def fulfil(self, order, key, to_status="shipped", client=None):
        body = {} if to_status is None else {"to_status": to_status}
        return (client or self.api).post(
            f"/api/v1/admin/orders/{order.pk}/fulfill/",
            body,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_a_key_must_name_the_status_it_wants(self):
        order = self.order()
        refused = self.fulfil(order, "ship", to_status=None)
        self.assertEqual(refused.status_code, 400)
        self.assertIn("to_status", refused.json()["error"])
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")

    def test_a_retry_under_a_new_name_does_not_take_a_second_step(self):
        order = self.order()
        codes = [self.fulfil(order, name).status_code for name in ("one", "two")]
        self.assertEqual(codes, [200, 409])
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(OrderStatusEvent.objects.filter(order=order).count(), 1)

    def test_the_path_and_method_are_part_of_the_action(self):
        first, second = self.order(), self.order()
        for order, expected in ((first, 200), (second, 409)):
            response = self.fulfil(order, "ship")
            self.assertEqual(response.status_code, expected)
        second.refresh_from_db()
        self.assertEqual(second.status, "confirmed")

        detail = f"/api/v1/store/products/{self.product.slug}/"
        for method, expected in (("patch", 200), ("put", 409)):
            response = getattr(self.api, method)(
                detail,
                {"name": "Rose", "description": "d", "category": "Floral"},
                format="json",
                HTTP_IDEMPOTENCY_KEY="edit",
            )
            self.assertEqual(response.status_code, expected, response.content)

    def test_a_retried_create_lists_the_product_once(self):
        def create(stock=5):
            return self.api.post(
                "/api/v1/store/products/",
                {
                    "name": "Oud",
                    "description": "d",
                    "category": "Floral",
                    "variants": [{"name": "50ml", "price": "10.00", "stock": stock}],
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY="create",
            )

        first, again = create(), create()
        other_stock = create(stock=6)
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(first.json(), again.json())
        self.assertEqual(other_stock.status_code, 409)
        self.assertEqual(Product.objects.filter(name="Oud").count(), 1)

    def test_a_retried_photo_upload_is_told_apart_by_its_content(self):
        def upload(colour="red"):
            image = BytesIO()
            Image.new("RGB", (8, 8), colour).save(image, "PNG")
            return self.api.patch(
                f"/api/v1/store/products/{self.product.slug}/",
                {"image": SimpleUploadedFile("a.png", image.getvalue())},
                format="multipart",
                HTTP_IDEMPOTENCY_KEY="photo",
            )

        with override_settings(STORAGES=IN_MEMORY_STORAGES):
            first, again = upload(), upload()
            other_image = upload("blue")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), again.json())
        self.assertEqual(other_image.status_code, 409)

    def test_a_key_cannot_delete_and_a_retried_delete_replays_its_answer(self):
        product = Product.objects.create(
            name="Gone",
            description="d",
            price=Decimal("1.00"),
            size=50,
            stock=0,
            category="Floral",
        )
        path = f"/api/v1/store/products/{product.slug}/"
        refused = self.api.delete(path, HTTP_IDEMPOTENCY_KEY="bin")
        self.assertEqual(refused.status_code, 403)
        self.api_login(self.user.username)
        codes = [
            self.client.delete(path, HTTP_IDEMPOTENCY_KEY="bin").status_code
            for _ in range(2)
        ]
        self.assertEqual(codes, [204, 204])

    def test_a_settled_refund_refuses_another_amount_from_a_key(self):
        order = self.order()
        order.razorpay_payment_id = "pay_1"
        order.save(update_fields=["razorpay_payment_id"])
        Refund.objects.create(
            order=order,
            amount=Decimal("4.00"),
            reason="damaged",
            idempotency_key="r1",
            status=Refund.Status.PROCESSED,
        )
        path = f"/api/v1/admin/orders/{order.pk}/refund/"

        def refund(client, **body):
            return client.post(
                path,
                {"reason": "damaged", **body},
                format="json",
                HTTP_IDEMPOTENCY_KEY="r1",
            )

        self.assertEqual(refund(self.api, amount="5.00").status_code, 409)
        self.assertEqual(refund(self.api, amount="4.00").status_code, 200)
        self.assertEqual(refund(self.api).status_code, 400)
        self.api_login(self.user.username)
        self.assertEqual(refund(self.client, amount="5.00").status_code, 409)
        self.assertEqual(refund(self.client, amount="4.00").status_code, 200)
        self.assertEqual(refund(self.client, reason="other").status_code, 409)

    def test_old_action_names_are_purged_and_recent_ones_kept(self):
        self.adjust("old")
        self.adjust("new")
        IdempotencyRecord.objects.filter(key="old").update(
            created_at=timezone.now() - IDEMPOTENCY_RETENTION - timedelta(minutes=1)
        )
        call_command("purge_notification_outbox", dry_run=True, verbosity=0)
        self.assertEqual(IdempotencyRecord.objects.count(), 2)
        call_command("purge_notification_outbox", verbosity=0)
        self.assertEqual(
            list(IdempotencyRecord.objects.values_list("key", flat=True)), ["new"]
        )

    def test_a_retry_replays_the_first_answer(self):
        first, again = self.adjust("a"), self.adjust("a")
        self.assertEqual((first.status_code, again.status_code), (201, 201))
        self.assertEqual(first.json(), again.json())
        self.assertEqual(self.stock(), 13)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_a_different_body_under_the_same_name_is_refused(self):
        self.adjust("a")
        self.assertEqual(self.adjust("a", delta=4).status_code, 409)
        self.assertEqual(self.stock(), 13)

    def test_a_refused_write_is_not_remembered(self):
        self.assertEqual(self.adjust("a", delta=-11).status_code, 400)
        self.assertFalse(IdempotencyRecord.objects.exists())
        ProductVariant.objects.filter(pk=self.variant.pk).update(stock=20)
        self.assertEqual(self.adjust("a", delta=-11).status_code, 201)

    def test_a_replay_still_needs_the_role(self):
        self.adjust("a")
        self.user.groups.clear()
        self.assertEqual(self.adjust("a").status_code, 403)

    def test_browser_and_jwt_calls_need_no_key(self):
        self.api_login(self.user.username)
        codes = [self.adjust(None, client=self.client).status_code for _ in range(2)]
        self.assertEqual(codes, [201, 201])
        self.assertEqual(self.stock(), 16)
        self.assertFalse(IdempotencyRecord.objects.exists())

    def test_a_jwt_call_that_names_its_action_is_not_repeated(self):
        self.api_login(self.user.username)
        first, again = (self.adjust("a", client=self.client) for _ in range(2))
        self.assertEqual((first.status_code, again.status_code), (201, 201))
        self.assertEqual(first.json(), again.json())
        self.assertEqual(self.adjust("a", 4, client=self.client).status_code, 409)
        self.assertEqual(self.adjust("a b", client=self.client).status_code, 400)
        self.assertEqual(self.stock(), 13)

    def test_a_blank_name_is_refused_rather_than_ignored(self):
        self.api_login(self.user.username)
        response = self.adjust("", client=self.client)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("1 to 128 characters", response.json()["error"])
        self.assertEqual(self.stock(), 10)

    def test_the_other_stock_route_is_another_request(self):
        self.adjust("a")
        response = self.api.post(
            "/api/v1/store/products/inventory/adjustments/",
            {"product_id": self.product.pk, "delta": 3, "reason": "restock"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="a",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.stock(), 13)

    def test_the_user_row_is_locked_before_the_record_that_references_it(self):
        records_at_lock = []

        def locking(user):
            records_at_lock.append(IdempotencyRecord.objects.count())
            return lock_user(user)

        with (
            patch.object(idempotency, "lock_user", side_effect=locking),
            CaptureQueriesContext(connection) as queries,
        ):
            self.adjust("a")
        self.assertEqual(records_at_lock, [0])
        # SQLite emits no row locks, so only PostgreSQL can show this one.
        if connection.vendor == "postgresql":
            self.assertTrue(
                any(
                    'FROM "auth_user"' in q["sql"] and "FOR NO KEY UPDATE" in q["sql"]
                    for q in queries
                )
            )

    def test_a_dry_run_needs_no_name_and_leaves_no_trace(self):
        audits = AuditEvent.objects.count()
        for path, item, expected in [
            (
                "/api/v1/admin/products/bulk-stock/",
                {"delta": -4, "reason": "damage"},
                {"current_stock": 10, "resulting_stock": 6},
            ),
            (
                "/api/v1/admin/products/bulk-price/",
                {"price": "450"},
                {"resulting_price": "450.00"},
            ),
        ]:
            with self.subTest(path):
                body = {"items": [{"product_id": self.product.pk, **item}]}
                response = self.api.post(f"{path}?dry_run=true", body, format="json")
                self.assertEqual(response.status_code, 200, response.content)
                self.assertLessEqual(
                    expected.items(), response.json()["preview"][0].items()
                )
                self.assertEqual(AuditEvent.objects.count(), audits)
        self.assertEqual(self.stock(), 10)
        self.assertFalse(IdempotencyRecord.objects.exists())

    def test_a_dry_run_flag_does_not_excuse_other_writes(self):
        for query in (
            "dry_run=true",
            "dry_run=false",
            "dryRun=true",
            "dry-run=1",
            "dry_run%20=true",
        ):
            with self.subTest(query):
                response = self.api.post(
                    f"{ADJUST}?{query}",
                    {"product_id": self.product.pk, "delta": 3, "reason": "restock"},
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="preview",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("not supported here", response.json()["error"])
                self.assertEqual(self.stock(), 10)

    def test_a_preview_flag_in_the_body_does_not_write(self):
        adjustment = {"product_id": self.product.pk, "delta": 3, "reason": "restock"}
        order = Order.objects.create(
            user=self.make_user(),
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("500.00"),
            razorpay_payment_id="pay_1",
        )
        gateway = self.razorpay_mock()
        refund = f"/api/v1/admin/orders/{order.pk}/refund/"
        for path, body, format_, name in [
            (ADJUST, adjustment, "json", "dry_run"),
            (ADJUST, adjustment, "multipart", "Dry-Run "),
            (refund, {"reason": "Damaged"}, "json", "dry_run"),
            (refund, {"reason": "Damaged"}, "multipart", "dryRun"),
        ]:
            with self.subTest(path=path, format=format_):
                response = self.api.post(
                    path,
                    {**body, name: "true"},
                    format=format_,
                    HTTP_IDEMPOTENCY_KEY="preview",
                )
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("not supported here", response.json()["error"])
        gateway.refund.create.assert_not_called()
        self.assertFalse(Refund.objects.exists())
        self.assertEqual(self.stock(), 10)

    def test_bulk_stock_and_price_replay(self):
        stock = {
            "items": [{"product_id": self.product.pk, "delta": 2, "reason": "restock"}]
        }
        price = {"items": [{"product_id": self.product.pk, "price": "450.00"}]}
        for name, path, body in [
            ("s", "/api/v1/admin/products/bulk-stock/", stock),
            ("p", "/api/v1/admin/products/bulk-price/", price),
        ]:
            with self.subTest(path):
                answers = [
                    self.api.post(path, body, format="json", HTTP_IDEMPOTENCY_KEY=name)
                    for _ in range(2)
                ]
                self.assertEqual(answers[0].json(), answers[1].json())
        self.assertEqual(self.stock(), 12)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_a_fulfil_retry_does_not_take_a_second_step(self):
        order = Order.objects.create(
            user=self.make_user(),
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("10.00"),
        )
        product, variant = self.product, self.variant
        order.items.create(
            product=product, variant=variant, quantity=1, price=Decimal("10.00")
        )
        answers = [self.fulfil(order, "ship-1") for _ in range(2)]
        self.assertEqual([a.status_code for a in answers], [200, 200])
        self.assertEqual(answers[0].json(), answers[1].json())
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(OrderStatusEvent.objects.filter(order=order).count(), 1)


@skipUnless(connection.vendor == "postgresql", "needs real row and index locks")
@ApiSettings
class KeyConcurrencyTests(TransactionTestCase):
    def race(self, call, count=2):
        barrier = threading.Barrier(count)
        results = []

        def run():
            try:
                barrier.wait(timeout=10)
                results.append(call())
            finally:
                connection.close()

        threads = [threading.Thread(target=run) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        return results

    def test_concurrent_retries_move_stock_once(self):
        user = staff_user()
        _, secret = make_key(user, "plugin")
        product, variant = make_stock(10)
        body = {"product_id": product.pk, "delta": 3, "reason": "restock"}

        answers = self.race(
            lambda: (
                key_client(secret)
                .post(ADJUST, body, format="json", HTTP_IDEMPOTENCY_KEY="same")
                .json()
            ),
            count=4,
        )

        variant.refresh_from_db()
        self.assertEqual(variant.stock, 13)
        self.assertEqual(len(answers), 4)
        self.assertEqual([a for a in answers if a != answers[0]], [])

    def test_concurrent_fulfils_take_one_step(self):
        user = staff_user()
        _, secret = make_key(user, "plugin")
        product, variant = make_stock(10)
        for names, expected in (
            (["same", "same"], [200, 200]),
            (["one", "two"], [200, 409]),
        ):
            with self.subTest(names):
                order = Order.objects.create(
                    user=user,
                    status="confirmed",
                    payment_status="captured",
                    total_amount=Decimal("10.00"),
                )
                order.items.create(
                    product=product, variant=variant, quantity=1, price=Decimal("10.00")
                )
                keys = iter(names)
                path = f"/api/v1/admin/orders/{order.pk}/fulfill/"

                def call(keys=keys, path=path):
                    return (
                        key_client(secret)
                        .post(
                            path,
                            {"to_status": "shipped"},
                            format="json",
                            HTTP_IDEMPOTENCY_KEY=next(keys),
                        )
                        .status_code
                    )

                self.assertEqual(sorted(self.race(call)), expected)
                order.refresh_from_db()
                self.assertEqual(order.status, "shipped")
                self.assertEqual(
                    OrderStatusEvent.objects.filter(order=order).count(), 1
                )

    def test_no_key_survives_a_concurrent_mfa_disable(self):
        for attempt in range(10):
            user = staff_user(f"disabler{attempt}")
            device = TOTPDevice.objects.get(user=user)

            def disable(device=device):
                with transaction.atomic():
                    device.enabled = False
                    device.save(update_fields=["enabled"])

            jobs = iter([partial(make_key, user, "raced"), disable])

            def one(jobs=jobs):
                with suppress(KeyRefused):
                    next(jobs)()

            self.race(one)
            self.assertFalse(
                ApiKey.objects.filter(user=user, revoked_at__isnull=True).exists()
            )

    def test_no_key_survives_a_concurrent_password_change(self):
        for attempt in range(10):
            user = staff_user(f"racer{attempt}")
            stale = User.objects.get(pk=user.pk)
            changer = User.objects.get(pk=user.pk)
            changer.set_password("An0ther-Passphrase!")
            jobs = iter([partial(make_key, stale, "raced"), changer.save])

            def one(jobs=jobs):
                with suppress(KeyRefused):
                    next(jobs)()

            self.race(one)
            self.assertFalse(
                ApiKey.objects.filter(user=user, revoked_at__isnull=True).exists()
            )

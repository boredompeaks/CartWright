"""Staff API keys: authority, lifetime, where they work, and retry safety."""

import threading
from contextlib import suppress
from datetime import timedelta
from decimal import Decimal
from functools import partial
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import connection, transaction
from django.db.models.signals import pre_save
from django.test import TransactionTestCase, override_settings
from django.urls import URLResolver, get_resolver
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from accounts.api_key_auth import ApiKeyAuthentication
from accounts.api_key_throttle import ApiKeyThrottle
from accounts.api_keys import KeyRefused, create_key, revoke_key
from accounts.models import ApiKey, TOTPDevice
from accounts.services import erase_account
from accounts.tokens import password_reset_token_generator
from common import totp
from common.models import AuditEvent, IdempotencyRecord
from common.roles import ROLE_ADMIN, ROLE_INVENTORY, ROLE_SUPPORT
from common.sentry import build_before_send
from common.testing import TEST_TOTP_SECRET, ApiSettings, ApiTestCase
from orders.models import Order, OrderStatusEvent
from products.models import Product, ProductVariant, StockMovement

ORDERS = "/api/v1/admin/orders/"
ADJUST = "/api/v1/admin/inventory/adjustments/"


def staff_user(username="operator", role=ROLE_ADMIN, **flags):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="S3cure-Passphrase!",
        is_staff=True,
        **flags,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def key_client(secret, **defaults):
    client = APIClient(**defaults)
    client.credentials(HTTP_AUTHORIZATION=f"Api-Key {secret}")
    return client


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
        self.key, self.secret = create_key(self.user, "plugin")
        self.api = key_client(self.secret)

    def test_the_secret_is_not_stored(self):
        self.assertTrue(self.secret.startswith("cwk_"))
        self.assertEqual(self.key.prefix, self.secret[:12])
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
            "scoped": lambda: ApiKey.objects.update(scopes=["orders.read"]),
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
                self.assertIn(response.status_code, (401, 403))

    def test_a_key_does_not_open_the_admin_pages_or_make_keys(self):
        response = self.api.post("/admin/api-keys/", {"name": "another"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])
        self.assertEqual(ApiKey.objects.count(), 1)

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
                "key_prefix": self.secret[:12],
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
        _, self.secret = create_key(self.user, "plugin")

    def test_each_key_has_its_own_budget(self):
        _, other = create_key(self.user, "second")
        with patch.dict(SimpleRateThrottle.THROTTLE_RATES, {"api_key": "2/min"}):
            codes = [key_client(self.secret).get(ORDERS).status_code for _ in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            self.assertEqual(key_client(other).get(ORDERS).status_code, 200)

    @override_settings(API_KEY_FAILURE_THROTTLE_RATE="2/min")
    def test_refused_keys_spend_a_per_client_budget(self):
        guesser = key_client("cwk_wrong", REMOTE_ADDR="203.0.113.7")
        codes = [guesser.get(ORDERS).status_code for _ in range(3)]
        self.assertEqual(codes, [401, 401, 429])
        same_ip = key_client(self.secret, REMOTE_ADDR="203.0.113.7")
        self.assertEqual(same_ip.get(ORDERS).status_code, 429)
        elsewhere = key_client(self.secret, REMOTE_ADDR="203.0.113.8")
        self.assertEqual(elsewhere.get(ORDERS).status_code, 200)


class KeyLifecycleTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.key, _ = create_key(self.user, "plugin")

    def revoked(self):
        self.key.refresh_from_db()
        return self.key.revoked_at is not None

    def test_default_and_maximum_lifetime(self):
        lifetime = self.key.expires_at - self.key.created_at
        self.assertEqual(round(lifetime.total_seconds() / 86400), 90)
        create_key(self.user, "year", 365)
        for days in (0, 366):
            with self.subTest(days), self.assertRaises(KeyRefused):
                create_key(self.user, "bad", days)

    def test_superusers_and_non_staff_get_no_key(self):
        root = User.objects.create_superuser("root", "root@example.com", "x" * 12)
        shopper = self.make_user()
        for user in (root, shopper):
            with self.subTest(user.username), self.assertRaises(KeyRefused):
                create_key(user, "no")

    def test_changing_the_password_revokes(self):
        self.user.set_password("An0ther-Passphrase!")
        self.user.save()
        self.assertTrue(self.revoked())
        event = AuditEvent.objects.get(event_type="auth.api_key_revoked")
        self.assertEqual(event.detail["key_id"], self.key.pk)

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
            create_key(stale, "late")

    def test_a_key_minted_while_the_password_is_being_saved_dies_too(self):
        # The window between the first revoke and the row being written:
        # a receiver connected now runs after the app's own, before the write.
        stale = User.objects.get(pk=self.user.pk)

        def mint(**kwargs):
            create_key(stale, "slipped-in")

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
        self.user = staff_user("catalogue", role=ROLE_INVENTORY)
        self.client.force_login(self.user)

    def enrol(self):
        TOTPDevice.objects.create(
            user=self.user,
            secret=TEST_TOTP_SECRET,
            enabled=True,
            confirmed_at=timezone.now(),
        )

    def create(self, code=None, **fields):
        data = {"name": "laptop", "days": 30, **fields}
        data["code"] = code or totp.totp(TEST_TOTP_SECRET, totp.now())
        return self.client.post(self.URL, data, format="multipart")

    def test_creating_needs_mfa_set_up(self):
        self.assertContains(self.client.get(self.URL), "Set up multi-factor")
        self.assertEqual(self.create().status_code, 403)
        self.assertFalse(ApiKey.objects.exists())

    def test_creating_needs_a_fresh_code_and_shows_the_key_once(self):
        self.enrol()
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
        other, _ = create_key(staff_user("boss"), "bosses-key")
        self.assertNotContains(self.client.get(self.URL), "bosses-key")
        response = self.client.post(f"{self.URL}{other.pk}/revoke/")
        self.assertEqual(response.status_code, 404)
        other.refresh_from_db()
        self.assertIsNone(other.revoked_at)

    def test_staff_managers_may_list_and_revoke_others(self):
        key, secret = create_key(self.user, "theirs")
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


class RetrySafetyTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        _, self.secret = create_key(self.user, "plugin")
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

    def test_a_key_must_name_the_action(self):
        for path in (
            ADJUST,
            "/api/v1/admin/products/bulk-price/",
            "/api/v1/admin/products/bulk-stock/",
            "/api/v1/admin/orders/1/fulfill/",
        ):
            with self.subTest(path):
                response = self.api.post(path, {}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("Idempotency-Key", response.json()["error"])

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
        path = f"/api/v1/admin/orders/{order.pk}/fulfill/"
        answers = [self.api.post(path, HTTP_IDEMPOTENCY_KEY="ship-1") for _ in range(2)]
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
        _, secret = create_key(user, "plugin")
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

    def test_no_key_survives_a_concurrent_password_change(self):
        for attempt in range(10):
            user = staff_user(f"racer{attempt}")
            stale = User.objects.get(pk=user.pk)
            changer = User.objects.get(pk=user.pk)
            changer.set_password("An0ther-Passphrase!")
            jobs = iter([partial(create_key, stale, "raced"), changer.save])

            def one(jobs=jobs):
                with suppress(KeyRefused):
                    next(jobs)()

            self.race(one)
            self.assertFalse(
                ApiKey.objects.filter(user=user, revoked_at__isnull=True).exists()
            )

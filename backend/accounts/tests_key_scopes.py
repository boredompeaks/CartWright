"""What one API key may do: its scopes, its mode, who may make it and what is kept."""

import logging
import sys
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, User
from django.core.management import CommandError, call_command
from django.test import RequestFactory, override_settings
from django.urls import get_resolver
from django.utils import timezone
from rest_framework.decorators import api_view, authentication_classes
from rest_framework.response import Response

from accounts.api_key_auth import (
    PUBLIC,
    ApiKeyAuthentication,
    RefuseStrayApiKeyMiddleware,
    accepts_api_key,
)
from accounts.api_key_throttle import ApiKeyThrottle
from accounts.api_keys import KeyRefused, create_key
from accounts.models import ApiKey
from accounts.tests_api_keys import (
    ADJUST,
    ORDERS,
    _views,
    enrol,
    key_client,
    make_key,
    make_stock,
    staff_user,
)
from common import totp
from common.gateway_mode import install_mode
from common.middleware import RequestIDFormatter
from common.models import AuditEvent
from common.permissions import user_has_capability
from common.redact import redact_api_keys
from common.roles import (
    CAPABILITY_ROLES,
    KEY_SCOPES,
    ROLE_ADMIN,
    ROLE_FINANCE,
    ROLE_INVENTORY,
    ROLE_SUPPORT,
)
from common.testing import TEST_TOTP_SECRET, ApiTestCase

KEYS = "/api/v1/admin/keys/"
PRODUCTS = "/api/v1/store/products/"


def unspent_code():
    """The next step's code: signing in spent the current one."""
    return totp.totp(TEST_TOTP_SECRET, totp.now() + totp.STEP)


def path_for(route, slug="none"):
    return "/" + route.replace("<int:order_id>", "1").replace("<int:pk>", "1").replace(
        "<slug:slug>", slug
    )


class ScopeTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.product, self.variant = make_stock()

    def client_with(self, *scopes):
        return key_client(make_key(self.user, scopes=scopes)[1])

    def test_every_route_refuses_a_key_without_the_scope_it_declares(self):
        """The whole URL conf, so a new route cannot be forgotten."""
        checked = 0
        for route, cls in _views(get_resolver()):
            if not cls or ApiKeyAuthentication not in cls.authentication_classes:
                continue
            for method, scope in cls.permission_classes[0].scopes.items():
                if method.lower() not in cls.http_method_names or scope == PUBLIC:
                    continue
                other = next(s for s in sorted(KEY_SCOPES) if s != scope)
                call = getattr(self.client_with(other), method.lower())
                with self.subTest(route=route, method=method):
                    response = call(path_for(route, self.product.slug), {})
                    self.assertEqual(response.status_code, 403)
                    self.assertIn(scope, str(response.json()))
                    checked += 1
        self.assertGreater(checked, 12)

    def test_every_other_api_route_refuses_every_key(self):
        key = make_key(self.user)[1]
        refused = 0
        for route, cls in _views(get_resolver()):
            if (
                not route.startswith("api/v1/")
                or "<uuid" in route
                or (cls and ApiKeyAuthentication in cls.authentication_classes)
            ):
                continue
            with self.subTest(route):
                response = key_client(key).get(path_for(route))
                # A converter these paths do not fill, or a regex mount.
                if response.status_code != 404:
                    self.assertEqual(response.status_code, 401)
                    refused += 1
        self.assertGreater(refused, 40)

    def test_a_route_that_reads_keys_but_declares_no_scope_refuses_them(self):
        @api_view(["GET"])
        @authentication_classes([ApiKeyAuthentication])
        def undeclared(request):
            return Response()

        header = {"HTTP_AUTHORIZATION": f"ApiKey {make_key(self.user)[1]}"}
        request = RequestFactory().get("/", **header)
        gate = RefuseStrayApiKeyMiddleware(undeclared)
        self.assertEqual(
            gate.process_view(request, undeclared, (), {}).status_code, 401
        )

    def test_a_scope_does_only_its_own_work(self):
        api = self.client_with("orders.read")
        self.assertEqual(api.get(ORDERS).status_code, 200)
        stock = api.post(
            ADJUST,
            {"product_id": self.product.pk, "delta": 1, "reason": "restock"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="a",
        )
        self.assertEqual(stock.status_code, 403)
        self.variant.refresh_from_db()
        self.assertEqual(self.variant.stock, 10)

    def test_the_users_role_still_limits_the_scope(self):
        api = self.client_with("orders.read")
        self.user.groups.set([Group.objects.get_or_create(name=ROLE_INVENTORY)[0]])
        self.assertEqual(api.get(ORDERS).status_code, 403)

    def test_a_refusal_names_what_is_missing_and_what_to_do(self):
        api = self.client_with("orders.read")
        lacking = api.post(f"{ORDERS}1/cancel/", HTTP_IDEMPOTENCY_KEY="a")
        self.assertEqual(lacking.status_code, 403)
        self.assertIn("orders.cancel scope", lacking.json()["error"])
        self.assertIn("create a new key", lacking.json()["error"])

        self.user.groups.set([Group.objects.get_or_create(name=ROLE_INVENTORY)[0]])
        demoted = api.get(ORDERS)

        self.assertEqual(demoted.status_code, 403)
        self.assertIn("Your role does not allow orders.read.", demoted.json()["error"])
        refused = AuditEvent.objects.filter(event_type="auth.api_key_refused")
        self.assertEqual(refused.order_by("pk").last().detail["reason"], "role")

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.redis.RedisCache",
                "LOCATION": "redis://127.0.0.1:1/0",
            }
        }
    )
    def test_a_scope_refusal_stays_a_refusal_with_the_cache_down(self):
        api = self.client_with("orders.read")
        with self.assertLogs("accounts.api_keys", "WARNING") as logs:
            answer = api.post(f"{ORDERS}1/cancel/", HTTP_IDEMPOTENCY_KEY="a")
        self.assertEqual(answer.status_code, 403)
        self.assertIn("orders.cancel", answer.json()["error"])
        self.assertIn("reason=scope", logs.output[0])

    def test_a_capability_checked_inside_a_view_is_limited_too(self):
        """Stock is private to staff who may adjust it."""
        for scope, seen in (("inventory.adjust", True), ("orders.read", False)):
            key = make_key(self.user, scopes=[scope])[0]
            user = User.objects.get(pk=self.user.pk)
            self.assertTrue(user_has_capability(user, "inventory.adjust"))
            user.acting_api_key = key
            with self.subTest(scope):
                self.assertEqual(user_has_capability(user, "inventory.adjust"), seen)

    def test_editing_products_includes_their_staff_view_and_not_deleting(self):
        api = self.client_with("products.write")
        detail = f"{PRODUCTS}{self.product.slug}/"
        self.variant.is_active = False
        self.variant.save()
        self.assertEqual(api.get(detail).status_code, 200)
        self.assertEqual(self.client_with("orders.read").get(detail).status_code, 404)
        gone = api.delete(detail, HTTP_IDEMPOTENCY_KEY="bin")
        self.assertEqual(gone.status_code, 403)
        self.product.refresh_from_db()

    def test_customer_staff_and_settings_capabilities_never_reach_a_key(self):
        never = {
            "staff.manage",
            "settings.manage",
            "platform.configure",
            "customers.read",
        }
        self.assertFalse(KEY_SCOPES & never)
        self.assertLessEqual(KEY_SCOPES, set(CAPABILITY_ROLES))
        for scope in never:
            with self.subTest(scope):
                with self.assertRaises(KeyRefused):
                    create_key(self.user, "plugin", scopes=[scope])
                with self.assertRaises(ValueError):
                    accepts_api_key(scope)
        with self.assertRaises(ValueError):
            accepts_api_key()

    def test_a_stored_scope_that_is_not_grantable_gives_nothing(self):
        key, secret = make_key(self.user, scopes=["orders.read"])
        for scopes in (["customers.read"], [], "orders.read", {"orders.read": 1}):
            ApiKey.objects.filter(pk=key.pk).update(scopes=scopes)
            with self.subTest(scopes):
                self.assertEqual(key_client(secret).get(ORDERS).status_code, 403)

    def test_a_key_from_the_first_release_works_except_for_refunds(self):
        key, secret = make_key(self.user)
        ApiKey.objects.filter(pk=key.pk).update(
            scopes=None, mode="", refund_limit=None, refund_daily_limit=None
        )
        api = key_client(secret)
        self.assertEqual(api.get(ORDERS).status_code, 200)
        refund = api.post(
            f"{ORDERS}1/refund/",
            {"amount": "1.00", "reason": "r"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="r",
        )
        self.assertEqual(refund.status_code, 403)

    def test_both_header_spellings_work_and_nothing_else_does(self):
        secret = make_key(self.user)[1]
        for spelling in ("ApiKey", "Api-Key", "apikey"):
            with self.subTest(spelling):
                self.client.credentials(HTTP_AUTHORIZATION=f"{spelling} {secret}")
                self.assertEqual(self.client.get(ORDERS).status_code, 200)
        self.client.credentials()
        without = self.client.get(ORDERS).status_code
        self.assertIn(without, (401, 403))
        self.client.cookies["api_key"] = secret
        for name in ("api_key", "token", "key"):
            with self.subTest(name):
                answer = self.client.get(ORDERS, {name: secret})
                self.assertEqual(answer.status_code, without)

    @patch.object(ApiKeyThrottle, "write_rate", "2/min")
    def test_reads_and_writes_have_separate_budgets(self):
        api = self.client_with("orders.read", "orders.cancel")
        codes = [
            api.post(f"{ORDERS}999/cancel/", HTTP_IDEMPOTENCY_KEY=str(n)).status_code
            for n in range(3)
        ]
        self.assertEqual(codes, [404, 404, 429])
        self.assertEqual(api.get(ORDERS).status_code, 200)


class ModeTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()

    def test_a_key_works_only_beside_the_gateway_keys_it_was_made_with(self):
        with override_settings(RAZORPAY_KEY_ID="rzp_live_x"):
            self.assertEqual(install_mode(), "live")
            live = make_key(self.user)[1]
            self.assertTrue(live.startswith("cw_live_"))
            self.assertEqual(key_client(live).get(ORDERS).status_code, 200)
        for gateway in ("rzp_test_CI_DUMMY", ""):
            with self.subTest(gateway), override_settings(RAZORPAY_KEY_ID=gateway):
                self.assertEqual(key_client(live).get(ORDERS).status_code, 401)
                test = make_key(self.user)[1]
                self.assertTrue(test.startswith("cw_test_"))
                self.assertEqual(key_client(test).get(ORDERS).status_code, 200)
        with override_settings(RAZORPAY_KEY_ID="rzp_live_x"):
            self.assertEqual(key_client(test).get(ORDERS).status_code, 401)


class GrantTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()

    def refusal(self, **grant):
        with self.assertRaises(KeyRefused) as refused:
            create_key(self.user, "plugin", **grant)
        self.assertFalse(ApiKey.objects.exists())
        return str(refused.exception)

    def test_nobody_can_give_a_scope_they_do_not_hold(self):
        self.user.groups.set([Group.objects.get_or_create(name=ROLE_SUPPORT)[0]])
        self.assertIn("inventory.adjust", self.refusal(scopes=["inventory.adjust"]))
        create_key(self.user, "plugin", scopes=["orders.read"])

    def test_a_key_needs_a_scope_and_it_must_exist(self):
        self.assertIn("at least one", self.refusal(scopes=[]))
        self.assertIn("orders.raed", self.refusal(scopes=["orders.raed"]))

    def test_refunds_need_both_limits_and_sensible_ones(self):
        ten, five = Decimal("10.00"), Decimal("5.00")
        for each, daily in [
            (None, None),
            (ten, None),
            (None, ten),
            (ten, five),
            (Decimal(0), five),
            (Decimal(-1), five),
            (Decimal("1.001"), five),
            (Decimal("NaN"), five),
            (five, Decimal("Infinity")),
            (five, Decimal(10) ** 8),
        ]:
            with self.subTest(each=each, daily=daily):
                self.refusal(
                    scopes=["refunds.create"],
                    refund_limit=each,
                    refund_daily_limit=daily,
                )
        self.refusal(scopes=["orders.read"], refund_limit=five)
        key, _ = create_key(
            self.user,
            "plugin",
            scopes=["refunds.create"],
            refund_limit=Decimal("0.01"),
            refund_daily_limit=five,
        )
        self.assertEqual(key.refund_currency, "INR")


class RefusalRecordTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.key, self.secret = make_key(self.user, scopes=["orders.read"])

    def reasons(self):
        return [
            event.detail["reason"]
            for event in AuditEvent.objects.filter(
                event_type="auth.api_key_refused"
            ).order_by("pk")
        ]

    def test_a_refused_known_key_is_recorded_once_a_minute_per_reason(self):
        api = key_client(self.secret)
        for _ in range(3):
            api.post(f"{ORDERS}1/cancel/", HTTP_IDEMPOTENCY_KEY="a")
        self.assertEqual(self.reasons(), ["scope"])
        ApiKey.objects.update(expires_at=timezone.now())
        for _ in range(3):
            api.get(ORDERS)
        self.assertEqual(self.reasons(), ["scope", "expired"])
        event = AuditEvent.objects.filter(event_type="auth.api_key_refused").last()
        self.assertEqual(event.detail["key_id"], self.key.pk)
        self.assertEqual(event.detail["key_name"], "plugin")

    def test_each_reason_is_told_apart(self):
        product, _ = make_stock()
        key_client(self.secret).delete(f"{PRODUCTS}{product.slug}/")
        user = User.objects.filter(pk=self.user.pk)
        for undo, kill in [
            (
                lambda: user.update(is_active=True),
                lambda: user.update(is_active=False),
            ),
            (
                lambda: ApiKey.objects.update(mode="test"),
                lambda: ApiKey.objects.update(mode="live"),
            ),
            (None, lambda: ApiKey.objects.update(revoked_at=timezone.now())),
        ]:
            kill()
            self.assertEqual(key_client(self.secret).get(ORDERS).status_code, 401)
            if undo:
                undo()
        self.assertEqual(self.reasons(), ["method", "owner", "mode", "revoked"])

    def test_a_head_request_is_not_a_way_in(self):
        answer = key_client(self.secret).head(ORDERS)
        self.assertEqual(answer.status_code, 405)

    def test_a_made_up_key_is_not_recorded(self):
        key_client("cw_test_" + "x" * 43).get(ORDERS)
        self.assertEqual(self.reasons(), [])


class KeyTrailTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.product, _ = make_stock()
        self.key, self.secret = make_key(self.user)

    def test_what_a_key_wrote_says_which_key(self):
        key_client(self.secret).post(
            "/api/v1/admin/products/bulk-price/",
            {"items": [{"product_id": self.product.pk, "price": "450.00"}]},
            format="json",
            HTTP_IDEMPOTENCY_KEY="a",
        )
        event = AuditEvent.objects.get(event_type="catalogue.updated")
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.detail["via_key"], {"id": self.key.pk, "name": "plugin"})
        self.assertIn(
            f"Via API key #{self.key.pk} (plugin)",
            LogEntry.objects.get().change_message,
        )

    def test_the_same_write_by_a_person_names_no_key(self):
        self.api_login(self.user.username)
        self.client.post(
            "/api/v1/admin/products/bulk-price/",
            {"items": [{"product_id": self.product.pk, "price": "450.00"}]},
            format="json",
        )
        event = AuditEvent.objects.get(event_type="catalogue.updated")
        self.assertNotIn("via_key", event.detail)
        self.assertNotIn("API key", LogEntry.objects.get().change_message)

    def test_no_log_line_holds_a_key(self):
        formatter = RequestIDFormatter("%(message)s")
        for secret in (self.secret, "cwk_" + "x" * 43, "cw_live_" + "-_" * 21 + "y"):
            try:
                raise ValueError(secret)
            except ValueError as error:
                record = logging.LogRecord(
                    "x",
                    logging.ERROR,
                    "f",
                    1,
                    "header %s",
                    (f"ApiKey {secret}",),
                    (ValueError, error, error.__traceback__),
                )
            line = formatter.format(record)
            with self.subTest(secret[:8]):
                self.assertNotIn(secret, line)
                self.assertNotIn(secret[16:], line)
                self.assertEqual(line.count("[api key]"), 2)

    def test_the_visible_prefix_survives_redaction(self):
        self.assertEqual(redact_api_keys(self.key.prefix), self.key.prefix)


class KeyApiTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()
        self.api_login(self.user.username)

    def create(self, **fields):
        body = {
            "name": "plugin",
            "scopes": ["orders.read"],
            "code": unspent_code(),
            **fields,
        }
        return self.client.post(KEYS, body, format="json")

    def test_create_shows_the_key_once(self):
        response = self.create(
            scopes=["orders.read", "refunds.create"],
            refund_limit="10.00",
            refund_daily_limit="50.00",
            days=7,
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        secret = response.json()["key"]
        self.assertEqual(key_client(secret).get(ORDERS).status_code, 200)
        key = ApiKey.objects.get()
        self.assertEqual(key.user, self.user)
        self.assertLess(key.expires_at, timezone.now() + timedelta(days=8))
        listed = self.client.get(KEYS)
        self.assertNotIn(secret, listed.content.decode())
        self.assertEqual(listed.json()[0]["scopes"], ["orders.read", "refunds.create"])
        self.assertEqual(listed.json()[0]["refund_daily_limit"], "50.00")
        for detail in AuditEvent.objects.values_list("detail", flat=True):
            self.assertNotIn(secret, str(detail))

    def test_create_needs_a_fresh_code(self):
        for code in ("000000x", ""):
            with self.subTest(code):
                self.assertEqual(self.create(code=code).status_code, 400)
        code = unspent_code()
        codes = [self.create(code=code).status_code for _ in range(2)]
        self.assertEqual(codes, [201, 400])
        self.assertEqual(ApiKey.objects.count(), 1)

    def test_a_mistake_in_the_request_does_not_spend_the_code(self):
        self.assertEqual(self.create(scopes=["customers.read"]).status_code, 400)
        self.assertEqual(self.create(scopes=["refunds.create"]).status_code, 400)
        self.assertEqual(self.create().status_code, 201)

    def test_a_person_without_mfa_cannot_create_one(self):
        self.user.totp_device.delete()
        response = self.create()
        self.assertEqual(response.status_code, 400)
        self.assertIn("multi-factor", response.json()["error"])

    def test_revoke_is_for_your_own_keys_unless_you_manage_staff(self):
        mine, secret = make_key(self.user)
        clerk = staff_user("clerk", role=ROLE_FINANCE)
        theirs, _ = make_key(clerk, scopes=["orders.read"])
        for _ in range(2):
            answer = self.client.post(f"{KEYS}{mine.pk}/revoke/")
            self.assertEqual(answer.status_code, 200)
            self.assertIsNotNone(answer.json()["revoked_at"])
        self.assertEqual(key_client(secret).get(ORDERS).status_code, 401)
        self.assertEqual(
            self.client.post(f"{KEYS}{theirs.pk}/revoke/").status_code, 200
        )

        other, _ = make_key(self.user)
        self.api_login("clerk")
        self.assertEqual(
            [row["owner"] for row in self.client.get(KEYS).json()], ["clerk"]
        )
        self.assertEqual(self.client.post(f"{KEYS}{other.pk}/revoke/").status_code, 404)

    def test_neither_a_key_nor_a_customer_gets_in(self):
        key, secret = make_key(self.user)
        api = key_client(secret)
        for method, path in [
            ("get", KEYS),
            ("post", KEYS),
            ("post", f"{KEYS}{key.pk}/revoke/"),
        ]:
            with self.subTest(method=method, path=path):
                self.assertEqual(getattr(api, method)(path).status_code, 401)
        self.make_user(username="buyer")
        self.api_login("buyer")
        self.assertEqual(self.client.get(KEYS).status_code, 403)
        self.client.credentials()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(KEYS).status_code, 401)


class KeyCommandTests(ApiTestCase):
    def setUp(self):
        self.user = staff_user()

    def run_command(self, *args):
        out = StringIO()
        call_command("api_keys", *args, stdout=out, stderr=StringIO())
        return out.getvalue().strip()

    def test_create_list_and_revoke(self):
        code = totp.totp(TEST_TOTP_SECRET, totp.now())
        secret = self.run_command(
            "create",
            "operator",
            "nightly",
            "--scope=orders.read",
            "--scope=refunds.create",
            "--refund-limit=5",
            "--refund-daily-limit=20",
            f"--code={code}",
        )
        self.assertEqual(key_client(secret).get(ORDERS).status_code, 200)
        listed = self.run_command("list", "--username=operator")
        self.assertIn("nightly", listed)
        self.assertNotIn(secret, listed)
        self.assertEqual(self.run_command("list", "--username=nobody"), "")
        self.run_command("revoke", str(ApiKey.objects.get().pk))
        self.assertEqual(key_client(secret).get(ORDERS).status_code, 401)
        self.assertIn("revoked", self.run_command("list"))

    def test_mistakes_are_explained(self):
        base = ("create", "operator", "nightly", "--scope=orders.read")
        for args in [
            (*base, "--code=000000x"),
            ("create", "nobody", "n", "--scope=orders.read", "--code=1"),
            ("create", "operator", "n" * 61, "--scope=orders.read", "--code=1"),
            ("create", "operator", "n", "--scope=staff.manage", "--code=1"),
            (*base, "--refund-limit=lots", "--code=1"),
            ("revoke", "999"),
        ]:
            with self.subTest(args), self.assertRaises(CommandError):
                self.run_command(*args)
        self.assertFalse(ApiKey.objects.exists())

    def test_it_asks_for_the_code_without_touching_stdout(self):
        """``KEY=$(manage.py api_keys create ...)`` must hold the key alone."""
        code = totp.totp(TEST_TOTP_SECRET, totp.now())
        out, err = StringIO(), StringIO()
        with (
            patch.object(sys, "stdin", StringIO(f"{code}\n")),
            patch.object(sys, "stdout", out),
        ):
            call_command(
                "api_keys",
                "create",
                "operator",
                "n",
                "--scope=orders.read",
                stdout=out,
                stderr=err,
            )
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertTrue(out.getvalue().startswith("cw_test_"))
        self.assertIn("Authenticator code: ", err.getvalue())

    def test_no_code_to_read_is_explained(self):
        with (
            patch.object(sys, "stdin", StringIO()),
            self.assertRaises(CommandError) as raised,
        ):
            self.run_command("create", "operator", "n", "--scope=orders.read")
        self.assertIn("--code", str(raised.exception))

    def test_the_owner_sees_why_a_key_is_refused(self):
        secret = make_key(self.user)[1]
        self.client.force_login(self.user)
        with override_settings(RAZORPAY_KEY_ID="rzp_live_x"):
            why = "test key, this store runs live"
            self.assertIn(why, self.run_command("list"))
            self.assertContains(self.client.get("/admin/api-keys/"), why, html=False)
            answer = key_client(secret).get(ORDERS)
            self.assertEqual(answer.json()["error"], "Invalid API key.")
        self.assertIn("active, expires", self.run_command("list"))
        ApiKey.objects.update(expires_at=timezone.now())
        self.assertIn("  expired ", self.run_command("list"))
        User.objects.filter(pk=self.user.pk).update(is_staff=False)
        ApiKey.objects.update(expires_at=timezone.now() + timedelta(days=1))
        self.assertIn("refused: the owner", self.run_command("list"))


class KeyPageScopeTests(ApiTestCase):
    URL = "/admin/api-keys/"

    def test_the_form_offers_what_you_hold_and_ticks_nothing(self):
        user = staff_user("clerk", role=ROLE_SUPPORT)
        self.client.force_login(user)
        page = self.client.get(self.URL)
        self.assertContains(page, "name, email, phone and address")
        self.assertContains(page, 'value="orders.read"')
        self.assertNotContains(page, 'value="refunds.create"')
        self.assertNotContains(page, " checked")

    def test_a_refund_key_shows_its_limits(self):
        user = staff_user("boss", role=ROLE_ADMIN)
        enrol(user)
        self.client.force_login(user)
        data = {
            "name": "refunder",
            "days": 30,
            "scopes": ["refunds.create"],
            "code": totp.totp(TEST_TOTP_SECRET, totp.now()),
        }
        self.assertContains(self.client.post(self.URL, data), "needs a limit")
        limits = {"refund_limit": "10", "refund_daily_limit": "40"}
        self.client.post(self.URL, {**data, **limits})
        self.assertContains(self.client.get(self.URL), "up to 10.00 INR each")

"""Admin shell: theme persistence, header auto-hide scripts, nav grouping."""

import json
import re
from pathlib import Path

from django.contrib.auth.models import Group, User
from django.contrib.staticfiles import finders
from django.test import Client, TestCase, tag
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from accounts.models import TOTPDevice
from backoffice.models import StaffPreference
from backoffice.nav import NAV_GROUPS
from cart.models import Cart
from common.roles import ROLE_SUPPORT
from ops.models import InvoiceSettings, SiteSettings
from orders.models import OrderStatusEvent, OrderTaxLine
from shipping.models import ShipmentEvent, ShippingProvider, ShippingRate
from tax.models import TaxPolicy, TaxRate

TEST_PASSWORD = "S3cure-Passphrase!"
THEME_URL = "/admin/preferences/theme/"


def make_staff(username, role=None):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    if role:
        user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def make_customer(username):
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
    )


def models_in(app_list, slug):
    return [
        model["model"]
        for app in app_list
        if app["app_label"] == slug
        for model in app["models"]
    ]


def all_models(app_list):
    return [model["model"] for app in app_list for model in app["models"]]


class ThemeEndpointTests(TestCase):
    def setUp(self):
        self.user = make_staff("shell-theme")
        self.client.force_login(self.user)

    def test_form_post_saves_theme(self):
        res = self.client.post(THEME_URL, {"theme": "dark"})

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True, "theme": "dark"})
        self.assertEqual(StaffPreference.objects.get(user=self.user).theme, "dark")

    def test_json_post_saves_theme(self):
        res = self.client.post(
            THEME_URL,
            data=json.dumps({"theme": "light"}),
            content_type="application/json",
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True, "theme": "light"})
        self.assertEqual(StaffPreference.objects.get(user=self.user).theme, "light")

    def test_invalid_theme_is_rejected_and_writes_nothing(self):
        for payload in ({"theme": "neon"}, {"theme": ""}, {}):
            with self.subTest(payload=payload):
                res = self.client.post(THEME_URL, payload)
                self.assertEqual(res.status_code, 400)
        res = self.client.post(
            THEME_URL,
            data=json.dumps({"theme": "neon"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertFalse(StaffPreference.objects.exists())

    def test_get_is_method_not_allowed(self):
        self.assertEqual(self.client.get(THEME_URL).status_code, 405)

    def test_non_staff_is_forbidden(self):
        customer = make_customer("shell-buyer")
        self.client.force_login(customer)

        self.assertEqual(
            self.client.post(THEME_URL, {"theme": "dark"}).status_code, 403
        )
        self.assertFalse(StaffPreference.objects.exists())

    def test_anonymous_is_redirected_to_the_admin_login(self):
        self.client.logout()

        res = self.client.post(THEME_URL, {"theme": "dark"})

        self.assertEqual(res.status_code, 302)
        self.assertTrue(res["Location"].startswith("/admin/login/"))

    def test_csrf_is_enforced(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)

        rejected = client.post(THEME_URL, {"theme": "dark"})
        self.assertEqual(rejected.status_code, 403)
        self.assertFalse(StaffPreference.objects.exists())

        page = client.get("/admin/preferences/")
        token = page.cookies["csrftoken"].value
        accepted = client.post(
            THEME_URL,
            data=json.dumps({"theme": "dark"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(StaffPreference.objects.get(user=self.user).theme, "dark")


class ThemePersistenceContractTests(TestCase):
    def setUp(self):
        self.user = make_staff("shell-render")
        self.client.force_login(self.user)

    def test_saved_theme_is_rendered_as_the_server_meta(self):
        StaffPreference.objects.create(user=self.user, theme="dark")

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, '<meta name="backoffice-theme" content="dark">')

    def test_base_site_loads_shell_assets_with_a_csp_nonce(self):
        html = self.client.get("/admin/").content.decode()

        for name in ("theme.js", "tooltips.js", "app-shell.js"):
            pattern = (
                r'<script src="[^"]*backoffice/'
                + re.escape(name)
                + r'"[^>]*\bnonce="[^"]+"'
            )
            with self.subTest(asset=name):
                self.assertRegex(html, pattern)
        self.assertRegex(
            html,
            r'<link rel="stylesheet" href="[^"]*backoffice/backoffice\.css"'
            r'[^>]*\bnonce="[^"]+"',
        )


class NavGroupingTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "shell-root", "shell-root@example.com", TEST_PASSWORD
        )
        self.client.force_login(self.root)

    def test_shipping_provider_sits_under_shipping_after_rates(self):
        app_list = self.client.get("/admin/").context["app_list"]

        shipping = models_in(app_list, "shipping")
        self.assertIn(ShippingProvider, shipping)
        self.assertLess(shipping.index(ShippingRate), shipping.index(ShippingProvider))
        self.assertNotIn(ShippingProvider, models_in(app_list, "advanced"))

    def test_store_invoice_and_tax_models_sit_under_settings(self):
        app_list = self.client.get("/admin/").context["app_list"]

        settings_models = models_in(app_list, "settings")
        self.assertEqual(
            settings_models, [SiteSettings, InvoiceSettings, TaxPolicy, TaxRate]
        )
        self.assertNotIn(InvoiceSettings, models_in(app_list, "advanced"))
        self.assertNotIn(TaxPolicy, models_in(app_list, "advanced"))
        self.assertNotIn(TaxRate, models_in(app_list, "advanced"))

    def test_technical_models_remain_in_advanced(self):
        app_list = self.client.get("/admin/").context["app_list"]

        advanced = models_in(app_list, "advanced")
        for model in (
            TOTPDevice,
            Group,
            BlacklistedToken,
            OutstandingToken,
            OrderStatusEvent,
            OrderTaxLine,
            ShipmentEvent,
            Cart,
        ):
            with self.subTest(model=model.__name__):
                self.assertIn(model, advanced)

    def test_group_order_follows_nav_groups(self):
        app_list = self.client.get("/admin/").context["app_list"]
        order = [slug for slug, _, _ in NAV_GROUPS]

        slugs = [app["app_label"] for app in app_list]
        self.assertEqual(slugs, sorted(slugs, key=order.index))


class RestrictedNavVisibilityTests(TestCase):
    def test_support_role_sees_no_settings_or_technical_groups_it_cannot_view(self):
        self.client.force_login(make_staff("shell-support", ROLE_SUPPORT))

        res = self.client.get("/admin/")
        app_list = res.context["app_list"]

        self.assertEqual(res.status_code, 200)
        group_names = [app["name"] for app in app_list]
        self.assertNotIn("Settings", group_names)
        self.assertNotIn(SiteSettings, all_models(app_list))
        self.assertNotIn(TaxPolicy, all_models(app_list))
        self.assertNotIn(TaxRate, all_models(app_list))
        self.assertNotIn(ShippingProvider, all_models(app_list))
        self.assertNotIn(ShippingProvider, models_in(app_list, "shipping"))
        self.assertNotIn(BlacklistedToken, all_models(app_list))
        self.assertNotIn(Group, all_models(app_list))

    def test_support_group_order_is_preserved(self):
        self.client.force_login(make_staff("shell-support-order", ROLE_SUPPORT))

        app_list = self.client.get("/admin/").context["app_list"]
        order = [slug for slug, _, _ in NAV_GROUPS]

        slugs = [app["app_label"] for app in app_list]
        self.assertEqual(slugs, sorted(slugs, key=order.index))


@tag("e2e")
class ShellStaticAssetTests(TestCase):
    def test_shell_assets_exist_via_staticfiles_finders(self):
        for name, marker in (
            ("backoffice/theme.js", "theme_server"),
            ("backoffice/tooltips.js", "data-bo-tip-key"),
            ("backoffice/app-shell.js", "bo-header-hidden"),
            ("backoffice/backoffice.css", "bo-header-hidden"),
        ):
            with self.subTest(asset=name):
                found = finders.find(name)
                self.assertIsNotNone(found)
                self.assertIn(marker, Path(found).read_text(encoding="utf-8"))

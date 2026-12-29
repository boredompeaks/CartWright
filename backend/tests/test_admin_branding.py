from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import TestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext

from backoffice.branding import admin_branding
from common.roles import ROLE_ADMIN, ROLE_SUPPORT
from ops.admin import SiteSettingsAdmin, SiteSettingsForm
from ops.models import SiteSettings

TEST_PASSWORD = "S3cure-Passphrase!"


def make_superuser(username="brand-root"):
    return User.objects.create_superuser(
        username, f"{username}@example.com", TEST_PASSWORD
    )


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


@tag("e2e")
class AdminBrandingTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser())
        SiteSettings.objects.create(name="Acme Goods")

    def test_admin_index_dashboard_and_audit_log_use_store_branding(self):
        for url in ("/admin/", "/admin/dashboard/", "/admin/audit-log/"):
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200)
                self.assertContains(res, "Acme Goods — store admin")
                self.assertContains(res, "Acme Goods admin")
                self.assertNotContains(res, "Django administration")
                self.assertNotContains(res, "Django site admin")
                self.assertNotContains(res, "Maison Aurel")

    def test_login_page_uses_store_branding(self):
        self.client.logout()
        res = self.client.get("/admin/login/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Acme Goods — store admin")
        self.assertContains(res, "Acme Goods admin")
        self.assertNotContains(res, "Django administration")
        self.assertNotContains(res, "Django site admin")


@tag("e2e")
class BlankStoreNameBrandingTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser("brand-blank"))
        SiteSettings.objects.create(name="")

    def test_blank_name_falls_back_to_store_admin(self):
        res = self.client.get("/admin/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Store admin")
        self.assertNotContains(res, "Maison Aurel")
        self.assertNotContains(res, "Django administration")
        self.assertNotContains(res, "Django site admin")


class AdminBrandingReadTests(TestCase):
    def test_admin_get_never_creates_the_settings_row(self):
        SiteSettings.objects.all().delete()
        self.client.force_login(make_superuser("brand-nowrite"))
        for url in ("/admin/audit-log/", "/admin/login/"):
            self.client.get(url)
        self.assertFalse(SiteSettings.objects.exists())

    def test_admin_branding_costs_one_query(self):
        SiteSettings.objects.create(name="Acme Goods")
        with CaptureQueriesContext(connection) as captured:
            branding = admin_branding()
        self.assertEqual(len(captured.captured_queries), 1)
        self.assertEqual(branding["site_header"], "Acme Goods — store admin")
        self.assertEqual(branding["site_title"], "Acme Goods admin")
        self.assertEqual(branding["index_title"], "Store operations")

    @override_settings(STOREFRONT_URL="https://shop.example")
    def test_site_url_comes_from_the_storefront_setting(self):
        self.assertEqual(admin_branding()["site_url"], "https://shop.example")


@tag("e2e")
class AdminChromeLinkTests(TestCase):
    def setUp(self):
        SiteSettings.objects.create(name="Acme Goods")

    def test_admin_role_sees_audit_log_and_guide_links(self):
        self.client.force_login(make_role_user(ROLE_ADMIN, "chrome-admin"))
        res = self.client.get("/admin/")
        self.assertContains(res, 'href="/admin/audit-log/"')
        self.assertContains(res, 'href="/admin/onboarding/"')
        self.assertContains(res, 'id="global-search"')

    def test_support_role_sees_guide_but_not_audit_log(self):
        self.client.force_login(make_role_user(ROLE_SUPPORT, "chrome-support"))
        res = self.client.get("/admin/")
        self.assertNotContains(res, 'href="/admin/audit-log/"')
        self.assertContains(res, 'href="/admin/onboarding/"')
        self.assertContains(res, 'id="global-search"')

    def test_login_page_has_no_staff_links_or_search(self):
        res = self.client.get("/admin/login/")
        self.assertNotContains(res, 'href="/admin/audit-log/"')
        self.assertNotContains(res, 'href="/admin/onboarding/"')
        self.assertNotContains(res, 'id="global-search"')


class MerchantCopyTests(TestCase):
    def test_settings_form_uses_merchant_labels_and_help(self):
        form = SiteSettingsForm()
        expected = {
            "name": "Store name",
            "logo": "Logo",
            "locale": "Language",
            "whatsapp_number": "WhatsApp number",
            "whatsapp_message": "WhatsApp message",
            "return_window_days": "Return window (days)",
            "maintenance_mode": "Pause store",
        }
        for field, label in expected.items():
            with self.subTest(field=field):
                self.assertEqual(form.fields[field].label, label)
        for field in form.fields.values():
            self.assertNotIn("BCP 47", str(field.help_text))
            self.assertNotIn("maintenance flag", str(field.help_text))
        self.assertIs(SiteSettingsAdmin.form, SiteSettingsForm)

    def test_settings_fieldset_descriptions_have_no_internal_jargon(self):
        model_admin = SiteSettingsAdmin(SiteSettings, admin.site)
        prose = " ".join(
            str(fieldset[1].get("description", ""))
            for fieldset in model_admin.fieldsets
        )
        for leak in (
            "/api/v1/store/config/",
            "SPEC-3-06",
            "returns gate",
            "BCP 47",
            "maintenance_mode",
            "publish",
        ):
            self.assertNotIn(leak, prose)

    def test_dashboard_health_rows_are_merchant_facing(self):
        self.client.force_login(make_superuser("copy-root"))
        res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        for expected in ("Store data", "Image uploads", "Email", "Payments"):
            self.assertContains(res, expected)
        for leak in (
            "Razorpay key mode",
            "Health JSON",
            "EMAIL_HOST_PASSWORD",
            "Media directory writable",
        ):
            self.assertNotContains(res, leak)

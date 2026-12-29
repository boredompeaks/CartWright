import csv
import io
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, tag
from django.utils import timezone, translation

from backoffice.forms import PreferencesForm
from backoffice.middleware import StaffPreferenceMiddleware
from backoffice.models import StaffPreference
from backoffice.preferences import resolve_preferences
from backoffice.timezones import (
    format_export_datetime,
    fresh_site_timezone,
    invalidate_site_timezone_cache,
    resolve_display_timezone,
    site_timezone,
    site_timezone_name,
)
from common.testing import ApiTestCase
from ops.models import SiteSettings
from orders.admin import OrderAdmin
from orders.models import Order

TEST_PASSWORD = "S3cure-Passphrase!"
CHANGE_URL = "/admin/ops/sitesettings/1/change/"
PREFERENCES_URL = "/admin/preferences/"
MIGRATION_NAME = "0004_sitesettings_timezone"


def make_staff(username, role="support"):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    if role:
        user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def response_body(response):
    if hasattr(response, "streaming_content"):
        return b"".join(response.streaming_content)
    return response.content


@tag("e2e")
class SiteSettingsTimezoneFieldTests(ApiTestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser(
            "tz-boss", "tz-boss@example.com", TEST_PASSWORD
        )
        self.assertTrue(self.client.login(username="tz-boss", password=TEST_PASSWORD))
        self.row = SiteSettings.load()

    def _payload(self, **overrides):
        data = {
            "name": self.row.name,
            "locale": self.row.locale,
            "timezone": self.row.timezone,
            "support_email": self.row.support_email,
            "support_phone": self.row.support_phone,
            "whatsapp_number": self.row.whatsapp_number,
            "whatsapp_message": self.row.whatsapp_message,
            "instagram_url": self.row.instagram_url,
            "_save": "Save",
        }
        data.update(overrides)
        return data

    def test_default_is_blank_and_field_is_bounded(self):
        self.assertEqual(self.row.timezone, "")
        field = SiteSettings._meta.get_field("timezone")
        self.assertTrue(field.blank)
        self.assertEqual(field.max_length, 64)

    def test_admin_form_saves_valid_iana_timezone(self):
        res = self.client.post(
            CHANGE_URL, self._payload(timezone="Asia/Kolkata"), follow=True
        )
        self.assertEqual(res.status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.timezone, "Asia/Kolkata")

    def test_admin_form_rejects_invalid_timezone(self):
        res = self.client.post(
            CHANGE_URL, self._payload(timezone="Mars/Olympus"), follow=True
        )
        self.assertEqual(res.status_code, 200)
        self.assertFormError(
            res.context["adminform"].form, "timezone", "Unknown time zone."
        )
        self.row.refresh_from_db()
        self.assertEqual(self.row.timezone, "")

    def test_admin_form_uses_searchable_widget(self):
        res = self.client.get(CHANGE_URL)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "<datalist")
        self.assertContains(res, 'placeholder="Start typing a time zone"')

    def test_migration_adds_timezone_and_is_applied(self):
        executor = MigrationExecutor(connection)
        state = executor.loader.project_state(("ops", MIGRATION_NAME))
        fields = state.models[("ops", "sitesettings")].fields
        self.assertIn("timezone", fields)
        applied = MigrationRecorder(connection).migration_qs.filter(
            app="ops", name=MIGRATION_NAME
        )
        self.assertTrue(applied.exists())


@tag("e2e")
class SiteTimezoneHelperTests(ApiTestCase):
    def setUp(self):
        invalidate_site_timezone_cache()

    def tearDown(self):
        invalidate_site_timezone_cache()

    def test_blank_setting_falls_back_to_settings_time_zone(self):
        SiteSettings.load()
        self.assertEqual(site_timezone_name(), settings.TIME_ZONE)

    def test_valid_setting_wins(self):
        row = SiteSettings.load()
        row.timezone = "Asia/Kolkata"
        row.save()
        self.assertEqual(site_timezone_name(), "Asia/Kolkata")
        self.assertEqual(site_timezone().key, "Asia/Kolkata")

    def test_invalid_stored_value_falls_back(self):
        SiteSettings.objects.filter(pk=1).update(timezone="Not/AZone")
        invalidate_site_timezone_cache()
        self.assertEqual(site_timezone_name(), settings.TIME_ZONE)

    def test_resolved_name_is_cached(self):
        row = SiteSettings.load()
        row.timezone = "Asia/Tokyo"
        row.save()
        self.assertEqual(site_timezone_name(), "Asia/Tokyo")
        with self.assertNumQueries(0):
            self.assertEqual(site_timezone_name(), "Asia/Tokyo")

    def test_save_invalidates_the_cache(self):
        row = SiteSettings.load()
        row.timezone = "Asia/Tokyo"
        row.save()
        self.assertEqual(site_timezone_name(), "Asia/Tokyo")
        row.timezone = "Europe/Berlin"
        row.save()
        self.assertEqual(site_timezone_name(), "Europe/Berlin")


@tag("e2e")
class TimezoneResolutionChainTests(ApiTestCase):
    def setUp(self):
        invalidate_site_timezone_cache()
        SiteSettings.load()

    def tearDown(self):
        invalidate_site_timezone_cache()

    def _set_store(self, name):
        row = SiteSettings.load()
        row.timezone = name
        row.save()

    def test_valid_user_preference_wins(self):
        self._set_store("Asia/Kolkata")
        self.assertEqual(
            resolve_display_timezone("America/New_York"), "America/New_York"
        )

    def test_blank_or_invalid_preference_falls_to_store_timezone(self):
        self._set_store("Asia/Kolkata")
        self.assertEqual(resolve_display_timezone(""), "Asia/Kolkata")
        self.assertEqual(resolve_display_timezone(None), "Asia/Kolkata")
        self.assertEqual(resolve_display_timezone("Not/AZone"), "Asia/Kolkata")

    def test_blank_store_and_preference_fall_to_settings(self):
        self.assertEqual(resolve_display_timezone(""), settings.TIME_ZONE)

    def test_resolve_preferences_uses_store_and_never_writes(self):
        self._set_store("Asia/Kolkata")
        user = make_staff("tz-resolve", role=None)
        prefs = resolve_preferences(user)
        self.assertEqual(prefs.timezone, "Asia/Kolkata")
        self.assertFalse(StaffPreference.objects.exists())

    def test_middleware_activates_store_timezone_and_deactivates(self):
        self._set_store("Asia/Kolkata")
        user = make_staff("tz-mw", role=None)
        request = RequestFactory().get("/admin/")
        request.user = user
        seen = {}

        def get_response(req):
            seen["timezone"] = timezone.get_current_timezone_name()
            return HttpResponse("ok")

        timezone.deactivate()
        translation.deactivate()
        StaffPreferenceMiddleware(get_response)(request)
        self.assertEqual(seen["timezone"], "Asia/Kolkata")
        self.assertEqual(timezone.get_current_timezone_name(), settings.TIME_ZONE)


@tag("e2e")
class SearchableTimezoneWidgetTests(TestCase):
    def test_form_renders_input_and_datalist(self):
        html = str(PreferencesForm()["timezone"])
        self.assertIn('type="text"', html)
        self.assertIn("<datalist", html)
        self.assertIn('list="id_timezone_timezones"', html)
        self.assertIn('value="Asia/Kolkata"', html)
        self.assertIn('placeholder="Start typing a time zone"', html)

    def test_typed_valid_timezone_saves(self):
        user = make_staff("tz-typed")
        self.client.force_login(user)
        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "Europe/Paris", "language": "", "theme": "auto"},
        )
        self.assertEqual(res.status_code, 302)
        self.assertEqual(
            StaffPreference.objects.get(user=user).timezone, "Europe/Paris"
        )

    def test_invalid_typed_timezone_is_a_form_error(self):
        user = make_staff("tz-forged")
        self.client.force_login(user)
        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "Mars/Olympus", "language": "", "theme": "auto"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertFormError(res.context["form"], "timezone", "Unknown time zone.")
        self.assertFalse(StaffPreference.objects.exists())

    def test_blank_saves_default(self):
        user = make_staff("tz-blank")
        self.client.force_login(user)
        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "", "language": "", "theme": "auto"},
        )
        self.assertEqual(res.status_code, 302)
        self.assertEqual(StaffPreference.objects.get(user=user).timezone, "")

    def test_page_explains_store_timezone_and_exports(self):
        row = SiteSettings.load()
        row.timezone = "Asia/Kolkata"
        row.save()
        user = make_staff("tz-copy")
        self.client.force_login(user)
        res = self.client.get(PREFERENCES_URL)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Exports")
        self.assertContains(res, "Asia/Kolkata")


@tag("e2e")
class ExportTimezoneTests(ApiTestCase):
    def setUp(self):
        invalidate_site_timezone_cache()
        row = SiteSettings.load()
        row.timezone = "Asia/Kolkata"
        row.save()
        self.admin = OrderAdmin(Order, self.admin_site())
        self.request = RequestFactory().post("/admin/orders/order/")
        self.request.user = self.make_user("tz-exporter")

    def tearDown(self):
        invalidate_site_timezone_cache()

    @staticmethod
    def admin_site():
        from django.contrib import admin as django_admin

        return django_admin.site

    def _order(self, **overrides):
        fields = {
            "guest_email": "tz-guest@example.com",
            "guest_token": f"tz-token-{Order.objects.count()}",
            "full_name": "Timezone Fixture",
            "phone": "9876543210",
            "address": "1 Export Way",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
            "status": "confirmed",
            "total_amount": "100.00",
            "discount_amount": "0.00",
        }
        fields.update(overrides)
        return Order.objects.create(**fields)

    def test_export_uses_store_timezone_not_user_preference(self):
        staff = make_staff("tz-pref", role=None)
        StaffPreference.objects.create(user=staff, timezone="UTC")
        self.request.user = staff
        order = self._order()
        fixed = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        Order.objects.filter(pk=order.pk).update(created_at=fixed)
        queryset = Order.objects.filter(pk=order.pk)
        response = self.admin.export_csv(self.request, queryset)
        parsed = list(csv.reader(io.StringIO(response_body(response).decode())))
        self.assertEqual(parsed[0][-1], "created_at")
        self.assertEqual(parsed[1][-1], "2026-01-01 17:30:00+05:30")

    def test_export_query_count_is_constant(self):
        small = [self._order() for _ in range(2)]
        large = [self._order() for _ in range(10)]

        def export(orders):
            queryset = Order.objects.filter(pk__in=[o.pk for o in orders])
            response = self.admin.export_csv(self.request, queryset)
            response_body(response)

        with self.assertNumQueries(2):
            export(small)
        with self.assertNumQueries(2):
            export(large)

    def test_fresh_site_timezone_reads_the_store_zone(self):
        self.assertEqual(fresh_site_timezone().key, "Asia/Kolkata")

    def test_format_export_datetime_handles_none_and_naive(self):
        self.assertEqual(format_export_datetime(None), "")
        naive = datetime(2026, 1, 1, 12, 0, 0)
        self.assertEqual(
            format_export_datetime(naive, ZoneInfo("Asia/Kolkata")),
            "2026-01-01 12:00:00+05:30",
        )
        self.assertEqual(
            format_export_datetime(naive, ZoneInfo("UTC")),
            "2026-01-01 12:00:00+00:00",
        )

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group, User
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, tag
from django.utils import timezone, translation

from backoffice.context_processors import backoffice_theme
from backoffice.middleware import StaffPreferenceMiddleware
from backoffice.models import StaffPreference
from backoffice.preferences import resolve_preferences

TEST_PASSWORD = "S3cure-Passphrase!"
PREFERENCES_URL = "/admin/preferences/"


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


def make_customer(username):
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
    )


@tag("e2e")
class PreferenceResolutionTests(TestCase):
    def test_blank_row_resolves_to_site_defaults_without_creating_a_row(self):
        user = make_staff("state-default")

        prefs = resolve_preferences(user)

        self.assertEqual(prefs.timezone, settings.TIME_ZONE)
        self.assertEqual(prefs.language, settings.LANGUAGE_CODE)
        self.assertEqual(prefs.theme, "auto")
        self.assertIsNone(prefs.onboarding_completed_at)
        self.assertIsNone(prefs.row)
        self.assertFalse(StaffPreference.objects.exists())

    def test_stored_values_are_resolved_as_saved(self):
        user = make_staff("state-saved")
        StaffPreference.objects.create(
            user=user,
            timezone="Asia/Tokyo",
            language="fr",
            theme="dark",
            tooltips_seen=["nav.help"],
            ui_state={"completed": ["take_tour"]},
        )

        prefs = resolve_preferences(user)

        self.assertEqual(prefs.timezone, "Asia/Tokyo")
        self.assertEqual(prefs.language, "fr")
        self.assertEqual(prefs.theme, "dark")
        self.assertEqual(prefs.tooltips_seen, ("nav.help",))
        self.assertEqual(prefs.ui_state, {"completed": ["take_tour"]})
        self.assertIsNotNone(prefs.row)

    def test_an_unknown_stored_timezone_or_language_falls_back(self):
        user = make_staff("state-bad")
        StaffPreference.objects.create(
            user=user, timezone="Not/AZone", language="zz", theme="neon"
        )

        prefs = resolve_preferences(user)

        self.assertEqual(prefs.timezone, settings.TIME_ZONE)
        self.assertEqual(prefs.language, settings.LANGUAGE_CODE)
        self.assertEqual(prefs.theme, "auto")


@tag("e2e")
class StaffPreferenceMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        timezone.deactivate()
        translation.deactivate()

    def _run(self, request):
        seen = {}

        def get_response(req):
            seen["timezone"] = timezone.get_current_timezone_name()
            seen["language"] = translation.get_language()
            seen["has_prefs"] = hasattr(req, "staff_preferences")
            seen["prefs"] = getattr(req, "staff_preferences", None)
            return HttpResponse("ok")

        StaffPreferenceMiddleware(get_response)(request)
        return seen

    def test_staff_on_admin_paths_get_their_timezone_and_language_activated(self):
        user = make_staff("mw-staff")
        StaffPreference.objects.create(user=user, timezone="Asia/Tokyo", language="fr")
        request = self.factory.get("/admin/")
        request.user = user

        seen = self._run(request)

        self.assertEqual(seen["timezone"], "Asia/Tokyo")
        self.assertEqual(seen["language"], "fr")
        self.assertTrue(seen["has_prefs"])
        self.assertEqual(seen["prefs"].theme, "auto")
        # Deactivated in finally: no thread-local leak after the response.
        self.assertEqual(timezone.get_current_timezone_name(), settings.TIME_ZONE)
        self.assertEqual(translation.get_language(), settings.LANGUAGE_CODE)

    def test_a_default_user_request_is_unaffected_by_the_previous_staff_request(self):
        tokyo = make_staff("mw-tokyo")
        StaffPreference.objects.create(user=tokyo, timezone="Asia/Tokyo", language="fr")
        request = self.factory.get("/admin/")
        request.user = tokyo
        self._run(request)

        other = make_staff("mw-default", role=None)
        second = self.factory.get("/admin/")
        second.user = other
        seen = self._run(second)

        self.assertEqual(seen["timezone"], settings.TIME_ZONE)
        self.assertEqual(seen["language"], settings.LANGUAGE_CODE)
        self.assertEqual(seen["prefs"].theme, "auto")

    def test_non_staff_and_anonymous_requests_are_untouched(self):
        for user in (make_customer("mw-buyer"), AnonymousUser()):
            with self.subTest(user=user):
                request = self.factory.get("/admin/")
                request.user = user

                seen = self._run(request)

                self.assertFalse(seen["has_prefs"])
                self.assertEqual(seen["timezone"], settings.TIME_ZONE)
                self.assertEqual(seen["language"], settings.LANGUAGE_CODE)

    def test_staff_outside_admin_paths_are_untouched(self):
        user = make_staff("mw-api")
        StaffPreference.objects.create(user=user, timezone="Asia/Tokyo")
        request = self.factory.get("/api/v1/store/products/")
        request.user = user

        seen = self._run(request)

        self.assertFalse(seen["has_prefs"])
        self.assertEqual(seen["timezone"], settings.TIME_ZONE)

    def test_invalid_stored_values_fall_back_without_raising(self):
        user = make_staff("mw-invalid")
        StaffPreference.objects.create(user=user, timezone="Not/AZone", language="zz")
        request = self.factory.get("/admin/")
        request.user = user

        seen = self._run(request)

        self.assertEqual(seen["timezone"], settings.TIME_ZONE)
        self.assertEqual(seen["language"], settings.LANGUAGE_CODE)
        self.assertEqual(timezone.get_current_timezone_name(), settings.TIME_ZONE)


@tag("e2e")
class PreferencesPageTests(TestCase):
    def test_anonymous_is_sent_to_the_admin_login(self):
        res = self.client.get(PREFERENCES_URL)

        self.assertEqual(res.status_code, 302)
        self.assertTrue(res["Location"].startswith("/admin/login/"))

    def test_non_staff_customer_gets_403(self):
        self.client.force_login(make_customer("pref-buyer"))

        self.assertEqual(self.client.get(PREFERENCES_URL).status_code, 403)

    def test_get_renders_the_form_and_creates_no_row(self):
        user = make_staff("pref-view")
        self.client.force_login(user)

        res = self.client.get(PREFERENCES_URL)

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Preferences")
        self.assertContains(res, "support")
        self.assertEqual(res.context["backoffice_theme"], "auto")
        self.assertFalse(StaffPreference.objects.exists())

    def test_valid_post_saves_preferences_and_redirects(self):
        user = make_staff("pref-save")
        self.client.force_login(user)

        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "Asia/Tokyo", "language": "fr", "theme": "dark"},
        )

        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], PREFERENCES_URL)
        row = StaffPreference.objects.get(user=user)
        self.assertEqual(row.timezone, "Asia/Tokyo")
        self.assertEqual(row.language, "fr")
        self.assertEqual(row.theme, "dark")

    def test_invalid_timezone_is_rejected_and_writes_nothing(self):
        user = make_staff("pref-tz")
        self.client.force_login(user)

        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "Mars/Olympus", "language": "", "theme": "auto"},
        )

        self.assertEqual(res.status_code, 200)
        self.assertFormError(
            res.context["form"],
            "timezone",
            "Select a valid choice. Mars/Olympus is not one of the available choices.",
        )
        self.assertFalse(StaffPreference.objects.exists())

    def test_invalid_language_is_rejected_and_writes_nothing(self):
        user = make_staff("pref-lang")
        self.client.force_login(user)

        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "", "language": "zz", "theme": "auto"},
        )

        self.assertEqual(res.status_code, 200)
        self.assertIn("language", res.context["form"].errors)
        self.assertFalse(StaffPreference.objects.exists())

    def test_invalid_theme_is_rejected(self):
        user = make_staff("pref-theme")
        self.client.force_login(user)

        res = self.client.post(
            PREFERENCES_URL,
            {"timezone": "", "language": "", "theme": "neon"},
        )

        self.assertEqual(res.status_code, 200)
        self.assertIn("theme", res.context["form"].errors)
        self.assertFalse(StaffPreference.objects.exists())

    def test_theme_context_processor_exposes_the_resolved_theme(self):
        user = make_staff("pref-dark")
        StaffPreference.objects.create(user=user, theme="dark")
        self.client.force_login(user)

        res = self.client.get(PREFERENCES_URL)

        self.assertEqual(res.context["backoffice_theme"], "dark")
        self.assertContains(res, 'name="backoffice-theme" content="dark"')

    def test_context_processor_defaults_to_auto_without_request_preferences(self):
        request = RequestFactory().get("/admin/")
        request.staff_preferences = None

        self.assertEqual(backoffice_theme(request)["backoffice_theme"], "auto")

    def test_base_site_links_to_preferences_and_the_setup_guide(self):
        user = make_staff("pref-nav")
        self.client.force_login(user)

        res = self.client.get("/admin/")

        self.assertContains(res, 'href="/admin/preferences/"')
        self.assertContains(res, 'href="/admin/wizard/"')
        self.assertContains(res, "backoffice/theme.js")

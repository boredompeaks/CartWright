"""Store setup flow: modal, dismiss/finish, setup wizard vs role checklist."""

from django.contrib.auth.models import Group, User
from django.test import tag
from django.utils import timezone

from accounts.models import TOTPDevice
from backoffice.capability_labels import capability_label
from backoffice.models import StaffPreference
from backoffice.onboarding_steps import (
    is_setup_capable,
    setup_steps_for_user,
    steps_for_user,
)
from common import totp
from common.roles import (
    ROLE_ADMIN,
    ROLE_CATALOGUE,
    ROLE_SUPERADMIN,
)
from common.testing import TEST_TOTP_SECRET, ApiTestCase

TEST_PASSWORD = "S3cure-Passphrase!"
WIZARD_URL = "/admin/wizard/"
DISMISS_URL = "/admin/setup/dismiss/"
ONBOARDING_URL = "/admin/onboarding/"

SETUP_STEP_KEYS = [
    "store_identity",
    "shipping",
    "add_product",
    "review_orders",
    "invite_team",
]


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


def make_superuser(username):
    return User.objects.create_superuser(
        username, f"{username}@example.com", TEST_PASSWORD
    )


def enroll(user):
    return TOTPDevice.objects.create(
        user=user, secret=TEST_TOTP_SECRET, enabled=True, confirmed_at=timezone.now()
    )


def next_code(user):
    device = user.totp_device
    device.refresh_from_db()
    base = totp.now() // totp.STEP
    counter = base if device.last_used_counter is None else base + 1
    return totp.hotp(device.secret, counter)


def step_keys(steps):
    return [step.key for step in steps]


@tag("e2e")
class SetupCapabilityTests(ApiTestCase):
    def test_setup_capable_is_superuser_or_settings_manage(self):
        root = make_superuser("setup-root")
        admin = make_staff("setup-admin", ROLE_ADMIN)
        superadmin = make_staff("setup-superadmin", ROLE_SUPERADMIN)
        catalogue = make_staff("setup-catalogue", ROLE_CATALOGUE)
        plain = make_staff("setup-plain")
        customer = User.objects.create_user(
            username="setup-buyer",
            email="setup-buyer@example.com",
            password=TEST_PASSWORD,
        )

        self.assertTrue(is_setup_capable(root))
        self.assertTrue(is_setup_capable(admin))
        self.assertTrue(is_setup_capable(superadmin))
        self.assertFalse(is_setup_capable(catalogue))
        self.assertFalse(is_setup_capable(plain))
        self.assertFalse(is_setup_capable(customer))

    def test_setup_steps_exclude_the_role_tour(self):
        root = make_superuser("setup-steps-root")
        superadmin = make_staff("setup-steps-superadmin", ROLE_SUPERADMIN)
        catalogue = make_staff("setup-steps-catalogue", ROLE_CATALOGUE)

        self.assertEqual(step_keys(setup_steps_for_user(root)), SETUP_STEP_KEYS)
        self.assertEqual(
            step_keys(setup_steps_for_user(superadmin)),
            ["store_identity", "invite_team"],
        )
        self.assertEqual(step_keys(setup_steps_for_user(catalogue)), ["add_product"])
        self.assertIn("take_tour", step_keys(steps_for_user(root)))


@tag("e2e")
class SetupModalTests(ApiTestCase):
    def _login(self, user):
        res = self.client.post(
            "/admin/login/",
            {
                "username": user.username,
                "password": TEST_PASSWORD,
                "totp": next_code(user),
            },
        )
        self.assertEqual(res.status_code, 302)

    def test_setup_capable_first_login_shows_the_modal_once(self):
        user = make_staff("setup-modal-admin", ROLE_ADMIN)
        enroll(user)
        self._login(user)

        first = self.client.get("/admin/")

        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.context["backoffice_show_setup_modal"])
        self.assertContains(first, 'role="dialog"')
        self.assertContains(first, "Welcome! Let's set up your store.")
        self.assertContains(
            first, "We'll walk you through the essentials step by step."
        )
        self.assertContains(first, 'href="/admin/wizard/"')
        self.assertContains(first, "Dismiss")
        self.assertNotIn("backoffice_show_wizard", self.client.session)

        second = self.client.get("/admin/")
        self.assertEqual(second.status_code, 200)
        self.assertNotContains(second, 'role="dialog"')

    def test_non_setup_staff_first_login_gets_no_modal(self):
        user = make_staff("setup-modal-catalogue", ROLE_CATALOGUE)
        self.client.post(
            "/admin/login/",
            {"username": user.username, "password": TEST_PASSWORD},
        )

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')

    def test_force_login_never_shows_the_modal(self):
        user = make_staff("setup-modal-force", ROLE_ADMIN)
        self.client.force_login(user)

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')

    def test_completed_setup_suppresses_the_modal(self):
        user = make_staff("setup-modal-done", ROLE_ADMIN)
        enroll(user)
        StaffPreference.objects.create(
            user=user, onboarding_completed_at=timezone.now()
        )
        self._login(user)

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')

    def test_dismissed_setup_suppresses_the_modal(self):
        user = make_staff("setup-modal-dismissed", ROLE_ADMIN)
        enroll(user)
        StaffPreference.objects.create(user=user, setup_dismissed_at=timezone.now())
        self._login(user)

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')


@tag("e2e")
class SetupDismissAndFinishTests(ApiTestCase):
    def setUp(self):
        self.user = make_staff("setup-actions", ROLE_ADMIN)
        self.client.force_login(self.user)

    def test_dismiss_post_persists_and_redirects(self):
        res = self.client.post(DISMISS_URL)

        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], "/admin/")
        row = StaffPreference.objects.get(user=self.user)
        self.assertIsNotNone(row.setup_dismissed_at)
        self.assertTrue(row.ui_state["skipped"])

    def test_dismiss_get_is_not_allowed(self):
        self.assertEqual(self.client.get(DISMISS_URL).status_code, 405)
        self.assertFalse(StaffPreference.objects.exists())

    def test_dismiss_non_staff_is_forbidden(self):
        customer = User.objects.create_user(
            username="setup-actions-buyer",
            email="setup-actions-buyer@example.com",
            password=TEST_PASSWORD,
        )
        self.client.force_login(customer)

        self.assertEqual(self.client.post(DISMISS_URL).status_code, 403)
        self.assertFalse(StaffPreference.objects.exists())

    def test_finish_sets_onboarding_completed_at(self):
        res = self.client.post(WIZARD_URL, {"action": "finish"})

        self.assertEqual(res.status_code, 302)
        row = StaffPreference.objects.get(user=self.user)
        self.assertIsNotNone(row.onboarding_completed_at)

    def test_skip_marks_setup_dismissed(self):
        res = self.client.post(WIZARD_URL, {"action": "skip"})

        self.assertEqual(res.status_code, 302)
        row = StaffPreference.objects.get(user=self.user)
        self.assertTrue(row.ui_state["skipped"])
        self.assertIsNotNone(row.setup_dismissed_at)


@tag("e2e")
class SetupWizardPageTests(ApiTestCase):
    def test_superuser_sees_store_setup_steps_with_progress_no_tour(self):
        root = make_superuser("setup-wizard-root")
        self.client.force_login(root)

        res = self.client.get(WIZARD_URL)

        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context["setup_mode"])
        self.assertEqual(step_keys(res.context["steps"]), SETUP_STEP_KEYS)
        self.assertContains(res, "1 of 5 done")
        self.assertContains(res, "Set your store identity")
        self.assertNotContains(res, "Take the guided tour")

    def test_superadmin_role_is_management_only_in_setup(self):
        superadmin = make_staff("setup-wizard-superadmin", ROLE_SUPERADMIN)
        self.client.force_login(superadmin)

        res = self.client.get(WIZARD_URL)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            step_keys(res.context["steps"]), ["store_identity", "invite_team"]
        )
        self.assertContains(res, "1 of 2 done")
        self.assertNotContains(res, "Set up shipping")
        self.assertNotContains(res, "Add your first product")
        self.assertNotContains(res, "Take the guided tour")

    def test_non_setup_staff_gets_the_role_checklist(self):
        catalogue = make_staff("setup-wizard-catalogue", ROLE_CATALOGUE)
        self.client.force_login(catalogue)

        res = self.client.get(WIZARD_URL)

        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.context["setup_mode"])
        self.assertEqual(step_keys(res.context["steps"]), ["add_product", "take_tour"])
        self.assertContains(res, "Take the guided tour")
        self.assertNotContains(res, "Set your store identity")


@tag("e2e")
class SetupNavVisibilityTests(ApiTestCase):
    def setUp(self):
        self.user = make_staff("setup-nav", ROLE_ADMIN)
        self.client.force_login(self.user)

    def test_incomplete_setup_shows_the_nav_link_and_slim_bar(self):
        res = self.client.get("/admin/")

        self.assertContains(res, 'href="/admin/wizard/"')
        self.assertContains(res, "Finish setup guide")
        self.assertContains(res, 'href="/admin/onboarding/"')
        self.assertContains(res, "Back to setup")

    def test_dismiss_hides_the_setup_nav_link_and_bar(self):
        self.client.post(DISMISS_URL)

        res = self.client.get("/admin/")

        self.assertNotContains(res, 'href="/admin/wizard/"')
        self.assertNotContains(res, "Back to setup")
        self.assertContains(res, 'href="/admin/onboarding/"')

    def test_completion_hides_the_setup_nav_link(self):
        self.client.post(WIZARD_URL, {"action": "finish"})

        res = self.client.get("/admin/")

        self.assertNotContains(res, 'href="/admin/wizard/"')
        self.assertContains(res, 'href="/admin/onboarding/"')

    def test_non_setup_staff_gets_no_setup_bar(self):
        catalogue = make_staff("setup-nav-catalogue", ROLE_CATALOGUE)
        self.client.force_login(catalogue)

        res = self.client.get("/admin/")

        self.assertNotContains(res, "Back to setup")


@tag("e2e")
class OnboardingPageLeanTests(ApiTestCase):
    def setUp(self):
        self.user = make_staff("setup-lean-admin", ROLE_ADMIN)
        self.client.force_login(self.user)

    def test_onboarding_page_has_no_technical_leaks(self):
        res = self.client.get(ONBOARDING_URL)

        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        for leak in (
            "CAPABILITY_ROLES",
            "capability_map",
            "action_capabilities",
            "scoped_view_capability",
            "surface_count",
            "RBAC metadata",
            "<code>",
            "products.read",
            "Django superuser",
            "(scoped view)",
            "actions: mark_",
        ):
            self.assertNotIn(leak, html, leak)

    def test_onboarding_page_shows_plain_capability_labels(self):
        res = self.client.get(ONBOARDING_URL)

        for label in (
            "View products",
            "Edit products",
            "Publish or delist products",
            "Issue refunds",
            "Manage shipping rates and methods",
            "Fulfil orders",
            "Platform configuration",
            "Manage staff account access",
            "Bulk actions:",
            "limited view",
        ):
            self.assertContains(res, label)

    def test_onboarding_page_keeps_plain_superuser_vs_superadmin_distinction(self):
        res = self.client.get(ONBOARDING_URL)

        self.assertContains(res, "full-access superuser")
        self.assertContains(res, "management-tier access manager")
        self.assertContains(res, "Open the setup guide")

    def test_wizard_and_preferences_have_no_technical_leaks(self):
        for url in (WIZARD_URL, "/admin/preferences/"):
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200)
                self.assertNotContains(res, "Django superuser")
                self.assertNotContains(res, "<code>")

    def test_unknown_capability_ids_get_a_sanitised_label(self):
        self.assertEqual(capability_label("products.read"), "View products")
        self.assertEqual(capability_label("made.up_id"), "Made Up Id")

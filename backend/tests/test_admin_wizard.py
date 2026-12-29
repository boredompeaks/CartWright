import json
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import tag
from django.utils import timezone

from accounts.models import TOTPDevice
from backoffice.models import StaffPreference
from backoffice.onboarding_steps import role_context, steps_for_user
from common import totp
from common.roles import (
    ROLE_ADMIN,
    ROLE_CATALOGUE,
    ROLE_FINANCE,
    ROLE_SUPERADMIN,
    ROLE_SUPPORT,
)
from common.testing import TEST_TOTP_SECRET, ApiTestCase
from ops.models import SiteSettings
from orders.models import Order
from shipping.models import ShippingMethod

TEST_PASSWORD = "S3cure-Passphrase!"
WIZARD_URL = "/admin/wizard/"
TOOLTIP_URL = "/admin/preferences/tooltip-dismissed/"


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


def step_keys(user):
    return [step.key for step in steps_for_user(user)]


def make_order(user):
    return Order.objects.create(
        user=user,
        full_name="Wizard Customer",
        phone="9876543210",
        address="1 Wizard Way",
        city="Mumbai",
        state="Maharashtra",
        pincode="400001",
        status="pending",
        total_amount=Decimal("100.00"),
    )


@tag("e2e")
class WizardStepGatingTests(ApiTestCase):
    def test_support_sees_only_its_own_steps(self):
        user = make_staff("wiz-support", ROLE_SUPPORT)

        self.assertEqual(step_keys(user), ["review_orders", "take_tour"])

    def test_catalogue_sees_only_product_and_tour_steps(self):
        user = make_staff("wiz-catalogue", ROLE_CATALOGUE)

        self.assertEqual(step_keys(user), ["add_product", "take_tour"])

    def test_finance_sees_shipping_and_order_steps(self):
        user = make_staff("wiz-finance", ROLE_FINANCE)

        self.assertEqual(step_keys(user), ["shipping", "review_orders", "take_tour"])

    def test_admin_sees_every_step(self):
        user = make_staff("wiz-admin", ROLE_ADMIN)

        self.assertEqual(
            step_keys(user),
            [
                "store_identity",
                "shipping",
                "add_product",
                "review_orders",
                "invite_team",
                "take_tour",
            ],
        )

    def test_superadmin_role_is_not_a_superuser_and_sees_only_its_held_steps(self):
        user = make_staff("wiz-superadmin", ROLE_SUPERADMIN)

        self.assertFalse(user.is_superuser)
        self.assertEqual(
            step_keys(user), ["store_identity", "invite_team", "take_tour"]
        )
        context = role_context(user)
        self.assertTrue(context["is_superadmin_role"])
        self.assertFalse(context["is_superuser"])

    def test_django_superuser_sees_all_steps(self):
        root = User.objects.create_superuser(
            "wiz-root", "wiz-root@example.com", TEST_PASSWORD
        )

        self.assertEqual(
            step_keys(root),
            [
                "store_identity",
                "shipping",
                "add_product",
                "review_orders",
                "invite_team",
                "take_tour",
            ],
        )
        context = role_context(root)
        self.assertTrue(context["is_superuser"])
        self.assertFalse(context["is_superadmin_role"])

    def test_roleless_staff_only_gets_the_tour(self):
        user = make_staff("wiz-plain")

        self.assertEqual(step_keys(user), ["take_tour"])


@tag("e2e")
class WizardStepCompletionTests(ApiTestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "wiz-complete", "wiz-complete@example.com", TEST_PASSWORD
        )

    def done_map(self, user=None):
        return {step.key: step.is_done for step in steps_for_user(user or self.root)}

    def test_fresh_store_marks_data_steps_undone(self):
        done = self.done_map()

        self.assertFalse(done["store_identity"])
        self.assertFalse(done["shipping"])
        self.assertFalse(done["add_product"])
        self.assertFalse(done["review_orders"])
        self.assertFalse(done["take_tour"])
        # A staff account exists (the caller), so inviting is considered done.
        self.assertTrue(done["invite_team"])

    def test_store_identity_done_once_name_is_set(self):
        SiteSettings.objects.create(name="Acme Goods")

        self.assertTrue(self.done_map()["store_identity"])

    def test_shipping_done_once_an_active_method_exists(self):
        ShippingMethod.objects.create(code="standard", name="Standard", is_active=True)

        self.assertTrue(self.done_map()["shipping"])

    def test_add_product_done_once_a_product_exists(self):
        self.make_product()

        self.assertTrue(self.done_map()["add_product"])

    def test_review_orders_done_once_an_order_exists(self):
        make_order(self.root)

        self.assertTrue(self.done_map()["review_orders"])

    def test_take_tour_is_done_only_when_marked(self):
        self.assertFalse(self.done_map()["take_tour"])
        StaffPreference.objects.create(
            user=self.root, ui_state={"completed": ["take_tour"]}
        )

        self.assertTrue(self.done_map()["take_tour"])


@tag("e2e")
class WizardViewTests(ApiTestCase):
    def setUp(self):
        self.support = make_staff("wiz-view-support", ROLE_SUPPORT)
        self.client.force_login(self.support)

    def test_get_renders_only_the_users_steps_and_creates_no_row(self):
        res = self.client.get(WIZARD_URL)

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Review your orders")
        self.assertContains(res, "Take the guided tour")
        self.assertNotContains(res, "Set your store identity")
        self.assertContains(res, "support")
        self.assertFalse(StaffPreference.objects.exists())

    def test_anonymous_is_sent_to_the_admin_login(self):
        self.client.logout()

        res = self.client.get(WIZARD_URL)

        self.assertEqual(res.status_code, 302)
        self.assertTrue(res["Location"].startswith("/admin/login/"))

    def test_non_staff_customer_gets_403(self):
        customer = User.objects.create_user(
            username="wiz-buyer",
            email="wiz-buyer@example.com",
            password=TEST_PASSWORD,
        )
        self.client.force_login(customer)

        self.assertEqual(self.client.get(WIZARD_URL).status_code, 403)

    def test_complete_persists_idempotently_in_ui_state(self):
        res = self.client.post(
            WIZARD_URL, {"action": "complete", "step": "review_orders"}
        )

        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], WIZARD_URL)
        row = StaffPreference.objects.get(user=self.support)
        self.assertEqual(row.ui_state["completed"], ["review_orders"])

        self.client.post(WIZARD_URL, {"action": "complete", "step": "review_orders"})
        row.refresh_from_db()
        self.assertEqual(row.ui_state["completed"], ["review_orders"])

    def test_complete_rejects_a_step_outside_the_users_steps(self):
        res = self.client.post(
            WIZARD_URL, {"action": "complete", "step": "store_identity"}
        )

        self.assertEqual(res.status_code, 400)
        self.assertFalse(StaffPreference.objects.exists())

    def test_skip_sets_the_skipped_flag(self):
        res = self.client.post(WIZARD_URL, {"action": "skip"})

        self.assertEqual(res.status_code, 302)
        row = StaffPreference.objects.get(user=self.support)
        self.assertTrue(row.ui_state["skipped"])

    def test_finish_sets_onboarding_completed_at(self):
        res = self.client.post(WIZARD_URL, {"action": "finish"})

        self.assertEqual(res.status_code, 302)
        row = StaffPreference.objects.get(user=self.support)
        self.assertIsNotNone(row.onboarding_completed_at)

    def test_unknown_action_is_a_bad_request(self):
        res = self.client.post(WIZARD_URL, {"action": "grant-everything"})

        self.assertEqual(res.status_code, 400)
        self.assertFalse(StaffPreference.objects.exists())


@tag("e2e")
class WizardFirstEntryTests(ApiTestCase):
    def _setup_user(self, username, role=ROLE_ADMIN):
        user = make_staff(username, role)
        TOTPDevice.objects.create(
            user=user,
            secret=TEST_TOTP_SECRET,
            enabled=True,
            confirmed_at=timezone.now(),
        )
        return user

    def _login(self, client, user):
        device = user.totp_device
        device.refresh_from_db()
        base = totp.now() // totp.STEP
        counter = base if device.last_used_counter is None else base + 1
        res = client.post(
            "/admin/login/",
            {
                "username": user.username,
                "password": TEST_PASSWORD,
                "totp": totp.hotp(device.secret, counter),
            },
        )
        self.assertEqual(res.status_code, 302)
        return res

    def test_first_admin_index_visit_after_real_login_shows_the_setup_modal_once(self):
        user = self._setup_user("wiz-first")
        self._login(self.client, user)

        first = self.client.get("/admin/")

        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.context["backoffice_show_setup_modal"])
        self.assertContains(first, 'role="dialog"')
        self.assertContains(first, "Welcome! Let's set up your store.")
        self.assertContains(first, 'href="/admin/wizard/"')
        self.assertNotIn("backoffice_show_wizard", self.client.session)

        second = self.client.get("/admin/")
        self.assertEqual(second.status_code, 200)
        self.assertNotContains(second, 'role="dialog"')
        self.assertEqual(self.client.get(WIZARD_URL).status_code, 200)

    def test_force_login_never_shows_the_setup_modal(self):
        user = self._setup_user("wiz-force")
        self.client.force_login(user)

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')

    def test_completed_onboarding_suppresses_the_modal(self):
        user = self._setup_user("wiz-done")
        StaffPreference.objects.create(
            user=user, onboarding_completed_at=timezone.now()
        )
        self._login(self.client, user)

        res = self.client.get("/admin/")

        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')

    def test_dismiss_persists_and_suppresses_the_modal_on_the_next_login(self):
        user = self._setup_user("wiz-skip")
        self._login(self.client, user)
        self.assertContains(self.client.get("/admin/"), 'role="dialog"')

        dismissed = self.client.post("/admin/setup/dismiss/")

        self.assertEqual(dismissed.status_code, 302)
        row = StaffPreference.objects.get(user=user)
        self.assertIsNotNone(row.setup_dismissed_at)
        self.assertTrue(row.ui_state["skipped"])
        self.client.logout()
        self._login(self.client, user)

        res = self.client.get("/admin/")
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'role="dialog"')


@tag("e2e")
class TooltipDismissTests(ApiTestCase):
    def setUp(self):
        self.support = make_staff("wiz-tooltip", ROLE_SUPPORT)
        self.client.force_login(self.support)

    def test_form_post_appends_a_key_once(self):
        first = self.client.post(TOOLTIP_URL, {"key": "orders.filters"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(json.loads(first.content)["tooltips_seen"], ["orders.filters"])
        second = self.client.post(TOOLTIP_URL, {"key": "orders.filters"})

        self.assertEqual(second.status_code, 200)
        row = StaffPreference.objects.get(user=self.support)
        self.assertEqual(row.tooltips_seen, ["orders.filters"])

    def test_json_post_accepts_the_key(self):
        res = self.client.post(
            TOOLTIP_URL,
            json.dumps({"key": "nav.help"}),
            content_type="application/json",
        )

        self.assertEqual(res.status_code, 200)
        row = StaffPreference.objects.get(user=self.support)
        self.assertEqual(row.tooltips_seen, ["nav.help"])

    def test_empty_or_overlong_keys_are_rejected(self):
        for payload in ({"key": ""}, {"key": "   "}, {"key": "x" * 65}, {}):
            with self.subTest(payload=payload):
                res = self.client.post(TOOLTIP_URL, payload)
                self.assertEqual(res.status_code, 400)
        self.assertFalse(StaffPreference.objects.exists())

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(TOOLTIP_URL).status_code, 405)

    def test_non_staff_customer_gets_403(self):
        customer = User.objects.create_user(
            username="wiz-tooltip-buyer",
            email="wiz-tooltip-buyer@example.com",
            password=TEST_PASSWORD,
        )
        self.client.force_login(customer)

        self.assertEqual(self.client.post(TOOLTIP_URL, {"key": "x"}).status_code, 403)


@tag("e2e")
class OnboardingFallbackPageTests(ApiTestCase):
    def setUp(self):
        self.support = make_staff("wiz-onboarding", ROLE_SUPPORT)
        self.client.force_login(self.support)

    def test_role_descriptions_and_wizard_link_render(self):
        res = self.client.get("/admin/onboarding/")

        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn("Answers customers", html)
        self.assertIn("Runs the store day to day", html)
        self.assertIn("/admin/wizard/", html)
        # Existing derived data stays: the capability table is still present.
        self.assertIn("refunds.create", html)
        self.assertIn('href="/admin/shipping/shippingmethod/"', html)

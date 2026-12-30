"""Two-factor any active staff member may turn on, and is then held to."""

import threading
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from accounts import mfa_enrollment
from accounts.models import ApiKey, MFAEnrollmentToken, TOTPDevice
from accounts.tests_mfa_enrollment import (
    BASE,
    PASSWORD,
    OnboardingCase,
    action_url,
    enrolled,
    staff,
)
from accounts.tokens import password_reset_token_generator
from common import db_timeouts, totp
from common.roles import ROLE_CATALOGUE, ROLE_FINANCE
from common.testing import TEST_TOTP_SECRET
from tests.lock_wait_support import relaxed_lock_timeout

NONE, ACTIVE = False, True


def account(kind, device, username):
    if kind in ("customer", "former"):
        user = User.objects.create_user(username, f"{username}@x.test", PASSWORD)
    else:
        role = ROLE_CATALOGUE if kind == "catalogue" else ROLE_FINANCE
        user = staff(username, role)
    if device:
        enrolled(user)
    return user


@override_settings(ADMIN_LOGIN_THROTTLE_RATE="1000/min")
class DoorCase(OnboardingCase):
    def setUp(self):
        super().setUp()
        self.clock = 1_000_000_010
        ticking = mock.patch.object(totp, "now", side_effect=lambda: self.clock)
        ticking.start()
        self.addCleanup(ticking.stop)

    def fresh_code(self, secret=TEST_TOTP_SECRET):
        self.clock += totp.STEP
        return totp.totp(secret, self.clock)

    def sign_in(self, user, door="login", password=PASSWORD, **extra):
        body = {"username": user.username, "password": password, **extra}
        return self.post(door, body)

    def session(self, user, code=None):
        """An API client holding what a staff sign-in handed out."""
        extra = {"totp": code} if code else {}
        response = self.sign_in(user, **extra)
        self.assertEqual(response.status_code, 200, response.data)
        client = APIClient()
        client.cookies = response.cookies
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return client

    def admin_signs_in(self, user, **extra):
        cache.clear()
        client = self.client_class()
        client.post(
            "/admin/login/",
            {"username": user.username, "password": PASSWORD, **extra},
        )
        return "_auth_user_id" in client.session

    def with_code(self, path, client, body=None):
        cache.clear()
        return client.post(f"{BASE}/{path}/", body or {}, format="json")


class DoorMatrixTests(DoorCase):
    # account, device: staff door, shop door, admin door lets a password in
    DOORS = {
        ("customer", NONE): (200, 200, False),
        ("former", NONE): (200, 200, False),
        ("former", ACTIVE): (400, 403, False),
        ("catalogue", NONE): (200, 200, True),
        ("catalogue", ACTIVE): (400, 403, False),
        ("finance", NONE): (400, 403, False),
        ("finance", ACTIVE): (400, 403, False),
    }

    def test_a_password_alone_at_each_door(self):
        for number, ((kind, device), expected) in enumerate(self.DOORS.items()):
            with self.subTest(kind=kind, device=device):
                user = account(kind, device, f"u{number}")
                got = (
                    self.sign_in(user).status_code,
                    self.sign_in(user, "storefront/login").status_code,
                    self.admin_signs_in(user),
                )
                self.assertEqual(got, expected)

    def test_an_optional_device_opens_both_staff_doors_with_a_code(self):
        user = account("catalogue", ACTIVE, "cat")
        self.assertEqual(
            self.sign_in(user, totp=self.fresh_code()).status_code, 200, user
        )
        self.assertTrue(self.admin_signs_in(user, totp=self.fresh_code()))
        self.assertEqual(self.sign_in(user, totp="000000").status_code, 400)

    def test_trust_skips_the_code_only_in_the_browser_that_asked(self):
        user = account("catalogue", ACTIVE, "cat")
        client = self.session(user, self.fresh_code())
        trusted = self.with_code("mfa/trust", client, {"code": self.fresh_code()})
        self.assertEqual(trusted.status_code, 200, trusted.data)
        body = {"username": user.username, "password": PASSWORD}
        self.assertEqual(self.with_code("login", client, body).status_code, 200)
        self.assertEqual(self.sign_in(user).status_code, 400)

    def test_a_password_reset_leaves_the_device_in_force(self):
        user = account("catalogue", ACTIVE, "cat")
        new = "An0ther-Passphrase!"
        response = self.post(
            "password-reset/confirm",
            {
                "uid": urlsafe_base64_encode(force_bytes(user.pk)),
                "token": password_reset_token_generator.make_token(user),
                "password": new,
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.sign_in(user, password=new).status_code, 400)

    def test_self_service_follows_staff_status_or_a_device(self):
        # account, device: status, trust, recovery-codes with a fresh code
        expected = {
            ("customer", NONE): (403, 403, 403),
            ("former", ACTIVE): (200, 200, 200),
            ("catalogue", NONE): (200, 400, 400),
            ("catalogue", ACTIVE): (200, 200, 200),
            ("finance", ACTIVE): (200, 200, 200),
        }
        for number, ((kind, device), statuses) in enumerate(expected.items()):
            with self.subTest(kind=kind, device=device):
                user = account(kind, device, f"u{number}")
                client = self.session(user, self.fresh_code() if device else None)
                cache.clear()
                status = client.get(f"{BASE}/mfa/status/").status_code
                got = [status] + [
                    self.with_code(
                        path, client, {"code": self.fresh_code()}
                    ).status_code
                    for path in ("mfa/trust", "mfa/recovery-codes")
                ]
                self.assertEqual(tuple(got), statuses)


class OptionalEnrollmentTests(DoorCase):
    def setUp(self):
        super().setUp()
        self.joiner.groups.set([Group.objects.get_or_create(name=ROLE_CATALOGUE)[0]])

    def enroll_joiner(self):
        token = self.issue()
        setup = self.post("mfa/setup", self.proof(token))
        self.assertEqual(setup.status_code, 200, setup.data)
        secret = setup.data["secret"]
        confirm = self.post(
            "mfa/confirm", self.proof(token, code=self.fresh_code(secret))
        )
        self.assertEqual(confirm.status_code, 200, confirm.data)
        return secret

    def make_key(self, client, secret):
        return self.with_code_at(
            client,
            "/api/v1/admin/keys/",
            {
                "name": "bot",
                "scopes": ["products.write"],
                "code": self.fresh_code(secret),
            },
        )

    def with_code_at(self, client, path, body):
        cache.clear()
        return client.post(path, body, format="json")

    def test_catalogue_staff_enroll_then_edit_a_product_with_a_key(self):
        product = self.make_product()
        secret = self.enroll_joiner()
        client = self.session(self.joiner, self.fresh_code(secret))
        created = self.make_key(client, secret)
        self.assertEqual(created.status_code, 201, created.data)
        detail = f"/api/v1/store/products/{product.slug}/"
        edited = APIClient().patch(
            detail,
            {"name": "Renamed"},
            format="json",
            HTTP_AUTHORIZATION=f"ApiKey {created.data['key']}",
            HTTP_IDEMPOTENCY_KEY="rename",
        )
        self.assertEqual(edited.status_code, 200, edited.data)
        product.refresh_from_db()
        self.assertEqual(product.name, "Renamed")

        off = self.with_code("mfa/disable", client, {"code": self.fresh_code(secret)})
        self.assertEqual(off.status_code, 200, off.data)
        self.assertFalse(ApiKey.objects.filter(revoked_at__isnull=True).exists())
        self.assertEqual(self.sign_in(self.joiner).status_code, 200)

    def test_a_session_alone_cannot_enroll_a_first_device(self):
        client = self.session(self.joiner)
        response = self.with_code("mfa/setup", client)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(TOTPDevice.objects.exists())

    def test_nor_after_the_device_was_turned_off(self):
        secret = self.enroll_joiner()
        client = self.session(self.joiner, self.fresh_code(secret))
        off = self.with_code("mfa/disable", client, {"code": self.fresh_code(secret)})
        self.assertEqual(off.status_code, 200, off.data)
        for label, session in (
            ("kept", self.carried(off)),
            ("password", self.session(self.joiner)),
        ):
            with self.subTest(session=label):
                response = self.with_code("mfa/setup", session)
                self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(TOTPDevice.objects.get().enabled)

    def carried(self, response):
        """The sign-in a factor change hands back to whoever made it."""
        client = APIClient()
        client.cookies = response.cookies
        cache.clear()
        refreshed = client.post(f"{BASE}/token/refresh/", {}, format="json")
        if refreshed.status_code == 200:
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {refreshed.data['access']}")
        return client

    def test_an_enrolled_session_can_move_to_a_new_phone(self):
        secret = self.enroll_joiner()
        client = self.session(self.joiner, self.fresh_code(secret))
        setup = self.with_code("mfa/setup", client, {"code": self.fresh_code(secret)})
        self.assertEqual(setup.status_code, 200, setup.data)
        again = self.with_code("mfa/setup", self.carried(setup))
        self.assertEqual(again.status_code, 200, again.data)

    def start_replacing(self):
        """Enrolled, then a new phone set up and never confirmed."""
        secret = self.enroll_joiner()
        client = self.session(self.joiner, self.fresh_code(secret))
        setup = self.with_code("mfa/setup", client, {"code": self.fresh_code(secret)})
        self.assertEqual(setup.status_code, 200, setup.data)
        return setup

    def assert_password_alone_refused(self):
        got = (
            self.sign_in(self.joiner).status_code,
            self.sign_in(self.joiner, "storefront/login").status_code,
            self.admin_signs_in(self.joiner),
        )
        self.assertEqual(got, (400, 403, False))

    def test_an_unfinished_replacement_keeps_two_factor_on(self):
        setup = self.start_replacing()
        self.assert_password_alone_refused()
        again = self.with_code("mfa/setup", self.carried(setup))
        self.assertEqual(again.status_code, 200, again.data)
        self.assert_password_alone_refused()

    def test_finishing_a_replacement_leaves_it_possible_to_turn_off(self):
        client = self.carried(self.start_replacing())
        secret = self.with_code("mfa/setup", client).data["secret"]
        confirm = self.with_code(
            "mfa/confirm", client, {"code": self.fresh_code(secret)}
        )
        self.assertEqual(confirm.status_code, 200, confirm.data)
        client = self.session(self.joiner, self.fresh_code(secret))
        off = self.with_code("mfa/disable", client, {"code": self.fresh_code(secret)})
        self.assertEqual(off.status_code, 200, off.data)
        self.assertEqual(self.sign_in(self.joiner).status_code, 200)

    def test_an_admin_token_finishes_an_unfinished_replacement(self):
        self.start_replacing()
        secret = self.enroll_joiner()
        code = self.fresh_code(secret)
        self.assertEqual(self.sign_in(self.joiner, totp=code).status_code, 200)

    def test_an_admin_reset_frees_someone_who_left_mid_replacement(self):
        self.start_replacing()
        User.objects.filter(pk=self.joiner.pk).update(is_staff=False)
        page = self.admin(self.owner).get(f"/admin/auth/user/{self.joiner.pk}/change/")
        self.assertContains(page, "A replacement is unfinished")
        _, response = self.act("reset")
        self.assertEqual(response.status_code, 302, response.content)
        self.assertEqual(self.sign_in(self.joiner).status_code, 200)

    def test_gaining_a_sensitive_role_without_a_device_requires_one(self):
        self.joiner.groups.add(Group.objects.get_or_create(name=ROLE_FINANCE)[0])
        self.assertEqual(self.sign_in(self.joiner).status_code, 400)
        self.enroll_joiner()

    def test_changing_roles_while_enrolled_keeps_the_code(self):
        secret = self.enroll_joiner()
        for role in (ROLE_FINANCE, ROLE_CATALOGUE):
            with self.subTest(role=role):
                self.joiner.groups.set([Group.objects.get_or_create(name=role)[0]])
                self.assertEqual(self.sign_in(self.joiner).status_code, 400)
                code = self.fresh_code(secret)
                self.assertEqual(self.sign_in(self.joiner, totp=code).status_code, 200)

    def test_admin_resets_an_optional_device_and_says_it_is_optional(self):
        self.enroll_joiner()
        page = self.admin(self.owner).get(f"/admin/auth/user/{self.joiner.pk}/change/")
        self.assertContains(page, "Two-factor is optional for this account.")
        confirm = self.admin(self.owner).get(action_url(self.joiner, "reset"))
        self.assertContains(confirm, "Two-factor is optional for joiner.")
        self.assertContains(confirm, "signs them out of the admin")
        self.assertNotContains(confirm, "no new token")
        self.issue(action="reset")
        self.assertIsNone(TOTPDevice.active_for(self.joiner))
        self.assertEqual(self.sign_in(self.joiner).status_code, 200)

    def test_admin_pages_do_not_call_a_required_factor_optional(self):
        finance = staff("fin")
        page = self.admin(self.owner).get(f"/admin/auth/user/{finance.pk}/change/")
        self.assertNotContains(page, "Two-factor is optional")
        confirm = self.admin(self.owner).get(action_url(finance, "enrollment-token"))
        self.assertNotContains(confirm, "Two-factor is optional")

    def test_admin_can_free_a_former_staff_member_who_lost_the_phone(self):
        former = account("former", ACTIVE, "gone")
        page = self.admin(self.owner).get(f"/admin/auth/user/{former.pk}/change/")
        self.assertContains(page, action_url(former, "reset"))
        confirm = self.admin(self.owner).get(action_url(former, "reset"))
        self.assertContains(confirm, "no new token is issued")
        client, response = self.act("reset", target=former)
        self.assertEqual(response.status_code, 302)
        self.assertContains(client.get(response.url), "Two-factor was removed.")
        self.assertFalse(MFAEnrollmentToken.objects.exists())
        self.assertEqual(self.sign_in(former, "storefront/login").status_code, 200)

    def test_customers_are_offered_nothing(self):
        buyer = account("customer", NONE, "buyer")
        body = {"username": buyer.username, "password": PASSWORD}
        self.assertEqual(self.post("mfa/setup", body).status_code, 403)
        refused = self.admin(self.owner).get(action_url(buyer, "enrollment-token"))
        self.assertEqual(refused.status_code, 403)


@skipUnlessDBFeature("has_select_for_update")
class EnrollmentRacingSignInTests(TransactionTestCase):
    def test_a_password_sign_in_cannot_outlive_a_first_enrollment(self):
        user = staff("joiner", ROLE_CATALOGUE)
        device = TOTPDevice.objects.create(user=user, secret=TEST_TOTP_SECRET)
        enrolling, release = threading.Event(), threading.Event()
        real = mfa_enrollment.replace_recovery_codes
        replies = {}

        def paused(target):
            enrolling.set()
            release.wait(timeout=10)
            return real(target)

        def enroll():
            try:
                mfa_enrollment.finish_enrollment(user, device, None, False)
            finally:
                connection.close()

        def sign_in():
            try:
                replies["login"] = APIClient().post(
                    f"{BASE}/login/",
                    {"username": "joiner", "password": PASSWORD},
                    format="json",
                )
            finally:
                connection.close()

        cache.clear()
        with (
            relaxed_lock_timeout(),
            mock.patch.object(mfa_enrollment, "replace_recovery_codes", paused),
            mock.patch.object(db_timeouts, "PATH_TIMEOUTS", (("/api/", (0, 0)),)),
        ):
            enrollment = threading.Thread(target=enroll)
            enrollment.start()
            self.assertTrue(enrolling.wait(timeout=10))
            login = threading.Thread(target=sign_in)
            login.start()
            login.join(timeout=2)
            waited = login.is_alive()
            release.set()
            enrollment.join(timeout=30)
            login.join(timeout=30)

        self.assertTrue(waited, replies)
        self.assertEqual(replies["login"].status_code, 400, replies["login"].data)
        self.assertNotIn("access", replies["login"].data)
        self.assertTrue(OutstandingToken.objects.filter(user=user).exists())

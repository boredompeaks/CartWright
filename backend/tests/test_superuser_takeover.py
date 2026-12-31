"""Regression tests for #109.

A staff admin must not be able to take over the Django superuser trust anchor.
The attack has two halves: the admin user surface lets a non-superuser rewrite
a superuser's password (and any ``is_active`` denial of service), and the
password-only MFA bootstrap then lets that same attacker attach a device they
control. Both halves are pinned here, including the full five-step chain.
"""

from io import StringIO

from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.test import RequestFactory, tag
from django.utils import timezone

from accounts.models import TOTPDevice
from common import totp
from common.roles import ROLE_ADMIN, ROLE_SUPERADMIN
from common.testing import TEST_TOTP_SECRET, ApiTestCase, allow_enrollment

TEST_PASSWORD = "S3cure-Passphrase!"
NEW_PASSWORD = "N3w-Attacker-Passphrase!"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def request_for(user, method="get"):
    request = getattr(RequestFactory(), method)("/admin/")
    request.user = user
    return request


def enroll(user):
    return TOTPDevice.objects.create(
        user=user,
        secret=TEST_TOTP_SECRET,
        enabled=True,
        confirmed_at=timezone.now(),
    )


def code_after(device):
    """The next code accepted after the replay watermark."""
    device.refresh_from_db()
    return totp.hotp(device.secret, (device.last_used_counter or 0) + 1)


class BrokenOutput:
    """A stdout stand-in that fails on the first write."""

    def write(self, message):
        raise OSError("simulated output failure")


class SuperuserTakeoverChainTests(ApiTestCase):
    """The admin half: a non-superuser cannot rewrite a superuser account."""

    def setUp(self):
        self.attacker = make_role_user(ROLE_ADMIN, "staff-admin")
        enroll(self.attacker)
        self.superuser = User.objects.create_superuser(
            "zeta-superuser", "zeta-superuser@example.com", TEST_PASSWORD
        )
        self.staff_target = User.objects.create_user(
            username="ordinary-staff",
            email="ordinary-staff@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )

    def password_url(self, target):
        return f"/admin/auth/user/{target.pk}/password/"

    def change_url(self, target):
        return f"/admin/auth/user/{target.pk}/change/"

    def admin_login(self):
        code = totp.hotp(TEST_TOTP_SECRET, totp.now() // totp.STEP)
        self.client.post(
            "/admin/login/",
            {
                "username": self.attacker.username,
                "password": TEST_PASSWORD,
                "totp": code,
            },
            follow=True,
        )
        self.assertIn("_auth_user_id", self.client.session)

    def test_full_five_step_takeover_chain_is_closed(self):
        self.admin_login()

        # Steps 1-2: open the superuser's password-change page and post a new
        # password.
        page = self.client.get(self.password_url(self.superuser))
        self.assertNotEqual(page.status_code, 200)
        changed = self.client.post(
            self.password_url(self.superuser),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(changed.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.check_password(TEST_PASSWORD))

        # The attacker calls the MFA endpoints as an anonymous client, so the
        # admin session above cannot turn them into the authenticated path.
        # The real password is used here: even a valid first factor must not
        # mint a device for the trust anchor.
        api = self.fresh_client()
        credentials = {
            "username": self.superuser.username,
            "password": TEST_PASSWORD,
        }

        # Step 3: password-only setup is refused, discloses no secret and
        # leaves no device behind.
        setup = api.post(
            "/api/v1/account/mfa/setup/",
            credentials,
            format="json",
        )
        self.assertEqual(setup.status_code, 403)
        self.assertNotIn("secret", setup.data)
        self.assertNotIn("otpauth_uri", setup.data)
        self.assertFalse(TOTPDevice.objects.filter(user=self.superuser).exists())

        # Step 4: confirm is refused too.
        confirm = api.post(
            "/api/v1/account/mfa/confirm/",
            {**credentials, "code": "000000"},
            format="json",
        )
        self.assertEqual(confirm.status_code, 403)
        self.assertFalse(TOTPDevice.objects.filter(user=self.superuser).exists())

        # Step 5: the password alone cannot open a superuser session; the
        # mandatory factor still stands and there is no device to answer it.
        login = api.post(
            "/api/v1/account/login/",
            credentials,
            format="json",
        )
        self.assertNotEqual(login.status_code, 200)
        self.assertNotIn("access", login.data)

    def test_password_change_against_a_superuser_is_refused(self):
        self.client.force_login(self.attacker)
        self.assertEqual(
            self.client.get(self.password_url(self.superuser)).status_code, 403
        )
        res = self.client.post(
            self.password_url(self.superuser),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(res.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.check_password(TEST_PASSWORD))
        self.assertFalse(self.superuser.check_password(NEW_PASSWORD))

    def test_admin_can_still_change_an_ordinary_staff_password(self):
        self.client.force_login(self.attacker)
        res = self.client.post(
            self.password_url(self.staff_target),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(res.status_code, 302)
        self.staff_target.refresh_from_db()
        self.assertTrue(self.staff_target.check_password(NEW_PASSWORD))

        # The preserved staff path must not reopen the trust-anchor target.
        refused = self.client.post(
            self.password_url(self.superuser),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(refused.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.check_password(TEST_PASSWORD))

    def test_password_change_against_the_superadmin_tier_is_refused(self):
        higher_tier = make_role_user(ROLE_SUPERADMIN, "zeta-tier-top")
        self.client.force_login(self.attacker)
        res = self.client.post(
            self.password_url(higher_tier),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(res.status_code, 403)
        higher_tier.refresh_from_db()
        self.assertTrue(higher_tier.check_password(TEST_PASSWORD))

    def test_target_sensitive_change_permission(self):
        user_admin = admin.site._registry[User]
        request = request_for(self.attacker)

        self.assertTrue(user_admin.has_change_permission(request, self.staff_target))
        self.assertFalse(user_admin.has_change_permission(request, self.superuser))

        # The superadmin tier is above an admin too: an admin may not grant it,
        # so it may not rewrite the password of an account holding it.
        higher_tier = make_role_user(ROLE_SUPERADMIN, "zeta-tier-top")
        self.assertFalse(user_admin.has_change_permission(request, higher_tier))

        # The superuser bypass is preserved for the trust anchor itself.
        root_request = request_for(self.superuser)
        self.assertTrue(user_admin.has_change_permission(root_request, self.superuser))
        self.assertTrue(user_admin.has_change_permission(root_request, higher_tier))

    def test_admin_queryset_hides_superusers(self):
        user_admin = admin.site._registry[User]

        visible = user_admin.get_queryset(request_for(self.attacker))
        self.assertIn(self.staff_target, visible)
        self.assertNotIn(self.superuser, visible)

        root_visible = user_admin.get_queryset(request_for(self.superuser))
        self.assertIn(self.superuser, root_visible)

        self.client.force_login(self.attacker)
        changelist = self.client.get("/admin/auth/user/")
        self.assertEqual(changelist.status_code, 200)
        self.assertNotContains(changelist, self.superuser.username)

    def test_superuser_actor_still_changes_passwords(self):
        self.client.force_login(self.superuser)
        res = self.client.post(
            self.password_url(self.staff_target),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(res.status_code, 302)
        self.staff_target.refresh_from_db()
        self.assertTrue(self.staff_target.check_password(NEW_PASSWORD))

        # The same superuser actor path stays open, but an ordinary staff
        # admin cannot use it against the trust anchor.
        self.client.force_login(self.attacker)
        refused = self.client.post(
            self.password_url(self.superuser),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(refused.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.check_password(TEST_PASSWORD))

    def test_direct_privilege_flag_posting_to_a_superuser_is_ignored(self):
        self.client.force_login(self.attacker)
        payload = {
            "username": self.superuser.username,
            "first_name": "",
            "last_name": "",
            "email": self.superuser.email,
            "is_active": "on",
            "is_staff": "on",
            "is_superuser": "on",
            "date_joined_0": self.superuser.date_joined.strftime("%Y-%m-%d"),
            "date_joined_1": self.superuser.date_joined.strftime("%H:%M:%S"),
            "orders-TOTAL_FORMS": "0",
            "orders-INITIAL_FORMS": "0",
            "orders-MIN_NUM_FORMS": "0",
            "orders-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        }
        res = self.client.post(self.change_url(self.superuser), payload)
        self.assertNotEqual(res.status_code, 200)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_superuser)
        self.assertTrue(self.superuser.is_staff)

        # The direct flag path is closed as well as the password endpoint.
        refused = self.client.post(
            self.password_url(self.superuser),
            {
                "password1": NEW_PASSWORD,
                "password2": NEW_PASSWORD,
                "usable_password": "true",
            },
        )
        self.assertEqual(refused.status_code, 403)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.check_password(TEST_PASSWORD))


@tag("e2e")
class SuperuserMfaBootstrapTests(ApiTestCase):
    """The MFA half: a password alone cannot enroll the trust anchor."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            "zeta-root", "zeta-root@example.com", TEST_PASSWORD
        )

    def test_password_only_setup_is_refused_without_secret_or_device(self):
        res = self.client.post(
            "/api/v1/account/mfa/setup/",
            {"username": self.superuser.username, "password": TEST_PASSWORD},
            format="json",
        )
        self.assertEqual(res.status_code, 403)
        self.assertNotIn("secret", res.data)
        self.assertNotIn("otpauth_uri", res.data)
        self.assertFalse(TOTPDevice.objects.filter(user=self.superuser).exists())

    def test_password_only_confirm_is_refused(self):
        res = self.client.post(
            "/api/v1/account/mfa/confirm/",
            {
                "username": self.superuser.username,
                "password": TEST_PASSWORD,
                "code": "000000",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 403)
        self.assertFalse(TOTPDevice.objects.filter(user=self.superuser).exists())

    def test_an_active_device_is_still_refused_by_the_existing_check(self):
        device = enroll(self.superuser)
        res = self.client.post(
            "/api/v1/account/mfa/setup/",
            {"username": self.superuser.username, "password": TEST_PASSWORD},
            format="json",
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn("already enrolled", res.data["error"])
        device.refresh_from_db()
        self.assertEqual(device.secret, TEST_TOTP_SECRET)

        # With no existing device, the new trust-anchor refusal is the gate.
        other_root = User.objects.create_superuser(
            "zeta-no-device-root", "zeta-no-device-root@example.com", TEST_PASSWORD
        )
        anonymous = self.fresh_client()
        refused = anonymous.post(
            "/api/v1/account/mfa/setup/",
            {"username": other_root.username, "password": TEST_PASSWORD},
            format="json",
        )
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn("secret", refused.data)
        self.assertFalse(TOTPDevice.objects.filter(user=other_root).exists())

    def test_superuser_jwt_enrollment_is_unaffected(self):
        enroll(self.superuser)
        _, token = self.api_login(self.superuser.username)
        self.auth(token)
        device = TOTPDevice.objects.get(user=self.superuser)
        res = self.client.post(
            "/api/v1/account/mfa/setup/",
            {"code": code_after(device)},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn("secret", res.data)

        # The authenticated superuser path remains usable; anonymous
        # password-only bootstrap for another root does not.
        other_root = User.objects.create_superuser(
            "zeta-jwt-other-root",
            "zeta-jwt-other-root@example.com",
            TEST_PASSWORD,
        )
        anonymous = self.fresh_client()
        refused = anonymous.post(
            "/api/v1/account/mfa/setup/",
            {"username": other_root.username, "password": TEST_PASSWORD},
            format="json",
        )
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn("secret", refused.data)
        self.assertFalse(TOTPDevice.objects.filter(user=other_root).exists())

    def test_admin_password_bootstrap_still_works(self):
        admin_user = make_role_user(ROLE_ADMIN, "bootstrap-admin")
        res = self.client.post(
            "/api/v1/account/mfa/setup/",
            {
                "username": admin_user.username,
                "password": TEST_PASSWORD,
                "enrollment_token": allow_enrollment(admin_user.username),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn("secret", res.data)

        # Operational roles keep password bootstrap; the superuser trust
        # anchor must use the out-of-band path instead.
        anonymous = self.fresh_client()
        refused = anonymous.post(
            "/api/v1/account/mfa/setup/",
            {"username": self.superuser.username, "password": TEST_PASSWORD},
            format="json",
        )
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn("secret", refused.data)
        self.assertFalse(TOTPDevice.objects.filter(user=self.superuser).exists())


class SuperuserOutOfBandEnrollmentTests(ApiTestCase):
    """The operator path that replaces the closed password bootstrap."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            "zeta-oob-root", "zeta-oob-root@example.com", TEST_PASSWORD
        )

    def test_command_enrolls_superuser_and_login_accepts_the_factor(self):
        self.assertIn("enroll_superuser_mfa", get_commands())
        out = StringIO()
        call_command("enroll_superuser_mfa", self.superuser.username, stdout=out)
        output = out.getvalue()

        device = TOTPDevice.objects.get(user=self.superuser)
        self.assertTrue(device.enabled)
        self.assertIsNotNone(device.confirmed_at)
        self.assertIn(device.secret, output)
        self.assertIn("otpauth://", output)

        res = self.client.post(
            "/api/v1/account/login/",
            {
                "username": self.superuser.username,
                "password": TEST_PASSWORD,
                "totp": totp.totp(device.secret, totp.now()),
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn("access", res.data)

    def test_output_failure_rolls_back_so_a_retry_can_enroll(self):
        self.assertIn("enroll_superuser_mfa", get_commands())
        with self.assertRaises(OSError):
            call_command(
                "enroll_superuser_mfa",
                self.superuser.username,
                stdout=BrokenOutput(),
            )
        self.assertFalse(TOTPDevice.objects.filter(user=self.superuser).exists())

        out = StringIO()
        call_command("enroll_superuser_mfa", self.superuser.username, stdout=out)
        device = TOTPDevice.objects.get(user=self.superuser)
        self.assertTrue(device.enabled)
        self.assertIn(device.secret, out.getvalue())

    def test_command_refuses_non_superuser(self):
        self.assertIn("enroll_superuser_mfa", get_commands())
        admin_user = make_role_user(ROLE_ADMIN, "oob-admin")
        with self.assertRaises(CommandError):
            call_command("enroll_superuser_mfa", admin_user.username, stdout=StringIO())
        self.assertFalse(TOTPDevice.objects.filter(user=admin_user).exists())

    def test_command_refuses_unknown_user(self):
        self.assertIn("enroll_superuser_mfa", get_commands())
        with self.assertRaises(CommandError):
            call_command("enroll_superuser_mfa", "nobody", stdout=StringIO())

    def test_command_refuses_to_replace_an_active_device(self):
        self.assertIn("enroll_superuser_mfa", get_commands())
        device = enroll(self.superuser)
        with self.assertRaises(CommandError):
            call_command(
                "enroll_superuser_mfa", self.superuser.username, stdout=StringIO()
            )
        device.refresh_from_db()
        self.assertEqual(device.secret, TEST_TOTP_SECRET)

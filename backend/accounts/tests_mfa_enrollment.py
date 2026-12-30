"""Staff onboarding and recovery: enrollment tokens, recovery codes, resets."""

import json
import re
import threading
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import mfa_enrollment
from accounts.api_keys import create_key
from accounts.models import (
    ApiKey,
    MFAEnrollmentToken,
    RecoveryCode,
    TOTPDevice,
    secret_digest,
)
from common import totp
from common.models import AuditEvent
from common.roles import ROLE_ADMIN, ROLE_FINANCE, ROLE_SUPERADMIN
from common.testing import TEST_TOTP_SECRET, ApiTestCase

PASSWORD = "S3cure-Passphrase!"
CODE_TIME = 1_000_000_010
BASE = "/api/v1/account"


def staff(username, role=ROLE_FINANCE):
    user = User.objects.create_user(
        username, f"{username}@example.com", PASSWORD, is_staff=True
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def superuser(username="owner"):
    return User.objects.create_superuser(username, f"{username}@example.com", PASSWORD)


def enrolled(user):
    return TOTPDevice.objects.create(
        user=user,
        secret=TEST_TOTP_SECRET,
        enabled=True,
        confirmed_at=timezone.now(),
    )


def code_now(secret=TEST_TOTP_SECRET):
    return totp.totp(secret, CODE_TIME)


def action_url(user, action):
    return f"/admin/auth/user/{user.pk}/mfa/{action}/"


def shown_token(response):
    return re.search(r"<code>([^<]+)</code>", response.content.decode()).group(1)


class FrozenClock:
    def freeze(self):
        clock = mock.patch.object(totp, "now", return_value=CODE_TIME)
        clock.start()
        self.addCleanup(clock.stop)


class OnboardingCase(FrozenClock, ApiTestCase):
    def setUp(self):
        self.freeze()
        self.owner = superuser()
        self.joiner = staff("joiner")

    def admin(self, user):
        client = Client()
        client.force_login(user)
        return client

    def issue(self, target=None, actor=None, action="enrollment-token"):
        response = self.admin(actor or self.owner).post(
            action_url(target or self.joiner, action)
        )
        self.assertEqual(response.status_code, 200, response.content)
        return shown_token(response)

    def post(self, path, body, client=None):
        from django.core.cache import cache

        cache.clear()
        return (client or APIClient()).post(f"{BASE}/{path}/", body, format="json")

    def proof(self, token=None, **extra):
        body = {"username": self.joiner.username, "password": PASSWORD, **extra}
        if token is not None:
            body["enrollment_token"] = token
        return body

    def enroll(self, token):
        setup = self.post("mfa/setup", self.proof(token))
        self.assertEqual(setup.status_code, 200, setup.data)
        code = code_now(setup.data["secret"])
        confirm = self.post("mfa/confirm", self.proof(token, code=code))
        self.assertEqual(confirm.status_code, 200, confirm.data)
        return confirm.data["recovery_codes"]

    def login(self, code):
        return self.post("login", self.proof(totp=code))

    def assert_token_refused(self, token):
        response = self.post("mfa/setup", self.proof(token))
        self.assertEqual(response.status_code, 403, response.data)
        self.assertIn("Ask an administrator", response.data["error"])


class EnrollmentTokenTests(OnboardingCase):
    def test_setup_needs_a_live_token(self):
        for token in (None, "", "guess"):
            self.assert_token_refused(token)
        self.assertFalse(TOTPDevice.objects.exists())

    def test_confirm_needs_a_live_token(self):
        TOTPDevice.objects.create(user=self.joiner, secret=TEST_TOTP_SECRET)
        response = self.post("mfa/confirm", self.proof(code=code_now()))
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(TOTPDevice.objects.get().enabled)

    def test_a_first_device_needs_a_token_in_a_session_too(self):
        customer = User.objects.create_user("later", "later@example.com", PASSWORD)
        client = APIClient()
        self.api_login("later", client=client)
        customer.is_staff = True
        customer.save()
        customer.groups.add(Group.objects.get_or_create(name=ROLE_FINANCE)[0])
        response = self.post("mfa/setup", {}, client)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(TOTPDevice.objects.exists())

    def test_issued_token_is_emailed_hashed_and_enrolls_once(self):
        token = self.issue()
        self.assertIn(token, mail.outbox[-1].body)
        self.assertEqual(mail.outbox[-1].to, [self.joiner.email])
        self.assertNotEqual(MFAEnrollmentToken.objects.get().digest, token)
        self.enroll(token)
        self.assertFalse(MFAEnrollmentToken.objects.exists())
        TOTPDevice.objects.all().delete()
        self.assert_token_refused(token)

    def test_token_expires_after_a_day(self):
        token = self.issue()
        later = timezone.now() + timedelta(hours=24, seconds=1)
        with mock.patch.object(timezone, "now", return_value=later):
            self.assert_token_refused(token)

    def test_a_new_token_ends_the_old_one(self):
        old = self.issue()
        new = self.issue()
        self.assert_token_refused(old)
        self.enroll(new)

    def test_a_failed_email_still_shows_the_token(self):
        with mock.patch.object(
            mfa_enrollment, "send_email", side_effect=OSError("down")
        ):
            response = self.admin(self.owner).post(
                action_url(self.joiner, "enrollment-token")
            )
        self.assertContains(response, "No email was sent")
        self.enroll(shown_token(response))

    def test_opening_the_page_changes_nothing(self):
        response = self.admin(self.owner).get(
            action_url(self.joiner, "enrollment-token")
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(MFAEnrollmentToken.objects.exists())

    def test_no_token_for_someone_already_enrolled(self):
        enrolled(self.joiner)
        response = self.admin(self.owner).post(
            action_url(self.joiner, "enrollment-token")
        )
        self.assertContains(response, "Use Reset MFA", status_code=403)

    def test_the_user_page_links_to_both_actions(self):
        response = self.admin(self.owner).get(
            f"/admin/auth/user/{self.joiner.pk}/change/"
        )
        self.assertContains(response, action_url(self.joiner, "enrollment-token"))
        self.assertContains(response, action_url(self.joiner, "reset"))

    def test_a_late_setup_cannot_disable_an_enrolled_device(self):
        token = self.issue()
        enrolled(self.joiner)
        with self.assertRaises(mfa_enrollment.Refused):
            mfa_enrollment.begin_enrollment(self.joiner, None, token, None)
        self.assertTrue(TOTPDevice.objects.get().enabled)

    def test_a_rotation_in_flight_cannot_undo_a_reset(self):
        stale = enrolled(self.joiner)
        self.issue(action="reset")
        with self.assertRaises(mfa_enrollment.CodeRefused):
            mfa_enrollment.begin_enrollment(self.joiner, stale, None, stale.pk)
        self.assertFalse(TOTPDevice.objects.exists())

    def test_a_malformed_token_is_just_wrong(self):
        # Sent as raw JSON: a lone surrogate cannot be rendered by the client.
        body = json.dumps(self.proof("\ud800"))
        response = APIClient().post(
            f"{BASE}/mfa/setup/", body, content_type="application/json"
        )
        self.assertEqual(response.status_code, 403, response.data)

    def test_a_customer_page_offers_no_mfa_actions(self):
        customer = User.objects.create_user("buyer", password=PASSWORD)
        response = self.admin(self.owner).get(f"/admin/auth/user/{customer.pk}/change/")
        self.assertNotContains(response, action_url(customer, "reset"))


class RecoveryCodeTests(OnboardingCase):
    def setUp(self):
        super().setUp()
        self.codes = self.enroll(self.issue())

    def test_codes_are_stored_hashed(self):
        self.assertEqual(len(set(self.codes)), 8)
        stored = set(RecoveryCode.objects.values_list("digest", flat=True))
        self.assertEqual(len(stored), 8)
        self.assertFalse(stored & set(self.codes))

    def test_each_code_signs_in_once_however_it_is_typed(self):
        typed = self.codes[0].upper().replace("-", " ")
        self.assertEqual(self.login(typed).status_code, 200)
        self.assertEqual(self.login(self.codes[0]).status_code, 400)
        self.assertEqual(RecoveryCode.objects.count(), 7)
        self.assertTrue(
            AuditEvent.objects.filter(event_type="auth.mfa_recovery_code_used")
        )

    def test_the_admin_door_accepts_a_code(self):
        client = Client()
        client.post("/admin/login/", self.proof(totp=self.codes[0]))
        self.assertIn("_auth_user_id", client.session)

    def test_wrong_codes_lock_the_recovery_codes_too(self):
        for _ in range(5):
            self.assertEqual(self.login("0" * 20).status_code, 400)
        self.assertEqual(self.login(self.codes[0]).status_code, 400)
        self.assertEqual(RecoveryCode.objects.count(), 8)

    def test_a_lost_phone_is_replaced_with_two_codes(self):
        client = APIClient()
        response = self.post("login", self.proof(totp=self.codes[0]), client)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        setup = self.post("mfa/setup", {"code": self.codes[1]}, client)
        self.assertEqual(setup.status_code, 200, setup.data)
        code = code_now(setup.data["secret"])
        confirm = self.post("mfa/confirm", {"code": code}, client)
        self.assertEqual(confirm.status_code, 200, confirm.data)
        self.assertEqual(self.login(self.codes[2]).status_code, 400)

    def test_only_a_totp_code_regenerates(self):
        client = APIClient()
        client.force_authenticate(self.joiner)
        for path in ("mfa/recovery-codes", "mfa/trust", "mfa/disable"):
            response = self.post(path, {"code": self.codes[0]}, client)
            self.assertEqual(response.status_code, 400, path)
        TOTPDevice.objects.update(last_used_counter=None)
        secret = TOTPDevice.objects.get().secret
        response = self.post("mfa/recovery-codes", {"code": code_now(secret)}, client)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.login(self.codes[0]).status_code, 400)
        fresh = response.data["recovery_codes"][0]
        self.assertEqual(self.login(fresh).status_code, 200)


class ResetTests(OnboardingCase):
    def test_reset_ends_everything_and_starts_over(self):
        enrolled(self.joiner)
        RecoveryCode.objects.create(user=self.joiner, digest="x" * 64)
        api = APIClient()
        response, _ = self.api_login("joiner", client=api)
        browser = self.admin(self.joiner)
        self.assertEqual(browser.get("/admin/").status_code, 200)
        create_key(self.joiner, "script")

        token = self.issue(action="reset")

        self.assertFalse(TOTPDevice.objects.exists())
        self.assertFalse(RecoveryCode.objects.exists())
        self.assertFalse(ApiKey.objects.filter(revoked_at=None).exists())
        self.assertEqual(browser.get("/admin/").status_code, 302)
        self.assertEqual(api.post(f"{BASE}/token/refresh/").status_code, 401)
        # The old access token lives on briefly but cannot enroll anything.
        self.assertEqual(self.post("mfa/setup", {}, api).status_code, 403)
        event = AuditEvent.objects.get(event_type="auth.mfa_reset")
        self.assertEqual(event.actor, self.owner)
        self.assertEqual(event.detail["target_id"], self.joiner.pk)
        pending = self.post("mfa/setup", self.proof(token))
        self.assertEqual(pending.status_code, 200, pending.data)
        # Nor can it replace the secret the new holder is enrolling.
        self.assertEqual(self.post("mfa/setup", {}, api).status_code, 403)

    def test_an_admin_may_reset_staff_within_their_rights(self):
        enrolled(self.joiner)
        boss = staff("boss", ROLE_ADMIN)
        enrolled(boss)
        self.issue(actor=boss, action="reset")

    def test_who_may_not_reset(self):
        boss = staff("boss", ROLE_ADMIN)
        tier = staff("tier", ROLE_SUPERADMIN)
        finance = staff("finance")
        cases = {
            "self": (boss, boss),
            "a superuser": (boss, self.owner),
            "a higher tier": (boss, tier),
            "rights the actor lacks": (tier, finance),
            "no staff.manage": (finance, self.joiner),
            "a superuser, by a superuser": (superuser("second"), self.owner),
        }
        for name, (actor, target) in cases.items():
            with self.subTest(name):
                enrolled_before = TOTPDevice.objects.get_or_create(
                    user=target, defaults={"secret": TEST_TOTP_SECRET}
                )[0]
                for action in ("reset", "enrollment-token"):
                    response = self.admin(actor).post(action_url(target, action))
                    self.assertIn(response.status_code, (403, 404))
                self.assertTrue(TOTPDevice.objects.filter(pk=enrolled_before.pk))
                self.assertFalse(MFAEnrollmentToken.objects.exists())

    def test_erasing_an_account_drops_its_recovery_material(self):
        self.enroll(self.issue())
        client = APIClient()
        client.force_authenticate(self.joiner)
        response = self.post("account/erase", {}, client)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(RecoveryCode.objects.exists())


class EnrolledStaffTests(OnboardingCase):
    def test_an_enrolled_account_signs_in_and_rotates_as_before(self):
        enrolled(self.joiner)
        client = APIClient()
        response = self.post("login", self.proof(totp=code_now()), client)
        self.assertEqual(response.status_code, 200, response.data)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        TOTPDevice.objects.update(last_used_counter=None)
        first = self.post("mfa/setup", {"code": code_now()}, client)
        self.assertEqual(first.status_code, 200, first.data)
        again = self.post("mfa/setup", {}, client)
        self.assertEqual(again.status_code, 200, again.data)


class SuperuserCommandTests(FrozenClock, ApiTestCase):
    def run_command(self, *args):
        out = StringIO()
        call_command("enroll_superuser_mfa", "owner", *args, stdout=out)
        return out.getvalue()

    def test_a_lost_device_needs_the_reset_flag(self):
        owner = superuser()
        first = self.run_command()
        with self.assertRaisesMessage(CommandError, "--reset"):
            self.run_command()
        browser = Client()
        browser.force_login(owner)
        second = self.run_command("--reset")
        self.assertNotEqual(
            TOTPDevice.objects.get().secret,
            re.search(r"secret: (\S+)", first).group(1),
        )
        self.assertEqual(browser.get("/admin/").status_code, 302)
        codes = re.findall(r"^    ([0-9a-f-]{23})$", second, re.M)
        self.assertEqual(len(codes), 8)
        self.assertTrue(RecoveryCode.spend(owner, codes[0]))


@skipUnlessDBFeature("has_select_for_update")
class ConcurrencyTests(FrozenClock, TransactionTestCase):
    def setUp(self):
        self.freeze()
        self.user = staff("joiner")

    def race(self, *calls):
        barrier = threading.Barrier(len(calls))
        results = []

        def run(call):
            try:
                barrier.wait(timeout=10)
                results.append(call())
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(call,)) for call in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), len(calls))
        return results

    def test_one_token_enrolls_once(self):
        token = "race-token"
        MFAEnrollmentToken.objects.create(
            user=self.user,
            digest=secret_digest(token),
            expires_at=timezone.now() + timedelta(hours=1),
        )
        device = mfa_enrollment.begin_enrollment(self.user, None, token, None)

        def finish():
            own = TOTPDevice.objects.get(pk=device.pk)
            try:
                return mfa_enrollment.finish_enrollment(self.user, own, token, True)
            except mfa_enrollment.Refused:
                return None

        results = self.race(finish, finish)
        self.assertEqual(results.count(None), 1)
        self.assertEqual(RecoveryCode.objects.count(), 8)

    def test_two_setups_leave_one_secret(self):
        token = "race-token"
        MFAEnrollmentToken.objects.create(
            user=self.user,
            digest=secret_digest(token),
            expires_at=timezone.now() + timedelta(hours=1),
        )

        def begin():
            return mfa_enrollment.begin_enrollment(self.user, None, token, None)

        devices = self.race(begin, begin)
        stored = TOTPDevice.objects.get().secret
        self.assertEqual(sum(device.secret == stored for device in devices), 1)

    def test_a_recovery_code_is_spent_once(self):
        pk = enrolled(self.user).pk
        code = mfa_enrollment.replace_recovery_codes(self.user)[0]
        devices = [TOTPDevice.objects.get(pk=pk) for _ in range(2)]
        results = self.race(
            *(
                lambda device=device: device.consume_code(code, allow_recovery=True)
                for device in devices
            )
        )
        self.assertCountEqual(results, [True, None])

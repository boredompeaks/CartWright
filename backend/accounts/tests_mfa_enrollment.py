"""Staff onboarding and recovery: enrollment tokens, recovery codes, resets."""

import json
import re
import threading
import time
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.core import mail, signing
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.models.signals import pre_save
from django.test import (
    Client,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts import mfa_enrollment, views
from accounts.api_keys import CodeRefused, create_key, create_key_with_code
from accounts.mfa_messages import MFA_APP_CODE_NEEDED
from accounts.models import (
    ApiKey,
    FactorGeneration,
    MFAEnrollmentToken,
    RecoveryCode,
    TOTPDevice,
    secret_digest,
)
from accounts.sessions import blacklist_user_refresh_tokens
from accounts.tokens import password_reset_token_generator
from common import db_timeouts, totp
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

    def act(self, action="enrollment-token", actor=None, target=None):
        """Press the button as the page offers it; returns (client, response)."""
        client = self.admin(actor or self.owner)
        url = action_url(target or self.joiner, action)
        generation = client.get(url).context["generation"]
        return client, client.post(url, {"generation": generation})

    def issue(self, target=None, actor=None, action="enrollment-token"):
        client, response = self.act(action, actor, target)
        self.assertEqual(response.status_code, 302, response.content)
        return shown_token(client.get(response.url))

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
            client, posted = self.act()
        response = client.get(posted.url)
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
        _, response = self.act()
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
            mfa_enrollment.begin_enrollment(self.joiner, stale, None, 0)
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

    def test_a_token_enrolls_only_its_own_account(self):
        theirs = self.issue(target=staff("colleague"))
        self.assert_token_refused(theirs)

    def test_confirm_without_a_token_spends_no_attempt(self):
        TOTPDevice.objects.create(user=self.joiner, secret=TEST_TOTP_SECRET)
        self.post("mfa/confirm", self.proof(code="000000"))
        self.assertEqual(TOTPDevice.objects.get().failed_attempts, 0)

    def pending(self):
        token = self.issue()
        return token, mfa_enrollment.begin_enrollment(self.joiner, None, token, None)

    def test_finishing_rechecks_the_secret(self):
        token, device = self.pending()
        mfa_enrollment.begin_enrollment(self.joiner, None, token, None)
        with self.assertRaises(mfa_enrollment.CodeRefused):
            mfa_enrollment.finish_enrollment(self.joiner, device, token, True)

    def test_finishing_happens_once(self):
        token, device = self.pending()
        mfa_enrollment.finish_enrollment(self.joiner, device, token, True)
        with self.assertRaises(mfa_enrollment.CodeRefused):
            mfa_enrollment.finish_enrollment(self.joiner, device, token, False)

    def test_finishing_rechecks_the_token(self):
        token, device = self.pending()
        MFAEnrollmentToken.objects.all().delete()
        with self.assertRaises(mfa_enrollment.TokenRefused):
            mfa_enrollment.finish_enrollment(self.joiner, device, token, True)

    def test_a_password_reset_ends_the_token(self):
        token = self.issue()
        response = self.post(
            "password-reset/confirm",
            {
                "uid": urlsafe_base64_encode(force_bytes(self.joiner.pk)),
                "token": password_reset_token_generator.make_token(self.joiner),
                "password": "An0ther-Passphrase!",
            },
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(MFAEnrollmentToken.objects.exists())
        body = self.proof(token, password="An0ther-Passphrase!")
        self.assertEqual(self.post("mfa/setup", body).status_code, 403)

    def test_account_changes_end_the_token(self):
        changes = {
            "password": lambda user: user.set_password("An0ther-Passphrase!"),
            "unusable password": lambda user: user.set_unusable_password(),
            "deactivated": lambda user: setattr(user, "is_active", False),
            "no longer staff": lambda user: setattr(user, "is_staff", False),
        }
        for name, change in changes.items():
            with self.subTest(name):
                user = staff(name.replace(" ", "-"))
                self.issue(target=user)
                change(user)
                user.save()
                self.assertFalse(MFAEnrollmentToken.objects.filter(user=user))

    def test_a_token_issued_while_the_change_is_saving_ends_too(self):
        def issue_meanwhile(instance, **kwargs):
            MFAEnrollmentToken.objects.create(
                user=instance, digest="x" * 64, expires_at=timezone.now()
            )

        # Connected last, so it runs after the accounts pre_save receivers.
        pre_save.connect(issue_meanwhile, sender=User)
        self.addCleanup(pre_save.disconnect, issue_meanwhile, sender=User)
        self.joiner.is_active = False
        self.joiner.save()
        self.assertFalse(MFAEnrollmentToken.objects.exists())

    def test_signing_in_keeps_the_token(self):
        token = self.issue()
        self.joiner.last_login = timezone.now()
        self.joiner.save(update_fields=["last_login"])
        self.enroll(token)

    def test_the_token_cannot_be_read_after_a_minute(self):
        client, posted = self.act()
        later = time.time() + 61
        with mock.patch.object(signing.time, "time", return_value=later):
            response = client.get(posted.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("token", response.context)

    def test_submitting_the_token_page_twice_sends_one_live_token(self):
        client = self.admin(self.owner)
        url = action_url(self.joiner, "enrollment-token")
        page = {"generation": client.get(url).context["generation"]}

        first, second = client.post(url, page), client.post(url, page)

        self.assertEqual((first.status_code, second.status_code), (302, 403))
        self.assertEqual(len(mail.outbox), 1)
        self.enroll(shown_token(client.get(first.url)))

    def test_reloading_the_result_page_cannot_reset_again(self):
        client = self.admin(self.owner)
        url = action_url(self.joiner, "reset")
        form = {"generation": client.get(url).context["generation"]}
        posted = client.post(url, form)
        self.assertEqual((posted.status_code, posted.url), (302, url))
        token = shown_token(client.get(url))
        self.assertNotContains(client.get(url), token)
        self.assertNotIn(token, str(dict(client.session)))
        self.enroll(token)

        resubmitted = client.post(url, form)

        self.assertContains(resubmitted, "changed since", status_code=403)
        self.assertIsNotNone(TOTPDevice.active_for(self.joiner))

    def test_the_email_has_no_link_without_a_storefront(self):
        with override_settings(MFA_ENROLL_URL="http://localhost:3000/staff/mfa"):
            token = self.issue()
        self.assertNotIn("localhost", mail.outbox[-1].body)
        self.assertIn("/api/v1/account/mfa/setup/", mail.outbox[-1].body)
        self.assertIn(token, mail.outbox[-1].body)
        with override_settings(MFA_ENROLL_URL="https://shop.example.com/staff/mfa"):
            self.issue()
        self.assertIn("https://shop.example.com/staff/mfa", mail.outbox[-1].body)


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

    def test_a_recovery_code_in_the_wrong_place_is_not_a_wrong_code(self):
        client = APIClient()
        client.force_authenticate(self.joiner)
        for path in ("mfa/recovery-codes", "mfa/trust", "mfa/disable") * 2:
            response = self.post(path, {"code": self.codes[0]}, client)
            self.assertContains(response, "authenticator app", status_code=400)
        self.assertEqual(TOTPDevice.objects.get().failed_attempts, 0)
        self.assertEqual(self.login(self.codes[0]).status_code, 200)

    def test_confirm_does_not_count_a_recovery_code(self):
        client = APIClient()
        client.force_authenticate(self.joiner)
        self.post("mfa/setup", {"code": self.codes[0]}, client)
        for _ in range(6):
            response = self.post("mfa/confirm", {"code": self.codes[1]}, client)
            self.assertContains(response, "authenticator app", status_code=400)
        self.assertEqual(TOTPDevice.objects.get().failed_attempts, 0)

    def test_the_api_key_page_does_not_count_a_recovery_code(self):
        client = self.admin(self.joiner)
        response = client.post(
            "/admin/api-keys/",
            {"name": "x", "days": 30, "scopes": ["orders.read"], "code": self.codes[0]},
        )
        self.assertEqual(response.context["form"].errors["code"], [MFA_APP_CODE_NEEDED])
        self.assertEqual(TOTPDevice.objects.get().failed_attempts, 0)

    def test_a_key_over_the_api_or_shell_does_not_count_a_recovery_code(self):
        client = APIClient()
        client.force_authenticate(self.joiner)
        body = {"name": "x", "scopes": ["orders.read"], "code": self.codes[0]}
        response = client.post("/api/v1/admin/keys/", body, format="json")
        self.assertContains(response, "authenticator app", status_code=400)
        with self.assertRaisesMessage(CommandError, "authenticator app"):
            call_command(
                "api_keys",
                "create",
                "joiner",
                "x",
                "--scope=orders.read",
                f"--code={self.codes[0]}",
            )
        self.assertEqual(TOTPDevice.objects.get().failed_attempts, 0)
        self.assertEqual(RecoveryCode.objects.count(), 8)
        self.assertFalse(ApiKey.objects.exists())

    def test_no_key_when_the_factor_changes_after_its_code(self):
        consume = TOTPDevice.consume_code

        def then_changed(device, code, *args, **kwargs):
            matched = consume(device, code, *args, **kwargs)
            FactorGeneration.bump(device.user)
            return matched

        TOTPDevice.objects.update(last_used_counter=None)
        code = totp.totp(TOTPDevice.objects.get().secret, totp.now())
        with (
            mock.patch.object(TOTPDevice, "consume_code", then_changed),
            self.assertRaises(CodeRefused),
        ):
            create_key_with_code(self.joiner, code, "x", scopes=["orders.read"])
        self.assertFalse(ApiKey.objects.exists())

    def test_sign_in_errors_say_how_to_get_back_in(self):
        for response in (self.post("login", self.proof()), self.login("000000")):
            self.assertContains(response, "recovery code", status_code=400)
            self.assertContains(response, "enroll_superuser_mfa", status_code=400)
        page = Client().get("/admin/login/")
        self.assertContains(page, "ask an administrator to reset")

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


class SessionTests(OnboardingCase):
    """What a change of authenticator leaves signed in."""

    def setUp(self):
        super().setUp()
        self.codes = self.enroll(self.issue())

    def sign_in(self, code):
        client = APIClient()
        response = self.post("login", self.proof(totp=code), client)
        self.assertEqual(response.status_code, 200, response.data)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return client

    def refresh(self, client):
        client.credentials()
        response = self.post("token/refresh", {}, client)
        if response.status_code == 200:
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response.status_code

    def replace(self, client, code):
        setup = self.post("mfa/setup", {"code": code}, client)
        self.assertEqual(setup.status_code, 200, setup.data)
        secret = setup.data["secret"]
        confirm = self.post("mfa/confirm", {"code": code_now(secret)}, client)
        self.assertEqual(confirm.status_code, 200, confirm.data)
        self.assertNotIn("refresh", confirm.data)
        return secret, confirm.data["recovery_codes"]

    def test_replacing_the_device_ends_the_other_sessions(self):
        mine, other = self.sign_in(self.codes[0]), self.sign_in(self.codes[1])
        browser = self.admin(self.joiner)

        _, codes = self.replace(mine, self.codes[2])

        self.assertEqual(browser.get("/admin/").status_code, 302)
        self.assertEqual(self.refresh(mine), 200)
        # A later rotation is pending: only the session that may can restart it.
        self.assertEqual(
            self.post("mfa/setup", {"code": codes[0]}, mine).status_code, 200
        )
        self.assertEqual(self.post("mfa/setup", {}, other).status_code, 403)
        self.assertEqual(self.refresh(mine), 200)
        self.assertEqual(self.post("mfa/setup", {}, mine).status_code, 200)
        self.assertEqual(self.refresh(other), 401)

    def test_disabling_ends_the_other_sessions_and_keeps_this_one(self):
        mine, other = self.sign_in(self.codes[0]), self.sign_in(self.codes[1])
        TOTPDevice.objects.update(last_used_counter=None)
        code = code_now(TOTPDevice.objects.get().secret)

        response = self.post("mfa/disable", {"code": code}, mine)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.post("mfa/setup", {}, other).status_code, 403)
        self.assertEqual(self.refresh(other), 401)
        self.assertEqual(self.refresh(mine), 200)
        self.assertEqual(self.post("mfa/setup", {}, mine).status_code, 200)

    def change_factor(self, client):
        """Replace, then disable; returns the two replies that end sign-ins."""
        setup = self.post("mfa/setup", {"code": self.codes[2]}, client)
        secret = setup.data["secret"]
        replaced = self.post("mfa/confirm", {"code": code_now(secret)}, client)
        yield replaced
        TOTPDevice.objects.update(last_used_counter=None)
        yield self.post("mfa/disable", {"code": code_now(secret)}, client)

    def assert_no_refresh_issued(self, client, cookie=None):
        for response in self.change_factor(client):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertNotIn("refresh", response.data)
            self.assertNotIn(settings.JWT_REFRESH_COOKIE_NAME, response.cookies)
            if cookie:
                client.cookies[settings.JWT_REFRESH_COOKIE_NAME] = cookie

    def test_a_caller_without_a_refresh_cookie_is_issued_none(self):
        mine = self.sign_in(self.codes[0])
        mine.cookies.clear()
        self.assert_no_refresh_issued(mine)

    def test_another_users_refresh_cookie_is_not_carried_over(self):
        mine = self.sign_in(self.codes[0])
        User.objects.create_user("shopper", "shopper@example.com", PASSWORD)
        theirs = APIClient()
        self.api_login("shopper", client=theirs)
        cookie = theirs.cookies[settings.JWT_REFRESH_COOKIE_NAME].value
        mine.cookies[settings.JWT_REFRESH_COOKIE_NAME] = cookie
        self.assert_no_refresh_issued(mine, cookie)

    def test_another_users_session_is_not_carried_over(self):
        mine = self.sign_in(self.codes[0])
        colleague = staff("colleague")
        mine.force_login(colleague)
        for response in self.change_factor(mine):
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(mine.session["mfa_generation"], 0)

    def test_after_disabling_a_bearer_only_client_is_told_the_ways_back(self):
        mine = self.sign_in(self.codes[0])
        mine.cookies.clear()
        TOTPDevice.objects.update(last_used_counter=None)
        code = code_now(TOTPDevice.objects.get().secret)
        self.post("mfa/disable", {"code": code}, mine)

        refusal = self.post("mfa/setup", {}, mine)

        self.assertEqual(refusal.status_code, 403, refusal.data)
        for way in ("refresh", "administrator", "enroll_superuser_mfa"):
            self.assertIn(way, refusal.data["error"].lower())
        # Signing in again is not a way back: it needs an active device.
        self.assertNotIn("sign in again", refusal.data["error"].lower())
        again = self.post("login", self.proof(totp=self.codes[1]))
        self.assertEqual(again.status_code, 400, again.data)

    def test_a_device_swap_ends_the_other_sessions_at_setup(self):
        mine, other = self.sign_in(self.codes[0]), self.sign_in(self.codes[1])

        setup = self.post("mfa/setup", {"code": self.codes[2]}, mine)

        self.assertEqual(setup.status_code, 200, setup.data)
        self.assertEqual(self.post("mfa/setup", {}, other).status_code, 403)
        self.assertEqual(self.refresh(other), 401)
        self.assertEqual(self.refresh(mine), 200)
        self.assertEqual(self.post("mfa/setup", {}, mine).status_code, 200)

    def test_the_browser_that_starts_a_swap_stays_signed_in(self):
        browser = self.sign_in(self.codes[0])
        browser.force_login(self.joiner)
        self.post("mfa/setup", {"code": self.codes[1]}, browser)
        browser.credentials()
        self.assertEqual(browser.get("/admin/").status_code, 200)

    def after_the_code(self, change):
        """Run ``change`` between a code being spent and what it authorised."""
        real = TOTPDevice.consume_code

        def consume(device, code, **kwargs):
            result = real(device, code, **kwargs)
            change()
            return result

        return mock.patch.object(TOTPDevice, "consume_code", consume)

    def test_a_reset_racing_a_code_is_a_refusal(self):
        for path in ("mfa/disable", "mfa/trust"):
            with self.subTest(path):
                TOTPDevice.objects.all().delete()
                enrolled(self.joiner)
                client = APIClient()
                client.force_authenticate(self.joiner)

                with self.after_the_code(TOTPDevice.objects.all().delete):
                    response = self.post(path, {"code": code_now()}, client)

                self.assertEqual(response.status_code, 400, response.data)

    def test_a_disable_racing_a_swap_leaves_nothing_to_confirm(self):
        mine = self.sign_in(self.codes[0])

        with self.after_the_code(lambda: TOTPDevice.objects.update(enabled=False)):
            response = self.post("mfa/setup", {"code": self.codes[1]}, mine)

        self.assertEqual(response.status_code, 400, response.data)

    def test_a_reset_racing_an_admin_sign_in_ends_that_session(self):
        browser = Client()
        with self.after_the_code(lambda: FactorGeneration.bump(self.joiner)):
            posted = browser.post(
                "/admin/login/?next=/admin/",
                {
                    "username": self.joiner.username,
                    "password": PASSWORD,
                    "totp": self.codes[0],
                },
            )
        self.assertEqual(posted.status_code, 302, posted.content)
        self.assertEqual(browser.get("/admin/").status_code, 302)

    def test_a_reset_that_wins_the_row_is_not_outlived(self):
        real = mfa_enrollment.lock_user

        def change(path, client, body):
            def reset_first(user):
                if not done:
                    done.append(True)
                    blacklist_user_refresh_tokens(self.joiner)
                return real(user)

            done = []
            with (
                mock.patch.object(views, "lock_user", reset_first),
                mock.patch.object(mfa_enrollment, "lock_user", reset_first),
            ):
                response = self.post(path, body, client)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertNotIn(settings.JWT_REFRESH_COOKIE_NAME, response.cookies)
            return response

        for path in ("mfa/setup", "mfa/confirm", "mfa/disable"):
            with self.subTest(path):
                TOTPDevice.objects.all().delete()
                enrolled(self.joiner)
                client = self.sign_in(code_now())
                TOTPDevice.objects.update(last_used_counter=None)
                if path == "mfa/confirm":
                    setup = self.post("mfa/setup", {"code": code_now()}, client)
                    code = code_now(setup.data["secret"])
                else:
                    code = code_now()
                change(path, client, {"code": code})

    def test_the_browser_that_replaced_the_device_stays_signed_in(self):
        browser = self.sign_in(self.codes[0])
        browser.force_login(self.joiner)
        self.replace(browser, self.codes[1])
        browser.credentials()
        self.assertEqual(browser.get("/admin/").status_code, 200)

    def test_a_session_from_before_the_upgrade_lasts_until_a_reset(self):
        # As the upgrade finds it: no generation row, nothing in the session.
        FactorGeneration.objects.all().delete()
        browser = self.admin(self.joiner)
        session = browser.session
        del session["mfa_generation"]
        session.save()
        self.assertEqual(browser.get("/admin/").status_code, 200)

        self.issue(action="reset")

        self.assertEqual(browser.get("/admin/").status_code, 302)

    def test_a_reset_reads_no_sessions(self):
        with CaptureQueriesContext(connection) as queries:
            mfa_enrollment.reset_mfa(
                self.owner, self.joiner, FactorGeneration.of(self.joiner)
            )
        self.assertFalse([q for q in queries if "django_session" in q["sql"]])


class ResetTests(OnboardingCase):
    def test_reset_ends_everything_and_starts_over(self):
        enrolled(self.joiner)
        RecoveryCode.objects.create(user=self.joiner, digest="x" * 64)
        api = APIClient()
        response, _ = self.api_login("joiner", client=api)
        browser = self.admin(self.joiner)
        self.assertEqual(browser.get("/admin/").status_code, 200)
        create_key(self.joiner, "script", scopes=["orders.read"])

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

    def test_rights_the_actor_lacks_are_compared_beyond_roles(self):
        extra = Permission.objects.get(codename="delete_session")
        self.joiner.user_permissions.add(extra)
        boss = staff("boss", ROLE_ADMIN)
        for action in ("reset", "enrollment-token"):
            _, response = self.act(action, actor=boss)
            self.assertContains(
                response, "administrator who holds their roles", status_code=403
            )
        self.assertFalse(MFAEnrollmentToken.objects.exists())

    def test_the_service_refuses_without_the_admin_page_in_front(self):
        inactive = staff("gone")
        inactive.is_active = False
        inactive.save()
        cases = [
            (self.owner, inactive, "does not use MFA"),
            (staff("clerk"), self.joiner, "can manage staff"),
        ]
        for actor, target, reason in cases:
            for perform in (mfa_enrollment.issue_token, mfa_enrollment.reset_mfa):
                with self.assertRaisesMessage(mfa_enrollment.Refused, reason):
                    perform(actor, target, 0)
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
        # A reload refreshes from the cookie, then picks the swap up again.
        client.credentials()
        access = self.post("token/refresh", {}, client).data["access"]
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        again = self.post("mfa/setup", {}, client)
        self.assertEqual(again.status_code, 200, again.data)
        code = code_now(again.data["secret"])
        confirm = self.post("mfa/confirm", {"code": code}, client)
        self.assertEqual(confirm.status_code, 200, confirm.data)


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

    def test_enrolling_again_ends_sessions_from_before(self):
        browser = Client()
        browser.force_login(superuser())
        self.run_command()
        self.assertEqual(browser.get("/admin/").status_code, 302)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrencyTests(FrozenClock, TransactionTestCase):
    def setUp(self):
        self.freeze()
        self.user = staff("joiner")

    def test_a_password_reset_during_confirm_leaves_no_session(self):
        from django.core.cache import cache

        cache.clear()
        enrolled(self.user)
        client = APIClient()
        credentials = {"username": "joiner", "password": PASSWORD}
        signed_in = client.post(
            f"{BASE}/login/", {**credentials, "totp": code_now()}, format="json"
        )
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {signed_in.data['access']}")
        TOTPDevice.objects.update(last_used_counter=None)
        setup = client.post(f"{BASE}/mfa/setup/", {"code": code_now()}, format="json")
        reset = {
            "uid": urlsafe_base64_encode(force_bytes(self.user.pk)),
            "token": password_reset_token_generator.make_token(self.user),
            "password": "An0ther-Passphrase!",
        }
        checked, reset_done = threading.Event(), threading.Event()
        real = mfa_enrollment.finish_enrollment
        replies = {}

        def paused_finish(*args):
            checked.set()
            # Times out when the reset is rightly waiting for this transaction.
            reset_done.wait(timeout=5)
            return real(*args)

        def confirm():
            try:
                replies["confirm"] = client.post(
                    f"{BASE}/mfa/confirm/",
                    {"code": code_now(setup.data["secret"])},
                    format="json",
                )
            finally:
                connection.close()

        def reset_password():
            try:
                checked.wait(timeout=10)
                replies["reset"] = APIClient().post(
                    f"{BASE}/password-reset/confirm/", reset, format="json"
                )
            finally:
                reset_done.set()
                connection.close()

        # The waiting reset must outlast the pause, not the route's lock timeout.
        patient = (("/api/v1/account/", (15000, 10000)),)
        with (
            mock.patch.object(db_timeouts, "PATH_TIMEOUTS", patient),
            mock.patch.object(mfa_enrollment, "finish_enrollment", paused_finish),
        ):
            threads = [threading.Thread(target=f) for f in (confirm, reset_password)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)

        self.assertEqual(replies["confirm"].status_code, 200, replies["confirm"].data)
        self.assertEqual(replies["reset"].status_code, 200, replies["reset"].data)
        client.credentials()
        refreshed = client.post(f"{BASE}/token/refresh/", {}, format="json")
        self.assertEqual(refreshed.status_code, 401)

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

    def test_one_page_resets_once(self):
        enrolled(self.user)
        owner = superuser()

        def reset():
            try:
                return mfa_enrollment.reset_mfa(owner, self.user, 0)
            except mfa_enrollment.Refused:
                return None

        results = self.race(reset, reset)
        self.assertEqual(results.count(None), 1)
        self.assertEqual(FactorGeneration.of(self.user), 1)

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

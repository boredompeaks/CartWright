"""Per-account login backoff (#61 partial): literal oracles, frozen clock.

Threshold 3 / base 60s / cap 150s / window 900s throughout, so every
expected delay below is a hand-written literal, never derived from the
code under test.
"""

from unittest import mock

from django.core.cache import cache
from django.core.cache import cache as default_cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.throttling import ScopedRateThrottle

from accounts.login_backoff import AccountLoginBackoff, submitted_username
from accounts.models import TOTPDevice
from common import totp
from common.models import AuditEvent
from common.testing import TEST_TOTP_SECRET, ApiTestCase, allow_enrollment

BACKOFF_SETTINGS = override_settings(
    ACCOUNT_LOGIN_BACKOFF_THRESHOLD=3,
    ACCOUNT_LOGIN_BACKOFF_BASE_SECONDS=60,
    ACCOUNT_LOGIN_BACKOFF_MAX_SECONDS=150,
    ACCOUNT_LOGIN_BACKOFF_WINDOW_SECONDS=900,
)
PASSWORD = "S3cure-Passphrase!"
ALICE_KEY = (
    "account_login_backoff:"
    "2bd806c97f0e00af1a1fc3328fa763a9269723c8db8fac4f93af71db186d6e90"
)


class BackoffCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.clock = [1000.0]
        BACKOFF_SETTINGS.enable()
        self.addCleanup(BACKOFF_SETTINGS.disable)
        for patcher in (
            mock.patch.object(
                AccountLoginBackoff, "timer", staticmethod(lambda: self.clock[0])
            ),
            mock.patch.object(
                ScopedRateThrottle, "THROTTLE_RATES", {"auth": "100/min"}
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backoff = AccountLoginBackoff()

    def fail_times(self, username, count):
        for _ in range(count):
            self.backoff.record_failure(username)

    def login(self, username, password="wrong-password", ip=None, path=None, **extra):
        kwargs = {"REMOTE_ADDR": ip} if ip else {}
        payload = {"username": username, "password": password}
        payload.update(extra)
        return self.client.post(
            path or "/api/v1/account/login/",
            payload,
            format="json",
            **kwargs,
        )


class DefaultBackoffTests(SimpleTestCase):
    def test_defaults_are_the_real_clock_and_default_cache(self):
        import time

        self.assertIs(AccountLoginBackoff.timer, time.time)
        self.assertIs(AccountLoginBackoff.cache, default_cache)


class BackoffUnitTests(BackoffCase):
    def test_cache_key_is_the_literal_sha256_of_the_username(self):
        self.assertEqual(self.backoff.cache_key("alice"), ALICE_KEY)
        self.assertNotIn("alice", self.backoff.cache_key("alice"))
        self.assertNotEqual(
            self.backoff.cache_key("alice"), self.backoff.cache_key("bob")
        )

    def test_submitted_username_shapes(self):
        self.assertEqual(submitted_username({"username": "alice"}), "alice")
        self.assertEqual(submitted_username({"username": "  alice\t"}), "alice")
        self.assertEqual(submitted_username({"username": 123}), "123")
        self.assertEqual(submitted_username({"username": None}), "")
        self.assertEqual(submitted_username({"username": ""}), "")
        self.assertEqual(submitted_username({}), "")
        self.assertEqual(submitted_username(["alice"]), "")
        self.assertEqual(submitted_username(None), "")

    def test_progression_threshold_and_cap_are_literal(self):
        self.fail_times("alice", 3)
        self.assertEqual(self.backoff.retry_after("alice"), 0)
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 60)
        self.clock[0] = 1059.2
        self.assertEqual(self.backoff.retry_after("alice"), 1)
        self.clock[0] = 1060.0
        self.assertEqual(self.backoff.retry_after("alice"), 0)
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 120)
        self.clock[0] = 1180.0
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 150)
        self.clock[0] = 1330.0
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 150)

    def test_window_prunes_at_the_exact_boundary(self):
        self.fail_times("alice", 3)
        self.clock[0] = 1900.0
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 0)
        self.fail_times("alice", 2)
        self.assertEqual(self.backoff.retry_after("alice"), 0)
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 60)

    def test_record_failure_stores_with_literal_timeout_sum(self):
        recording = mock.Mock()
        recording.get.return_value = []
        self.backoff.cache = recording
        self.backoff.record_failure("alice")
        recording.set.assert_called_once_with(ALICE_KEY, [1000.0], 1050)

    def test_empty_username_is_never_bucketed(self):
        self.fail_times("", 6)
        self.assertEqual(self.backoff.retry_after(""), 0)
        self.assertIsNone(cache.get(self.backoff.cache_key("")))

    def test_success_clears_the_bucket(self):
        self.fail_times("alice", 4)
        self.assertEqual(self.backoff.retry_after("alice"), 60)
        self.backoff.record_success("alice")
        self.assertEqual(self.backoff.retry_after("alice"), 0)
        self.fail_times("alice", 3)
        self.assertEqual(self.backoff.retry_after("alice"), 0)
        self.fail_times("alice", 1)
        self.assertEqual(self.backoff.retry_after("alice"), 60)


class BackoffApiTests(BackoffCase):
    def test_blocked_account_is_isolated_same_and_cross_ip(self):
        self.make_user("alice", password=PASSWORD)
        self.make_user("bob", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("alice", ip="1.1.1.1").status_code, 401)
        blocked = self.login("alice", PASSWORD, ip="2.2.2.2")
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertEqual(blocked.data["code"], "throttled")
        self.assertIn("60 seconds", blocked.data["error"])
        failed = AuditEvent.objects.filter(event_type="auth.login_failed")
        self.assertEqual(failed.count(), 4)
        self.assertEqual(self.login("bob", ip="1.1.1.1").status_code, 401)
        self.assertEqual(self.login("bob", PASSWORD, ip="1.1.1.1").status_code, 200)

    def test_blocked_attempt_neither_counts_nor_extends(self):
        self.make_user("alice", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("alice").status_code, 401)
        self.clock[0] = 1030.0
        blocked = self.login("alice")
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertIn("30 seconds", blocked.data["error"])
        self.clock[0] = 1059.2
        last_second = self.login("alice", PASSWORD)
        self.assertEqual(last_second.status_code, 429, last_second.data)
        self.assertIn("in 1 second.", last_second.data["error"])
        self.clock[0] = 1060.0
        self.assertEqual(self.login("alice", PASSWORD).status_code, 200)

    def test_success_resets_the_account(self):
        self.make_user("alice", password=PASSWORD)
        for _ in range(3):
            self.assertEqual(self.login("alice").status_code, 401)
        self.assertEqual(self.login("alice", PASSWORD).status_code, 200)
        for _ in range(4):
            self.assertEqual(self.login("alice").status_code, 401)
        self.assertEqual(self.login("alice").status_code, 429)

    def test_unknown_account_backs_off_identically(self):
        self.make_user("alice", password=PASSWORD)
        alice_first = self.login("alice")
        ghost_first = self.login("ghost")
        self.assertEqual(alice_first.status_code, 401)
        self.assertEqual(dict(ghost_first.data), dict(alice_first.data))
        for _ in range(3):
            self.assertEqual(self.login("alice").status_code, 401)
            self.assertEqual(self.login("ghost").status_code, 401)
        alice_blocked = self.login("alice", PASSWORD)
        ghost_blocked = self.login("ghost")
        self.assertEqual(alice_blocked.status_code, 429)
        self.assertEqual(ghost_blocked.status_code, 429)
        self.assertEqual(dict(ghost_blocked.data), dict(alice_blocked.data))

    def test_block_carries_across_staff_and_storefront_doors(self):
        self.make_user("alice", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("alice").status_code, 401)
        storefront = self.login(
            "alice", PASSWORD, path="/api/v1/account/storefront/login/"
        )
        self.assertEqual(storefront.status_code, 429, storefront.data)

    def test_ip_throttle_and_account_backoff_apply_independently(self):
        ScopedRateThrottle.THROTTLE_RATES = {"auth": "2/min"}
        self.make_user("alice", password=PASSWORD)
        self.make_user("carol", password=PASSWORD)
        self.assertEqual(self.login("alice", ip="1.1.1.1").status_code, 401)
        self.assertEqual(self.login("alice", ip="1.1.1.1").status_code, 401)
        self.assertEqual(self.login("carol", ip="1.1.1.1").status_code, 429)
        self.assertEqual(self.login("carol", ip="2.2.2.2").status_code, 401)
        self.assertEqual(self.login("alice", ip="2.2.2.2").status_code, 401)
        self.assertEqual(self.login("alice", ip="3.3.3.3").status_code, 401)
        self.assertEqual(self.login("alice", ip="4.4.4.4").status_code, 429)

    def test_failed_second_factor_counts_toward_the_backoff(self):
        # PR191-delta2: enrolled officer + invalid code is a genuine
        # second-factor failure (the unenrolled case is pinned separately).
        officer = self.make_staff("officer", password=PASSWORD)
        TOTPDevice.objects.create(
            user=officer,
            secret=TEST_TOTP_SECRET,
            enabled=True,
            confirmed_at=timezone.now(),
        )
        wrong = totp.hotp(TEST_TOTP_SECRET, totp.now() // totp.STEP + 3)
        for _ in range(4):
            response = self.login("officer", PASSWORD, totp=wrong)
            self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.login("officer", PASSWORD, totp=wrong).status_code, 429)

    def test_whitespace_padded_username_shares_the_bucket(self):
        self.make_user("alice", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("  alice  ").status_code, 401)
        self.assertEqual(self.login("alice", PASSWORD).status_code, 429)

    def test_malformed_logins_are_never_account_bucketed(self):
        for _ in range(5):
            response = self.client.post("/api/v1/account/login/", {}, format="json")
            self.assertEqual(response.status_code, 400, response.data)
            response = self.login("")
            self.assertEqual(response.status_code, 400, response.data)


class EnrollmentBackoffTests(BackoffCase):
    # PR191-delta1: the MFA setup/confirm password door shares the bucket.
    SETUP = "/api/v1/account/mfa/setup/"
    CONFIRM = "/api/v1/account/mfa/confirm/"

    def enroll(self, path, username, password=PASSWORD, ip=None, **extra):
        payload = {"username": username, "password": password}
        payload["enrollment_token"] = allow_enrollment(username)
        payload.update(extra)
        kwargs = {"REMOTE_ADDR": ip} if ip else {}
        return self.client.post(path, payload, format="json", **kwargs)

    def test_backed_off_setup_refuses_correct_password_cross_ip(self):
        officer = self.make_staff("officer", password=PASSWORD)
        other = self.make_staff("other-officer", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("officer", ip="1.1.1.1").status_code, 401)
        blocked = self.enroll(self.SETUP, "officer", ip="2.2.2.2")
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertEqual(blocked.data["code"], "throttled")
        self.assertIn("60 seconds", blocked.data["error"])
        self.assertNotIn("secret", blocked.data)
        self.assertFalse(TOTPDevice.objects.filter(user=officer).exists())
        unaffected = self.enroll(self.SETUP, "other-officer", ip="2.2.2.2")
        self.assertEqual(unaffected.status_code, 200, unaffected.data)
        self.assertIn("secret", unaffected.data)
        self.assertTrue(TOTPDevice.objects.filter(user=other).exists())

    def test_backed_off_confirm_refuses_correct_password(self):
        officer = self.make_staff("officer", password=PASSWORD)
        setup = self.enroll(self.SETUP, "officer")
        self.assertEqual(setup.status_code, 200, setup.data)
        for _ in range(4):
            self.assertEqual(self.login("officer").status_code, 401)
        code = totp.hotp(setup.data["secret"], totp.now() // totp.STEP)
        blocked = self.enroll(self.CONFIRM, "officer", code=code)
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertEqual(blocked.data["code"], "throttled")
        self.assertNotIn("secret", blocked.data)
        self.assertFalse(TOTPDevice.objects.get(user=officer).enabled)

    def test_wrong_enrollment_password_counts_toward_the_bucket(self):
        officer = self.make_staff("officer", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(
                self.enroll(self.SETUP, "officer", "wrong-password").status_code, 401
            )
        blocked = self.enroll(self.SETUP, "officer")
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertFalse(TOTPDevice.objects.filter(user=officer).exists())

    def test_blocked_enrollment_attempt_neither_counts_nor_extends(self):
        self.make_staff("officer", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("officer").status_code, 401)
        self.clock[0] = 1030.0
        blocked = self.enroll(self.SETUP, "officer")
        self.assertEqual(blocked.status_code, 429, blocked.data)
        self.assertIn("30 seconds", blocked.data["error"])
        self.clock[0] = 1059.2
        last_second = self.enroll(self.SETUP, "officer")
        self.assertEqual(last_second.status_code, 429, last_second.data)
        self.assertIn("in 1 second.", last_second.data["error"])
        self.clock[0] = 1060.0
        self.assertEqual(self.enroll(self.SETUP, "officer").status_code, 200)

    def test_successful_enrollment_does_not_clear_the_bucket(self):
        # Password-only proof is not a full login: the bucket survives a
        # successful setup, so one more failure still crosses the threshold.
        self.make_staff("officer", password=PASSWORD)
        for _ in range(3):
            self.assertEqual(self.login("officer").status_code, 401)
        self.assertEqual(self.enroll(self.SETUP, "officer").status_code, 200)
        self.assertEqual(
            self.enroll(self.SETUP, "officer", "wrong-password").status_code, 401
        )
        self.assertEqual(self.enroll(self.SETUP, "officer").status_code, 429)

    def test_enrollment_refusals_are_byte_equal_for_ghost_and_officer(self):
        self.make_staff("officer", password=PASSWORD)
        officer_first = self.enroll(self.SETUP, "officer", "wrong-password")
        ghost_first = self.enroll(self.SETUP, "ghost", "wrong-password")
        self.assertEqual(officer_first.status_code, 401)
        self.assertEqual(ghost_first.status_code, 401)
        self.assertEqual(ghost_first.content, officer_first.content)
        for _ in range(3):
            self.assertEqual(
                self.enroll(self.SETUP, "officer", "wrong-password").status_code, 401
            )
            self.assertEqual(
                self.enroll(self.SETUP, "ghost", "wrong-password").status_code, 401
            )
        officer_blocked = self.enroll(self.SETUP, "officer")
        ghost_blocked = self.enroll(self.SETUP, "ghost", "wrong-password")
        self.assertEqual(officer_blocked.status_code, 429, officer_blocked.data)
        self.assertEqual(ghost_blocked.status_code, 429, ghost_blocked.data)
        self.assertEqual(ghost_blocked.content, officer_blocked.content)

    def test_whitespace_padded_enrollment_failures_share_the_bucket(self):
        self.make_staff("officer", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(
                self.enroll(self.SETUP, "  officer  ", "wrong-password").status_code,
                401,
            )
        self.assertEqual(self.enroll(self.SETUP, "officer").status_code, 429)


class EnrollmentGateBackoffTests(BackoffCase):
    # PR191-delta2: the post-password enrollment gate is not a failed login.
    SETUP = "/api/v1/account/mfa/setup/"
    STOREFRONT = "/api/v1/account/storefront/login/"

    def history(self, username):
        return cache.get(self.backoff.cache_key(username), [])

    def setup_officer(self):
        return self.client.post(
            self.SETUP,
            {
                "username": "officer",
                "password": PASSWORD,
                "enrollment_token": allow_enrollment("officer"),
            },
            format="json",
        )

    def test_enrollment_refusal_after_five_wrong_passwords_does_not_count(self):
        self.make_staff("officer", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("officer").status_code, 401)
        self.clock[0] = 1060.0
        self.assertEqual(self.login("officer").status_code, 401)
        self.assertEqual(len(self.history("officer")), 5)
        self.clock[0] = 1180.0
        refused = self.login("officer", PASSWORD)
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertEqual(len(self.history("officer")), 5)
        setup = self.setup_officer()
        self.assertEqual(setup.status_code, 200, setup.data)
        self.assertIn("secret", setup.data)

    def test_repeated_enrollment_refusals_never_trigger_backoff(self):
        self.make_staff("officer", password=PASSWORD)
        for _ in range(6):
            self.assertEqual(self.login("officer", PASSWORD).status_code, 400)
        self.assertEqual(self.history("officer"), [])
        setup = self.setup_officer()
        self.assertEqual(setup.status_code, 200, setup.data)
        self.assertIn("secret", setup.data)

    def test_storefront_privileged_refusal_still_counts(self):
        # Sabotage pin: exempting every refusal would break this count.
        self.make_staff("officer", password=PASSWORD)
        for _ in range(4):
            response = self.login("officer", PASSWORD, path=self.STOREFRONT)
            self.assertEqual(response.status_code, 403, response.data)
        blocked = self.login("officer", PASSWORD, path=self.STOREFRONT)
        self.assertEqual(blocked.status_code, 429, blocked.data)

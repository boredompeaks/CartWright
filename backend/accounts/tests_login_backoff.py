"""Per-account login backoff (#61 partial): literal oracles, frozen clock.

Threshold 3 / base 60s / cap 150s / window 900s throughout, so every
expected delay below is a hand-written literal, never derived from the
code under test.
"""

from unittest import mock

from django.core.cache import cache
from django.core.cache import cache as default_cache
from django.test import SimpleTestCase, override_settings
from rest_framework.throttling import ScopedRateThrottle

from accounts.login_backoff import AccountLoginBackoff, submitted_username
from common.models import AuditEvent
from common.testing import ApiTestCase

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

    def login(self, username, password="wrong-password", ip=None, path=None):
        kwargs = {"REMOTE_ADDR": ip} if ip else {}
        return self.client.post(
            path or "/api/accounts/login/",
            {"username": username, "password": password},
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
            "alice", PASSWORD, path="/api/accounts/storefront/login/"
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
        self.make_staff("officer", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("officer", PASSWORD).status_code, 400)
        self.assertEqual(self.login("officer", PASSWORD).status_code, 429)

    def test_whitespace_padded_username_shares_the_bucket(self):
        self.make_user("alice", password=PASSWORD)
        for _ in range(4):
            self.assertEqual(self.login("  alice  ").status_code, 401)
        self.assertEqual(self.login("alice", PASSWORD).status_code, 429)

    def test_malformed_logins_are_never_account_bucketed(self):
        for _ in range(5):
            response = self.client.post("/api/accounts/login/", {}, format="json")
            self.assertEqual(response.status_code, 400, response.data)
            response = self.login("")
            self.assertEqual(response.status_code, 400, response.data)

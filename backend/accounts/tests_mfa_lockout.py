"""Wrong MFA codes are limited per account, at every door that takes one."""

import threading
from datetime import UTC, datetime, timedelta
from unittest import mock

from django.db import connection, transaction
from django.test import RequestFactory, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.admin import MFAAdminAuthenticationForm
from accounts.models import TOTPDevice
from common import totp
from common.models import AuditEvent
from common.testing import TEST_TOTP_SECRET, ApiTestCase, allow_enrollment

PASSWORD = "S3cure-Passphrase!"
CODE_TIME = 1_000_000_010
WRONG = "000000"
LOCKED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def right_code():
    return totp.totp(TEST_TOTP_SECRET, CODE_TIME)


class LockoutCase(ApiTestCase):
    def setUp(self):
        self.user = self.make_staff()
        clock = mock.patch.object(totp, "now", return_value=CODE_TIME)
        clock.start()
        self.addCleanup(clock.stop)

    def enroll(self, active=True):
        return TOTPDevice.objects.create(
            user=self.user,
            secret=TEST_TOTP_SECRET,
            enabled=active,
            confirmed_at=timezone.now() if active else None,
        )

    def post(self, path, body):
        self._pre_setup_caches()
        return self.client.post(f"/api/v1/account/{path}/", body, format="json")

    def _pre_setup_caches(self):
        # The per-IP and per-worker limits are not under test here.
        from django.core.cache import cache

        cache.clear()

    def assert_limited(self, attempt):
        """``attempt(code)`` returns whether the door accepted the code."""
        with mock.patch.object(timezone, "now", return_value=LOCKED_AT):
            for _ in range(5):
                self.assertFalse(attempt(WRONG))
            self.assertFalse(attempt(right_code()))
        device = TOTPDevice.objects.get(user=self.user)
        self.assertEqual(device.locked_until, LOCKED_AT + timedelta(minutes=15))
        self.assertIsNone(device.last_used_counter)
        event = AuditEvent.objects.get(event_type="auth.mfa_locked")
        self.assertEqual((event.actor, event.detail), (self.user, {}))
        almost = LOCKED_AT + timedelta(minutes=14, seconds=59)
        with mock.patch.object(timezone, "now", return_value=almost):
            self.assertFalse(attempt(right_code()))
        later = LOCKED_AT + timedelta(minutes=15)
        with mock.patch.object(timezone, "now", return_value=later):
            self.assertTrue(attempt(right_code()))
        device.refresh_from_db()
        self.assertEqual((device.failed_attempts, device.locked_until), (0, None))


class EntryPointTests(LockoutCase):
    def api_attempt(self, path, field="code", body=None):
        def attempt(code):
            res = self.post(path, {**(body or {}), field: code})
            return res.status_code == 200

        return attempt

    def credentials(self):
        return {
            "username": self.user.username,
            "password": PASSWORD,
            "enrollment_token": allow_enrollment(self.user.username),
        }

    def admin_attempt(self, code, password=PASSWORD):
        self._pre_setup_caches()
        return MFAAdminAuthenticationForm(
            request=RequestFactory().post("/admin/login/"),
            data={"username": "staff", "password": password, "totp": code},
        ).is_valid()

    def test_staff_login(self):
        self.enroll()
        self.assert_limited(self.api_attempt("login", "totp", self.credentials()))

    def test_admin_login(self):
        self.enroll()
        self.assert_limited(self.admin_attempt)

    def test_disable(self):
        self.enroll()
        self.client.force_authenticate(self.user)
        self.assert_limited(self.api_attempt("mfa/disable"))

    def test_trust(self):
        self.enroll()
        self.client.force_authenticate(self.user)
        self.assert_limited(self.api_attempt("mfa/trust"))

    def test_re_enrollment(self):
        self.enroll()
        self.client.force_authenticate(self.user)
        # A successful setup rotates the secret and clears nothing by itself.
        self.assert_limited(self.api_attempt("mfa/setup"))

    def test_confirm(self):
        self.enroll(active=False)
        self.assert_limited(self.api_attempt("mfa/confirm", body=self.credentials()))

    def test_confirm_does_not_enable_a_secret_rotated_after_the_code_matched(self):
        self.enroll(active=False)
        real_consume = TOTPDevice.consume_code

        def rotate_after(device, code):
            counter = real_consume(device, code)
            TOTPDevice.objects.filter(pk=device.pk).update(
                secret=totp.generate_secret()
            )
            return counter

        with mock.patch.object(TOTPDevice, "consume_code", rotate_after):
            res = self.post("mfa/confirm", {**self.credentials(), "code": right_code()})
        self.assertEqual(res.status_code, 400, res.data)
        self.assertFalse(TOTPDevice.objects.get().enabled)

    def test_a_new_setup_does_not_lift_the_lock(self):
        self.enroll(active=False)
        for _ in range(5):
            self.post("mfa/confirm", {**self.credentials(), "code": WRONG})
        res = self.post("mfa/setup", self.credentials())
        self.assertEqual(res.status_code, 200, res.data)
        code = totp.totp(res.data["secret"], CODE_TIME)
        res = self.post("mfa/confirm", {**self.credentials(), "code": code})
        self.assertEqual(res.status_code, 400, res.data)

    def test_locked_answer_is_the_same_for_right_and_wrong(self):
        self.enroll()
        body = self.credentials()
        for _ in range(5):
            self.post("login", {**body, "totp": WRONG})
        wrong = self.post("login", {**body, "totp": WRONG})
        right = self.post("login", {**body, "totp": right_code()})
        self.assertEqual((right.status_code, right.data), (400, wrong.data))

    def test_success_clears_the_count(self):
        device = self.enroll()
        for _ in range(4):
            self.assertIsNone(device.consume_code(WRONG))
        self.assertIsNotNone(device.consume_code(right_code()))
        for _ in range(4):
            self.assertIsNone(device.consume_code(WRONG))
        device.refresh_from_db()
        self.assertEqual((device.failed_attempts, device.locked_until), (4, None))

    def test_missing_code_is_not_counted(self):
        device = self.enroll()
        self.assertIsNone(device.consume_code(None))
        self.assertIsNone(device.consume_code(""))
        device.refresh_from_db()
        self.assertEqual(device.failed_attempts, 0)

    def test_stale_secret_is_refused_and_not_counted(self):
        stale = self.enroll()
        fresh = TOTPDevice.objects.get(pk=stale.pk)
        fresh.secret = totp.generate_secret()
        fresh.save(update_fields=["secret"])
        self.assertIsNone(stale.consume_code(right_code()))
        fresh.refresh_from_db()
        self.assertEqual((fresh.failed_attempts, fresh.last_used_counter), (0, None))

    def test_a_stranger_without_the_password_cannot_count(self):
        self.enroll()
        wrong_password = {
            "username": "staff",
            "password": PASSWORD + "-wrong",
            "code": WRONG,
        }
        for _ in range(6):
            self.post("login", {**wrong_password, "totp": WRONG})
            self.post("mfa/setup", wrong_password)
            self.post("mfa/confirm", wrong_password)
            self.post("mfa/disable", {"code": WRONG})
            self.post("mfa/trust", {"code": WRONG})
            self.post("mfa/setup", {"code": WRONG})
            self.assertFalse(self.admin_attempt(WRONG, password=PASSWORD + "-wrong"))
        # The right password with a device active: the bootstrap stays closed.
        for path in ("mfa/setup", "mfa/confirm"):
            res = self.post(path, {**self.credentials(), "code": WRONG})
            self.assertEqual(res.status_code, 403)
        self.assertEqual(TOTPDevice.objects.get(user=self.user).failed_attempts, 0)

    def test_customer_without_mfa_is_unaffected(self):
        self.make_user()
        body = {"username": "buyer", "password": PASSWORD, "totp": WRONG}
        for _ in range(6):
            self.assertEqual(self.post("login", body).status_code, 200)
        self.assertFalse(TOTPDevice.objects.exists())


@skipUnlessDBFeature("has_select_for_update")
class ConcurrencyTests(TransactionTestCase):
    def setUp(self):
        clock = mock.patch.object(totp, "now", return_value=CODE_TIME)
        clock.start()
        self.addCleanup(clock.stop)
        user = ApiTestCase.make_staff(self)
        self.pk = TOTPDevice.objects.create(
            user=user,
            secret=TEST_TOTP_SECRET,
            enabled=True,
            confirmed_at=timezone.now(),
        ).pk

    def device(self):
        return TOTPDevice.objects.get(pk=self.pk)

    def run_parallel(self, codes):
        devices = [self.device() for _ in codes]
        barrier = threading.Barrier(len(codes))
        results = []

        def attempt(device, code):
            try:
                barrier.wait(timeout=10)
                results.append(device.consume_code(code))
            finally:
                connection.close()

        threads = [
            threading.Thread(target=attempt, args=pair)
            for pair in zip(devices, codes, strict=True)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(results, [None] * len(codes))

    def test_a_device_erased_since_it_was_read_is_refused(self):
        device = self.device()
        TOTPDevice.objects.all().delete()
        self.assertIsNone(device.consume_code(right_code()))

    def test_parallel_wrong_codes_each_count(self):
        self.run_parallel([WRONG] * 4)
        self.assertEqual(self.device().failed_attempts, 4)

    def test_parallel_burst_locks_once(self):
        self.run_parallel([WRONG] * 8)
        self.assertIsNotNone(self.device().locked_until)
        self.assertEqual(
            AuditEvent.objects.filter(event_type="auth.mfa_locked").count(), 1
        )

    def test_right_code_checked_before_the_lock_landed_is_refused(self):
        for _ in range(4):
            self.device().consume_code(WRONG)
        real_verify = totp.verify_code

        def lock_in_between(secret, code, **kwargs):
            counter = real_verify(secret, code, **kwargs)
            if code == right_code():
                self.run_parallel([WRONG])
            return counter

        device = self.device()
        with mock.patch.object(totp, "verify_code", lock_in_between):
            self.assertIsNone(device.consume_code(right_code()))
        self.assertIsNone(self.device().last_used_counter)

    def test_the_user_row_is_locked_before_the_device(self):
        device = self.device()
        with CaptureQueriesContext(connection) as queries:
            device.consume_code(WRONG)
        locks = [q["sql"] for q in queries if " FOR " in q["sql"]]
        self.assertEqual(
            [sql.split(' FROM "')[1].split('"')[0] for sql in locks],
            ["auth_user", "accounts_totpdevice"],
        )

    def test_cannot_run_inside_a_transaction_that_could_roll_back(self):
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.device().consume_code(WRONG)

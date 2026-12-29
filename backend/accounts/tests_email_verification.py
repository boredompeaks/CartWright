"""Email links apply only to accounts awaiting their first verification."""

import threading
import time
import unittest
from importlib import import_module
from unittest import mock

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.db import connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from accounts.models import Address, WishlistItem
from accounts.serializers import RegisterSerializer
from accounts.services import erase_account
from accounts.tokens import (
    email_verification_token_generator,
    password_reset_token_generator,
)
from accounts.verification import activate_by_link
from common.models import AuditEvent
from common.testing import ApiTestCase
from orders.models import Order
from products.models import Product

PASSWORD = "S3cure-Passphrase!"
VERIFY = "/api/v1/account/verify-email/"
RESEND = "/api/v1/account/resend-verification/"


def sign_up(username):
    serializer = RegisterSerializer(
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": PASSWORD,
        }
    )
    serializer.is_valid(raise_exception=True)
    user = serializer.save()
    AuditEvent.record(AuditEvent.EventType.AUTH_REGISTERED, actor=user)
    return user


def link(user, generator=email_verification_token_generator):
    user = User.objects.get(pk=user.pk)
    return {
        "uid": urlsafe_base64_encode(force_bytes(user.pk)),
        "token": generator.make_token(user),
    }


def set_active(user, value):
    account = User.objects.get(pk=user.pk)
    account.is_active = value
    account.save()


def is_active(user):
    return User.objects.get(pk=user.pk).is_active


def blocked_on_a_lock(thread):
    with connection.cursor() as cursor:
        while thread.is_alive():
            cursor.execute("SELECT 1 FROM pg_locks WHERE NOT granted")
            if cursor.fetchone():
                return True
            time.sleep(0.01)
    return False


@tag("accounts")
class EmailLinkEligibilityTests(ApiTestCase):
    def assert_not_eligible(self, user, sent_earlier=None):
        unknown = self.client.post(RESEND, {"email": "ghost@example.com"}, "json")
        mail.outbox.clear()
        resent = self.client.post(RESEND, {"email": user.email}, "json")
        self.assertEqual(
            (resent.status_code, resent.data), (unknown.status_code, unknown.data)
        )
        self.assertEqual(mail.outbox, [])

        bad = self.client.post(VERIFY, {"uid": "x", "token": "y"}, "json")
        for payload in filter(None, (sent_earlier, link(user))):
            res = self.client.post(VERIFY, payload, "json")
            self.assertEqual(res.status_code, 400, res.data)
            self.assertEqual(res.data["error"], bad.data["error"])
        self.assertFalse(is_active(user))

    def verified(self, username):
        user = sign_up(username)
        sent = link(user)
        self.assertEqual(self.client.post(VERIFY, sent, "json").status_code, 200)
        return user, sent

    def test_verified_account_gets_no_further_activation(self):
        user, sent = self.verified("customer")
        set_active(user, False)
        self.assert_not_eligible(user, sent)

    def test_staff_account_is_not_eligible(self):
        user = sign_up("staffer")
        User.objects.filter(pk=user.pk).update(is_staff=True)
        self.assert_not_eligible(user)

    def test_superuser_account_is_not_eligible(self):
        user = sign_up("trustee")
        User.objects.filter(pk=user.pk).update(is_superuser=True)
        self.assert_not_eligible(user)

    def test_account_with_a_role_is_not_eligible(self):
        user = sign_up("roleholder")
        user.groups.add(Group.objects.create(name="any-role"))
        self.assert_not_eligible(user)

    def test_saving_an_unverified_account_keeps_it_eligible(self):
        user = sign_up("edited")
        set_active(user, False)
        res = self.client.post(VERIFY, link(user), "json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(is_active(user))

    def test_bad_token_takes_no_row_lock(self):
        user = sign_up("guessed")
        with self.assertNumQueries(0):
            self.assertFalse(activate_by_link(user, "bad-token"))

    def test_token_is_checked_again_against_the_locked_row(self):
        stale = User.objects.get(pk=sign_up("changed").pk)
        token = email_verification_token_generator.make_token(stale)
        User.objects.filter(pk=stale.pk).update(email="new@example.com")
        self.assertFalse(activate_by_link(stale, token))
        self.assertFalse(is_active(stale))

    def test_bulk_activation_ends_eligibility(self):
        user = sign_up("bulk")
        sent = link(user)
        User.objects.filter(pk=user.pk).update(is_active=True)
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.assert_not_eligible(user, sent)

    def test_account_without_a_sign_up_is_not_eligible(self):
        self.assert_not_eligible(self.make_user("held", is_active=False))

    def test_erasure_ends_eligibility(self):
        user = sign_up("erasable")
        erase_account(user)
        user.refresh_from_db()
        self.assert_not_eligible(user)

    def test_staff_admin_form_reactivates(self):
        user, _ = self.verified("returning")
        set_active(user, False)
        root = User.objects.create_superuser("root", "root@example.com", PASSWORD)
        self.client.force_login(root)
        account = User.objects.get(pk=user.pk)
        joined = account.date_joined
        res = self.client.post(
            reverse("admin:auth_user_change", args=[user.pk]),
            {
                "username": account.username,
                "email": account.email,
                "is_active": "on",
                "date_joined_0": joined.strftime("%Y-%m-%d"),
                "date_joined_1": joined.strftime("%H:%M:%S"),
                "orders-TOTAL_FORMS": "0",
                "orders-INITIAL_FORMS": "0",
            },
        )
        self.assertEqual(res.status_code, 302)
        self.assertTrue(is_active(user))

    def test_reset_link_requires_an_active_account(self):
        user, _ = self.verified("resetter")
        sent = link(user, password_reset_token_generator)
        set_active(user, False)
        res = self.client.post(
            "/api/v1/account/password-reset/confirm/",
            {**sent, "password": "An0ther-Passphrase!"},
            "json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertTrue(User.objects.get(pk=user.pk).check_password(PASSWORD))

    def test_session_and_tokens_require_an_active_account(self):
        user, _ = self.verified("signedin")
        login = self.client.post(
            "/api/v1/account/storefront/login/",
            {"username": "signedin", "password": PASSWORD},
            "json",
        )
        access = login.data["access"]
        set_active(user, False)
        refresh = self.client.post("/api/v1/account/token/refresh/", {}, "json")
        self.assertEqual(refresh.status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(self.client.get("/api/v1/account/addresses/").status_code, 401)
        self.client.credentials()
        self.client.force_login(User.objects.get(pk=user.pk))
        self.assertIn(
            self.client.get("/api/v1/account/addresses/").status_code, (401, 403)
        )


@tag("accounts")
@unittest.skipUnless(connection.vendor == "postgresql", "needs real row locks")
class VerificationRowLockTests(TransactionTestCase):
    def test_link_waits_for_an_account_update_in_progress(self):
        user = User.objects.get(pk=sign_up("racer").pk)
        token = link(user)["token"]
        outcome = []

        def verify():
            try:
                outcome.append(activate_by_link(user, token))
            finally:
                connections.close_all()

        thread = threading.Thread(target=verify)
        with transaction.atomic():
            set_active(user, True)
            set_active(user, False)
            thread.start()
            # Commit as soon as the thread blocks, well inside lock_timeout.
            self.assertTrue(blocked_on_a_lock(thread), "verification did not wait")
        thread.join(timeout=10)
        self.assertEqual(outcome, [False])
        self.assertFalse(is_active(user))


@tag("migrations")
class PendingVerificationBackfillTests(TransactionTestCase):
    @mock.patch.object(
        import_module("accounts.migrations.0008_backfill_pending_verification"),
        "CHUNK",
        2,
    )
    def test_marks_only_accounts_awaiting_verification(self):
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([("accounts", "0006_totpdevice_failed_attempts")])

            def account(name, events=("auth.registered",), **fields):
                user = User.objects.create_user(
                    name,
                    f"{name}@example.com",
                    PASSWORD,
                    **{"is_active": False} | fields,
                )
                for event in events:
                    AuditEvent.record(event, actor=user)
                return user

            account("unverified")
            account("guessed", ("auth.registered", "auth.login_failed"))
            account("no_history", ())
            account("verified", ("auth.registered", "auth.email_verified"))
            account("logged_in", ("auth.registered", "auth.login"))
            account("staff", is_staff=True)
            account("role").groups.add(Group.objects.create(name="any-role"))
            account("active", is_active=True)
            account("superuser", is_superuser=True)
            account("seen", last_login=timezone.now())
            # No save(): live signal handlers expect the schema at head.
            User.objects.filter(pk=account("erased").pk).update(
                password=make_password(None)
            )
            account("permitted").user_permissions.add(Permission.objects.first())
            Address.objects.create(
                user=account("has_address"),
                line1="1 Rose St",
                city="Pune",
                postal_code="411001",
                country="India",
            )
            WishlistItem.objects.create(
                user=account("has_wishlist"),
                product=Product.objects.create(
                    name="Rose", price=1, size=50, stock=1, category="Floral"
                ),
            )
            Order.objects.create(user=account("has_order"), total_amount=1)
            OutstandingToken.objects.create(
                user=account("has_token"),
                jti="jti",
                token="token",
                expires_at=timezone.now(),
            )
            LogEntry.objects.create(
                user=account("editor", (), is_active=True),
                content_type=ContentType.objects.get_for_model(User),
                object_id=str(account("staff_edited").pk),
                object_repr="staff_edited",
                action_flag=CHANGE,
            )
            account("latecomer")
        finally:
            MigrationExecutor(connection).migrate(leaves)

        self.assertEqual(
            set(
                User.objects.filter(
                    pending_email_verification__isnull=False
                ).values_list("username", flat=True)
            ),
            {"unverified", "guessed", "latecomer"},
        )

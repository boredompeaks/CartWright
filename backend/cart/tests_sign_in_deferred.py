"""Sign-in while the cart merge cannot run yet, on real PostgreSQL."""

import unittest

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import TOTPDevice
from cart.models import Cart, CartItem, PendingMerge
from cart.services import complete_pending_merges
from cart.tests_cart_claims import CART_URL, LOGIN_URL, PASSWORD, SECRET, CartHelpers
from cart.tests_write_races import _settle, _spawn
from common import totp
from products.models import Product


@tag("cart")
@override_settings(ADMISSION_ENABLED=False, RAZORPAY_WEBHOOK_SECRET=SECRET)
@unittest.skipUnless(connection.vendor == "postgresql", "real row locks")
class DeferredMergeTests(CartHelpers):
    def _while_held(self, rows, call):
        """Run ``call`` to completion while another transaction holds ``rows``."""
        outcome = {}
        with override_settings(CART_LOCK_WAIT_MS=20), transaction.atomic():
            list(rows.select_for_update())
            thread = _spawn("call", call, outcome)
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive(), outcome)
        return outcome["call"]

    def _post(self, client, url, body):
        def call():
            response = client.post(url, body, format="json")
            return response.status_code, response.data

        return call

    def _login(self, client, user, url=LOGIN_URL, **extra):
        return self._post(
            client, url, {"username": user.username, "password": PASSWORD, **extra}
        )

    def _cart(self, client):
        response = client.get(CART_URL)
        self.assertEqual(response.status_code, 200)
        return sorted(
            (line["variant"], line["quantity"]) for line in response.data["items"]
        )

    def _rose(self):
        return Product.objects.filter(pk=self.rose.pk)

    def test_each_door_signs_in_and_the_merge_completes_on_the_next_read(self):
        doors = ("account/login/", "account/storefront/login/")
        for door in doors:
            for held in ("product", "line"):
                with self.subTest(door=door, held=held):
                    user, _, account = self._shopper((self.oud, self.b, 1))
                    guest, source = self._guest(self.rose, self.a, 2)
                    rows = (
                        self._rose()
                        if held == "product"
                        else CartItem.objects.filter(cart=account)
                        | CartItem.objects.filter(cart=source)
                    )

                    status, data = self._while_held(
                        rows, self._login(guest, user, f"/api/v1/{door}")
                    )

                    self.assertEqual(status, 200, data)
                    self.assertIn("access", data)
                    self.assertEqual(self._lines(source), [(self.a.id, 2)])
                    self.assertEqual(self._lines(account), [(self.b.id, 1)])
                    guest.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access']}")
                    merged = sorted([(self.a.id, 2), (self.b.id, 1)])
                    self.assertEqual(self._cart(guest), merged)
                    self.assertEqual(self._cart(guest), merged)
                    self.assertFalse(Cart.objects.filter(pk=source.pk).exists())
                    self.assertEqual(PendingMerge.objects.count(), 0)

    def test_an_mfa_code_is_not_spent_on_a_failed_sign_in(self):
        admin = User.objects.create_superuser("root", "root@example.com", PASSWORD)
        secret = totp.generate_secret()
        TOTPDevice.objects.create(
            user=admin, secret=secret, enabled=True, confirmed_at=timezone.now()
        )
        guest, source = self._guest(self.rose, self.a, 2)
        code = totp.totp(secret, totp.now())

        status, data = self._while_held(
            self._rose(), self._login(guest, admin, totp=code)
        )

        self.assertEqual(status, 200, data)
        self.assertIn("access", data)
        complete_pending_merges(admin)
        self.assertEqual(self._lines(Cart.objects.get(user=admin)), [(self.a.id, 2)])

    def test_registration_keeps_the_guest_cart_for_the_new_account(self):
        guest, source = self._guest(self.rose, self.a, 2)
        body = {
            "username": "newcomer",
            "email": "newcomer@example.com",
            "password": PASSWORD,
            "password2": PASSWORD,
        }

        status, data = self._while_held(
            Cart.objects.filter(pk=source.pk),
            self._post(guest, "/api/v1/account/register/", body),
        )

        self.assertEqual(status, 201, data)
        user = User.objects.get(username="newcomer")
        complete_pending_merges(user)
        self.assertEqual(Cart.objects.get(user=user).pk, source.pk)
        self.assertEqual(self._lines(source), [(self.a.id, 2)])

    def test_the_next_account_in_that_browser_receives_nothing(self):
        first, _, account = self._shopper()
        second, _, other = self._shopper()
        guest, source = self._guest(self.rose, self.a, 2)
        self._while_held(self._rose(), self._login(guest, first))
        guest.credentials()

        self.assertEqual(self._cart(guest), [])
        self._sign_in(guest, second)
        self.assertEqual(self._cart(guest), [])
        self.assertEqual(self._lines(other), [])

        elsewhere = APIClient()
        self._sign_in(elsewhere, first)
        self.assertEqual(self._lines(account), [(self.a.id, 2)])

    def test_concurrent_completions_move_the_units_once(self):
        user, _, account = self._shopper((self.rose, self.a, 1))
        guest, source = self._guest(self.rose, self.a, 2)
        self._while_held(self._rose(), self._login(guest, user))
        outcome, pids = {}, []

        with override_settings(CART_LOCK_WAIT_MS=20000):
            with transaction.atomic():
                list(self._rose().select_for_update())
                first = _spawn(
                    "first", lambda: complete_pending_merges(user), outcome, pids
                )
                _settle(first, pids)
                second_pids = []
                second = _spawn(
                    "second",
                    lambda: complete_pending_merges(user),
                    outcome,
                    second_pids,
                )
                # pg_stat_activity is frozen per transaction once read.
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_stat_clear_snapshot()")
                _settle(second, second_pids)
            first.join(timeout=30)
            second.join(timeout=30)

        self.assertEqual(outcome, {"first": True, "second": True})
        self.assertEqual(self._lines(account), [(self.a.id, 3)])

    def test_a_guest_order_paid_before_the_merge_takes_its_units(self):
        user, _, account = self._shopper((self.rose, self.a, 1))
        guest, source = self._guest(self.rose, self.a, 2)
        order, _ = self._checkout(guest, guest_email="g@example.com")
        self._while_held(self._rose(), self._login(guest, user))

        self._webhook(order)()
        complete_pending_merges(user)

        self.assertEqual(self._lines(account), [(self.a.id, 1)])

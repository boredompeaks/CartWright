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
from cart.tests_sale_cleanup import CHECKOUT_URL
from cart.tests_write_races import _settle, _spawn, paused_at_sql
from common import totp
from products.models import Product

REGISTER_URL = "/api/v1/account/register/"
COUPON_URL = f"{CART_URL}coupon/"
RESERVE = r'^INSERT INTO "cart_pendingmerge"'
GUEST_ORDER = {
    "full_name": "Sale Buyer",
    "phone": "9876543210",
    "address": "12 Rose Lane",
    "city": "Mumbai",
    "state": "Maharashtra",
    "pincode": "400001",
    "guest_email": "g@example.com",
}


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

    def _post_status(self, client, url, body, headers):
        return lambda: client.post(url, body, format="json", **headers).status_code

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

    def _booted_guest(self):
        """A storefront visitor: the boot GET issues ``cart_guest`` first."""
        client = APIClient()
        client.get(CART_URL)
        self._add(client, self.rose, self.a, 2)
        source = Cart.objects.get(session_id=client.session.session_key)
        self.assertIn(source.session_id, client.cookies["cart_guest"].value)
        return client, source

    def _as_key(self, key):
        """Another request still presenting the guest session ``key``."""
        client = APIClient()
        client.cookies["sessionid"] = key
        return client

    def _lose_the_session(self, how, client, source):
        """Sign in without the merge; return the account that now owns it."""
        if how == "cookie_lost":
            user, _, _ = self._shopper()
            status, data = self._while_held(self._rose(), self._login(client, user))
            self.assertEqual(status, 200, data)
            del client.cookies["sessionid"]
            return user
        body = {
            "username": "unmailed",
            "email": "unmailed@example.com",
            "password": PASSWORD,
            "password2": PASSWORD,
        }
        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
            EMAIL_HOST="127.0.0.1",
            EMAIL_PORT=1,
        ):
            status, data = self._while_held(
                Cart.objects.filter(pk=source.pk),
                self._post(client, REGISTER_URL, body),
            )
        self.assertEqual(status, 503, data)
        self.assertEqual(client.cookies["sessionid"].value, source.session_id)
        return User.objects.get(username="unmailed")

    def test_a_reserved_cart_never_reaches_another_visitor(self):
        for how in ("cookie_lost", "smtp_503"):
            with self.subTest(how=how):
                guest, source = self._booted_guest()
                first = self._lose_the_session(how, guest, source)
                second, _, other = self._shopper()

                self.assertEqual(self._cart(guest), [])
                added = self._add(guest, self.oud, self.b, 1)
                self.assertNotEqual(added["id"], source.pk)
                self.assertNotEqual(guest.session.session_key, source.session_id)
                self._sign_in(guest, second)

                self.assertEqual(self._lines(other), [(self.b.id, 1)])
                self.assertEqual(self._lines(source), [(self.a.id, 2)])
                self.assertEqual(
                    PendingMerge.objects.get(cart_id=source.pk).user_id, first.pk
                )
                complete_pending_merges(first)
                self.assertEqual(
                    self._lines(Cart.objects.get(user=first)), [(self.a.id, 2)]
                )

    def test_a_stale_key_cannot_read_change_or_check_out_the_cart(self):
        user, _, _ = self._shopper()
        guest, source = self._guest(self.rose, self.a, 2)
        key = source.session_id
        line = source.items.get()
        self._while_held(self._rose(), self._login(guest, user))
        item = f"{CART_URL}{line.pk}/"

        self.assertEqual(self._cart(self._as_key(key)), [])
        for response in (
            self._as_key(key).patch(item, {"quantity": 5}, format="json"),
            self._as_key(key).delete(item),
            self._as_key(key).post(COUPON_URL, {"code": "X"}, format="json"),
            self._as_key(key).delete(COUPON_URL),
            self._as_key(key).post(
                CHECKOUT_URL, GUEST_ORDER, format="json", HTTP_IDEMPOTENCY_KEY="k1"
            ),
        ):
            self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(self._lines(source), [(self.a.id, 2)])

    def test_deleting_the_account_does_not_free_the_cart(self):
        user, _, _ = self._shopper()
        guest, source = self._guest(self.rose, self.a, 2)
        key = source.session_id
        self._while_held(self._rose(), self._login(guest, user))

        user.delete()

        self.assertEqual(self._cart(self._as_key(key)), [])
        self.assertEqual(self._lines(source), [(self.a.id, 2)])

    def _while_reserving(self, guest, source, user, call):
        """Run ``call`` while ``user``'s reservation is written, not committed."""
        outcome, pids = {}, []
        with paused_at_sql(RESERVE, after=True) as (reached, release):
            with override_settings(CART_LOCK_WAIT_MS=20), transaction.atomic():
                list(self._rose().select_for_update())
                first = _spawn("first", self._login(guest, user), outcome)
                self.assertTrue(reached.wait(timeout=20), outcome)
            with override_settings(CART_LOCK_WAIT_MS=20000):
                second = _spawn("second", call, outcome, pids)
                _settle(second, pids)
                release.set()
                first.join(timeout=30)
                second.join(timeout=30)
        self.assertEqual(outcome["first"][0], 200, outcome)
        self.assertEqual(
            list(PendingMerge.objects.values_list("cart_id", "user_id")),
            [(source.pk, user.pk)],
        )
        self.assertEqual(self._lines(source), [(self.a.id, 2)])
        return outcome["second"]

    def test_an_anonymous_write_during_a_reservation_is_refused(self):
        add = {"product_id": self.oud.id, "variant_id": self.b.id, "quantity": 1}
        writes = (
            (CART_URL, add, 404, {}),
            (CHECKOUT_URL, GUEST_ORDER, 400, {"HTTP_IDEMPOTENCY_KEY": "k2"}),
        )
        for url, body, expected, headers in writes:
            with self.subTest(url=url):
                PendingMerge.objects.all().delete()
                user, _, _ = self._shopper()
                guest, source = self._guest(self.rose, self.a, 2)
                other = self._as_key(source.session_id)

                write = self._post_status(other, url, body, headers)

                status = self._while_reserving(guest, source, user, write)

                self.assertEqual(status, expected)

    def test_another_sign_in_during_a_reservation_takes_nothing(self):
        user, _, _ = self._shopper()
        second, _, other = self._shopper()
        guest, source = self._guest(self.rose, self.a, 2)
        rival = self._as_key(source.session_id)

        status, _ = self._while_reserving(
            guest, source, user, self._login(rival, second)
        )

        self.assertEqual(status, 200)
        self.assertEqual(self._lines(other), [])

    def test_an_add_in_flight_neither_fails_nor_stalls_the_sign_in(self):
        user, _, _ = self._shopper()
        guest, source = self._guest(self.rose, self.a, 2)
        adder = self._as_key(source.session_id)
        body = {"product_id": self.oud.id, "variant_id": self.b.id, "quantity": 1}
        outcome = {}

        with paused_at_sql(r'^INSERT INTO "cart_cartitem"') as (reached, release):
            first = _spawn(
                "first",
                lambda: adder.post(CART_URL, body, format="json").status_code,
                outcome,
            )
            self.assertTrue(reached.wait(timeout=20), outcome)
            with override_settings(CART_LOCK_WAIT_MS=20):
                second = _spawn("second", self._login(guest, user), outcome)
                second.join(timeout=10)
                finished = not second.is_alive()
                release.set()
                first.join(timeout=30)
                second.join(timeout=30)

        self.assertTrue(finished, outcome)
        self.assertEqual((outcome["first"], outcome["second"][0]), (201, 200), outcome)
        self.assertEqual(PendingMerge.objects.get(cart_id=source.pk).user_id, user.pk)
        complete_pending_merges(user)
        self.assertEqual(
            self._lines(Cart.objects.get(user=user)),
            [(self.a.id, 2), (self.b.id, 1)],
        )

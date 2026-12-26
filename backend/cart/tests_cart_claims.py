"""Which units each order takes out of the cart, on real PostgreSQL."""

import unittest
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import OperationalError, connection, transaction
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart import services
from cart.models import Cart, CartClaim, CartItem, SaleCleanup
from cart.tests_sale_cleanup import (
    CART_URL,
    CHECKOUT_URL,
    PASSWORD,
    SECRET,
    SaleCleanupTests,
)
from cart.tests_write_races import _settle, _spawn, paused_at_sql
from common.roles import ROLE_ADMIN
from orders.models import Coupon, Order

LOGIN_URL = "/api/v1/account/login/"


class CartHelpers(TransactionTestCase):
    setUp = SaleCleanupTests.setUp
    _product = SaleCleanupTests._product
    _shopper = SaleCleanupTests._shopper
    _checkout = SaleCleanupTests._checkout
    _quantities = SaleCleanupTests._quantities
    _lines = SaleCleanupTests._lines
    _webhook = SaleCleanupTests._webhook
    _delivery = SaleCleanupTests._delivery

    def _guest(self, product, variant, quantity):
        client = APIClient()
        added = self._add(client, product, variant, quantity)
        return client, Cart.objects.get(pk=added["id"])

    def _add(self, client, product, variant, quantity):
        response = client.post(
            CART_URL,
            {"product_id": product.id, "variant_id": variant.id, "quantity": quantity},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def _sign_in(self, client, user):
        response = client.post(
            LOGIN_URL,
            {"username": user.username, "password": PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response

    def _patch(self, client, line, **body):
        response = client.patch(f"{CART_URL}{line.pk}/", body, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    @staticmethod
    def _delayed(capture):
        """Capture with the request's own cleanup lost, as under a held line."""
        with patch.object(services, "run_sale_cleanup", lambda job_id, **kwargs: None):
            return capture()


@override_settings(COD_ENABLED=True)
@tag("cart")
@override_settings(ADMISSION_ENABLED=False, RAZORPAY_WEBHOOK_SECRET=SECRET)
@unittest.skipUnless(connection.vendor == "postgresql", "real row locks")
class CartClaimTests(CartHelpers):
    def test_cleanup_locks_the_cart_a_merge_moved_its_lines_to(self):
        user, _, account = self._shopper((self.rose, self.a, 1))
        guest, _ = self._guest(self.rose, self.a, 2)
        order, _ = self._checkout(guest, guest_email="g@example.com")
        self._delayed(self._webhook(order))
        outcome, pids = {}, []
        login = paused_at_sql(r'^DELETE FROM "cart_cart"')
        write = paused_at_sql(r'^UPDATE "cart_cartitem"', name="second")

        with login as (merged, commit), write as (writing, finish):
            first = _spawn("first", lambda: self._sign_in(guest, user), outcome)
            self.assertTrue(merged.wait(timeout=20), outcome)
            second = _spawn("second", services.drain_sale_cleanups, outcome, pids)
            _settle(second, pids)
            commit.set()
            first.join(timeout=30)
            self.assertTrue(writing.wait(timeout=20), outcome)
            try:
                with self.assertRaises(OperationalError), transaction.atomic():
                    Cart.objects.select_for_update(nowait=True).get(pk=account.pk)
            finally:
                finish.set()
                second.join(timeout=30)

        self.assertEqual(self._lines(account), [(self.a.id, 1)])

    def test_a_legacy_line_retargeted_keeps_what_the_order_did_not_buy(self):
        for how in ("patch", "add", "sign_in"):
            with self.subTest(how=how):
                rose, a = self._product(f"Legacy {how}", f"LEG-{how}")
                user, client, account = self._shopper()
                line = CartItem.objects.create(cart=account, product=rose)
                order, _ = self._checkout(client)
                other = rose.variants.create(
                    name="Other", sku=f"OTH-{how}", price="10.00", stock=5
                )
                if how == "patch":
                    self._patch(client, line, quantity=1, variant_id=other.id)
                    kept = 1
                elif how == "add":
                    self._add(client, rose, other, 2)
                    kept = 3
                else:
                    guest, _ = self._guest(rose, other, 2)
                    self._sign_in(guest, user)
                    kept = 3

                self._webhook(order)()

                self.assertEqual(self._lines(account), [(other.id, kept)])

    def test_a_guest_cod_retry_with_changed_details_is_a_conflict(self):
        guest, _ = self._guest(self.rose, self.a, 1)
        body = {
            "full_name": "Sale Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
            "guest_email": "g@example.com",
            "payment_method": "cod",
        }

        def place(**changes):
            return guest.post(
                CHECKOUT_URL,
                {**body, **changes},
                format="json",
                HTTP_IDEMPOTENCY_KEY="cod-retry",
            )

        self.assertEqual(place().status_code, 201)
        self.assertEqual(place().status_code, 200)
        for changes in (
            {"address": "99 Other Road"},
            {"payment_method": "prepaid"},
            {"payment_method": "cheque"},
            {"payment_method": None},
            {"shipping_method": "nope"},
            {"coupon_code": "NOPE"},
        ):
            with self.subTest(changes=changes):
                response = place(**changes)
                self.assertEqual(response.status_code, 409, response.data)

    def test_a_guest_cod_retry_after_removing_the_coupon_is_a_conflict(self):
        coupon = Coupon.objects.create(
            code="CODCUT",
            discount_type="fixed",
            discount_value="1.00",
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        guest, cart = self._guest(self.rose, self.a, 1)
        Cart.objects.filter(pk=cart.pk).update(coupon=coupon)
        body = {
            "full_name": "Sale Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
            "guest_email": "g@example.com",
            "payment_method": "cod",
        }

        def place():
            return guest.post(
                CHECKOUT_URL, body, format="json", HTTP_IDEMPOTENCY_KEY="cod-cut"
            )

        self.assertEqual(place().status_code, 201)
        self.assertEqual(place().status_code, 200)
        guest.delete(f"{CART_URL}coupon/")

        self.assertEqual(place().status_code, 409)

    def test_a_job_for_a_missing_order_does_not_starve_later_jobs(self):
        SaleCleanup.objects.create(order_id=10**9)
        user, client, account = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)
        self._delayed(self._webhook(order))

        with self.assertLogs("cart.services", "WARNING") as logs:
            services.drain_sale_cleanups()

        self.assertIn(str(10**9), logs.output[0])
        self.assertEqual(SaleCleanup.objects.count(), 0)
        self.assertEqual(self._lines(account), [])

    def test_delayed_cleanup_follows_paid_units_merged_into_a_newer_line(self):
        user, _, account = self._shopper()
        guest, _ = self._guest(self.rose, self.a, 2)
        order, _ = self._checkout(guest, guest_email="g@example.com")
        self._delayed(self._webhook(order))
        CartItem.objects.create(cart=account, product=self.rose, variant=self.a)

        self._sign_in(guest, user)
        self.assertEqual(self._lines(account), [(self.a.id, 3)])
        services.drain_sale_cleanups()

        self.assertEqual(self._lines(account), [(self.a.id, 1)])

    def test_guest_units_removed_after_sign_in_are_not_taken_again(self):
        user, _, account = self._shopper((self.rose, self.a, 3))
        guest, _ = self._guest(self.rose, self.a, 2)
        order, _ = self._checkout(guest, guest_email="g@example.com")
        self._sign_in(guest, user)

        self._patch(guest, account.items.get(), quantity=3)
        self._webhook(order)()

        self.assertEqual(self._lines(account), [(self.a.id, 3)])

    def test_guest_units_partly_removed_take_only_what_is_left(self):
        user, _, account = self._shopper((self.rose, self.a, 3))
        guest, _ = self._guest(self.rose, self.a, 2)
        order, _ = self._checkout(guest, guest_email="g@example.com")
        self._sign_in(guest, user)

        self._patch(guest, account.items.get(), quantity=4)
        self._webhook(order)()

        self.assertEqual(self._lines(account), [(self.a.id, 3)])

    def test_account_and_guest_orders_on_one_merged_line_each_take_their_own(self):
        for first in (0, 1):
            with self.subTest(first=first):
                user, client, account = self._shopper((self.rose, self.a, 3))
                mine, _ = self._checkout(client)
                guest, _ = self._guest(self.rose, self.a, 2)
                theirs, _ = self._checkout(guest, guest_email="g@example.com")
                self._sign_in(guest, user)
                orders = [mine, theirs] if first == 0 else [theirs, mine]
                self._add(guest, self.rose, self.a, 4)

                self._webhook(orders[0])()
                self._webhook(orders[1])()

                self.assertEqual(self._lines(account), [(self.a.id, 4)])

    def test_units_removed_after_an_earlier_order_is_paid_come_off_the_rest(self):
        user, client, account = self._shopper((self.rose, self.a, 3))
        mine, _ = self._checkout(client)
        guest, _ = self._guest(self.rose, self.a, 2)
        theirs, _ = self._checkout(guest, guest_email="g@example.com")
        self._sign_in(guest, user)

        self._webhook(mine)()
        self._patch(guest, account.items.get(), quantity=1)
        self._webhook(theirs)()

        self.assertEqual(self._lines(account), [])

    def test_two_guest_orders_paid_by_webhook_alone(self):
        user, _, account = self._shopper()
        orders = []
        for product, variant in ((self.rose, self.a), (self.oud, self.b)):
            guest, _ = self._guest(product, variant, 2)
            orders.append(self._checkout(guest, guest_email="g@example.com")[0])
            self._sign_in(guest, user)

        for order in orders:
            self._webhook(order)()

        self.assertEqual(list(CartItem.objects.all()), [])

    def test_two_orders_of_the_same_units_take_them_once(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        first, _ = self._checkout(client)
        self._add(client, self.rose, self.a, 3)
        second, _ = self._checkout(client)

        self._webhook(first)()
        self._webhook(second)()

        self.assertEqual(self._lines(cart), [])
        self.assertEqual(CartClaim.objects.count(), 0)

    def test_a_removed_unit_added_again_stays(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)
        line = cart.items.get()

        self._patch(client, line, quantity=1)
        self._add(client, self.rose, self.a, 1)
        self._webhook(order)()

        self.assertEqual(self._lines(cart), [(self.a.id, 1)])

    def test_a_line_switched_to_another_variant_stays(self):
        other = self.rose.variants.create(
            name="Other", sku="SALE-A2", price=self.a.price, stock=50
        )
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)

        self._patch(client, cart.items.get(), quantity=2, variant_id=other.pk)
        self._webhook(order)()

        self.assertEqual(self._lines(cart), [(other.pk, 2)])

    def test_unrecorded_guest_order_takes_nothing_from_an_account_cart(self):
        user, _, account = self._shopper((self.rose, self.a, 3))
        guest, _ = self._guest(self.rose, self.a, 2)
        order, _ = self._checkout(guest, guest_email="g@example.com")
        CartClaim.objects.all().delete()
        self._sign_in(guest, user)

        self._webhook(order)()

        self.assertEqual(self._lines(account), [(self.a.id, 5)])

    def test_unrecorded_account_order_takes_only_lines_it_could_have_held(self):
        _, client, cart = self._shopper((self.rose, self.a, 2), (self.oud, self.b, 2))
        order, _ = self._checkout(client)
        CartClaim.objects.all().delete()
        cart.items.filter(product=self.oud).delete()
        self._add(client, self.oud, self.b, 1)

        self._webhook(order)()

        self.assertEqual(self._lines(cart), [(self.b.id, 1)])

    def test_cod_lines_leave_at_placement_and_later_adds_stay(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client, "cod")
        self.assertEqual(self._lines(cart), [])
        self._add(client, self.rose, self.a, 1)

        self.assertEqual(self._delivery(order)(), (200, "cod_collected"))

        self.assertEqual(self._lines(cart), [(self.a.id, 1)])
        self.assertEqual(SaleCleanup.objects.count(), 0)

    def test_cancelling_a_cod_order_does_not_refill_the_cart(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client, "cod")
        staff_user = User.objects.create_user("boss", password=PASSWORD, is_staff=True)
        staff_user.groups.add(Group.objects.get_or_create(name=ROLE_ADMIN)[0])
        staff = APIClient()
        staff.force_authenticate(staff_user)

        response = staff.post(f"/api/v1/admin/orders/{order.pk}/cancel/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self._lines(cart), [])

    def test_a_refused_cod_placement_leaves_the_cart(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        body = {
            "full_name": "Sale Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
            "payment_method": "cod",
        }
        with override_settings(COD_MAX_ORDER_TOTAL=1):
            response = client.post(CHECKOUT_URL, body, format="json")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self._lines(cart), [(self.a.id, 2)])

        # A refusal after the lines were already deleted in the transaction.
        self.a.stock = 1
        self.a.save(update_fields=["stock"])
        response = client.post(CHECKOUT_URL, body, format="json")

        self.assertGreaterEqual(response.status_code, 400, response.data)
        self.assertEqual(self._lines(cart), [(self.a.id, 2)])
        self.assertEqual(Order.objects.count(), 0)

    def test_cod_order_placed_before_claims_clears_its_lines_at_delivery(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        line = cart.items.get()
        order, _ = self._checkout(client, "cod")
        # As the previous release left it: lines in the cart and no record.
        CartClaim.objects.all().delete()
        line.save(force_insert=True)
        self._add(client, self.oud, self.b, 1)

        self.assertEqual(self._delivery(order)(), (200, "cod_collected"))

        self.assertEqual(self._lines(cart), [(self.b.id, 1)])

    def test_keyed_retry_of_a_cod_placement_returns_the_order(self):
        for guest in (False, True):
            with self.subTest(guest=guest):
                if guest:
                    client, _ = self._guest(self.rose, self.a, 2)
                    extra = {"guest_email": "g@example.com"}
                else:
                    _, client, _ = self._shopper((self.rose, self.a, 2))
                    extra = {}
                stranger_email = {"guest_email": "other@example.com"}
                body = {
                    "full_name": "Sale Buyer",
                    "phone": "9876543210",
                    "address": "12 Rose Lane",
                    "city": "Mumbai",
                    "state": "Maharashtra",
                    "pincode": "400001",
                    "payment_method": "cod",
                    **extra,
                }
                key = {"HTTP_IDEMPOTENCY_KEY": f"cod-retry-{guest}"}

                first = client.post(CHECKOUT_URL, body, format="json", **key)
                again = client.post(CHECKOUT_URL, body, format="json", **key)
                stranger = APIClient().post(
                    CHECKOUT_URL, {**body, **stranger_email}, format="json", **key
                )

                self.assertEqual((first.status_code, again.status_code), (201, 200))
                self.assertEqual(again.data["id"], first.data["id"])
                self.assertEqual(stranger.status_code, 404)

    def test_the_same_items_added_again_make_a_second_cod_order(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        first, _ = self._checkout(client, "cod")
        self._add(client, self.rose, self.a, 2)

        second, _ = self._checkout(client, "cod")

        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(self._lines(cart), [])

    def test_a_held_line_does_not_slow_the_capture(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)
        capture, outcome = self._webhook(order), {}

        with override_settings(CART_LOCK_WAIT_MS=20):
            with transaction.atomic():
                list(CartItem.objects.select_for_update().filter(cart=cart))
                sale = _spawn("sale", capture, outcome)
                # Well inside the request's own 3 s lock wait.
                sale.join(timeout=2)
                self.assertFalse(sale.is_alive(), outcome)

        self.assertEqual(outcome, {"sale": (200, "captured")})
        self.assertEqual(SaleCleanup.objects.count(), 1)
        services.drain_sale_cleanups()
        self.assertEqual(self._lines(cart), [])

    def test_drain_carries_on_past_a_cleanup_it_cannot_finish(self):
        carts = []
        for _ in range(2):
            _, client, cart = self._shopper((self.rose, self.a, 2))
            order, _ = self._checkout(client)
            self._delayed(self._webhook(order))
            carts.append(cart)
        outcome = {}

        with transaction.atomic():
            Cart.objects.select_for_update().get(pk=carts[0].pk)
            drain = _spawn("drain", services.drain_sale_cleanups, outcome)
            drain.join(timeout=20)

        self.assertEqual(outcome, {"drain": None})
        self.assertEqual(self._lines(carts[0]), [(self.a.id, 2)])
        self.assertEqual(self._lines(carts[1]), [])
        self.assertEqual(SaleCleanup.objects.count(), 1)

    def test_a_cleanup_already_being_applied_is_skipped(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)
        self._delayed(self._webhook(order))
        job, outcome = SaleCleanup.objects.get(), {}

        with transaction.atomic():
            SaleCleanup.objects.select_for_update().get(pk=job.pk)
            other = _spawn(
                "other",
                lambda: services.run_sale_cleanup(job.pk, lock_wait_ms=20),
                outcome,
            )
            other.join(timeout=20)

        self.assertEqual(outcome, {"other": None})
        self.assertEqual(self._lines(cart), [(self.a.id, 2)])

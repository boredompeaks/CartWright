"""What a completed sale takes out of the cart, on real PostgreSQL."""

import hashlib
import hmac
import itertools
import json
import threading
import unittest
import uuid
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

import razorpay
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartClaim, CartItem, SaleCleanup
from cart.services import drain_sale_cleanups
from cart.tests_write_races import _settle, _spawn, paused_at_sql
from orders.inventory import commit_order_sale
from orders.models import Coupon, Order
from products.models import Product, ProductVariant
from shipping.fake import FakeShippingAdapter
from shipping.lifecycle import sync_shipment_tracking
from shipping.models import Shipment
from shipping.provider import CarrierScan

CART_URL = "/api/v1/store/cart/"
CHECKOUT_URL = "/api/v1/store/orders/checkout/"
SECRET = "TESTINGONLY-WEBHOOK-SECRET-SALE-CLEANUP"
PASSWORD = "S3cure-Passphrase!"
LINE_WRITE = r'^(UPDATE|DELETE FROM) "cart_cartitem"'
METHODS = ("prepaid", "cod")


@override_settings(COD_ENABLED=True)
@tag("cart")
@override_settings(ADMISSION_ENABLED=False, RAZORPAY_WEBHOOK_SECRET=SECRET)
@unittest.skipUnless(connection.vendor == "postgresql", "real row locks")
class SaleCleanupTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        call_command("seed_shipping_methods", verbosity=0)
        self.serial = itertools.count(1)
        self.rose, self.a = self._product("Sale Rose", "SALE-A")
        self.oud, self.b = self._product("Sale Oud", "SALE-B")

    def _product(self, name, sku):
        product = Product.objects.create(
            name=name,
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=1000,
            category="Floral",
        )
        variant = product.variants.create(
            name="Default", sku=sku, price=Decimal("10.00"), stock=1000
        )
        return product, variant

    def _shopper(self, *lines):
        """A fresh account, its client and its cart holding ``lines``."""
        cache.clear()
        name = f"seller-{next(self.serial)}"
        user = User.objects.create_user(name, f"{name}@example.com", PASSWORD)
        client = APIClient()
        client.force_authenticate(user=user)
        cart = Cart.objects.create(user=user)
        for product, variant, quantity in lines:
            CartItem.objects.create(
                cart=cart, product=product, variant=variant, quantity=quantity
            )
        return user, client, cart

    def _checkout(self, client, payment_method="prepaid", **extra):
        response = client.post(
            CHECKOUT_URL,
            {
                "full_name": "Sale Buyer",
                "phone": "9876543210",
                "address": "12 Rose Lane",
                "city": "Mumbai",
                "state": "Maharashtra",
                "pincode": "400001",
                "payment_method": payment_method,
                **extra,
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
        )
        self.assertEqual(response.status_code, 201, response.data)
        return Order.objects.get(pk=response.data["id"]), response.data

    def _forget_record(self, order):
        """Leave ``order`` as one placed before cart claims were recorded."""
        CartClaim.objects.filter(order=order).delete()

    def _checkout_keeping_lines(self, client, method, **extra):
        """Check out; a COD order as the previous release left it, lines and all."""
        if method != "cod":
            return self._checkout(client, method, **extra)
        lines = list(CartItem.objects.all())
        order, body = self._checkout(client, method, **extra)
        self._forget_record(order)
        for line in lines:
            if not CartItem.objects.filter(pk=line.pk).exists():
                line.save(force_insert=True)
        return order, body

    def _quantities(self, cart, quantity, product=None):
        CartItem.objects.filter(cart=cart, product=product or self.rose).update(
            quantity=quantity
        )

    def _lines(self, cart):
        return [
            (line.variant_id, line.quantity)
            for line in CartItem.objects.filter(cart=cart)
        ]

    def _webhook(self, order):
        """The signed capture event for ``order``; each call is a new delivery."""
        Order.objects.filter(pk=order.pk, razorpay_order_id__isnull=True).update(
            razorpay_order_id=f"order_{order.pk}"
        )
        order.refresh_from_db()
        payload = json.dumps(
            {
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": f"pay_{order.pk}",
                            "amount": int(order.total_amount * 100),
                            "currency": order.currency,
                            "order_id": order.razorpay_order_id,
                            "captured": True,
                            "status": "captured",
                        }
                    }
                },
            }
        ).encode()

        def call():
            response = APIClient().post(
                "/api/v1/webhooks/razorpay/",
                data=payload,
                content_type="application/json",
                HTTP_X_RAZORPAY_EVENT_ID=f"evt_{next(self.serial)}",
                HTTP_X_RAZORPAY_SIGNATURE=hmac.new(
                    SECRET.encode(), payload, hashlib.sha256
                ).hexdigest(),
            )
            order.refresh_from_db()
            return response.status_code, order.payment_status

        return call

    def _verify(self, client, order, **headers):
        Order.objects.filter(pk=order.pk).update(razorpay_order_id=f"order_{order.pk}")
        order.refresh_from_db()
        record = {
            "id": f"pay_{order.pk}",
            "order_id": order.razorpay_order_id,
            "amount": int(order.total_amount * 100),
            "currency": order.currency,
            "status": "captured",
        }
        with patch.object(razorpay, "Client") as gateway:
            gateway.return_value.payment.fetch.return_value = record
            response = client.post(
                "/api/v1/store/orders/payment/verify/",
                {
                    "order_id": order.pk,
                    "razorpay_order_id": order.razorpay_order_id,
                    "razorpay_payment_id": record["id"],
                    "razorpay_signature": "sig",
                },
                format="json",
                **headers,
            )
        self.assertEqual(response.status_code, 200, response.data)

    def _delivery(self, order):
        shipment = Shipment.objects.create(
            order=order,
            tracking_number=f"SALE-COD-{order.pk}",
            carrier="Fake",
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )
        adapter = FakeShippingAdapter(scans=[CarrierScan(status="delivered")])

        def call():
            sync_shipment_tracking(shipment, adapter)
            order.refresh_from_db()
            return 200, order.payment_status

        return call

    def _sale(self, method, client):
        """Check out ``client``'s cart; returns the order and what completes it."""
        order, _ = self._checkout_keeping_lines(client, method)
        complete = self._delivery if method == "cod" else self._webhook
        return order, complete(order)

    def _done(self, method):
        return 200, "cod_collected" if method == "cod" else "captured"

    def _interleave(self, pattern, first, second, after=False):
        """Park ``first`` at ``pattern``, run ``second`` until done or blocked."""
        outcome, pids = {}, []
        with paused_at_sql(pattern, after=after) as (reached, release):
            leader = _spawn("first", first, outcome)
            self.assertTrue(reached.wait(timeout=20), outcome)
            follower = _spawn("second", second, outcome, pids)
            _settle(follower, pids)
            release.set()
            leader.join(timeout=30)
            follower.join(timeout=30)
        self.assertFalse(leader.is_alive() or follower.is_alive(), outcome)
        return outcome["first"], outcome["second"]

    def _request(self, client, method, url, body):
        def call():
            return getattr(client, method)(url, body, format="json").status_code

        return call

    def test_capture_and_its_replays_take_only_the_purchased_units(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, capture = self._sale("prepaid", client)
        self._quantities(cart, 5)
        CartItem.objects.create(cart=cart, product=self.oud, variant=self.b, quantity=4)

        self.assertEqual(capture(), (200, "captured"))
        self.assertEqual(self._lines(cart), [(self.a.id, 3), (self.b.id, 4)])

        self.assertEqual(self._webhook(order)(), (200, "captured"))
        self.assertEqual(self._lines(cart), [(self.a.id, 3), (self.b.id, 4)])

    def test_capture_of_more_units_than_the_cart_still_holds(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        _, capture = self._sale("prepaid", client)
        self._quantities(cart, 1)

        self.assertEqual(capture(), (200, "captured"))

        self.assertEqual(self._lines(cart), [])

    def test_the_bought_variant_is_taken_before_an_unnamed_line(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, capture = self._sale("prepaid", client)
        self._forget_record(order)
        cart.items.all().delete()
        for variant in (None, self.a):
            CartItem.objects.create(
                cart=cart,
                product=self.rose,
                variant=variant,
                quantity=5,
                created_at=order.created_at,
            )

        self.assertEqual(capture(), (200, "captured"))

        self.assertEqual(self._lines(cart), [(None, 5), (self.a.id, 3)])

    def test_a_sale_waiting_on_a_line_holds_no_later_one(self):
        _, client, cart = self._shopper((self.rose, self.a, 2), (self.oud, self.b, 1))
        order, capture = self._sale("prepaid", client)
        self._forget_record(order)
        cart.items.all().delete()
        # Stored highest id first, so table order cannot pass for id order.
        high, low = (
            CartItem.objects.create(
                pk=pk,
                cart=cart,
                product=product,
                variant=variant,
                quantity=2,
                created_at=order.created_at,
            )
            for pk, product, variant in (
                (9002, self.rose, self.a),
                (9001, self.oud, self.b),
            )
        )
        outcome, pids = {}, []

        with transaction.atomic():
            CartItem.objects.select_for_update().get(pk=low.pk)
            sale = _spawn("sale", capture, outcome, pids)
            _settle(sale, pids)
            CartItem.objects.select_for_update(nowait=True).get(pk=high.pk)
        sale.join(timeout=30)

        self.assertEqual(outcome, {"sale": (200, "captured")})

    def test_committing_a_captured_sale_again_leaves_the_cart(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)
        self._quantities(cart, 5)
        with transaction.atomic():
            commit_order_sale(order)
            order.payment_status = "captured"
            order.save(update_fields=["payment_status"])

        commit_order_sale(order)

        self.assertEqual(self._lines(cart), [(self.a.id, 3)])

    def test_verify_then_webhook_subtracts_once(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout(client)
        self._quantities(cart, 5)

        self._verify(client, order)
        self.assertEqual(self._webhook(order)(), (200, "captured"))

        self.assertEqual(self._lines(cart), [(self.a.id, 3)])

    def test_a_legacy_line_gives_up_the_variant_it_was_sold_as(self):
        _, client, cart = self._shopper((self.rose, None, 2))
        _, capture = self._sale("prepaid", client)
        self._quantities(cart, 5)

        self.assertEqual(capture(), (200, "captured"))

        self.assertEqual(self._lines(cart), [(None, 3)])

    def test_guest_verify_of_an_order_the_cart_moved_on_from(self):
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                self._verify_an_earlier_guest_order(recorded)

    def _verify_an_earlier_guest_order(self, recorded):
        cache.clear()
        client = APIClient()
        added = client.post(
            CART_URL, {"product_id": self.rose.id, "quantity": 2}, format="json"
        )
        cart = Cart.objects.get(pk=added.data["id"])
        older, body = self._checkout(client, guest_email="g@example.com")
        self._quantities(cart, 5)
        self._checkout(client, guest_email="g@example.com")
        if not recorded:
            self._forget_record(older)

        self._verify(client, older, HTTP_X_GUEST_ORDER_TOKEN=body["guest_token"])

        self.assertEqual(self._lines(cart), [(None, 3)])

    def test_add_committing_around_the_sale_is_kept(self):
        for method, add_first in itertools.product(METHODS, (True, False)):
            with self.subTest(method, add_first=add_first):
                _, client, cart = self._shopper((self.rose, self.a, 2))
                _, sale = self._sale(method, client)
                self._quantities(cart, 5)
                add = self._request(
                    client,
                    "post",
                    CART_URL,
                    {"product_id": self.rose.id, "quantity": 3},
                )

                if add_first:
                    added, sold = self._interleave(LINE_WRITE, add, sale)
                else:
                    sold, added = self._interleave(LINE_WRITE, sale, add)

                self.assertEqual((added, sold), (201, self._done(method)))
                self.assertEqual(self._lines(cart), [(self.a.id, 6)])

    def test_quantity_update_around_the_sale_serializes(self):
        for method, patch_first in itertools.product(METHODS, (True, False)):
            with self.subTest(method, patch_first=patch_first):
                _, client, cart = self._shopper((self.rose, self.a, 2))
                _, sale = self._sale(method, client)
                self._quantities(cart, 5)
                url = f"{CART_URL}{cart.items.get().id}/"
                update = self._request(client, "patch", url, {"quantity": 9})

                if patch_first:
                    updated, sold = self._interleave(LINE_WRITE, update, sale)
                else:
                    sold, updated = self._interleave(LINE_WRITE, sale, update)

                self.assertEqual((updated, sold), (200, self._done(method)))
                left = 7 if patch_first else 9
                self.assertEqual(self._lines(cart), [(self.a.id, left)])

    def _merging_shopper(self, method, guest_coupon=None, **extra):
        """An account with a sale pending and a guest browser about to sign in."""
        user, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout_keeping_lines(client, method, **extra)
        complete = self._delivery if method == "cod" else self._webhook
        self._quantities(cart, 5)
        guest = APIClient()
        added = guest.post(
            CART_URL, {"product_id": self.rose.id, "quantity": 3}, format="json"
        )
        Cart.objects.filter(pk=added.data["id"]).update(coupon=guest_coupon)
        login = self._request(
            guest,
            "post",
            "/api/v1/account/login/",
            {"username": user.username, "password": PASSWORD},
        )
        return cart, complete(order), login

    def test_sign_in_merge_around_the_sale(self):
        for method, merge_first in itertools.product(METHODS, (True, False)):
            with self.subTest(method, merge_first=merge_first):
                cart, sale, login = self._merging_shopper(method)

                if merge_first:
                    signed_in, sold = self._interleave(LINE_WRITE, login, sale)
                else:
                    sold, signed_in = self._interleave(LINE_WRITE, sale, login)

                self.assertEqual((signed_in, sold), (200, self._done(method)))
                self.assertEqual(self._lines(cart), [(self.a.id, 6)])

    def test_cod_collection_does_not_deadlock_with_a_merge_carrying_a_coupon(self):
        now = timezone.now()
        coupon = Coupon.objects.create(
            code="SALE10",
            discount_type="percentage",
            discount_value=Decimal("10"),
            minimum_order_amount=Decimal("0"),
            valid_from=now - timezone.timedelta(days=1),
            valid_until=now + timezone.timedelta(days=1),
        )
        cart, sale, login = self._merging_shopper(
            "cod", guest_coupon=coupon, coupon_code=coupon.code
        )

        signed_in, sold = self._interleave(LINE_WRITE, login, sale, after=True)

        self.assertEqual((signed_in, sold), (200, (200, "cod_collected")))
        self.assertEqual(self._lines(cart), [(self.a.id, 6)])
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

    def test_opposing_orders_on_shared_products_both_complete(self):
        _, first, one = self._shopper((self.rose, self.a, 2), (self.oud, self.b, 1))
        _, second, two = self._shopper((self.oud, self.b, 3), (self.rose, self.a, 4))
        _, collect = self._sale("cod", first)
        _, capture = self._sale("prepaid", second)
        self._quantities(one, 5)
        self._quantities(two, 9)

        outcomes = self._interleave(
            r'FROM "products_products" .*FOR NO KEY UPDATE',
            collect,
            capture,
            after=True,
        )

        self.assertEqual(outcomes, ((200, "cod_collected"), (200, "captured")))
        self.assertEqual(self._lines(one), [(self.a.id, 3)])
        self.assertEqual(self._lines(two), [(self.a.id, 5)])
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual((self.a.stock, self.b.stock), (994, 996))

    @contextmanager
    def _holding_lines(self, cart):
        held, release = threading.Event(), threading.Event()

        def hold():
            with transaction.atomic():
                list(CartItem.objects.select_for_update().filter(cart=cart))
                held.set()
                release.wait(timeout=30)

        holder = _spawn("holder", hold, {})
        self.assertTrue(held.wait(timeout=20))
        try:
            yield
        finally:
            release.set()
            holder.join(timeout=30)

    def _stock(self, variant):
        variant.refresh_from_db()
        return variant.stock

    def test_a_held_line_delays_the_cleanup_and_never_the_capture(self):
        for method in METHODS:
            with self.subTest(method):
                _, client, cart = self._shopper((self.rose, self.a, 2))
                _, sale = self._sale(method, client)
                self._quantities(cart, 5)
                before = self._stock(self.a)

                with self._holding_lines(cart):
                    self.assertEqual(sale(), self._done(method))

                self.assertEqual(self._stock(self.a), before - 2)
                self.assertEqual(self._lines(cart), [(self.a.id, 5)])
                with paused_at_sql(LINE_WRITE, after=True) as (reached, release):
                    first = _spawn("first", drain_sale_cleanups, {})
                    self.assertTrue(reached.wait(timeout=20))
                    pids = []
                    second = _spawn("second", drain_sale_cleanups, {}, pids)
                    _settle(second, pids)
                    release.set()
                    first.join(timeout=30)
                    second.join(timeout=30)
                drain_sale_cleanups()
                self.assertEqual(self._lines(cart), [(self.a.id, 3)])
                self.assertFalse(SaleCleanup.objects.exists())

    def test_a_retried_cleanup_keeps_a_line_added_after_the_capture(self):
        _, client, cart = self._shopper((self.rose, self.a, 2))
        _, capture = self._sale("prepaid", client)
        with self._holding_lines(cart):
            capture()
        cart.items.all().delete()
        CartItem.objects.create(cart=cart, product=self.rose, variant=self.a)

        drain_sale_cleanups()

        self.assertEqual(self._lines(cart), [(self.a.id, 1)])

    def test_paying_an_earlier_order_takes_only_what_it_held(self):
        _, client, cart = self._shopper((self.rose, self.a, 2), (self.oud, self.b, 1))
        _, capture = self._sale("prepaid", client)
        self._quantities(cart, 3)
        self._checkout(client)
        cart.items.filter(product=self.oud).delete()
        CartItem.objects.create(cart=cart, product=self.oud, variant=self.b)

        self.assertEqual(capture(), (200, "captured"))

        self.assertEqual(self._lines(cart), [(self.a.id, 1), (self.b.id, 1)])

    # The merge still holds the cart when the capture's cleanup asks for it; the
    # default wait leaves that cleanup to the drain on a slow runner.
    @override_settings(CART_LOCK_WAIT_MS=20000)
    def test_guest_capture_after_a_merge_into_an_account_cart(self):
        user, _, cart = self._shopper((self.oud, self.b, 1))
        guest = APIClient()
        guest.post(CART_URL, {"product_id": self.rose.id, "quantity": 2}, format="json")
        order, _ = self._checkout(guest, guest_email="g@example.com")
        login = self._request(
            guest,
            "post",
            "/api/v1/account/login/",
            {"username": user.username, "password": PASSWORD},
        )

        # The capture holds its order while the merge wants to link it.
        sold, signed_in = self._interleave(
            r'FROM "orders_order" .*FOR UPDATE',
            self._webhook(order),
            login,
            after=True,
        )

        self.assertEqual((sold, signed_in), ((200, "captured"), 200))
        self.assertEqual(self._lines(cart), [(self.b.id, 1)])

    def test_sign_in_keeps_the_link_a_pending_cod_order_needs(self):
        user, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout_keeping_lines(client, "cod")
        guest = APIClient()
        guest.post(CART_URL, {"product_id": self.oud.id}, format="json")
        self._checkout(guest, guest_email="g@example.com")
        login = {"username": user.username, "password": PASSWORD}
        self.assertEqual(
            self._request(guest, "post", "/api/v1/account/login/", login)(), 200
        )

        self.assertEqual(self._delivery(order)(), (200, "cod_collected"))

        self.assertEqual(self._lines(cart), [(None, 1)])

    def test_cod_collection_during_a_sibling_variant_delete(self):
        sibling = self.rose.variants.create(
            name="Big", sku="SALE-BIG", price=Decimal("10.00"), stock=10
        )
        _, client, cart = self._shopper((self.rose, self.a, 2))
        order, _ = self._checkout_keeping_lines(client, "cod")
        CartItem.objects.create(cart=cart, product=self.rose, variant=sibling)
        collect = self._delivery(order)
        before = self._stock(self.a)

        def delete():
            # A fresh instance: Django clears the pk of the one it deletes.
            ProductVariant.objects.get(pk=sibling.pk).delete()

        deleted, sold = self._interleave(
            r'FROM "products_productvariant" .*FOR UPDATE',
            delete,
            collect,
            after=True,
        )

        self.assertEqual((deleted, sold), (None, (200, "cod_collected")))
        self.assertEqual(self._stock(self.a), before - 2)
        self.assertEqual(self._lines(cart), [])

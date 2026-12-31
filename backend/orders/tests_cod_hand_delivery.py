"""Staff marking a COD order delivered settles it like a courier's delivered scan."""

import contextlib
import threading
from datetime import timedelta
from unittest.mock import patch

from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.db import connection, models
from django.test import Client, TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common.testing import ApiSettings, ApiTestCase
from orders.admin import OrderAdmin
from orders.admin.order import bulk_status, model_admin
from orders.models import Coupon, Order, OrderItem, OrderStatusEvent
from orders.tests_cod_holds import _Shop
from products.models import (
    ProductVariant,
    StockMovement,
    StockReservation,
)
from shipping.lifecycle import append_carrier_scan
from shipping.models import Shipment
from shipping.provider import CarrierScan

CHANGELIST = "/admin/orders/order/"
HELD = StockReservation.Status.ACTIVE
CONVERTED = StockReservation.Status.CONVERTED
SHORT = "cash recorded, but stock was not taken for Last Attar"
NOTE = "Marking a cash-on-delivery order delivered records the cash as received"


def _coupon(code):
    now = timezone.now()
    return Coupon.objects.create(
        code=code,
        discount_value=1,
        used_count=0,
        valid_from=now - timedelta(days=1),
        valid_until=now + timedelta(days=1),
    )


def _ship(order):
    models.QuerySet(Order).filter(pk=order.pk).update(
        status="shipped", fulfilment_status="fulfilled"
    )
    order.refresh_from_db()
    return order


def _bulk(client, *orders):
    return client.post(
        CHANGELIST,
        {"action": "mark_delivered", "_selected_action": [o.pk for o in orders]},
        follow=True,
    )


def _grid(client, *orders, status="delivered"):
    data = {
        "form-TOTAL_FORMS": str(len(orders)),
        "form-INITIAL_FORMS": str(len(orders)),
        "form-MIN_NUM_FORMS": "0",
        "form-MAX_NUM_FORMS": "1000",
        "_save": "Save",
    }
    for index, order in enumerate(orders):
        data[f"form-{index}-id"] = str(order.pk)
        data[f"form-{index}-status"] = status
    return client.post(CHANGELIST, data, follow=True)


def _change_form(client, order, status="delivered"):
    data = {
        name: getattr(order, name)
        for name in ("full_name", "phone", "address", "city", "state", "pincode")
    }
    data |= {
        "guest_email": order.guest_email,
        "status": status,
        "_save": "Save",
        "items-TOTAL_FORMS": "0",
        "items-INITIAL_FORMS": "0",
        "items-MIN_NUM_FORMS": "0",
        "items-MAX_NUM_FORMS": "1000",
    }
    return client.post(f"{CHANGELIST}{order.pk}/change/", data, follow=True)


def _fulfil(staff, order):
    client = APIClient()
    client.force_authenticate(staff)
    return client.post(f"/api/v1/admin/orders/{order.pk}/fulfill/")


def _parcel_form(client, order, status="delivered", parcel=None, tracking="HAND-1"):
    data = {
        "tracking_number": parcel.tracking_number if parcel else tracking,
        "carrier": "Own rider",
        "status": status,
        "internal_note": parcel.internal_note if parcel else "",
        "estimated_delivery": "",
        "provider": "",
        "_save": "Save",
    }
    if parcel is None:
        data["order"] = order.pk
        url = "/admin/shipping/shipment/add/"
    else:
        url = f"/admin/shipping/shipment/{parcel.pk}/change/"
    return client.post(url, data, follow=True)


def _said(response):
    return " | ".join(str(m) for m in get_messages(response.wsgi_request))


def _warnings(response):
    return [
        str(m)
        for m in get_messages(response.wsgi_request)
        if m.level == messages.WARNING
    ]


@tag("orders")
@override_settings(COD_ENABLED=True)
class CodHandDeliveryTests(_Shop, ApiTestCase):
    def setUp(self):
        self._stock_product(stock=5)
        # Superuser for the admin pages, admin role for the API.
        self.staff = self.make_staff()
        self.staff.is_superuser = True
        self.staff.save(update_fields=["is_superuser"])
        self.client.force_login(self.staff)

    def _shipped(self):
        return _ship(self._cod_order())

    def _parcel(self, order, tracking="P-1", cod=True, status="in_transit"):
        return Shipment.objects.create(
            order=order,
            tracking_number=tracking,
            carrier="Own rider",
            status=status,
            cod_amount=order.total_amount if cod else None,
        )

    def _state(self, order):
        order.refresh_from_db()
        return (
            order.status,
            order.payment_status,
            self._stock(),
            self._holds(order),
        )

    def _sales(self, order):
        return list(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.SALE
            ).values_list("delta", "created_by")
        )

    def assert_collected(self, order, *, on_hand=4):
        self.assertEqual(
            self._state(order),
            ("delivered", "cod_collected", on_hand, [CONVERTED]),
        )
        self.assertEqual(self._sales(order), [(-1, self.staff.pk)])
        self.assertEqual(self._available(), on_hand)

    def test_every_order_route_collects_once_and_names_the_staff_member(self):
        routes = {
            "bulk": lambda order: _bulk(self.client, order),
            "grid": lambda order: _grid(self.client, order),
            "change form": lambda order: _change_form(self.client, order),
            "api": lambda order: _fulfil(self.staff, order),
        }
        for name, route in routes.items():
            with self.subTest(route=name):
                Order.objects.all().delete()
                self.variant.stock = 5
                self.variant.save(update_fields=["stock"])
                order = self._shipped()
                route(order)
                self.assert_collected(order)
                event = OrderStatusEvent.objects.get(order=order, to_status="delivered")
                self.assertEqual(event.actor, self.staff)
                route(order)
                self.assert_collected(order)

    def test_later_courier_scans_change_nothing(self):
        order = self._shipped()
        parcel = self._parcel(order)
        _bulk(self.client, order)
        for status in ("delivered", "delivered", "rto"):
            append_carrier_scan(parcel, CarrierScan(status=status))
        self.assert_collected(order)

    def test_the_coupon_is_counted_once(self):
        coupon = _coupon("HAND")
        order = self._shipped()
        models.QuerySet(Order).filter(pk=order.pk).update(coupon=coupon)
        _bulk(self.client, order)
        _bulk(self.client, order)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

    def test_a_mixed_selection_only_settles_the_shipped_cod_order(self):
        cod = self._shipped()
        online, cancelled, historic = (self._shipped() for _ in range(3))
        models.QuerySet(Order).filter(pk=online.pk).update(
            payment_method="prepaid", payment_status="captured"
        )
        models.QuerySet(Order).filter(pk=cancelled.pk).update(status="cancelled")
        models.QuerySet(Order).filter(pk=historic.pk).update(status="delivered")
        _bulk(self.client, cod, online, cancelled, historic)
        self.assertEqual(
            self._state(cod), ("delivered", "cod_collected", 4, [CONVERTED])
        )
        self.assertEqual(self._state(online), ("delivered", "captured", 4, [HELD]))
        self.assertEqual(
            self._state(cancelled), ("cancelled", "cod_pending", 4, [HELD])
        )
        self.assertEqual(self._state(historic), ("delivered", "cod_pending", 4, [HELD]))
        self.assertEqual(StockMovement.objects.filter(order__isnull=False).count(), 1)

    def test_a_delivery_recorded_before_this_rule_is_not_rewritten(self):
        order = self._shipped()
        parcel = self._parcel(order)
        models.QuerySet(Order).filter(pk=order.pk).update(status="delivered")
        order.refresh_from_db()
        untouched = ("delivered", "cod_pending", 5, [HELD])
        _bulk(self.client, order)
        _grid(self.client, order)
        _change_form(self.client, order)
        _parcel_form(self.client, order, parcel=parcel)
        parcel.refresh_from_db()
        self.assertEqual(parcel.status, "delivered")
        self.assertEqual(self._state(order), untouched)

    def test_an_order_already_refused_at_the_door_collects_nothing(self):
        order = self._shipped()
        models.QuerySet(Order).filter(pk=order.pk).update(payment_status="cod_refused")
        _bulk(self.client, order)
        self.assertEqual(self._state(order), ("delivered", "cod_refused", 5, [HELD]))

    def test_short_stock_still_records_the_cash_and_warns(self):
        routes = {
            "bulk": lambda order, parcel: _bulk(self.client, order),
            "change form": lambda order, parcel: _change_form(self.client, order),
            "parcel": lambda order, parcel: _parcel_form(
                self.client, order, parcel=parcel
            ),
        }
        for name, route in routes.items():
            with self.subTest(route=name):
                Order.objects.all().delete()
                self.variant.stock = 1
                self.variant.save(update_fields=["stock"])
                order = self._shipped()
                parcel = self._parcel(order, tracking=f"SHORT-{order.pk}")
                self.variant.stock = 0
                self.variant.save(update_fields=["stock"])
                with self.assertLogs("shipping.lifecycle", level="ERROR"):
                    response = route(order, parcel)
                self.assertIn(
                    f"Order #{order.pk}: {SHORT}. Count the shelf and adjust stock.",
                    _warnings(response),
                )
                self.assertEqual(
                    self._state(order),
                    ("delivered", "cod_collected", 0, [CONVERTED]),
                )

    def test_the_warning_names_every_line_left_on_stock(self):
        order = self._shipped()
        other = self.make_product(name="Second Attar", stock=0)
        OrderItem.objects.create(
            order=order,
            product=other,
            product_name=other.name,
            price=other.price,
            quantity=1,
            subtotal=other.price,
        )
        self.variant.stock = 0
        self.variant.save(update_fields=["stock"])
        with self.assertLogs("shipping.lifecycle", level="ERROR"):
            response = _bulk(self.client, order)
        self.assertIn("taken for Last Attar, Second Attar.", _said(response))

    def test_a_parcel_moved_without_being_delivered_collects_nothing(self):
        order = self._shipped()
        parcel = self._parcel(order)
        _parcel_form(self.client, order, parcel=parcel, status="exception")
        _parcel_form(self.client, order, parcel=parcel, status="exception")
        self.assertEqual(self._state(order), ("shipped", "cod_pending", 5, [HELD]))

    def test_a_grid_save_locks_exactly_the_posted_orders(self):
        order = self._shipped()
        self._shipped()
        with patch.object(
            OrderAdmin, "_locked_orders", wraps=OrderAdmin._locked_orders
        ) as locked:
            _grid(self.client, order)
        self.assertEqual(list(locked.call_args.args[1]), [order.pk])

    def test_a_bulk_action_is_not_treated_as_a_grid_save(self):
        order = self._shipped()
        with patch.object(OrderAdmin, "_lock_grid_deliveries") as lock:
            _bulk(self.client, order)
        lock.assert_not_called()

    def test_short_stock_through_the_api_is_written_to_the_audit_trail(self):
        order = self._shipped()
        self.variant.stock = 0
        self.variant.save(update_fields=["stock"])
        with self.assertLogs("shipping.lifecycle", level="ERROR"):
            response = _fulfil(self.staff, order)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            order.audit_events.get(event_type="order.delivered").detail[
                "stock_not_taken"
            ],
            ["Last Attar"],
        )

    def test_the_parcel_form_collects_like_a_delivered_scan(self):
        order = self._shipped()
        parcel = self._parcel(order)
        _parcel_form(self.client, order, parcel=parcel)
        self.assert_collected(order)
        _parcel_form(self.client, order, parcel=parcel, status="in_transit")
        _parcel_form(self.client, order, parcel=parcel)
        append_carrier_scan(parcel, CarrierScan(status="delivered"))
        self.assert_collected(order)

    def test_a_parcel_added_as_delivered_collects(self):
        order = self._shipped()
        _parcel_form(self.client, order)
        self.assert_collected(order)

    def test_a_split_order_collects_with_the_cod_parcel(self):
        order = self._shipped()
        money = self._parcel(order, "COD")
        other = self._parcel(order, "PLAIN", cod=False)
        _parcel_form(self.client, order, parcel=other)
        self.assertEqual(self._state(order), ("shipped", "cod_pending", 5, [HELD]))
        _parcel_form(self.client, order, parcel=money)
        self.assert_collected(order)

    def test_the_cod_parcel_collects_before_its_sibling_arrives(self):
        order = self._shipped()
        money = self._parcel(order, "COD")
        self._parcel(order, "PLAIN", cod=False)
        _parcel_form(self.client, order, parcel=money)
        self.assertEqual(
            self._state(order), ("shipped", "cod_collected", 4, [CONVERTED])
        )

    def test_the_last_of_several_unpriced_parcels_collects(self):
        order = self._shipped()
        first = self._parcel(order, "A", cod=False)
        second = self._parcel(order, "B", cod=False)
        _parcel_form(self.client, order, parcel=first)
        self.assertEqual(self._state(order), ("shipped", "cod_pending", 5, [HELD]))
        _parcel_form(self.client, order, parcel=second)
        self.assert_collected(order)

    def test_two_collectable_parcels_are_not_settled_by_one(self):
        order = self._shipped()
        parcel = self._parcel(order, "COD")
        self._parcel(order, "COD-2")
        with self.assertLogs("shipping.lifecycle", level="ERROR"):
            append_carrier_scan(parcel, CarrierScan(status="rto"))
        parcel.refresh_from_db()
        _parcel_form(self.client, order, parcel=parcel)
        self.assertEqual(self._state(order), ("shipped", "cod_pending", 5, [HELD]))

    def test_staff_are_told_before_they_confirm(self):
        order = self._shipped()
        parcel = self._parcel(order)
        self.assertContains(
            self.client.get(CHANGELIST),
            "Mark selected as delivered (COD: records the cash as received)",
        )
        self.assertContains(self.client.get(CHANGELIST), f'title="{NOTE}')
        for url in (
            f"{CHANGELIST}{order.pk}/change/",
            f"/admin/shipping/shipment/{parcel.pk}/change/",
        ):
            fields = self.client.get(url).context["adminform"].form.fields
            self.assertEqual(
                [name for name in fields if NOTE in str(fields[name].help_text)],
                ["status"],
            )
            self.assertEqual(
                [name for name in fields if "title" in fields[name].widget.attrs],
                ["status"] if url.startswith(CHANGELIST) else [],
            )


@tag("orders")
@override_settings(COD_ENABLED=True)
@ApiSettings
class CodHandDeliveryRaceTests(_Shop, TransactionTestCase):
    reset_sequences = True

    make_product = ApiTestCase.make_product
    make_variant = ApiTestCase.make_variant
    seed_session_cart = ApiTestCase.seed_session_cart
    checkout = ApiTestCase.checkout
    checkout_payload = ApiTestCase.checkout_payload
    client_user_id = ApiTestCase.client_user_id

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock races are only real on PostgreSQL")
        self.staff = User.objects.create_superuser("root", "root@example.com", "pw")

    def _admin(self):
        client = Client()
        client.force_login(self.staff)
        return client

    def _order(self, product, coupon=None):
        self.product = product
        order = _ship(self._cod_order())
        if coupon is not None:
            models.QuerySet(Order).filter(pk=order.pk).update(coupon=coupon)
        return order

    def _products(self, count):
        return [self.make_product(name=f"Attar {n}", stock=9) for n in range(count)]

    def _run(self, *calls):
        errors = []

        def wrap(call):
            try:
                call()
            except Exception as exc:
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=wrap, args=(call,)) for call in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])

    def _meet_after_the_first_row(self, *calls):
        """Hold each writer after its first order until the other gets as far."""
        barrier = threading.Barrier(len(calls))
        # The bulk action and the grid bind the hook in their own modules.
        real = bulk_status.notify_transition
        seen = threading.local()

        def notify(*args):
            real(*args)
            if not getattr(seen, "met", False):
                seen.met = True
                # Broken means the other writer is already waiting on a row lock.
                with contextlib.suppress(threading.BrokenBarrierError):
                    barrier.wait(timeout=2)

        with (
            patch.object(bulk_status, "notify_transition", notify),
            patch.object(model_admin, "notify_transition", notify),
        ):
            self._run(*calls)

    def _assert_all_collected(self, count):
        self.assertEqual(
            Order.objects.filter(payment_status="cod_collected").count(), count
        )
        self.assertEqual(
            StockMovement.objects.filter(reason=StockMovement.Reason.SALE).count(),
            count,
        )

    def _crossed(self, route):
        first, second = self._products(2)
        orders = [self._order(p) for p in (second, first, first, second)]
        one, two = self._admin(), self._admin()
        self._meet_after_the_first_row(
            lambda: route(one, *orders[:2]), lambda: route(two, *orders[2:])
        )
        self._assert_all_collected(4)
        for product in (first, second):
            self.assertEqual(ProductVariant.objects.get(product=product).stock, 7)

    def test_bulk_actions_with_crossed_products_do_not_deadlock(self):
        self._crossed(_bulk)

    def test_grid_saves_with_crossed_products_do_not_deadlock(self):
        self._crossed(_grid)

    def test_bulk_actions_with_crossed_coupons_do_not_deadlock(self):
        one_code, two_code = _coupon("ONE"), _coupon("TWO")
        products = self._products(4)
        coupons = (two_code, one_code, one_code, two_code)
        orders = [
            self._order(product, coupon)
            for product, coupon in zip(products, coupons, strict=True)
        ]
        one, two = self._admin(), self._admin()
        self._meet_after_the_first_row(
            lambda: _bulk(one, *orders[:2]), lambda: _bulk(two, *orders[2:])
        )
        self._assert_all_collected(4)
        for coupon in (one_code, two_code):
            coupon.refresh_from_db()
            self.assertEqual(coupon.used_count, 2)

    def test_two_staff_and_a_courier_scan_collect_once(self):
        product = self._products(1)[0]
        order = self._order(product)
        parcel = Shipment.objects.create(
            order=order,
            tracking_number="RACE-1",
            carrier="Own rider",
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )
        one, two = self._admin(), self._admin()
        barrier = threading.Barrier(3)

        def after_barrier(call):
            def run():
                barrier.wait(timeout=10)
                call()

            return run

        self._run(
            after_barrier(lambda: _bulk(one, order)),
            after_barrier(lambda: _bulk(two, order)),
            after_barrier(
                lambda: append_carrier_scan(
                    Shipment.objects.get(pk=parcel.pk),
                    CarrierScan(status="delivered"),
                )
            ),
        )
        self._assert_all_collected(1)
        self.assertEqual(ProductVariant.objects.get(product=product).stock, 8)

    def test_bulk_delivery_against_a_checkout_of_the_same_products(self):
        first, second = self._products(2)
        orders = [self._order(second), self._order(first)]
        buyer = APIClient()
        self.seed_session_cart([(first, 1), (second, 1)], client=buyer)
        staff = self._admin()
        results = []
        self._run(
            lambda: _bulk(staff, *orders),
            lambda: results.append(
                self.checkout(
                    client=buyer,
                    guest_email="late@example.com",
                    payment_method="cod",
                ).status_code
            ),
        )
        self.assertEqual(results, [201])
        self._assert_all_collected(2)

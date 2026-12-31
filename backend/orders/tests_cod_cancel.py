"""When a COD order may still be cancelled: confirmed and unpaid, never once the cash
is recorded."""

from django.contrib.messages import get_messages
from django.db import models
from django.test import override_settings, tag
from rest_framework.test import APIClient

from common.testing import ApiTestCase
from orders.models import Order
from orders.tests_cod_hand_delivery import CHANGELIST, _change_form, _grid
from orders.tests_cod_holds import _Shop

ADVICE = "Pay the customer back directly."


def _said(response):
    return " | ".join(str(m) for m in get_messages(response.wsgi_request))


@tag("orders")
@override_settings(COD_ENABLED=True)
class CodCancelExemptionTests(_Shop, ApiTestCase):
    """The save guard: confirmed -> cancelled is legal for unpaid COD only."""

    def setUp(self):
        self._stock_product(stock=5)

    def _order(self, **stored):
        order = self._cod_order()
        models.QuerySet(Order).filter(pk=order.pk).update(
            **{"status": "confirmed"} | stored
        )
        order.refresh_from_db()
        return order

    def _refused(self, order, column="status", fields=("status",)):
        stored = Order.objects.values("status", "payment_status").get(pk=order.pk)
        with self.assertRaisesMessage(ValueError, f"cannot move {column} from"):
            order.save(update_fields=list(fields))
        self.assertEqual(
            Order.objects.values("status", "payment_status").get(pk=order.pk), stored
        )

    def test_a_confirmed_unpaid_cod_order_cancels(self):
        order = self._order()
        self.assertEqual(
            (order.status, order.payment_status), ("confirmed", "cod_pending")
        )
        order.status = "cancelled"
        order.save(update_fields=["status"])
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")

    def test_only_a_confirmed_cod_order_with_the_cash_outstanding_is_exempt(self):
        for stored in (
            {"status": "shipped"},
            {"status": "delivered"},
            {"payment_status": "cod_refused"},
            {"payment_status": "cod_collected"},
            {"payment_method": "prepaid"},
        ):
            with self.subTest(**stored):
                order = self._order(**stored)
                order.status = "cancelled"
                self._refused(order)

    def test_the_exemption_reads_the_stored_payment_not_the_instance(self):
        for stored, claimed in (
            ({"payment_status": "cod_refused"}, {"payment_status": "cod_pending"}),
            ({"payment_method": "prepaid"}, {"payment_method": "cod"}),
        ):
            with self.subTest(**stored):
                order = self._order(**stored)
                for name, value in claimed.items():
                    setattr(order, name, value)
                order.status = "cancelled"
                self._refused(order)

    def test_the_exemption_excuses_only_the_move_to_cancelled(self):
        order = self._order()
        order.status = "delivered"
        self._refused(order)

    def test_the_exemption_does_not_excuse_an_illegal_payment_move(self):
        order = self._order()
        order.status = "cancelled"
        order.payment_status = "captured"
        self._refused(order, "payment_status", ("status", "payment_status"))


@tag("orders")
@override_settings(COD_ENABLED=True)
class CodCollectedCancelTests(_Shop, ApiTestCase):
    def setUp(self):
        self._stock_product(stock=5)
        # Superuser for the admin pages, admin role for the API.
        self.staff = self.make_staff()
        self.staff.is_superuser = True
        self.staff.save(update_fields=["is_superuser"])
        self.client.force_login(self.staff)

    def _collected(self, status="pending"):
        """Cash on file for an order an earlier release left short of delivered."""
        order = self._cod_order()
        models.QuerySet(Order).filter(pk=order.pk).update(
            status=status, payment_status="cod_collected"
        )
        order.refresh_from_db()
        return order

    def _state(self, order):
        order.refresh_from_db()
        return order.status, order.payment_status, order.cancelled_at

    def _bulk_cancel(self, order, **confirm):
        return self.client.post(
            CHANGELIST,
            {"action": "cancel_pending", "_selected_action": [order.pk], **confirm},
            follow=True,
        )

    def test_the_api_refuses_and_says_what_to_do(self):
        order = self._collected()
        client = APIClient()
        client.force_authenticate(self.staff)
        response = client.post(f"/api/v1/admin/orders/{order.pk}/cancel/")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn(ADVICE, str(response.data))
        self.assertEqual(self._state(order), ("pending", "cod_collected", None))

    def test_no_door_sends_a_collected_order_to_the_refund_route(self):
        client = APIClient()
        client.force_authenticate(self.staff)
        for status in ("confirmed", "shipped", "delivered"):
            order = self._collected(status)
            said = {
                "api": str(
                    client.post(f"/api/v1/admin/orders/{order.pk}/cancel/").data
                ),
                "bulk": _said(self._bulk_cancel(order, confirm="yes")),
                "change form": _said(
                    _change_form(self.client, order, status="cancelled")
                ),
                "grid": _said(_grid(self.client, order, status="cancelled")),
            }
            for door, text in said.items():
                with self.subTest(status=status, door=door):
                    self.assertIn(ADVICE, text)
                    self.assertNotIn("/refund/", text)
                    self.assertNotIn("paid orders cannot be cancelled", text)
            self.assertEqual(self._state(order), (status, "cod_collected", None))

    def test_the_bulk_action_skips_it_and_does_not_promise_otherwise(self):
        order = self._collected()
        # Superusers are never shown the confirmation page.
        self.client.force_login(self.make_staff("clerk"))
        page = self._bulk_cancel(order)
        self.assertContains(page, "0 of 1 selected order(s) will be cancelled")
        self.assertContains(page, "(cash collected, never cancelled here)")
        said = _said(self._bulk_cancel(order, confirm="yes"))
        self.assertIn("1 order(s) skipped — their cash on delivery", said)
        self.assertNotIn("paid orders cannot be cancelled", said)
        self.assertEqual(self._state(order), ("pending", "cod_collected", None))

    def test_the_order_form_and_the_grid_refuse(self):
        for name, route in (("change form", _change_form), ("grid", _grid)):
            with self.subTest(route=name):
                order = self._collected()
                response = route(self.client, order, status="cancelled")
                self.assertIn("cash on delivery is already recorded", _said(response))
                self.assertEqual(self._state(order), ("pending", "cod_collected", None))

    def test_a_save_that_bypasses_the_writers_is_refused(self):
        order = self._collected()
        order.status = "cancelled"
        with self.assertRaisesMessage(ValueError, "already recorded"):
            order.save(update_fields=["status"])

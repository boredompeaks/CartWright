"""``to_status`` on the admin fulfil endpoint, for callers that may omit it."""

from decimal import Decimal

from django.contrib.auth.models import Group
from django.test import tag

from common.roles import ROLE_SUPPORT
from common.testing import ApiTestCase
from orders.models import Order, OrderItem, OrderStatusEvent


@tag("orders")
class FulfilToStatusTests(ApiTestCase):
    def setUp(self):
        self.support = self.make_user("support")
        self.support.is_staff = True
        self.support.save(update_fields=["is_staff"])
        self.support.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        self.client.force_authenticate(self.support)
        product = self.make_product(name="Rose Aurum", price="900.00")
        self.order = Order.objects.create(
            user=self.make_user("buyer"),
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("900.00"),
        )
        OrderItem.objects.create(
            order=self.order,
            product=product,
            product_name=product.name,
            price=Decimal("900.00"),
            quantity=1,
            subtotal=Decimal("900.00"),
        )

    def fulfil(self, *body):
        return self.client.post(
            f"/api/v1/admin/orders/{self.order.pk}/fulfill/", *body, format="json"
        )

    def assert_untouched(self, status="confirmed", events=0):
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, status)
        self.assertEqual(
            OrderStatusEvent.objects.filter(order=self.order).count(), events
        )

    def test_the_next_step_is_taken(self):
        response = self.fulfil({"to_status": "shipped"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "shipped")

    def test_a_repeat_of_the_step_just_taken_is_refused(self):
        self.fulfil({"to_status": "shipped"})
        response = self.fulfil({"to_status": "shipped"})
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(
            response.data["details"], {"status": "shipped", "next_status": "delivered"}
        )
        self.assert_untouched("shipped", events=1)

    def test_any_other_status_is_refused(self):
        for status in ("pending", "confirmed", "delivered", "cancelled", "nonsense"):
            with self.subTest(status):
                response = self.fulfil({"to_status": status})
                self.assertEqual(response.status_code, 409, response.data)
                self.assert_untouched()

    def test_a_malformed_status_is_not_read_as_absent(self):
        for value in (None, "", 1, ["shipped"]):
            with self.subTest(value):
                response = self.fulfil({"to_status": value})
                self.assertEqual(response.status_code, 400, response.data)
                self.assert_untouched()

    def test_it_stays_optional(self):
        for expected in ("shipped", "delivered"):
            response = self.fulfil()
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["status"], expected)

from datetime import UTC, datetime
from decimal import Decimal

from common.testing import ApiTestCase
from orders.models import Order, OrderItem
from shipping.models import ShippingMethod

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
STAMP = "2026-01-02T03:04:05Z"


class OrderReadQueryBudgetTests(ApiTestCase):
    """Order reads cost the same queries for one order as for a full page.

    The budgets are literals on purpose: a new query on a read path must be
    argued for, not absorbed.
    """

    def setUp(self):
        self.user = self.make_user()
        self.client.force_authenticate(self.user)
        self.product = self.make_product(name="Rose", stock=50)

    def _order(self, pk, *, user=None):
        coupon = self.make_coupon(code=f"SAVE{pk}", valid_from=FIXED, valid_until=FIXED)
        method = ShippingMethod.objects.create(code=f"method-{pk}", name=f"Method {pk}")
        Order.objects.create(
            id=pk,
            order_number=f"ORD-2026-{pk:08d}",
            user=user or self.user,
            full_name="Asha Rao",
            phone="9999999999",
            address="1 Lane",
            city="Pune",
            state="MH",
            pincode="411001",
            coupon=coupon,
            shipping_method=method,
            shipping_method_code=method.code,
            discount_amount=Decimal("1.00"),
            shipping_amount=Decimal("2.00"),
            total_amount=Decimal("31.00"),
            currency="INR",
        )
        Order.objects.filter(pk=pk).update(created_at=FIXED, updated_at=FIXED)
        # Highest id first, so heap order is not id order.
        for offset, name in ((2, "Second"), (1, "First")):
            OrderItem.objects.create(
                id=pk * 10 + offset,
                order_id=pk,
                product=self.product,
                product_name=name,
                variant_name=name,
                sku=f"SKU-{offset}",
                price=Decimal("10.00"),
                quantity=offset,
                subtotal=Decimal("10.00") * offset,
                currency="INR",
            )

    def _item(self, pk, name, quantity, subtotal):
        return {
            "id": pk,
            "product": self.product.pk,
            "product_name": name,
            "sku": f"SKU-{quantity}",
            "variant_name": name,
            "price": "10.00",
            "quantity": quantity,
            "subtotal": subtotal,
            "currency": "INR",
            "tax_amount": "0.00",
        }

    def _body(self, pk):
        return {
            "id": pk,
            "order_number": f"ORD-2026-{pk:08d}",
            "user": self.user.pk,
            "guest_email": "",
            "full_name": "Asha Rao",
            "phone": "9999999999",
            "address": "1 Lane",
            "city": "Pune",
            "state": "MH",
            "pincode": "411001",
            "status": "pending",
            "payment_status": "pending",
            "fulfilment_status": "unfulfilled",
            "payment_method": "prepaid",
            "coupon": f"SAVE{pk}",
            "discount_amount": "1.00",
            "total_amount": "31.00",
            "tax_amount": "0.00",
            "tax_inclusive": True,
            "shipping_method": f"method-{pk}",
            "shipping_amount": "2.00",
            "shipping_method_code": f"method-{pk}",
            "currency": "INR",
            "items": [
                self._item(pk * 10 + 1, "First", 1, "10.00"),
                self._item(pk * 10 + 2, "Second", 2, "20.00"),
            ],
            "created_at": STAMP,
            "updated_at": STAMP,
            "paid_at": None,
            "fulfilled_at": None,
            "shipped_at": None,
            "delivered_at": None,
            "cancelled_at": None,
            "refunded_at": None,
        }

    def _get(self, path, queries):
        with self.assertNumQueries(queries):
            res = self.client.get(path)
        self.assertEqual(res.status_code, 200, res.data)
        return res.json()

    def test_history_of_one_order(self):
        self._order(901)

        body = self._get("/api/v1/store/orders/", 3)

        self.assertEqual(body["results"], [self._body(901)])

    def test_history_of_many_orders_is_own_only_at_the_same_cost(self):
        for pk in (901, 902, 903, 904, 905):
            self._order(pk)
        self._order(906, user=self.make_user(username="other"))

        body = self._get("/api/v1/store/orders/", 3)

        self.assertEqual(body["count"], 5)
        self.assertEqual(
            body["results"], [self._body(pk) for pk in (905, 904, 903, 902, 901)]
        )

    def test_detail(self):
        self._order(901)

        self.assertEqual(self._get("/api/v1/store/orders/901/", 2), self._body(901))

    def test_admin_list_costs_the_same_for_one_and_many(self):
        self.client.force_authenticate(self.make_staff())
        self._order(901)
        # Role lookup, page count, orders, items.
        one = self._get("/api/v1/admin/orders/", 4)
        for pk in (902, 903, 904, 905):
            self._order(pk)
        many = self._get("/api/v1/admin/orders/", 4)

        self.assertEqual(one["results"], [self._body(901)])
        self.assertEqual(
            many["results"], [self._body(pk) for pk in (905, 904, 903, 902, 901)]
        )

    def test_admin_list_filters_cost_no_extra_query(self):
        self.client.force_authenticate(self.make_staff())
        self._order(901)
        status = self._body(901)["status"]

        body = self._get(
            f"/api/v1/admin/orders/?status={status}&created_after=2000-01-01", 4
        )

        self.assertEqual(body["results"], [self._body(901)])

    def test_admin_detail(self):
        self.client.force_authenticate(self.make_staff())
        self._order(901)

        self.assertEqual(self._get("/api/v1/admin/orders/901/", 3), self._body(901))

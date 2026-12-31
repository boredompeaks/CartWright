"""Property-based tests for the order admin's status, cancel and display rules."""

from decimal import Decimal

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.contrib.messages.storage.cookie import CookieStorage
from django.test import RequestFactory, SimpleTestCase, tag
from hypothesis import example, given, settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase

from orders.admin import OrderAdmin
from orders.admin.order.model_admin import SHORT_ADDRESS_MAX_LENGTH
from orders.models import Order, OrderStatusEvent
from orders.state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    PAYMENT_STATUS_CHOICES,
    fulfilment_for_status,
    precondition_failures,
    transition_allowed,
)

STATUSES = st.sampled_from([value for value, _ in Order.STATUS_CHOICES])
PAYMENTS = st.sampled_from([value for value, _ in PAYMENT_STATUS_CHOICES])
BULK_TARGETS = st.sampled_from(["confirmed", "shipped", "delivered"])


def _admin():
    return OrderAdmin(Order, AdminSite(name="admin"))


class _OrderCase(TestCase):
    def boss(self):
        return User.objects.get_or_create(
            username="boss", defaults={"is_staff": True, "is_superuser": True}
        )[0]

    def request(self):
        request = RequestFactory().post("/")
        request.user = self.boss()
        request._messages = CookieStorage(request)
        return request

    def order(self, status, payment_status):
        return Order.objects.create(
            user=self.boss(),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("100.00"),
            status=status,
            payment_status=payment_status,
        )

    def assert_moved_or_untouched(self, order, old, new, moved):
        order.refresh_from_db()
        self.assertEqual(order.status, new if moved else old)
        events = OrderStatusEvent.objects.filter(order=order)
        self.assertEqual(events.count(), 1 if moved and old != new else 0)
        if moved and old != new:
            self.assertEqual(order.fulfilment_status, fulfilment_for_status(new))


@tag("orders")
class StatusChangeProperties(_OrderCase):
    @settings(max_examples=60, deadline=None)
    @given(old=STATUSES, payment=PAYMENTS, new=STATUSES)
    def test_change_form_moves_only_what_the_machine_allows(self, old, payment, new):
        order = self.order(old, payment)
        order.status = new
        legal = transition_allowed(old, new) and not precondition_failures(order, new)
        held = (
            old == "pending"
            and new == "cancelled"
            and payment in CAPTURED_MONEY_PAYMENT_STATUSES
        )

        _admin().save_model(self.request(), order, None, True)

        self.assert_moved_or_untouched(order, old, new, legal and not held)

    @settings(max_examples=60, deadline=None)
    @given(old=STATUSES, payment=PAYMENTS, new=BULK_TARGETS)
    def test_bulk_action_moves_only_what_the_machine_allows(self, old, payment, new):
        order = self.order(old, payment)
        legal = (
            old != new
            and transition_allowed(old, new)
            and not precondition_failures(order, new)
        )
        action = getattr(_admin(), f"mark_{new}")

        action(self.request(), Order.objects.filter(pk=order.pk))

        self.assert_moved_or_untouched(order, old, new, legal)

    @settings(max_examples=40, deadline=None)
    @given(rows=st.lists(st.tuples(STATUSES, PAYMENTS), min_size=1, max_size=5))
    def test_cancel_does_exactly_what_its_confirmation_promised(self, rows):
        orders = [self.order(*row) for row in rows]
        selection = Order.objects.filter(pk__in=[order.pk for order in orders])
        admin, request = _admin(), self.request()
        promised = {
            row["label"]
            for row in admin.confirmation_details(
                request, "cancel_pending", selection.order_by("pk")
            )["rows"]
            if dict(row["fields"])["Resulting state"].endswith("→ cancelled")
        }

        admin.cancel_pending(request, selection)

        for order, (old, payment) in zip(orders, rows, strict=True):
            expected = (
                old == "pending"
                and payment not in CAPTURED_MONEY_PAYMENT_STATUSES
                and payment != "cod_collected"
            )
            self.assertEqual(str(order) in promised, expected)
            self.assert_moved_or_untouched(order, old, "cancelled", expected)


@tag("orders")
class ShortAddressProperties(SimpleTestCase):
    @given(address=st.text(max_size=200))
    @example(address="x" * 200)
    def test_preview_is_one_bounded_line(self, address):
        preview = _admin().short_address(Order(address=address))
        flat = " ".join(address.split())

        self.assertLessEqual(len(preview), SHORT_ADDRESS_MAX_LENGTH)
        self.assertEqual(preview, " ".join(preview.split()))
        if len(flat) <= SHORT_ADDRESS_MAX_LENGTH:
            self.assertEqual(preview, flat)
        else:
            self.assertTrue(preview.endswith("…"))
            self.assertTrue(flat.startswith(preview[:-1]))

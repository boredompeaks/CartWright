"""Property tests for the invariants ``Order.save`` enforces."""

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase

from orders.models import (
    ORDER_EVENT_TIMESTAMP_FIELDS,
    ORDER_FULL_SAVE_EXCLUDED_FIELDS,
    Order,
)
from orders.state import (
    FULFILMENT_STATUS_CHOICES,
    PAYMENT_METHOD_CHOICES,
    PAYMENT_STATUS_CHOICES,
    STATUS_CHOICES,
    fulfilment_transition_allowed,
    payment_transition_allowed,
    transition_allowed,
)

LIFECYCLE = ("status", "payment_status", "fulfilment_status")


def values(choices):
    return st.sampled_from([value for value, _ in choices])


lifecycles = st.fixed_dictionaries(
    {
        "status": values(STATUS_CHOICES),
        "payment_status": values(PAYMENT_STATUS_CHOICES),
        "fulfilment_status": values(FULFILMENT_STATUS_CHOICES),
    }
)
methods = values(PAYMENT_METHOD_CHOICES)
partial_fields = st.one_of(
    st.none(), st.sets(st.sampled_from([*LIFECYCLE, "city"]), min_size=1)
)
profile = settings(max_examples=150, deadline=None, derandomize=True)


def make_order(**fields):
    return Order.objects.create(
        guest_email="buyer@example.com",
        guest_token="t" * 32,
        full_name="Buyer",
        phone="9999999999",
        address="1 Road",
        city="Pune",
        state="MH",
        pincode="411001",
        total_amount=Decimal("100.00"),
        **fields,
    )


def row(order):
    return Order.objects.filter(pk=order.pk).values().get()


def illegal_edge(before, after, written, method):
    unpaid_cod_cancel = (
        before["status"] == "confirmed"
        and after["status"] == "cancelled"
        and before["payment_status"] == "cod_pending"
        and method == "cod"
    )
    checks = {
        "status": unpaid_cod_cancel
        or transition_allowed(before["status"], after["status"]),
        "payment_status": payment_transition_allowed(
            before["payment_status"], after["payment_status"]
        ),
        "fulfilment_status": fulfilment_transition_allowed(
            before["fulfilment_status"], after["fulfilment_status"]
        ),
    }
    return any(not checks[column] for column in written)


class OrderSaveProperties(TestCase):
    @profile
    @given(before=lifecycles, after=lifecycles, method=methods, fields=partial_fields)
    def test_a_save_is_legal_or_writes_nothing(self, before, after, method, fields):
        order = make_order(payment_method=method, **before)
        stored = row(order)
        for column, value in after.items():
            setattr(order, column, value)
        if fields is None:  # a full save never writes payment_status
            written = {"status", "fulfilment_status"}
        else:
            written = set(LIFECYCLE) & fields
        try:
            order.save(update_fields=fields)
        except ValueError:
            self.assertEqual(row(order), stored)
            return
        self.assertFalse(illegal_edge(before, after, written, method))
        for column in LIFECYCLE:
            expected = after[column] if column in written else before[column]
            self.assertEqual(row(order)[column], expected)

    @profile
    @given(state=lifecycles, method=methods, city=st.text("abc", max_size=20))
    def test_resaving_an_unchanged_lifecycle_is_accepted(self, state, method, city):
        order = make_order(payment_method=method, **state)
        order.city = city
        order.save()
        self.assertEqual(row(order)["city"], city)

    @profile
    @given(columns=st.sets(st.sampled_from(ORDER_EVENT_TIMESTAMP_FIELDS), min_size=1))
    def test_a_stale_save_never_erases_an_event_stamp(self, columns):
        order = make_order()
        stale = Order.objects.get(pk=order.pk)
        stamp = timezone.now() - timedelta(days=1)
        Order.objects.filter(pk=order.pk).update(**dict.fromkeys(columns, stamp))
        stale.save()
        for column in columns:
            self.assertEqual(row(order)[column], stamp)

    @profile
    @given(reference=st.text("abc123", min_size=1, max_size=20))
    def test_a_full_save_refuses_a_gateway_edit(self, reference):
        order = make_order()
        stored = row(order)
        order.razorpay_order_id = reference
        with self.assertRaises(ValueError):
            order.save()
        self.assertEqual(row(order), stored)

    @profile
    @given(reference=st.text("abc123", min_size=1, max_size=20))
    def test_a_stale_full_save_keeps_committed_gateway_columns(self, reference):
        order = make_order()
        stale = Order.objects.get(pk=order.pk)
        Order.objects.filter(pk=order.pk).update(razorpay_order_id=reference)
        stored = row(order)
        stale.save()
        for column in ORDER_FULL_SAVE_EXCLUDED_FIELDS:
            self.assertEqual(row(order)[column], stored[column])

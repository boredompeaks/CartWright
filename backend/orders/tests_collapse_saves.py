"""#66 slice 3: a lifecycle change is ONE persisted Order UPDATE.

The two-step writers persisted a split row inside the transaction (status
moved, dimension still stale), and the S2 edge check then ran against that
intermediate row. These pins record the row after every ``Order.save()`` a
lifecycle request performs -- and the exact ``update_fields`` that save wrote --
so each collapsed save must write its FULL lifecycle field set in one UPDATE,
not merely end up with the right values.
"""

from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db.models.signals import post_save
from django.test import tag

from common.roles import ROLE_SUPPORT
from orders.models import Order, OrderStatusEvent
from orders.tests import OrderTestBase, _attach_order_item

LIFECYCLE_COLUMNS = (
    "status",
    "payment_status",
    "fulfilment_status",
    "cancelled_at",
    "paid_at",
    "shipped_at",
    "fulfilled_at",
    "razorpay_payment_id",
)


@tag("orders")
class CollapseSavesTests(OrderTestBase):
    def _record_persisted_states(self, order):
        """Every row state and written field set an ``Order.save()`` persists.

        The row is re-read from the database, so a field the save did not list
        in ``update_fields`` keeps its stored value here even when the
        in-memory instance already carries the new one: value assertions alone
        cannot see such a drop when the new value equals the stored one.
        """
        states = []

        def receiver(sender, instance, using, update_fields=None, **kwargs):
            if instance.pk != order.pk:
                return
            state = (
                Order.objects.using(using)
                .filter(pk=order.pk)
                .values(*LIFECYCLE_COLUMNS, "updated_at")
                .get()
            )
            state["written"] = (
                None if update_fields is None else frozenset(update_fields)
            )
            states.append(state)

        post_save.connect(receiver, sender=Order)
        self.addCleanup(post_save.disconnect, receiver, sender=Order)
        return states

    def _assert_one_save(self, states, order, *, written, updated_at_before):
        """Exactly one save happened, it wrote ``written``, and the row agrees."""
        self.assertEqual(len(states), 1, states)
        state = states[0]
        self.assertEqual(state["written"], frozenset(written))
        self.assertGreater(state["updated_at"], updated_at_before)
        order.refresh_from_db()
        for column in (*LIFECYCLE_COLUMNS, "updated_at"):
            self.assertEqual(getattr(order, column), state[column], column)
        return state

    def _support_client(self):
        user = User.objects.create_user(
            "collapse_support",
            "collapse_support@example.com",
            "S3cure-Passphrase!",
        )
        user.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(user)
        return client

    def _direct_order(self, **overrides):
        fields = {
            "user": self.buyer,
            "full_name": "Collapse Buyer",
            "phone": "1",
            "address": "a",
            "city": "c",
            "state": "s",
            "pincode": "1",
            "total_amount": Decimal("10.00"),
        }
        fields.update(overrides)
        return Order.objects.create(**fields)

    def test_fulfil_persists_status_and_fulfilment_in_one_row_state(self):
        order = self._direct_order(status="confirmed", payment_status="captured")
        _attach_order_item(order, self.product)
        client = self._support_client()
        updated_at_before = order.updated_at
        states = self._record_persisted_states(order)

        res = client.post(f"/api/v1/admin/orders/{order.id}/fulfill/")

        self.assertEqual(res.status_code, 200, res.data)
        # Base persists (shipped, captured, unfulfilled) first: a row whose
        # status and fulfilment dimension disagree. Head persists only the
        # final tuple, and update_fields names every column of it (the model
        # appends the fulfilment event stamps); a dropped field would leave the
        # stored value behind.
        state = self._assert_one_save(
            states,
            order,
            written={
                "status",
                "fulfilment_status",
                "updated_at",
                "shipped_at",
                "fulfilled_at",
            },
            updated_at_before=updated_at_before,
        )
        self.assertEqual(state["status"], "shipped")
        self.assertEqual(state["payment_status"], "captured")
        self.assertEqual(state["fulfilment_status"], "fulfilled")
        self.assertIsNotNone(state["shipped_at"])
        self.assertIsNotNone(state["fulfilled_at"])
        self.assertIsNone(state["cancelled_at"])
        self.assertIsNone(state["paid_at"])
        self.assertIsNone(state["razorpay_payment_id"])
        self.assertEqual(OrderStatusEvent.objects.filter(order=order).count(), 1)

    def test_cancel_persists_status_and_fulfilment_in_one_row_state(self):
        order = self._direct_order()
        client = self._support_client()
        updated_at_before = order.updated_at
        states = self._record_persisted_states(order)

        res = client.post(f"/api/v1/admin/orders/{order.id}/cancel/")

        self.assertEqual(res.status_code, 200, res.data)
        # Base persists the same tuple twice (status+cancelled_at, then
        # fulfilment): two writes for one transition. The stored fulfilment is
        # already "unfulfilled", so only the written-field set can prove the
        # collapsed save still assigns it.
        state = self._assert_one_save(
            states,
            order,
            written={
                "status",
                "cancelled_at",
                "fulfilment_status",
                "updated_at",
            },
            updated_at_before=updated_at_before,
        )
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(state["payment_status"], "pending")
        self.assertEqual(state["fulfilment_status"], "unfulfilled")
        self.assertIsNotNone(state["cancelled_at"])
        self.assertIsNone(state["paid_at"])
        self.assertIsNone(state["shipped_at"])
        self.assertIsNone(state["fulfilled_at"])
        self.assertIsNone(state["razorpay_payment_id"])
        self.assertEqual(OrderStatusEvent.objects.filter(order=order).count(), 1)

    def test_verify_persists_status_and_payment_in_one_row_state(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_COLLAPSE")
        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        updated_at_before = order.updated_at
        events_before = OrderStatusEvent.objects.filter(order=order).count()
        states = self._record_persisted_states(order)

        res = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_COLLAPSE",
                "razorpay_signature": "sig",
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200, res.data)
        # Base persists (confirmed, pending, unfulfilled) first: confirmed
        # with the payment dimension still pending. Head writes the captured
        # tuple in one UPDATE; every field of it must be named.
        state = self._assert_one_save(
            states,
            order,
            written={
                "status",
                "payment_status",
                "razorpay_payment_id",
                "paid_at",
                "updated_at",
            },
            updated_at_before=updated_at_before,
        )
        self.assertEqual(state["status"], "confirmed")
        self.assertEqual(state["payment_status"], "captured")
        self.assertEqual(state["fulfilment_status"], "unfulfilled")
        self.assertEqual(state["razorpay_payment_id"], "pay_COLLAPSE")
        self.assertIsNotNone(state["paid_at"])
        self.assertIsNone(state["cancelled_at"])
        self.assertIsNone(state["shipped_at"])
        self.assertIsNone(state["fulfilled_at"])
        self.assertEqual(
            OrderStatusEvent.objects.filter(order=order).count(),
            events_before + 1,
        )

"""#66 slice 3: a lifecycle change is ONE persisted Order UPDATE.

The two-step writers persisted a split row inside the transaction (status
moved, dimension still stale), and the S2 edge check then ran against that
intermediate row. These pins record the row after every ``Order.save()`` a
lifecycle request performs: exactly one state may be persisted, it must be
the final tuple, and the explicit ``updated_at`` hop must move it.
"""

from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.db.models.signals import post_save
from django.test import tag

from common.roles import ROLE_SUPPORT
from orders.models import Order, OrderStatusEvent
from orders.tests import OrderTestBase, _attach_order_item


@tag("orders")
class CollapseSavesTests(OrderTestBase):
    def _record_persisted_states(self, order):
        """Every row state an ``Order.save()`` persists for ``order`` from now on."""
        states = []

        def receiver(sender, instance, using, **kwargs):
            if instance.pk != order.pk:
                return
            states.append(
                Order.objects.using(using)
                .filter(pk=order.pk)
                .values_list("status", "payment_status", "fulfilment_status")
                .get()
            )

        post_save.connect(receiver, sender=Order)
        self.addCleanup(post_save.disconnect, receiver, sender=Order)
        return states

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

        res = client.post(f"/api/admin/orders/{order.id}/fulfill/")

        self.assertEqual(res.status_code, 200, res.data)
        # Base persists (shipped, captured, unfulfilled) first: a row whose
        # status and fulfilment dimension disagree. Head persists only the
        # final tuple.
        self.assertEqual(states, [("shipped", "captured", "fulfilled")])
        order.refresh_from_db()
        self.assertEqual(OrderStatusEvent.objects.filter(order=order).count(), 1)
        # auto_now columns stay out of an update_fields save unless listed.
        self.assertGreater(order.updated_at, updated_at_before)

    def test_cancel_persists_status_and_fulfilment_in_one_row_state(self):
        order = self._direct_order()
        client = self._support_client()
        updated_at_before = order.updated_at
        states = self._record_persisted_states(order)

        res = client.post(f"/api/admin/orders/{order.id}/cancel/")

        self.assertEqual(res.status_code, 200, res.data)
        # Base persists the same tuple twice (status+cancelled_at, then
        # fulfilment): two writes for one transition.
        self.assertEqual(states, [("cancelled", "pending", "unfulfilled")])
        order.refresh_from_db()
        self.assertEqual(OrderStatusEvent.objects.filter(order=order).count(), 1)
        self.assertGreater(order.updated_at, updated_at_before)

    def test_verify_persists_status_and_payment_in_one_row_state(self):
        order = self.create_order()
        self.razorpay_mock(order_id="order_COLLAPSE")
        res = self.client.post(
            "/api/orders/payment/", {"order_id": order.id}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        updated_at_before = order.updated_at
        events_before = OrderStatusEvent.objects.filter(order=order).count()
        states = self._record_persisted_states(order)

        res = self.client.post(
            "/api/orders/payment/verify/",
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
        # with the payment dimension still pending. Head persists only the
        # captured tuple.
        self.assertEqual(states, [("confirmed", "captured", "unfulfilled")])
        order.refresh_from_db()
        self.assertEqual(
            OrderStatusEvent.objects.filter(order=order).count(),
            events_before + 1,
        )
        self.assertGreater(order.updated_at, updated_at_before)

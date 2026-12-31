"""Refund FSM + Order hardening pins (#167/#168/#183, #66 slice).

Every oracle below is a hand-written literal. Base failures (pre-PR):
helper/attestations/Order QS+save guards/re-drive did not exist, the
webhook adopted PENDING rows, and expired-reopen ignored explicit amounts.
"""

import itertools
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.test import RequestFactory, tag
from django.utils import timezone

from common.roles import ROLE_FINANCE
from common.testing import ApiTestCase
from orders import state as order_state
from orders.models import (
    Order,
    OrderItem,
    PaymentEvent,
    Refund,
    ReturnRequest,
    ReturnRequestLine,
)
from orders.provider import (
    REFUND_ATTEMPT_NOTE,
    ProviderRefundNotFound,
    RefundRecord,
)
from orders.refunds import (
    REFUND_ALLOWED_TRANSITIONS,
    RefundGatewayError,
    RefundRefused,
    Reservation,
    apply_refund_to_payment,
    gateway_refund_key,
    issue_refund,
    reserve_refund,
    settle_refund,
    transition_refund,
    verify_expired_reopen,
)
from orders.refunds import gateway as refund_gateway
from orders.refunds import settlement as refund_settlement
from orders.returns import (
    ReturnTransitionRefused,
    redrive_approved_return_refund,
    transition_return,
)


@tag("orders")
class RefundFSMBase(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("fsm-buyer")
        self.finance = User.objects.create_user(
            "fsm-fin", "fsm-fin@example.com", "S3cure-Passphrase!"
        )
        self.finance.is_staff = True
        self.finance.save(update_fields=["is_staff"])
        self.finance.groups.add(Group.objects.get_or_create(name=ROLE_FINANCE)[0])
        self._seq = itertools.count(1)

    def request_by(self, user=None):
        request = RequestFactory().post("/")
        request.user = user or self.finance
        return request

    def captured_order(self, total="900.00"):
        n = next(self._seq)
        return Order.objects.create(
            user=self.buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal(total),
            paid_at=timezone.now(),
            razorpay_order_id=f"order_FSM{n}",
            razorpay_payment_id=f"pay_FSM{n}",
        )

    def refund_row(self, order, *, amount="100.00", status=Refund.Status.PENDING, **kw):
        defaults = {
            "order": order,
            "amount": Decimal(amount),
            "reason": "fsm fixture",
            "kind": Refund.Kind.PARTIAL,
            "status": status,
            "actor": self.finance,
        }
        defaults.update(kw)
        return Refund.objects.create(**defaults)

    def gateway(self, prefix="rfnd_FSM"):
        client = self.razorpay_mock()
        counter = itertools.count(1)
        client.refund.create.side_effect = lambda *_a, **_k: {
            "id": f"{prefix}{next(counter)}",
            "status": "processed",
        }
        return client


@tag("orders")
class RefundFSMMatrixTests(RefundFSMBase):
    def test_the_table_is_the_literal(self):
        self.assertEqual(
            {k: set(v) for k, v in REFUND_ALLOWED_TRANSITIONS.items()},
            {
                "pending": {"processed", "failed"},
                "failed": {"pending"},
                "processed": set(),
            },
        )

    def test_pending_to_processed_and_failed_are_legal(self):
        order = self.captured_order()
        row = self.refund_row(order)
        self.assertEqual(
            transition_refund(
                row,
                Refund.Status.PROCESSED,
                expected_from=Refund.Status.PENDING,
                gateway_refund_id="rfnd_M1",
            ),
            1,
        )
        # The held instance is synced by the helper itself, no refresh needed.
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_M1")
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_M1")

        row2 = self.refund_row(order)
        self.assertEqual(
            transition_refund(
                row2,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                attestation="provider_refused",
                failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            ),
            1,
        )
        row2.refresh_from_db()
        self.assertEqual(row2.status, "failed")
        self.assertEqual(row2.failure_code, "provider_refused")

    def test_reservation_expired_failure_is_sweep_only(self):
        order = self.captured_order()
        row = self.refund_row(order)
        with self.assertRaises(ValueError) as caught:
            transition_refund(
                row,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            )
        self.assertEqual(
            str(caught.exception),
            "Refund ->FAILED(reservation_expired) is the sweep caller's edge only.",
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        self.assertIsNone(row.failure_code)
        self.assertEqual(
            transition_refund(
                row,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                attestation="sweep",
                failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            ),
            1,
        )
        row.refresh_from_db()
        self.assertEqual(row.failure_code, "reservation_expired")

    def test_failed_to_pending_requires_attestation(self):
        order = self.captured_order()
        row = self.refund_row(
            order,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )
        with self.assertRaises(ValueError) as caught:
            transition_refund(
                row, Refund.Status.PENDING, expected_from=Refund.Status.FAILED
            )
        self.assertEqual(
            str(caught.exception),
            "Refund FAILED->PENDING requires provider_refused_locked_retry "
            "or expired_reopen_verified attestation.",
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        self.assertEqual(
            transition_refund(
                row,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation="provider_refused_locked_retry",
            ),
            1,
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")

        row2 = self.refund_row(
            order,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
        )
        self.assertEqual(
            transition_refund(
                row2,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation="expired_reopen_verified",
            ),
            1,
        )

    def test_processed_exits_only_via_attested_exemptions(self):
        order = self.captured_order()
        row = self.refund_row(order, status=Refund.Status.PROCESSED)
        with self.assertRaises(ValueError) as caught:
            transition_refund(
                row, Refund.Status.PENDING, expected_from=Refund.Status.PROCESSED
            )
        self.assertEqual(
            str(caught.exception),
            "Refund cannot move from 'processed' to 'pending'. "
            "Allowed from 'processed': [].",
        )
        with self.assertRaises(ValueError):
            transition_refund(
                row,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PROCESSED,
                attestation="sweep",
                failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            )
        with self.assertRaises(ValueError):
            transition_refund(
                row, Refund.Status.PROCESSED, expected_from=Refund.Status.PROCESSED
            )
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(
            transition_refund(
                row,
                Refund.Status.PENDING,
                expected_from=Refund.Status.PROCESSED,
                attestation="coalesce_restore",
                gateway_refund_id=None,
            ),
            1,
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")

    def test_failed_to_processed_only_via_force_settle(self):
        order = self.captured_order()
        row = self.refund_row(order, status=Refund.Status.FAILED)
        with self.assertRaises(ValueError):
            transition_refund(
                row, Refund.Status.PROCESSED, expected_from=Refund.Status.FAILED
            )
        self.assertEqual(
            transition_refund(
                row,
                Refund.Status.PROCESSED,
                expected_from=Refund.Status.FAILED,
                attestation="force_settle",
                gateway_refund_id="rfnd_FORCE1",
            ),
            1,
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.gateway_refund_id, "rfnd_FORCE1")

    def test_create_only_at_pending_or_processed(self):
        order = self.captured_order()
        failed = Refund(
            order=order, amount=Decimal("10.00"), reason="x", kind=Refund.Kind.PARTIAL
        )
        with self.assertRaises(ValueError) as caught:
            transition_refund(failed, Refund.Status.FAILED, expected_from=None)
        self.assertEqual(
            str(caught.exception),
            "Refund cannot be created at 'failed'; allowed: "
            "[Refund.Status.PENDING, Refund.Status.PROCESSED].",
        )
        self.assertEqual(Refund.objects.filter(order=order).count(), 0)
        made = Refund(
            order=order, amount=Decimal("10.00"), reason="x", kind=Refund.Kind.PARTIAL
        )
        self.assertEqual(
            transition_refund(made, Refund.Status.PROCESSED, expected_from=None), 1
        )
        self.assertEqual(made.status, "processed")

    def test_conditional_update_miss_returns_zero_and_writes_nothing(self):
        order = self.captured_order()
        row = self.refund_row(order)  # PENDING, expected_from claims FAILED
        self.assertEqual(
            transition_refund(
                row,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation="provider_refused_locked_retry",
            ),
            0,
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")

    def test_refund_save_guard_mirrors_return_request(self):
        order = self.captured_order()
        row = self.refund_row(order, status=Refund.Status.PROCESSED)
        row.status = Refund.Status.PENDING
        with self.assertRaises(ValueError) as caught:
            row.save()
        self.assertEqual(
            str(caught.exception),
            f"Refund #{row.pk} cannot move from 'processed' to 'pending'. "
            "Allowed from 'processed': nothing.",
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        # A save that does not write status is not edge-checked.
        row.status = Refund.Status.FAILED
        row.reason = "annotated only"
        row.save(update_fields=["reason"])
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.reason, "annotated only")
        # Legal instance edge passes.
        pending = self.refund_row(order)
        pending.status = Refund.Status.PROCESSED
        pending.save()
        pending.refresh_from_db()
        self.assertEqual(pending.status, "processed")


@tag("orders")
class OrderHardeningTests(RefundFSMBase):
    def test_queryset_update_refuses_the_three_columns(self):
        order = self.captured_order()
        for column in ("status", "payment_status", "fulfilment_status"):
            with self.assertRaises(ValueError) as caught:
                Order.objects.filter(pk=order.pk).update(**{column: "x"})
            self.assertEqual(
                str(caught.exception),
                "Order queryset update() refuses lifecycle column(s) "
                f"{column}; move them through an instance save() on a locked "
                "row, which checks the state machine.",
            )
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.fulfilment_status, "unfulfilled")

    def test_queryset_bulk_update_refuses_the_three_columns(self):
        order = self.captured_order()
        for column in ("status", "payment_status", "fulfilment_status"):
            with self.assertRaises(ValueError) as caught:
                Order.objects.bulk_update([order], [column])
            self.assertEqual(
                str(caught.exception),
                "Order queryset bulk_update() refuses lifecycle column(s) "
                f"{column}; move them through an instance save() on a locked "
                "row, which checks the state machine.",
            )
        # Non-lifecycle columns stay updatable through the queryset.
        order.total_amount = Decimal("901.00")
        Order.objects.bulk_update([order], ["total_amount"])
        order.refresh_from_db()
        self.assertEqual(order.total_amount, Decimal("901.00"))

    def test_illegal_status_edge_refused_on_instance_save(self):
        order = self.captured_order()  # confirmed
        order.status = "delivered"  # confirmed -> delivered is not an edge
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move status from 'confirmed' to 'delivered'.",
        )
        # A full save writes status too, so the same edge is refused there.
        with self.assertRaises(ValueError):
            order.save()
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")

    def test_illegal_payment_edge_refused_on_instance_save(self):
        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="400001",
            status="pending",
            payment_status="pending",
            total_amount=Decimal("10.00"),
        )
        order.payment_status = "refunded"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["payment_status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move payment_status from 'pending' to 'refunded'.",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_legal_edges_and_self_save_and_create_pass(self):
        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="400001",
            status="pending",
            payment_status="pending",
            total_amount=Decimal("10.00"),
        )
        order.status = "confirmed"
        order.payment_status = "captured"
        order.save(update_fields=["status", "payment_status"])
        order.save(update_fields=["status"])  # self-transition
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")

    def test_only_the_written_column_is_checked(self):
        order = self.captured_order()  # confirmed/captured
        order.status = "cancelled"  # illegal in memory, but not written here
        order.payment_status = "partially_refunded"  # legal edge
        order.save(update_fields=["payment_status"])
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "partially_refunded")

    # --- #66 slice 2: fulfilment FSM (edge table + save() guard) ---
    # Hand-written literals throughout: the expected matrix below is the
    # contract, never recomputed from the implementation. Create is
    # unchecked (initial value, like status/payment), which is how the
    # illegal-start fixtures below are built.

    def _order_with_fulfilment(self, fulfilment):
        return Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="400001",
            status="pending",
            payment_status="pending",
            fulfilment_status=fulfilment,
            total_amount=Decimal("10.00"),
        )

    def test_fulfilment_edge_table_and_helper_are_the_literals(self):
        self.assertEqual(
            {k: set(v) for k, v in order_state.FULFILMENT_ALLOWED_TRANSITIONS.items()},
            {
                "unfulfilled": {"partially_fulfilled", "fulfilled"},
                "partially_fulfilled": {"fulfilled"},
                "fulfilled": set(),
            },
        )
        expected = {
            ("unfulfilled", "unfulfilled"): True,
            ("unfulfilled", "partially_fulfilled"): True,
            ("unfulfilled", "fulfilled"): True,
            ("partially_fulfilled", "unfulfilled"): False,
            ("partially_fulfilled", "partially_fulfilled"): True,
            ("partially_fulfilled", "fulfilled"): True,
            ("fulfilled", "unfulfilled"): False,
            ("fulfilled", "partially_fulfilled"): False,
            ("fulfilled", "fulfilled"): True,
        }
        for (old, new), allowed in expected.items():
            with self.subTest(old=old, new=new):
                self.assertEqual(
                    order_state.fulfilment_transition_allowed(old, new), allowed
                )
        # Unknown source value: only the self-move passes, mirroring the
        # status/payment helpers.
        self.assertFalse(
            order_state.fulfilment_transition_allowed("bogus", "fulfilled")
        )
        self.assertTrue(order_state.fulfilment_transition_allowed("bogus", "bogus"))

    def test_illegal_fulfilment_edges_refused_on_instance_save(self):
        for old, new in (
            ("partially_fulfilled", "unfulfilled"),
            ("fulfilled", "unfulfilled"),
            ("fulfilled", "partially_fulfilled"),
        ):
            with self.subTest(old=old, new=new):
                order = self._order_with_fulfilment(old)
                order.fulfilment_status = new
                with self.assertRaises(ValueError) as caught:
                    order.save(update_fields=["fulfilment_status"])
                self.assertEqual(
                    str(caught.exception),
                    f"Order #{order.pk} cannot move fulfilment_status from "
                    f"'{old}' to '{new}'.",
                )
                order.refresh_from_db()
                self.assertEqual(order.fulfilment_status, old)

    def test_legal_fulfilment_edges_pass_on_instance_save(self):
        # Includes the one-step unfulfilled -> fulfilled jump every current
        # writer relies on, plus every self-move.
        for old, new in (
            ("unfulfilled", "partially_fulfilled"),
            ("unfulfilled", "fulfilled"),
            ("partially_fulfilled", "fulfilled"),
            ("unfulfilled", "unfulfilled"),
            ("partially_fulfilled", "partially_fulfilled"),
            ("fulfilled", "fulfilled"),
        ):
            with self.subTest(old=old, new=new):
                order = self._order_with_fulfilment(old)
                order.fulfilment_status = new
                order.save(update_fields=["fulfilment_status"])
                order.refresh_from_db()
                self.assertEqual(order.fulfilment_status, new)

    def test_fulfilment_edge_checked_on_full_save_too(self):
        # A full save writes fulfilment_status (it is not an excluded
        # field), so the guard runs there exactly as for status.
        order = self._order_with_fulfilment("fulfilled")
        order.fulfilment_status = "unfulfilled"
        with self.assertRaises(ValueError) as caught:
            order.save()
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move fulfilment_status from "
            "'fulfilled' to 'unfulfilled'.",
        )
        order.refresh_from_db()
        self.assertEqual(order.fulfilment_status, "fulfilled")
        # The legal jump passes on a full save too.
        jumper = self._order_with_fulfilment("unfulfilled")
        jumper.fulfilment_status = "fulfilled"
        jumper.save()
        jumper.refresh_from_db()
        self.assertEqual(jumper.fulfilment_status, "fulfilled")

    def test_only_the_written_fulfilment_column_is_checked(self):
        order = self._order_with_fulfilment("fulfilled")
        order.fulfilment_status = "unfulfilled"  # illegal, but not written here
        order.save(update_fields=["status"])  # status self-move passes
        order.refresh_from_db()
        self.assertEqual(order.fulfilment_status, "fulfilled")

    # --- #66 slice 5: preconditions + joint guard inside save() ---
    # Hand-written literals again: the expected joint data/messages below are
    # the contract, never recomputed from the implementation.

    def _lifecycle_order(
        self,
        *,
        status="pending",
        payment="pending",
        fulfilment="unfulfilled",
        method="prepaid",
        held=False,
    ):
        return Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="400001",
            status=status,
            payment_status=payment,
            fulfilment_status=fulfilment,
            payment_method=method,
            held_for_refund_at=timezone.now() if held else None,
            total_amount=Decimal("10.00"),
        )

    def _add_item(self, order):
        return OrderItem.objects.create(
            order=order,
            product_name="Thing",
            price=Decimal("10.00"),
            quantity=1,
            subtotal=Decimal("10.00"),
        )

    def test_joint_guard_rules_are_the_literals(self):
        self.assertEqual(
            {
                status: [(dim, set(values)) for dim, values, _ in rules]
                for status, rules in order_state.JOINT_GUARD_RULES.items()
            },
            {
                "cancelled": [
                    ("payment_status", {"captured", "partially_refunded"}),
                    ("fulfilment_status", {"partially_fulfilled", "fulfilled"}),
                ]
            },
        )
        expected_legal = {
            # (status, payment, fulfilment) -> legal?
            ("cancelled", "captured", "unfulfilled"): False,
            ("cancelled", "partially_refunded", "unfulfilled"): False,
            ("cancelled", "captured", "fulfilled"): False,
            ("cancelled", "refunded", "unfulfilled"): True,
            ("cancelled", "cod_pending", "unfulfilled"): True,
            ("cancelled", "pending", "partially_fulfilled"): False,
            # Enumerated exceptions stay legal: held capture, COD, RTO.
            ("pending", "captured", "unfulfilled"): True,
            ("confirmed", "cod_pending", "unfulfilled"): True,
            ("delivered", "cod_refused", "fulfilled"): True,
            ("delivered", "refunded", "fulfilled"): True,
        }
        for (status, payment, fulfilment), legal in expected_legal.items():
            with self.subTest(status=status, payment=payment, fulfilment=fulfilment):
                self.assertEqual(
                    order_state.joint_guard_failures(status, payment, fulfilment) == [],
                    legal,
                )
        # Stored-tuple semantics: a violation the row already had is excused,
        # a new one is not.
        self.assertEqual(
            order_state.joint_guard_failures(
                "cancelled",
                "partially_refunded",
                "unfulfilled",
                stored=("cancelled", "captured", "unfulfilled"),
            ),
            [],
        )
        self.assertEqual(
            order_state.joint_guard_failures(
                "cancelled",
                "captured",
                "unfulfilled",
                stored=("pending", "captured", "unfulfilled"),
            ),
            [
                "payment_status is 'captured' (captured money is still "
                "held; refund it before cancelling)"
            ],
        )

    def test_joint_guard_refuses_cancel_of_captured_money(self):
        for payment in ("captured", "partially_refunded"):
            with self.subTest(payment=payment):
                order = self._lifecycle_order(payment=payment, held=True)
                order.status = "cancelled"
                with self.assertRaises(ValueError) as caught:
                    order.save(update_fields=["status"])
                self.assertEqual(
                    str(caught.exception),
                    f"Order #{order.pk} cannot be 'cancelled': payment_status "
                    f"is '{payment}' (captured money is still held; refund it "
                    "before cancelling).",
                )
                order.refresh_from_db()
                self.assertEqual(order.status, "pending")

    def test_joint_guard_refuses_cancel_of_fulfilled_order(self):
        # The COD allowance lets confirmed+cod_pending cancel; fulfilment is
        # not written by this save, so only the joint guard can see it.
        order = self._lifecycle_order(
            status="confirmed",
            payment="cod_pending",
            fulfilment="fulfilled",
            method="cod",
        )
        order.status = "cancelled"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot be 'cancelled': fulfilment_status is "
            "'fulfilled' (a cancelled order cannot be fulfilled).",
        )

    def test_joint_guard_allows_the_writer_shapes(self):
        # A fully refunded hold cancels (money already back).
        refunded = self._lifecycle_order(payment="refunded", held=True)
        refunded.status = "cancelled"
        refunded.save(update_fields=["status"])
        refunded.refresh_from_db()
        self.assertEqual(refunded.status, "cancelled")
        # Unpaid COD confirmed cancels (F3).
        cod = self._lifecycle_order(
            status="confirmed", payment="cod_pending", method="cod"
        )
        cod.status = "cancelled"
        cod.save(update_fields=["status"])
        cod.refresh_from_db()
        self.assertEqual(cod.status, "cancelled")
        # A held pending+captured row stays a legal STATE: self-saves and
        # non-lifecycle writes pass untouched.
        held = self._lifecycle_order(payment="captured", held=True)
        held.save(update_fields=["payment_status"])
        held.full_name = "B2"
        held.save(update_fields=["full_name"])
        held.refresh_from_db()
        self.assertEqual((held.status, held.payment_status), ("pending", "captured"))
        # RTO marker combo (D2s) is not a joint refusal.
        rto = self._lifecycle_order(
            status="delivered",
            payment="cod_pending",
            fulfilment="fulfilled",
            method="cod",
        )
        rto.payment_status = "cod_refused"
        rto.save(update_fields=["payment_status"])
        rto.refresh_from_db()
        self.assertEqual(rto.payment_status, "cod_refused")

    def test_joint_guard_only_fires_when_the_tuple_changes(self):
        # Legacy row already in a forbidden combo: an unchanged-tuple save
        # must not be refused (no new false rejections), a move WITHIN the
        # same violation must settle, and a NEW violation is still refused.
        order = self._lifecycle_order(status="cancelled", payment="captured")
        order.save(update_fields=["status"])
        order.payment_status = "partially_refunded"
        order.save(update_fields=["payment_status"])
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        order.fulfilment_status = "fulfilled"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["fulfilment_status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot be 'cancelled': fulfilment_status is "
            "'fulfilled' (a cancelled order cannot be fulfilled).",
        )

    def test_legacy_cancelled_partial_refund_settles(self):
        # Devin on #324: the gateway may partially refund a cancelled order
        # that still holds captured money. Both values are "captured money",
        # so the move is within the violation the row already had and must
        # not roll settlement back after the provider moved the money.
        order = self._lifecycle_order(status="cancelled", payment="captured")
        self.refund_row(order, amount="5.00", status=Refund.Status.PROCESSED)
        fields = apply_refund_to_payment(order)
        self.assertEqual(fields, ["payment_status", "refunded_at"])
        order.save(update_fields=fields)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")

    def test_joint_guard_allows_a_late_held_capture_on_a_cancelled_order(self):
        # #299 seam: the gateway captures money for an order already
        # cancelled. Recording it (with the held marker) is the only way the
        # refund seam can return it, so this one direction must save.
        order = self._lifecycle_order(status="cancelled", payment="pending")
        order.payment_status = "captured"
        order.held_for_refund_at = timezone.now()
        order.razorpay_payment_id = "pay_LATE"
        order.save(
            update_fields=[
                "payment_status",
                "held_for_refund_at",
                "razorpay_payment_id",
            ]
        )
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status), ("cancelled", "captured")
        )
        self.assertIsNotNone(order.held_for_refund_at)

    def test_joint_guard_still_refuses_a_late_capture_without_the_held_marker(self):
        # Same tuple move, no marker: not the held-capture writer, refused.
        order = self._lifecycle_order(status="cancelled", payment="pending")
        order.payment_status = "captured"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["payment_status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot be 'cancelled': payment_status is "
            "'captured' (captured money is still held; refund it before "
            "cancelling).",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_joint_guard_still_refuses_cancelling_a_held_capture(self):
        # The exemption is one-directional: a held capture cannot be
        # cancelled out from under the refund.
        order = self._lifecycle_order(payment="captured", held=True)
        order.status = "cancelled"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertIn("payment_status is 'captured'", str(caught.exception))
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    def test_joint_guard_held_marker_does_not_exempt_fulfilment(self):
        # The held-capture exemption is payment-only. The save below is shaped
        # exactly like the bind (payment_status and a NEW marker written
        # together, target captured), so only the payment rule may be
        # exempted; the fulfilment move to fulfilled must still be refused.
        order = self._lifecycle_order(status="cancelled", payment="pending")
        order.payment_status = "captured"
        order.fulfilment_status = "fulfilled"
        order.held_for_refund_at = timezone.now()
        with self.assertRaises(ValueError) as caught:
            order.save(
                update_fields=[
                    "payment_status",
                    "fulfilment_status",
                    "held_for_refund_at",
                ]
            )
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot be 'cancelled': fulfilment_status is "
            "'fulfilled' (a cancelled order cannot be fulfilled).",
        )
        order.refresh_from_db()
        self.assertEqual(
            (order.payment_status, order.fulfilment_status), ("pending", "unfulfilled")
        )

    def test_joint_guard_marker_only_save_does_not_arm_a_capture(self):
        # The exemption must come from the save that records the capture
        # (payment_status and the marker together), never from a marker an
        # earlier save left behind.
        order = self._lifecycle_order(status="cancelled", payment="pending")
        order.held_for_refund_at = timezone.now()
        order.save(update_fields=["held_for_refund_at"])
        order.payment_status = "captured"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["payment_status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot be 'cancelled': payment_status is "
            "'captured' (captured money is still held; refund it before "
            "cancelling).",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_joint_guard_stale_marker_relisted_does_not_arm_a_capture(self):
        # Membership is not change: re-listing an already persisted marker in
        # update_fields must not arm the exemption - only a NEWLY set marker
        # (stored value NULL) belongs to the save that records the capture.
        order = self._lifecycle_order(status="cancelled", payment="pending")
        order.held_for_refund_at = timezone.now()
        order.save(update_fields=["held_for_refund_at"])
        order.payment_status = "captured"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["payment_status", "held_for_refund_at"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot be 'cancelled': payment_status is "
            "'captured' (captured money is still held; refund it before "
            "cancelling).",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_shipped_without_items_refused_in_save(self):
        order = self._lifecycle_order(status="confirmed", payment="captured")
        order.status = "shipped"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move status to 'shipped': "
            "order has no items to ship.",
        )

    def test_shipped_without_capture_refused_in_save(self):
        order = self._lifecycle_order(status="confirmed", payment="pending")
        self._add_item(order)
        order.status = "shipped"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move status to 'shipped': "
            "payment must be captured (is 'pending').",
        )

    def test_confirm_of_held_capture_refused_in_save(self):
        order = self._lifecycle_order(payment="captured", held=True)
        order.status = "confirmed"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move status to 'confirmed': "
            "payment is held for refund and cannot be fulfilled.",
        )

    def test_queued_capture_cancel_refused_in_save(self):
        order = self._lifecycle_order()
        PaymentEvent.objects.create(
            event_id="evt_queued_cancel",
            event_type=order_state.WEBHOOK_EVENT_CAPTURED,
            order=order,
            payload={"id": "evt_queued_cancel"},
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        order.status = "cancelled"
        with self.assertRaises(ValueError) as caught:
            order.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Order #{order.pk} cannot move status to 'cancelled': a captured "
            "payment is queued against this order and has not been applied yet.",
        )

    def test_writer_shapes_pass_the_save_guards(self):
        # The precondition half accepts what the writers produce: a captured
        # legacy order with items ships, and a COD order ships on cod_pending.
        prepaid = self._lifecycle_order(status="confirmed", payment="captured")
        self._add_item(prepaid)
        prepaid.status = "shipped"
        prepaid.save(update_fields=["status"])
        cod = self._lifecycle_order(
            status="confirmed", payment="cod_pending", method="cod"
        )
        self._add_item(cod)
        cod.status = "shipped"
        cod.save(update_fields=["status"])
        # Self-saves never re-run preconditions.
        no_items = self._lifecycle_order(status="confirmed", payment="captured")
        no_items.save(update_fields=["status"])
        for order in (prepaid, cod, no_items):
            order.refresh_from_db()
        self.assertEqual(prepaid.status, "shipped")
        self.assertEqual(cod.status, "shipped")
        self.assertEqual(no_items.status, "confirmed")


def _noted(row):
    """The attempt note the gateway echoes back for ``row``."""
    return {"notes": {REFUND_ATTEMPT_NOTE: gateway_refund_key(row)}}


class _FetchStubAdapter:
    def __init__(self, record):
        self.record = record
        self.fetch_calls = []
        self.create_calls = []

    def fetch_refund(self, payment_id, gateway_refund_id):
        self.fetch_calls.append((payment_id, gateway_refund_id))
        return self.record

    def create_refund(self, *args, **kwargs):
        self.create_calls.append((args, kwargs))
        raise AssertionError("clean reopen must not call create_refund")


@tag("orders")
class ExpiredReopenAmountTests(RefundFSMBase):
    def _expired_row(self, order):
        return Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="Damaged in transit",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            gateway_refund_id="rfnd_EXPBIND1",
            actor=self.finance,
            idempotency_key="fsm-expired-bind",
        )

    def _adapter(self, order):
        return _FetchStubAdapter(
            RefundRecord(
                id="rfnd_EXPBIND1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw={},
            )
        )

    def test_explicit_amount_mismatch_is_refused_after_the_settle(self):
        order = self.captured_order()
        row = self._expired_row(order)
        adapter = self._adapter(order)
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            with self.assertRaises(RefundRefused) as caught:
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    amount=Decimal("100.00"),
                    reason="Damaged in transit",
                    source="test",
                    idempotency_key="fsm-expired-bind",
                )
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(
            caught.exception.message,
            "Idempotency-Key was used with a different amount. To retry that "
            "refund, send its original amount and reason; use a new "
            "Idempotency-Key for a new refund.",
        )
        # The provider had paid, so the ledger says so even though we refuse.
        self.assertEqual(adapter.create_calls, [])
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")
        self.assertEqual(row.amount, Decimal("900.00"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_explicit_amount_match_settles_without_new_gateway_call(self):
        order = self.captured_order()
        row = self._expired_row(order)
        adapter = self._adapter(order)
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                amount=Decimal("900.00"),
                reason="Damaged in transit",
                source="test",
                idempotency_key="fsm-expired-bind",
            )
        self.assertEqual(adapter.create_calls, [])
        self.assertEqual(receipt.refund.pk, row.pk)
        self.assertEqual(receipt.refund.status, "processed")


@tag("orders")
class SettleRecheckAndForceTests(RefundFSMBase):
    def _settle(self, refund, order, gateway_id):
        return settle_refund(
            reservation=Reservation(
                refund=refund,
                order=order,
                remaining=order.refundable_remaining,
                replayed=False,
            ),
            gateway_refund_id=gateway_id,
            request=self.request_by(),
            source="test",
            on_settled=None,
        )

    def test_settle_overdrawn_refused_when_processed_would_exceed_total(self):
        # PR193-delta3 (supersedes #183 log-only): never PROCESSED over total.
        order = self.captured_order(total="900.00")
        other = self.refund_row(
            order,
            amount="800.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OTHER800",
        )
        pending = self.refund_row(order, amount="300.00")
        with self.assertLogs("orders.refunds", level="CRITICAL") as logs:
            receipt = self._settle(pending, order, "rfnd_OVER1")
        self.assertTrue(
            any(
                f"Refund {pending.pk} settled at gateway rfnd_OVER1 but exceeds "
                "available balance 100.00"
                in line
                and "FAILED settle_overdrawn" in line
                for line in logs.output
            )
        )
        self.assertEqual(receipt.refund.status, "failed")
        self.assertEqual(receipt.refund.failure_code, "settle_overdrawn")
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_OVER1")
        self.assertIsNone(receipt.refund.reserved_until)
        self.assertEqual(Refund.refunded_total(order), Decimal("800.00"))
        other.refresh_from_db()
        self.assertEqual(other.status, "processed")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund),
            object_id=str(pending.pk),
        )
        self.assertIn("settle_overdrawn", entry.change_message)

    def test_settle_dedupes_reservation_represented_by_echo(self):
        # PR193-delta4 (Devin thread 1): echo+reservation are one money.
        order = self.captured_order(total="100.00")
        res_a = self.refund_row(order, amount="60.00")
        res_b = self.refund_row(order, amount="40.00")
        echo_a = self.refund_row(
            order,
            amount="60.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_D4ECHO60",
        )
        echo_b = self.refund_row(
            order,
            amount="40.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_D4ECHO40",
        )
        receipt_b = self._settle(res_b, order, "rfnd_D4ECHO40")
        self.assertEqual(receipt_b.refund.status, Refund.Status.PROCESSED)
        # B's own echo coalesces onto B; A's echo is untouched, money once.
        self.assertFalse(Refund.objects.filter(pk=echo_b.pk).exists())
        echo_a.refresh_from_db()
        self.assertEqual(echo_a.status, Refund.Status.PROCESSED)
        self.assertEqual(Refund.refunded_total(order), Decimal("100.00"))
        receipt_a = self._settle(res_a, order, "rfnd_D4ECHO60")
        self.assertEqual(receipt_a.refund.status, Refund.Status.PROCESSED)
        # Provider paid 60+40=100 exactly once: no second counting.
        self.assertEqual(Refund.refunded_total(order), Decimal("100.00"))
        processed = Refund.objects.filter(order=order, status=Refund.Status.PROCESSED)
        self.assertEqual(processed.count(), 2)
        self.assertEqual(
            {r.gateway_refund_id for r in processed},
            {"rfnd_D4ECHO60", "rfnd_D4ECHO40"},
        )

    def test_settle_recheck_still_blocks_when_deduped_balance_short(self):
        # PR193-delta4: dedupe must not disable the overdraw guard.
        order = self.captured_order(total="100.00")
        self.refund_row(order, amount="60.00")  # res A, represented below
        self.refund_row(
            order,
            amount="60.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_D4BLOCK60",
        )
        pending = self.refund_row(order, amount="70.00")
        with self.assertLogs("orders.refunds", level="CRITICAL"):
            receipt = self._settle(pending, order, "rfnd_D4OVER70")
        self.assertEqual(receipt.refund.status, Refund.Status.FAILED)
        self.assertEqual(receipt.refund.failure_code, "settle_overdrawn")
        self.assertEqual(Refund.refunded_total(order), Decimal("60.00"))

    def test_issue_overdrawn_raises_instead_of_success_receipt(self):
        # PR193-delta4 (P3): issue_refund callers must not link/advance.
        order = self.captured_order(total="900.00")
        client = self.gateway()

        def spend_midflight(*_args, **_kwargs):
            self.refund_row(
                order,
                amount="800.00",
                status=Refund.Status.PROCESSED,
                gateway_refund_id="rfnd_D4OTHER800",
            )
            return {"id": "rfnd_D4OVER300", "status": "processed"}

        client.refund.create.side_effect = spend_midflight
        with self.assertLogs("orders.refunds", level="CRITICAL"):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    amount=Decimal("300.00"),
                    reason="d4 overdrawn",
                    idempotency_key="d4-overdrawn-raise",
                    source="test",
                )
        pending = Refund.objects.get(idempotency_key="d4-overdrawn-raise")
        self.assertEqual(pending.status, Refund.Status.FAILED)
        self.assertEqual(pending.failure_code, "settle_overdrawn")
        self.assertEqual(pending.gateway_refund_id, "rfnd_D4OVER300")
        self.assertEqual(Refund.refunded_total(order), Decimal("800.00"))

    def test_claim_lost_settle_leaves_keyless_echo_intact(self):
        # PR193-delta3: ownership gate precedes echo delete, ledger survives.
        order = self.captured_order(total="900.00")
        echo = self.refund_row(
            order,
            amount="200.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_ECHOX1",
        )
        pending = self.refund_row(order, amount="200.00", claim_token="owner-token-d3")
        receipt = settle_refund(
            reservation=Reservation(
                refund=pending,
                order=order,
                remaining=order.refundable_remaining,
                replayed=False,
                claim_token="stale-token-d3",
            ),
            gateway_refund_id="rfnd_ECHOX1",
            request=self.request_by(),
            source="test",
            on_settled=None,
        )
        self.assertTrue(receipt.replayed)
        self.assertTrue(Refund.objects.filter(pk=echo.pk).exists())
        echo.refresh_from_db()
        self.assertEqual(echo.status, "processed")
        self.assertEqual(echo.gateway_refund_id, "rfnd_ECHOX1")
        pending.refresh_from_db()
        self.assertEqual(pending.status, "pending")
        self.assertEqual(pending.claim_token, "owner-token-d3")
        self.assertEqual(Refund.refunded_total(order), Decimal("200.00"))
        self.assertEqual(
            LogEntry.objects.filter(
                content_type=ContentType.objects.get_for_model(Refund),
                object_id=str(pending.pk),
            ).count(),
            0,
        )

    def test_force_settle_from_failed_writes_audit(self):
        order = self.captured_order(total="900.00")
        pending = self.refund_row(order, amount="200.00")
        Refund.objects.filter(pk=pending.pk).update(
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )
        pending.refresh_from_db()
        with self.assertLogs("orders.refunds", level="CRITICAL") as logs:
            receipt = self._settle(pending, order, "rfnd_FORCE2")
        self.assertTrue(
            any(
                f"Refund {pending.pk} settled at the gateway but its reservation "
                "was not PENDING (matched 0 rows); forcing PROCESSED with "
                "gateway id rfnd_FORCE2." in line
                for line in logs.output
            )
        )
        self.assertEqual(receipt.refund.status, "processed")
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund),
            object_id=str(pending.pk),
        )
        self.assertEqual(entry.action_flag, ADDITION)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")

    def test_force_settle_on_missing_row_writes_no_audit(self):
        order = self.captured_order(total="900.00")
        ghost = self.refund_row(order, amount="200.00")
        Refund.objects.filter(pk=ghost.pk).delete()
        with self.assertLogs("orders.refunds", level="CRITICAL") as logs:
            receipt = self._settle(ghost, order, "rfnd_GHOST1")
        self.assertTrue(
            any(
                f"Refund {ghost.pk} could not be force-settled (matched 0 rows); "
                "no payment/audit/event written." in line
                for line in logs.output
            )
        )
        self.assertFalse(receipt.replayed)
        self.assertEqual(receipt.refund.pk, ghost.pk)
        self.assertEqual(
            LogEntry.objects.filter(
                content_type=ContentType.objects.get_for_model(Refund),
                object_id=str(ghost.pk),
            ).count(),
            0,
        )
        self.assertEqual(receipt.refund.pk, ghost.pk)


@tag("orders")
class RedriveApprovedReturnTests(RefundFSMBase):
    def _approved_return(self, order, *, refund_id=None):
        return ReturnRequest.objects.create(
            order=order,
            reason_code="damaged",
            status=ReturnRequest.Status.APPROVED,
            refund_id=refund_id,
        )

    def test_legacy_stranded_approved_return_redrives_exactly_once(self):
        order = self.captured_order(total="900.00")
        ret = self._approved_return(order)
        client = self.gateway()
        refund = redrive_approved_return_refund(ret, request=self.request_by())
        self.assertIsNotNone(refund)
        self.assertEqual(refund.status, "processed")
        self.assertEqual(refund.amount, Decimal("900.00"))
        ret.refresh_from_db()
        self.assertEqual(ret.status, "approved")
        self.assertEqual(ret.refund_id, refund.pk)
        self.assertEqual(client.refund.create.call_count, 1)
        # Second re-drive: linked already, no second gateway call.
        self.assertIsNone(
            redrive_approved_return_refund(ret, request=self.request_by())
        )
        self.assertEqual(client.refund.create.call_count, 1)
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)

    def test_a_paid_but_unlinked_return_links_whatever_it_would_ask_for_now(self):
        order = self.captured_order(total="900.00")
        product = self.make_product(name="Rose Aurum", price="300.00")
        line = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("300.00"),
            quantity=3,
            subtotal=Decimal("900.00"),
        )
        ret = self._approved_return(order)
        ret.lines.create(order_item=line, quantity_returned=1)
        paid = self.refund_row(
            order,
            # The lines ask for 300.00 today.
            amount="250.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_UNLINKED",
            idempotency_key=f"return-request-{ret.pk}",
        )
        client = self.gateway()

        refund = redrive_approved_return_refund(ret, request=self.request_by())

        self.assertEqual(refund.pk, paid.pk)
        ret.refresh_from_db()
        self.assertEqual(ret.refund_id, paid.pk)
        client.refund.create.assert_not_called()

    def test_redrive_blocked_settle_overdrawn_stays_unlinked(self):
        # PR193-delta4 (P3): still-blocked settle_overdrawn replay must not
        # link the FAILED refund (which would block re-drive forever).
        order = self.captured_order(total="900.00")
        ret = self._approved_return(order)
        self.refund_row(
            order,
            amount="800.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_D4RET800",
        )
        self.refund_row(
            order,
            amount="900.00",
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.SETTLE_OVERDRAWN,
            gateway_refund_id="rfnd_D4RET900",
            idempotency_key=f"return-request-{ret.pk}",
        )
        client = self.gateway()
        with self.assertRaises(RefundGatewayError):
            redrive_approved_return_refund(ret, request=self.request_by())
        ret.refresh_from_db()
        self.assertEqual(ret.status, "approved")
        self.assertIsNone(ret.refund_id)
        self.assertEqual(client.refund.create.call_count, 0)

    def test_redrive_refuses_non_approved_and_linked_returns(self):
        order = self.captured_order(total="900.00")
        client = self.gateway()
        requested = ReturnRequest.objects.create(
            order=order,
            reason_code="damaged",
            status=ReturnRequest.Status.REQUESTED,
        )
        with self.assertRaises(ReturnTransitionRefused):
            redrive_approved_return_refund(requested, request=self.request_by())
        other_order = self.captured_order(total="900.00")
        linked_refund = self.refund_row(other_order, status=Refund.Status.PROCESSED)
        linked = self._approved_return(other_order, refund_id=linked_refund.pk)
        self.assertIsNone(
            redrive_approved_return_refund(linked, request=self.request_by())
        )
        self.assertEqual(client.refund.create.call_count, 0)

    def test_redrive_refused_while_unrelated_hold_live_then_succeeds_after_lapse(self):
        order = self.captured_order(total="900.00")
        hold = self.refund_row(
            order,
            amount="400.00",
            idempotency_key="other-operator-hold",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        ret = self._approved_return(order)
        client = self.gateway()
        with self.assertRaises(RefundRefused) as caught:
            redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(caught.exception.code, "conflict")
        self.assertIn(
            "another refund reservation is still in flight", caught.exception.message
        )
        self.assertEqual(client.refund.create.call_count, 0)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "approved")
        self.assertIsNone(ret.refund_id)
        # Hold lapses unpaid: reserved_until passes, reservation releases.
        Refund.objects.filter(pk=hold.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        refund = redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(client.refund.create.call_count, 1)
        self.assertIsNone(
            redrive_approved_return_refund(ret, request=self.request_by())
        )
        self.assertEqual(client.refund.create.call_count, 1)

    def test_partial_lines_redrive_hits_reserve_balance_gate_under_hold(self):
        order = self.captured_order(total="900.00")
        product = self.make_product(name="FSM Rose", price="450.00")
        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("450.00"),
            quantity=2,
            subtotal=Decimal("900.00"),
        )
        ret = self._approved_return(order)
        ReturnRequestLine.objects.create(
            return_request=ret, order_item=item, quantity_returned=1
        )
        self.refund_row(
            order,
            amount="800.00",
            idempotency_key="big-hold",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        client = self.gateway()
        with self.assertRaises(RefundRefused) as caught:
            redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(
            caught.exception.message,
            "Refund of 450.00 exceeds the refundable balance of 100.00",
        )
        self.assertEqual(client.refund.create.call_count, 0)
        ret.refresh_from_db()
        self.assertIsNone(ret.refund_id)


@tag("orders")
class FailedReuseOverflowTests(RefundFSMBase):
    def _failed_return_row(self, order, ret, amount="800.00"):
        return Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="prior attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            actor=self.finance,
            idempotency_key=f"return-request-{ret.pk}",
        )

    def test_permanent_consumption_refuses_loudly_every_retry(self):
        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        failed = self._failed_return_row(order, ret)
        self.refund_row(
            order,
            amount="500.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_CONSUMED500",
        )
        client = self.gateway()
        for _ in range(2):
            with self.assertRaises(RefundRefused) as caught:
                redrive_approved_return_refund(ret, request=self.request_by())
            self.assertEqual(
                caught.exception.message,
                "Refund of 800.00 exceeds the refundable balance of 400.00",
            )
        self.assertEqual(client.refund.create.call_count, 0)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "approved")
        self.assertIsNone(ret.refund_id)
        failed.refresh_from_db()
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.amount, Decimal("800.00"))

    def test_retryable_after_consuming_hold_lapses_reuses_stored_amount(self):
        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        self._failed_return_row(order, ret)
        hold = self.refund_row(
            order,
            amount="500.00",
            idempotency_key="fsm-hold-500",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        client = self.gateway()
        with self.assertRaises(RefundRefused):
            redrive_approved_return_refund(ret, request=self.request_by())
        Refund.objects.filter(pk=hold.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        refund = redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(refund.amount, Decimal("800.00"))
        self.assertEqual(refund.status, "processed")
        self.assertEqual(client.refund.create.call_count, 1)
        ret.refresh_from_db()
        self.assertEqual(ret.refund_id, refund.pk)


@tag("orders")
class ReturnToRefundPaymentDimE2ETests(RefundFSMBase):
    def test_approval_refund_moves_payment_dimension(self):
        order = self.captured_order(total="900.00")
        product = self.make_product(name="FSM E2E Rose", price="450.00")
        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("450.00"),
            quantity=2,
            subtotal=Decimal("900.00"),
        )
        ret = ReturnRequest.objects.create(order=order, reason_code="damaged")
        ReturnRequestLine.objects.create(
            return_request=ret, order_item=item, quantity_returned=1
        )
        self.gateway()
        locked = transition_return(
            self.request_by(),
            ret,
            from_status=ReturnRequest.Status.REQUESTED,
            to_status=ReturnRequest.Status.APPROVED,
        )
        self.assertEqual(locked.status, "approved")
        self.assertIsNotNone(locked.refund_id)
        refund = Refund.objects.get(pk=locked.refund_id)
        self.assertEqual(refund.status, "processed")
        self.assertEqual(refund.amount, Decimal("450.00"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("450.00"))
        self.assertIsNotNone(order.refunded_at)


@tag("orders")
class Round2PinTests(RefundFSMBase):
    def test_keyed_coalesce_restores_pending_reservation(self):
        order = self.captured_order(total="900.00")
        echoed = self.refund_row(
            order,
            amount="200.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_COAL1",
            idempotency_key="coal-keyed",
        )
        pending = self.refund_row(order, amount="200.00", idempotency_key="coal-seam")
        with self.assertLogs("orders.refunds", level="CRITICAL") as logs:
            receipt = settle_refund(
                reservation=Reservation(
                    refund=pending,
                    order=order,
                    remaining=order.refundable_remaining,
                    replayed=False,
                ),
                gateway_refund_id="rfnd_COAL1",
                request=self.request_by(),
                source="test",
                on_settled=None,
            )
        self.assertTrue(
            any("coalescing onto the settled attempt" in line for line in logs.output)
        )
        self.assertEqual(receipt.refund.status, "processed")
        echoed.refresh_from_db()
        self.assertEqual(echoed.status, "pending")
        self.assertIsNone(echoed.gateway_refund_id)
        self.assertIsNotNone(echoed.reserved_until)
        self.assertEqual(Refund.refunded_total(order), Decimal("200.00"))

    def test_verify_flags_for_missing_order_and_absent_provider_refund(self):
        missing, verified = verify_expired_reopen(
            request=self.request_by(),
            order_id=999999,
            idempotency_key="nope",
            source="test",
            on_settled=None,
        )
        self.assertIsNone(missing)
        self.assertFalse(verified)

        class NotFoundAdapter:
            def fetch_refund(self, payment_id, gateway_refund_id):
                raise ProviderRefundNotFound(gateway_refund_id)

        order = self.captured_order()
        Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="x",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            idempotency_key="fsm-verify-flags",
        )
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=NotFoundAdapter()
        ):
            receipt, verified = verify_expired_reopen(
                request=self.request_by(),
                order_id=order.pk,
                idempotency_key="fsm-verify-flags",
                source="test",
                on_settled=None,
            )
        self.assertIsNone(receipt)
        self.assertTrue(verified)

    def test_verify_refuses_reopen_when_adapter_returns_no_record(self):
        order = self.captured_order()
        row = self.refund_row(
            order,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            gateway_refund_id="rfnd_NONE1",
            idempotency_key="fsm-verify-none",
        )
        with mock.patch.object(
            refund_gateway,
            "get_provider_adapter",
            return_value=_FetchStubAdapter(None),
        ):
            with self.assertRaises(RefundGatewayError):
                verify_expired_reopen(
                    request=self.request_by(),
                    order_id=order.pk,
                    idempotency_key="fsm-verify-none",
                    source="test",
                    on_settled=None,
                )
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertEqual(row.failure_code, Refund.FailureCode.RESERVATION_EXPIRED)

    def test_clean_reopen_runs_the_settle_hook(self):
        order = self.captured_order()
        row = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="Damaged in transit",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            gateway_refund_id="rfnd_HOOK1",
            actor=self.finance,
            idempotency_key="fsm-hook-bind",
        )
        adapter = _FetchStubAdapter(
            RefundRecord(
                id="rfnd_HOOK1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw={},
            )
        )
        seen = []
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                reason="Damaged in transit",
                source="test",
                idempotency_key="fsm-hook-bind",
                on_settled=lambda r: seen.append(r.refund.pk),
            )
        self.assertEqual(seen, [row.pk])
        self.assertEqual(receipt.refund.status, "processed")

    def test_redrive_link_failure_is_loud_and_returns_the_refund(self):
        from orders import returns as returns_module

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        issued = self.refund_row(order, status=Refund.Status.PROCESSED)
        other = self.refund_row(order, status=Refund.Status.PROCESSED)

        def fake_issue(return_request, *, request):
            ReturnRequest.objects.filter(pk=ret.pk).update(refund=other)
            return issued

        with mock.patch.object(
            returns_module, "issue_refund_for_return", side_effect=fake_issue
        ):
            with self.assertLogs("orders.returns", level="CRITICAL") as logs:
                result = redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(result.pk, issued.pk)
        self.assertTrue(
            any(
                f"Return {ret.pk} APPROVED re-drive issued refund {issued.pk} "
                "but the row changed concurrently; refund left unlinked "
                "for operator review." in line
                for line in logs.output
            )
        )

    def test_redrive_not_approved_message_is_literal(self):
        order = self.captured_order()
        ret = ReturnRequest.objects.create(order=order, reason_code="damaged")
        with self.assertRaises(ReturnTransitionRefused) as caught:
            redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(
            str(caught.exception),
            f"Return request #{ret.pk} is not APPROVED; "
            "only an approved return can be re-driven.",
        )


@tag("orders")
class LostResponseRecoveryTests(RefundFSMBase):
    """Devin #189: lost gateway response + webhook echo + sweep must still
    recover the original key (verified at the provider, not amount alone)."""

    def _lost_full_attempt(self, *, echo_amount="900.00"):
        from io import StringIO

        from django.core.management import call_command

        order = self.captured_order(total="900.00")
        reservation = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal("900.00"),
            reason="Full refund lost response",
            idempotency_key="lost-full-1",
        ).refund
        echo = Refund.objects.create(
            order=order,
            amount=Decimal(echo_amount),
            reason="Provider refund rfnd_LOST1 reported by webhook",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_LOST1",
        )
        Refund.objects.filter(pk=reservation.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        with self.assertLogs(
            "orders.management.commands.sweep_refund_reservations", level="WARNING"
        ):
            call_command("sweep_refund_reservations", stdout=StringIO())
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "failed")
        self.assertEqual(reservation.failure_code, "reservation_expired")
        return order, reservation, echo

    def test_verified_echo_coalesces_onto_the_original_key_after_sweep(self):
        order, reservation, echo = self._lost_full_attempt()
        adapter = _FetchStubAdapter(
            RefundRecord(
                id="rfnd_LOST1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw=_noted(reservation),
            )
        )
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            with self.assertLogs("orders.refunds", level="INFO") as logs:
                receipt = issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    reason="Full refund lost response",
                    source="test",
                    idempotency_key="lost-full-1",
                )
        self.assertTrue(
            any(
                line.endswith(
                    f":Refund {reservation.pk} recovery coalescing webhook echo "
                    f"{echo.pk} (gateway rfnd_LOST1) onto the expired attempt."
                )
                for line in logs.output
            )
        )
        self.assertEqual(
            adapter.fetch_calls, [(order.razorpay_payment_id, "rfnd_LOST1")]
        )
        self.assertEqual(adapter.create_calls, [])
        self.assertEqual(receipt.refund.pk, reservation.pk)
        self.assertEqual(receipt.refund.status, "processed")
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_LOST1")
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)
        self.assertFalse(Refund.objects.filter(pk=echo.pk).exists())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_unverified_echo_amount_does_not_recover(self):
        order, reservation, echo = self._lost_full_attempt(echo_amount="500.00")

        class NotFoundForNoneAdapter:
            def fetch_refund(self, payment_id, gateway_refund_id):
                if gateway_refund_id is None:
                    raise ProviderRefundNotFound("none")
                raise AssertionError("echo id must not be fetched on amount mismatch")

        with mock.patch.object(
            refund_gateway,
            "get_provider_adapter",
            return_value=NotFoundForNoneAdapter(),
        ):
            with self.assertRaises(RefundRefused) as caught:
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    reason="Full refund lost response",
                    source="test",
                    idempotency_key="lost-full-1",
                )
        self.assertEqual(
            caught.exception.message,
            "Refund of 900.00 exceeds the refundable balance of 400.00",
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "failed")
        echo.refresh_from_db()
        self.assertEqual(echo.status, "processed")

    def test_settle_failure_rolls_back_the_echo_delete(self):

        order, reservation, echo = self._lost_full_attempt()
        adapter = _FetchStubAdapter(
            RefundRecord(
                id="rfnd_LOST1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw=_noted(reservation),
            )
        )
        with (
            mock.patch.object(
                refund_gateway, "get_provider_adapter", return_value=adapter
            ),
            mock.patch.object(
                refund_settlement,
                "settle_refund",
                side_effect=RuntimeError("settle exploded"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    reason="Full refund lost response",
                    source="test",
                    idempotency_key="lost-full-1",
                )
        echo.refresh_from_db()
        self.assertEqual(echo.status, "processed")
        self.assertEqual(echo.gateway_refund_id, "rfnd_LOST1")
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "failed")
        self.assertEqual(reservation.failure_code, "reservation_expired")
        self.assertIsNone(reservation.gateway_refund_id)
        self.assertEqual(Refund.refunded_total(order), Decimal("900.00"))

    def test_deadlock_during_recovery_retries_the_whole_transfer(self):
        from django.db import OperationalError

        from orders import refunds as refunds_module

        order, reservation, echo = self._lost_full_attempt()
        adapter = _FetchStubAdapter(
            RefundRecord(
                id="rfnd_LOST1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw=_noted(reservation),
            )
        )
        real_settle = refunds_module.settle_refund
        attempts = []

        def flaky_settle(**kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError("deadlock detected (40P01)")
            return real_settle(**kwargs)

        with (
            mock.patch.object(
                refund_gateway, "get_provider_adapter", return_value=adapter
            ),
            mock.patch.object(
                refund_settlement, "settle_refund", side_effect=flaky_settle
            ),
        ):
            receipt = issue_refund(
                self.request_by(),
                order_id=order.pk,
                reason="Full refund lost response",
                source="test",
                idempotency_key="lost-full-1",
            )
        self.assertEqual(len(attempts), 2)
        self.assertEqual(receipt.refund.pk, reservation.pk)
        self.assertEqual(receipt.refund.status, "processed")
        self.assertFalse(Refund.objects.filter(pk=echo.pk).exists())
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)


@tag("orders")
class Round3PinTests(RefundFSMBase):
    def test_keyed_echo_is_never_coalesced_or_deleted(self):
        # Blocker 1: a keyed independent PROCESSED refund keeps its replay
        # row, return link, and the attempt refuses loudly on balance.
        from io import StringIO

        from django.core.management import call_command

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        reservation = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal("900.00"),
            reason="Lost full",
            idempotency_key="lost-keyed-1",
        ).refund
        keyed = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="Independent refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_KEYED1",
            idempotency_key="independent-key",
            actor=self.finance,
        )
        ret.refund = keyed
        ret.save(update_fields=["refund"])
        Refund.objects.filter(pk=reservation.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        with self.assertLogs(
            "orders.management.commands.sweep_refund_reservations", level="WARNING"
        ):
            call_command("sweep_refund_reservations", stdout=StringIO())

        class NotFoundAdapter:
            def fetch_refund(self, payment_id, gateway_refund_id):
                if gateway_refund_id is None:
                    raise ProviderRefundNotFound("none")
                raise AssertionError("keyed echo id must never be fetched here")

        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=NotFoundAdapter()
        ):
            with self.assertRaises(RefundRefused) as caught:
                issue_refund(
                    self.request_by(),
                    order_id=order.pk,
                    reason="Lost full",
                    source="test",
                    idempotency_key="lost-keyed-1",
                )
        self.assertEqual(
            caught.exception.message, "Order has no refundable balance left"
        )
        keyed.refresh_from_db()
        self.assertEqual(keyed.status, "processed")
        self.assertEqual(keyed.gateway_refund_id, "rfnd_KEYED1")
        self.assertEqual(keyed.idempotency_key, "independent-key")
        ret.refresh_from_db()
        self.assertEqual(ret.refund_id, keyed.pk)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "failed")
        self.assertEqual(reservation.failure_code, "reservation_expired")
        self.assertEqual(Refund.refunded_total(order), Decimal("900.00"))
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_multi_column_qs_refusal_messages_are_exact(self):
        order = self.captured_order()
        with self.assertRaises(ValueError) as caught:
            Order.objects.filter(pk=order.pk).update(
                status="confirmed",
                payment_status="captured",
                fulfilment_status="fulfilled",
            )
        self.assertEqual(
            str(caught.exception),
            "Order queryset update() refuses lifecycle column(s) "
            "status, payment_status, fulfilment_status; move them through "
            "an instance save() on a locked row, which checks the state machine.",
        )
        with self.assertRaises(ValueError) as caught:
            Order.objects.bulk_update(
                [order], ["fulfilment_status", "payment_status", "status"]
            )
        self.assertEqual(
            str(caught.exception),
            "Order queryset bulk_update() refuses lifecycle column(s) "
            "status, payment_status, fulfilment_status; move them through "
            "an instance save() on a locked row, which checks the state machine.",
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")

    def test_refund_save_update_fields_status_illegal_edge(self):
        order = self.captured_order()
        row = self.refund_row(order, status=Refund.Status.PROCESSED)
        row.status = Refund.Status.PENDING
        with self.assertRaises(ValueError) as caught:
            row.save(update_fields=["status"])
        self.assertEqual(
            str(caught.exception),
            f"Refund #{row.pk} cannot move from 'processed' to 'pending'. "
            "Allowed from 'processed': nothing.",
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "processed")

    def test_refund_save_on_deleted_row_skips_guard_then_django_errors(self):
        from django.db import DatabaseError

        order = self.captured_order()
        row = self.refund_row(order, status=Refund.Status.PROCESSED)
        Refund.objects.filter(pk=row.pk).delete()
        row.status = Refund.Status.PENDING
        # Stored row is gone: the guard's stored-is-None branch skips it,
        # and Django's own update_fields write reports zero rows affected.
        from django.db import transaction

        with transaction.atomic():
            with self.assertRaises(DatabaseError) as caught:
                row.save(update_fields=["status"])
        self.assertIn(
            "Save with update_fields did not affect any rows.", str(caught.exception)
        )
        self.assertFalse(Refund.objects.filter(pk=row.pk).exists())

    def test_upsert_failed_row_and_pending_adopt_both_settle(self):
        from orders.webhooks import _upsert_refund

        order = self.captured_order(total="900.00")
        failed = self.refund_row(
            order,
            amount="200.00",
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            gateway_refund_id="rfnd_UPSERT1",
            reserved_until=timezone.now() + timedelta(minutes=5),
        )
        out = _upsert_refund(
            order=order,
            gateway_refund_id="rfnd_UPSERT1",
            amount=Decimal("200.00"),
            event_id="evt_UPSERT1",
        )
        self.assertEqual(out.pk, failed.pk)
        out.refresh_from_db()
        self.assertEqual(out.status, "processed")
        self.assertEqual(out.gateway_refund_id, "rfnd_UPSERT1")
        self.assertIsNone(out.reserved_until)
        self.assertIsNone(out.failure_code)

        pending = self.refund_row(order, amount="300.00")
        out2 = _upsert_refund(
            order=order,
            gateway_refund_id="rfnd_UPSERT2",
            amount=Decimal("300.00"),
            event_id="evt_UPSERT2",
        )
        self.assertEqual(out2.pk, pending.pk)
        out2.refresh_from_db()
        self.assertEqual(out2.status, "processed")
        self.assertEqual(out2.gateway_refund_id, "rfnd_UPSERT2")

    def test_verify_with_no_expired_row_never_fetches(self):
        order = self.captured_order()
        self.refund_row(
            order,
            amount="100.00",
            idempotency_key="fsm-pending-only",
            reserved_until=timezone.now() + timedelta(minutes=5),
        )

        class ExplodingAdapter:
            def fetch_refund(self, payment_id, gateway_refund_id):
                raise AssertionError("no expired candidate must not fetch")

        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=ExplodingAdapter()
        ):
            receipt, verified = verify_expired_reopen(
                request=self.request_by(),
                order_id=order.pk,
                idempotency_key="fsm-pending-only",
                source="test",
                on_settled=None,
            )
        self.assertIsNone(receipt)
        self.assertFalse(verified)

    def test_recovery_deadlock_attempts_are_exactly_three(self):
        from io import StringIO

        from django.core.management import call_command
        from django.db import OperationalError

        order = self.captured_order(total="900.00")
        reservation = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal("900.00"),
            reason="Lost full",
            idempotency_key="lost-attempts-1",
        ).refund
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="echo",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_ATTEMPTS1",
        )
        Refund.objects.filter(pk=reservation.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        with self.assertLogs(
            "orders.management.commands.sweep_refund_reservations", level="WARNING"
        ):
            call_command("sweep_refund_reservations", stdout=StringIO())
        adapter = _FetchStubAdapter(
            RefundRecord(
                id="rfnd_ATTEMPTS1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw=_noted(reservation),
            )
        )
        calls = []

        def always_deadlocked(**kwargs):
            calls.append(1)
            raise OperationalError("deadlock detected (40P01)")

        with (
            mock.patch.object(
                refund_gateway, "get_provider_adapter", return_value=adapter
            ),
            mock.patch.object(
                refund_settlement, "settle_refund", side_effect=always_deadlocked
            ),
        ):
            with self.assertLogs("orders.inventory", level="INFO") as logs:
                with self.assertRaises(OperationalError):
                    issue_refund(
                        self.request_by(),
                        order_id=order.pk,
                        reason="Retry",
                        source="test",
                        idempotency_key="lost-attempts-1",
                    )
        self.assertEqual(len(calls), 3)
        self.assertTrue(
            any("deadlock retries exhausted" in line for line in logs.output)
        )
        echo.refresh_from_db()
        self.assertEqual(echo.status, "processed")
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, "failed")
        self.assertEqual(Refund.refunded_total(order), Decimal("900.00"))

    def test_reserve_default_does_not_attest_expired_reopen(self):
        order = self.captured_order(total="900.00")
        row = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="expired",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            idempotency_key="fsm-default-attest",
        )
        with self.assertRaises(ValueError) as caught:
            reserve_refund(
                self.request_by(),
                order_id=order.pk,
                reason="expired",
                idempotency_key="fsm-default-attest",
            )
        self.assertEqual(
            str(caught.exception),
            "Refund FAILED->PENDING requires provider_refused_locked_retry "
            "or expired_reopen_verified attestation.",
        )
        row.refresh_from_db()
        self.assertEqual(row.status, "failed")
        reservation = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            reason="expired",
            idempotency_key="fsm-default-attest",
            expired_reopen_verified=True,
        )
        self.assertEqual(reservation.refund.pk, row.pk)
        self.assertEqual(reservation.refund.status, "pending")

    def test_self_edge_on_approved_return_wires_redrive_exactly_once(self):
        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        client = self.gateway()
        locked = transition_return(
            self.request_by(),
            ret,
            from_status=ReturnRequest.Status.APPROVED,
            to_status=ReturnRequest.Status.APPROVED,
        )
        self.assertEqual(locked.status, "approved")
        self.assertIsNotNone(locked.refund_id)
        refund = Refund.objects.get(pk=locked.refund_id)
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(refund.status, "processed")
        self.assertEqual(client.refund.create.call_count, 1)
        # Second self-edge: already linked, no second gateway call.
        again = transition_return(
            self.request_by(),
            locked,
            from_status=ReturnRequest.Status.APPROVED,
            to_status=ReturnRequest.Status.APPROVED,
        )
        self.assertEqual(again.refund_id, locked.refund_id)
        self.assertEqual(client.refund.create.call_count, 1)
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)

    def test_self_edge_redrive_refuses_under_unrelated_hold_then_succeeds(self):
        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        hold = self.refund_row(
            order,
            amount="400.00",
            idempotency_key="wire-hold",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        client = self.gateway()
        # Wired boundary translates seam refusals exactly like approval.
        with self.assertRaises(ReturnTransitionRefused) as caught:
            transition_return(
                self.request_by(),
                ret,
                from_status=ReturnRequest.Status.APPROVED,
                to_status=ReturnRequest.Status.APPROVED,
            )
        self.assertEqual(
            str(caught.exception),
            f"Return request #{ret.pk} was not re-driven: Return request "
            f"#{ret.pk} cannot be approved yet: another refund reservation "
            "is still in flight (400.00 held); approve again once it settles "
            "or expires so this return is not shortchanged..",
        )
        self.assertEqual(client.refund.create.call_count, 0)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "approved")
        self.assertIsNone(ret.refund_id)
        Refund.objects.filter(pk=hold.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        locked = transition_return(
            self.request_by(),
            ret,
            from_status=ReturnRequest.Status.APPROVED,
            to_status=ReturnRequest.Status.APPROVED,
        )
        self.assertIsNotNone(locked.refund_id)
        self.assertEqual(client.refund.create.call_count, 1)


@tag("orders")
class WiredRedriveBoundaryTests(RefundFSMBase):
    def test_self_edge_gateway_failure_is_translated_for_the_admin(self):
        from orders.refunds import RefundGatewayError

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        with mock.patch.object(
            refund_gateway,
            "refund_payment",
            side_effect=RefundGatewayError("provider timed out"),
        ):
            with self.assertRaises(ReturnTransitionRefused) as caught:
                transition_return(
                    self.request_by(),
                    ret,
                    from_status=ReturnRequest.Status.APPROVED,
                    to_status=ReturnRequest.Status.APPROVED,
                )
        self.assertEqual(
            str(caught.exception),
            f"Return request #{ret.pk} was not re-driven: the payment "
            "gateway could not complete the refund.",
        )
        ret.refresh_from_db()
        self.assertEqual(ret.status, "approved")
        self.assertIsNone(ret.refund_id)

    def test_self_edge_recovers_echo_consumed_expired_attempt(self):
        from io import StringIO

        from django.core.management import call_command

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        attempt = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal("900.00"),
            reason="lost response",
            idempotency_key=f"return-request-{ret.pk}",
        ).refund
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="webhook echo",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_RETREC1",
        )
        Refund.objects.filter(pk=attempt.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        with self.assertLogs(
            "orders.management.commands.sweep_refund_reservations", level="WARNING"
        ):
            call_command("sweep_refund_reservations", stdout=StringIO())
        adapter = _FetchStubAdapter(
            RefundRecord(
                id="rfnd_RETREC1",
                payment_id=order.razorpay_payment_id,
                amount_minor=90000,
                currency="INR",
                status="processed",
                raw=_noted(attempt),
            )
        )
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            locked = transition_return(
                self.request_by(),
                ret,
                from_status=ReturnRequest.Status.APPROVED,
                to_status=ReturnRequest.Status.APPROVED,
            )
        self.assertEqual(locked.refund_id, attempt.pk)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "processed")
        self.assertEqual(attempt.gateway_refund_id, "rfnd_RETREC1")
        self.assertFalse(Refund.objects.filter(pk=echo.pk).exists())
        self.assertEqual(adapter.create_calls, [])
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_approval_not_blocked_when_keyed_refund_exhausted_balance(self):
        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.REQUESTED
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="expired attempt",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            idempotency_key=f"return-request-{ret.pk}",
            actor=self.finance,
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="separate keyed refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_SEPKEYED1",
            idempotency_key="separate-admin-refund",
            actor=self.finance,
        )
        client = self.gateway()
        locked = transition_return(
            self.request_by(),
            ret,
            from_status=ReturnRequest.Status.REQUESTED,
            to_status=ReturnRequest.Status.APPROVED,
        )
        self.assertEqual(locked.status, "approved")
        self.assertIsNone(locked.refund_id)
        self.assertEqual(client.refund.create.call_count, 0)

    def test_echo_after_sweep_is_never_coalesced(self):
        from io import StringIO

        from django.core.management import call_command

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        attempt = reserve_refund(
            self.request_by(),
            order_id=order.pk,
            amount=Decimal("900.00"),
            reason="lost response",
            idempotency_key=f"return-request-{ret.pk}",
        ).refund
        Refund.objects.filter(pk=attempt.pk).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        with self.assertLogs(
            "orders.management.commands.sweep_refund_reservations", level="WARNING"
        ):
            call_command("sweep_refund_reservations", stdout=StringIO())
        # Dashboard refund lands only after the sweep stamp: outside window.
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="dashboard refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_DASH_LATE1",
        )
        client = self.gateway()
        locked = transition_return(
            self.request_by(),
            ret,
            from_status=ReturnRequest.Status.APPROVED,
            to_status=ReturnRequest.Status.APPROVED,
        )
        self.assertIsNone(locked.refund_id)
        self.assertEqual(client.refund.create.call_count, 0)
        echo.refresh_from_db()
        self.assertEqual(echo.status, "processed")
        self.assertEqual(echo.gateway_refund_id, "rfnd_DASH_LATE1")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "failed")

    def test_redrive_links_even_if_return_received_during_settle(self):
        from orders import returns as returns_module

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        issued = self.refund_row(
            order,
            amount="900.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_RACE1",
        )

        def fake_issue(return_request, *, request):
            fresh = ReturnRequest.objects.get(pk=ret.pk)
            fresh.status = ReturnRequest.Status.RECEIVED
            fresh.save(update_fields=["status"])
            return issued

        with mock.patch.object(
            returns_module, "issue_refund_for_return", side_effect=fake_issue
        ):
            result = redrive_approved_return_refund(ret, request=self.request_by())
        self.assertEqual(result.pk, issued.pk)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "received")
        self.assertEqual(ret.refund_id, issued.pk)


@tag("orders")
class Round4PinTests(RefundFSMBase):
    def test_refund_save_message_lists_pending_allowed_sorted(self):
        order = self.captured_order()
        row = self.refund_row(order, status=Refund.Status.PENDING)
        row.status = "bogus"
        with self.assertRaises(ValueError) as caught:
            row.save()
        self.assertEqual(
            str(caught.exception),
            f"Refund #{row.pk} cannot move from 'pending' to 'bogus'. "
            "Allowed from 'pending': failed, processed.",
        )

    def test_settle_at_exactly_total_logs_no_critical(self):
        order = self.captured_order(total="900.00")
        other = self.refund_row(
            order,
            amount="600.00",
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EXACT600",
        )
        pending = self.refund_row(order, amount="300.00")
        with self.assertNoLogs("orders.refunds", level="CRITICAL"):
            receipt = settle_refund(
                reservation=Reservation(
                    refund=pending,
                    order=order,
                    remaining=order.refundable_remaining,
                    replayed=False,
                ),
                gateway_refund_id="rfnd_EXACT300",
                request=self.request_by(),
                source="test",
                on_settled=None,
            )
        self.assertEqual(receipt.refund.status, "processed")
        self.assertEqual(Refund.refunded_total(order), Decimal("900.00"))
        other.refresh_from_db()
        self.assertEqual(other.status, "processed")

    def test_force_miss_returns_fresh_db_row_not_stale_instance(self):
        from orders import refunds as refunds_module

        order = self.captured_order(total="900.00")
        pending = self.refund_row(order, amount="200.00")
        Refund.objects.filter(pk=pending.pk).update(
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )
        pending.refresh_from_db()
        real_transition = refunds_module.transition_refund

        def zero_on_force(refund, target, *, expected_from, attestation=None, **kw):
            if attestation == "force_settle":
                return 0
            return real_transition(
                refund,
                target,
                expected_from=expected_from,
                attestation=attestation,
                **kw,
            )

        with (
            mock.patch.object(
                refund_settlement, "transition_refund", side_effect=zero_on_force
            ),
            self.assertLogs("orders.refunds", level="CRITICAL") as logs,
        ):
            receipt = settle_refund(
                reservation=Reservation(
                    refund=pending,
                    order=order,
                    remaining=order.refundable_remaining,
                    replayed=False,
                ),
                gateway_refund_id="rfnd_FORCE0",
                request=self.request_by(),
                source="test",
                on_settled=None,
            )
        self.assertTrue(
            any("could not be force-settled" in line for line in logs.output)
        )
        self.assertIsNot(receipt.refund, pending)
        self.assertEqual(receipt.refund.pk, pending.pk)
        self.assertEqual(receipt.refund.status, "failed")
        self.assertFalse(receipt.replayed)

    def test_refund_due_true_at_one_cent_settled(self):
        from orders.returns import refund_due_for_return

        order = self.captured_order(total="900.00")
        ret = ReturnRequest.objects.create(
            order=order, reason_code="damaged", status=ReturnRequest.Status.APPROVED
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("899.99"),
            reason="almost all",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_ALMOST899",
            actor=self.finance,
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("500.00"),
            reason="failed attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"return-request-{ret.pk}",
            actor=self.finance,
        )
        self.assertTrue(refund_due_for_return(ret))

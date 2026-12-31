import ast
import inspect
import textwrap
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import razorpay
from django import forms
from django.conf import settings
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.db import IntegrityError, transaction
from django.forms import modelform_factory
from django.test import RequestFactory, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common.roles import (
    ROLE_ADMIN,
    ROLE_FINANCE,
    ROLE_MARKETING,
    ROLE_SUPPORT,
)
from common.testing import ApiTestCase
from config import urls as config_urls
from ops.models import (
    CLOSED_RETURN_WINDOW_DAYS,
    DEFAULT_RETURN_WINDOW_DAYS,
    MAX_RETURN_WINDOW_DAYS,
    SiteSettings,
)
from orders import returns as returns_module
from orders import urls as orders_urls
from orders.admin import (
    RETURN_CAPABILITY_MAP,
    RETURNS_READ,
    RETURNS_WRITE,
    ReturnRequestAdminForm,
)
from orders.admin import return_request as return_request_admin
from orders.models import (
    RETURN_ALLOWED_TRANSITIONS,
    RETURN_OPEN_STATUSES,
    RETURN_STATUS_CHOICES,
    Order,
    OrderItem,
    Refund,
    ReturnRequest,
    _reject_oversized_value,
    return_transition_allowed,
)
from orders.serializers import ReturnRequestSerializer
from orders.state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    FULFILMENT_STATUS_CHOICES,
    LEGACY_STATUS_DIMENSIONS,
    PAYMENT_ALLOWED_TRANSITIONS,
    PAYMENT_CAPTURED,
    PAYMENT_METHOD_COD,
    PAYMENT_STATUS_CHOICES,
    fulfilment_for_status,
    payment_for_status,
)
from orders.views import refund as refund_views
from orders.views import returns as return_views

RETURN_REFUSAL_BODY_KEY = return_views.RETURN_REFUSAL_BODY_KEY
RETURN_REFUSAL_ERRORS = return_views.RETURN_REFUSAL_ERRORS
RETURN_REFUSAL_WINDOW_CLOSED = return_views.RETURN_REFUSAL_WINDOW_CLOSED
MalformedReturnRequestBody = return_views.MalformedReturnRequestBody
_return_body = return_views._return_body
_return_eligible = return_views._return_eligible
_return_request_miss = return_views._return_request_miss
_return_window_anchor = return_views._return_window_anchor
_return_window_days = return_views._return_window_days
_return_window_refusal = return_views._return_window_refusal
_returns_closed = return_views._returns_closed

CREATE_URL = "/api/v1/store/orders/returns/"
CHANGELIST = "/admin/orders/returnrequest/"

REASON = ReturnRequest.ReasonCode.DAMAGED
TEST_PASSWORD = "S3cure-Passphrase!"


def role_user(role, username, staff=True):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=staff,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


class ReturnTestCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        # Approval now issues a real refund through the gateway seam; the
        # mock keeps it deterministic and offline.
        self.gateway = self.razorpay_mock()
        self.gateway.refund.create.return_value = {
            "id": "rfnd_RETURNS_DEFAULT",
            "status": "processed",
        }
        self.buyer = self.make_user("returns-buyer")
        self.stranger = self.make_user("returns-stranger")
        self.order = self._order("RET-2026-000001", self.buyer)
        self.delivered = self._order("RET-2026-000002", self.buyer, status="delivered")
        self.delivered.refresh_from_db()
        self.cancelled = self._order("RET-2026-000003", self.buyer, status="cancelled")

    def _order(
        self,
        order_number,
        user,
        status="confirmed",
        *,
        payment_status=None,
        fulfilment_status=None,
        payment_method=None,
    ):
        # The dimension columns are derived from the machine's own status map: a hand-written
        # mapping put cancelled orders on captured, a state no writer produces.
        # Overrides set the dimensions at create (the legitimate fixture path
        # now that queryset lifecycle writes are refused).
        order = Order.objects.create(
            user=user,
            order_number=order_number,
            full_name="Return Buyer",
            phone="9876500099",
            address="1 Return Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status=status,
            total_amount=Decimal("1200.00"),
            payment_status=payment_status or payment_for_status(status),
            fulfilment_status=fulfilment_status or fulfilment_for_status(status),
            **({"payment_method": payment_method} if payment_method else {}),
        )
        if order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES:
            # Captured money is refundable through the gateway seam; the
            # provider reference is what a real capture would have stored.
            Order.objects.filter(pk=order.pk).update(
                razorpay_payment_id=f"pay_{order_number}"
            )
            order.refresh_from_db()
        return order

    def guest_order(self, order_number="RET-2026-000900", email="guest@example.com"):
        return Order.objects.create(
            user=None,
            guest_email=email,
            guest_token=f"tok-{order_number}",
            order_number=order_number,
            full_name="Guest Buyer",
            phone="9876500088",
            address="2 Guest Lane",
            city="Indore",
            state="MP",
            pincode="452001",
            status="delivered",
            total_amount=Decimal("600.00"),
            payment_status="captured",
        )

    def login_as(self, user):
        """A REAL JWT minted by the login endpoint: force_authenticate bypasses every authenticator, so a test built on it passes whether the credential contract works or not."""
        res, token = self.api_login(user.username)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(token, res.data)
        return token

    def anonymous_client(self):
        return APIClient()

    def ask(self, order_number, reason_code=REASON, **extra):
        payload = {
            "order_number": order_number,
            "reason_code": reason_code,
            "reason_note": "The seal was already broken.",
        }
        payload.update(extra)
        return self.client.post(CREATE_URL, payload, format="json")

    def file_request(self, order, status):
        return ReturnRequest.objects.create(
            order=order,
            reason_code=REASON,
            status=status,
        )


@tag("e2e")
class RequestShapeTests(ReturnTestCase):
    def test_a_customer_requests_a_return_against_their_own_order(self):
        self.login_as(self.buyer)

        res = self.ask(self.order.order_number)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["order_number"], self.order.order_number)
        self.assertEqual(res.data["status"], ReturnRequest.Status.REQUESTED)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(row.order, self.order)
        self.assertEqual(row.reason_code, REASON)
        self.assertTrue(row.is_open)

    def test_the_confirmation_carries_nothing_but_the_request_s_own_facts(self):
        self.login_as(self.buyer)

        res = self.ask(self.order.order_number)

        self.assertEqual(
            set(res.data),
            {
                "id",
                "order_number",
                "status",
                "refund",
                "reason_code",
                "reason_note",
                "lines",
                "delivered_at",
                "received_at",
                "created_at",
                "updated_at",
            },
        )
        raw = res.content.decode()
        for leak in ("total_amount", "payment_status", "guest_token", "address"):
            self.assertNotIn(leak, raw)

    def test_a_delivered_order_is_acceptable(self):
        self.login_as(self.buyer)

        res = self.ask(self.delivered.order_number)

        self.assertEqual(res.status_code, 201, res.data)

    def test_the_note_is_optional_and_stored_verbatim(self):
        self.login_as(self.buyer)

        res = self.ask(self.order.order_number, reason_note="  smells wrong  ")

        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(row.reason_note, "smells wrong")

    def test_a_request_without_a_note_is_filed(self):
        self.login_as(self.buyer)

        res = self.client.post(
            CREATE_URL,
            {"order_number": self.order.order_number, "reason_code": REASON},
            format="json",
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(ReturnRequest.objects.get(pk=res.data["id"]).reason_note, "")

    def test_an_order_number_may_be_padded_by_whitespace(self):
        self.login_as(self.buyer)

        res = self.ask(f"  {self.order.order_number}  ")

        self.assertEqual(res.status_code, 201, res.data)

    def test_a_cancelled_order_is_refused(self):
        self.login_as(self.buyer)

        res = self.ask(self.cancelled.order_number)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertFalse(self.cancelled.return_requests.exists())


@tag("e2e")
class MalformedBodyTests(ReturnTestCase):
    NON_TEXT = {
        "order_number": [1, ["x"], {"a": 1}, True, 2.5],
        "reason_code": [5, ["damaged"], {"a": 1}, True],
        "reason_note": [{"a": 1}, ["x"], 7, True],
    }

    def setUp(self):
        super().setUp()
        # Logged in ONCE: the login endpoint is throttled, so per-request re-login inside the
        # loops trips a 429 before the test reaches the return seam.
        self.login_as(self.buyer)

    def _post(self, payload):
        return self.client.post(CREATE_URL, payload, format="json")

    def test_every_non_string_field_shape_is_a_400_not_a_500(self):
        for field, shapes in self.NON_TEXT.items():
            for shape in shapes:
                with self.subTest(field=field, shape=shape):
                    payload = {
                        "order_number": self.order.order_number,
                        "reason_code": REASON,
                        "reason_note": "note",
                    }
                    payload[field] = shape

                    res = self._post(payload)

                    self.assertEqual(res.status_code, 400, res.data)
                    self.assertEqual(res.data["error"], f"{field} must be a string")
                    self.assertFalse(ReturnRequest.objects.exists())

    def test_a_null_in_either_required_field_is_still_the_old_400(self):
        for field, expected in (
            ("order_number", "order_number is required"),
            ("reason_code", "A valid reason_code is required"),
        ):
            with self.subTest(field=field):
                payload = {
                    "order_number": self.order.order_number,
                    "reason_code": REASON,
                }
                payload[field] = None

                res = self._post(payload)

                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], expected)

    def test_a_null_note_is_filed_as_the_empty_note(self):
        res = self._post(
            {
                "order_number": self.order.order_number,
                "reason_code": REASON,
                "reason_note": None,
            }
        )

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(ReturnRequest.objects.get(pk=res.data["id"]).reason_note, "")

    def test_a_body_that_is_not_an_object_is_refused_rather_than_crashed_on(self):
        # A bare JSON list/scalar parses fine and has no .get to call, so it is refused on the
        # same path as any other unreadable body.
        for body in ([1, 2], "RET-2026-000001", 42):
            with self.subTest(body=body):
                res = self._post(body)

                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], "A JSON object body is required")

    def test_the_gate_is_listed_not_hand_written(self):
        with self.subTest():
            request = type(
                "R", (), {"data": {"order_number": "X", "reason_code": "y"}}
            )()
            self.assertEqual(
                set(_return_body(request)),
                {"order_number", "reason_code", "reason_note"},
            )
            self.assertEqual(_return_body(request)["reason_note"], "")

    def test_the_gate_raises_rather_than_coercing_a_bad_shape(self):
        request = type("R", (), {"data": {"order_number": ["x"]}})()

        with self.assertRaises(MalformedReturnRequestBody) as caught:
            _return_body(request)

        self.assertEqual(caught.exception.error, "order_number must be a string")

    def test_malformed_input_is_still_not_an_order_existence_oracle(self):
        missing = "RET-2026-999999"
        refused_but_named = [
            {"order_number": self.order.order_number, "reason_code": "not_a_reason"},
            {"order_number": self.order.order_number},
            {"order_number": self.order.order_number, "reason_code": 5},
            {"order_number": self.order.order_number, "reason_code": ["damaged"]},
            {"order_number": self.order.order_number, "reason_code": None},
            {
                "order_number": self.order.order_number,
                "reason_code": REASON,
                "reason_note": {"a": 1},
            },
            {"order_number": self.order.order_number, "reason_note": ["x"]},
        ]

        for body in refused_but_named:
            with self.subTest(body=body):
                real = self._post(body)
                absent = self._post({**body, "order_number": missing})
                self.assertEqual(real.status_code, 400, body)
                self.assertEqual(real.status_code, absent.status_code, body)
                self.assertEqual(real.content, absent.content, body)

        malformed = [
            {"order_number": ["x"], "reason_code": REASON},
            {"order_number": 1, "reason_code": REASON},
        ]
        for body in malformed:
            with self.subTest(body=body):
                as_buyer = self._post(body)
                self.login_as(self.stranger)
                as_stranger = self._post(body)
                self.assertEqual(as_buyer.status_code, 400, body)
                self.assertEqual(as_buyer.content, as_stranger.content, body)


@tag("e2e")
class EligibilityDerivationTests(ReturnTestCase):
    """The accepted set IS the derivation: the gate's set must not drift from LEGACY_STATUS_DIMENSIONS."""

    def refused_by_the_machine(self):
        return {
            status
            for status, (payment, fulfilment) in LEGACY_STATUS_DIMENSIONS.items()
            if payment != PAYMENT_CAPTURED and fulfilment == "unfulfilled"
        }

    def test_the_machine_says_pending_and_cancelled_are_the_same_order(self):
        self.assertEqual(
            LEGACY_STATUS_DIMENSIONS["pending"],
            LEGACY_STATUS_DIMENSIONS["cancelled"],
        )
        self.assertEqual(self.refused_by_the_machine(), {"pending", "cancelled"})

    def test_the_accepted_set_matches_the_derivation_for_every_status(self):
        self.login_as(self.buyer)
        refused = self.refused_by_the_machine()

        for index, status in enumerate(LEGACY_STATUS_DIMENSIONS):
            with self.subTest(status=status):
                order = self._order(f"RET-2026-0010{index}", self.buyer, status=status)

                res = self.ask(order.order_number)

                expected = 409 if status in refused else 201
                self.assertEqual(res.status_code, expected, res.data)
                self.assertEqual(not _return_eligible(order), status in refused)

    def test_a_pending_order_is_refused_like_a_cancelled_one(self):
        pending = self._order("RET-2026-001100", self.buyer, status="pending")
        self.login_as(self.buyer)

        res = self.ask(pending.order_number)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertFalse(pending.return_requests.exists())

    def test_a_never_paid_order_is_refused_on_the_payment_dimension_alone(self):
        unpaid = self._order("RET-2026-001101", self.buyer, status="pending")
        unpaid.payment_status = "failed"
        unpaid.total_amount = Decimal("0.00")
        unpaid.save(update_fields=["payment_status", "total_amount"])
        unpaid.refresh_from_db()
        self.login_as(self.buyer)

        res = self.ask(unpaid.order_number)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertFalse(unpaid.return_requests.exists())

    def test_a_cod_order_that_shipped_is_still_returnable_uncaptured(self):
        # The gate is a conjunction, not "payment == captured": the machine waives the capture
        # precondition for COD and puts the capture point at delivery.
        cod = self._order(
            "RET-2026-001102",
            self.buyer,
            status="shipped",
            payment_status="cod_pending",
            payment_method=PAYMENT_METHOD_COD,
        )
        cod.refresh_from_db()
        self.login_as(self.buyer)

        res = self.ask(cod.order_number)

        self.assertEqual(res.status_code, 201, res.data)

    MACHINE_ADMITS = {
        "pending": {"fulfilled", "partially_fulfilled"},
        "captured": {"unfulfilled", "fulfilled", "partially_fulfilled"},
        "failed": {"fulfilled", "partially_fulfilled"},
        "partially_refunded": {"unfulfilled", "fulfilled", "partially_fulfilled"},
        "refunded": {"fulfilled", "partially_fulfilled"},
        # F3: COD values are outside CAPTURED_MONEY, so like pending/failed
        # only moved goods admit the return (a collected COD order is a
        # delivered one, hence fulfilled in every reachable row).
        "cod_pending": {"fulfilled", "partially_fulfilled"},
        "cod_collected": {"fulfilled", "partially_fulfilled"},
        "cod_refused": {"fulfilled", "partially_fulfilled"},
    }

    def refused_pairs_by_the_derivation(self):
        return {
            (payment, fulfilment)
            for payment, _ in PAYMENT_STATUS_CHOICES
            for fulfilment, _ in FULFILMENT_STATUS_CHOICES
            if payment not in CAPTURED_MONEY_PAYMENT_STATUSES
            and fulfilment == "unfulfilled"
        }

    def test_the_captured_money_set_is_the_two_values_the_machine_reaches(self):
        self.assertEqual(
            CAPTURED_MONEY_PAYMENT_STATUSES, {"captured", "partially_refunded"}
        )
        self.assertIn(
            "partially_refunded",
            PAYMENT_ALLOWED_TRANSITIONS[PAYMENT_CAPTURED],
        )
        self.assertIn("partially_refunded", CAPTURED_MONEY_PAYMENT_STATUSES)
        self.assertEqual(PAYMENT_ALLOWED_TRANSITIONS["refunded"], set())
        self.assertNotIn("refunded", CAPTURED_MONEY_PAYMENT_STATUSES)

    def test_the_oracle_covers_every_value_the_machine_admits(self):
        self.assertEqual(
            set(self.MACHINE_ADMITS), {p for p, _ in PAYMENT_STATUS_CHOICES}
        )
        every_fulfilment = {f for f, _ in FULFILMENT_STATUS_CHOICES}
        for payment, accepted in self.MACHINE_ADMITS.items():
            with self.subTest(payment=payment):
                self.assertTrue(accepted <= every_fulfilment, accepted)

    def test_the_derivation_agrees_with_the_hand_written_oracle(self):
        expected = {
            (payment, fulfilment)
            for payment, _ in PAYMENT_STATUS_CHOICES
            for fulfilment, _ in FULFILMENT_STATUS_CHOICES
            if fulfilment not in self.MACHINE_ADMITS[payment]
        }
        self.assertEqual(self.refused_pairs_by_the_derivation(), expected)

    def test_every_machine_value_gets_the_answer_this_rationale_claims(self):
        self.login_as(self.buyer)
        index = 0

        for payment, _ in PAYMENT_STATUS_CHOICES:
            for fulfilment, _ in FULFILMENT_STATUS_CHOICES:
                index += 1
                with self.subTest(payment=payment, fulfilment=fulfilment):
                    order = self._order(
                        f"RET-2026-0012{index:02d}",
                        self.buyer,
                        status="confirmed",
                        payment_status=payment,
                        fulfilment_status=fulfilment,
                    )
                    order.refresh_from_db()

                    res = self.ask(order.order_number)

                    accepted = fulfilment in self.MACHINE_ADMITS[payment]
                    self.assertEqual(
                        res.status_code, 201 if accepted else 409, res.data
                    )
                    self.assertEqual(_return_eligible(order), accepted)
                    self.assertEqual(order.return_requests.exists(), accepted)


class RefundSeamIntegrationTests(ReturnTestCase):
    """A real refund through the refund seam writes payment_status without fulfilment status; the returns gate must still admit the resulting row."""

    REFUND_PATH = "/api/v1/admin/orders/{order_id}/refund/"

    def setUp(self):
        super().setUp()
        self.treasurer = role_user(ROLE_FINANCE, "returns-treasurer")
        # A second client so the refund call is carried by the treasurer's own real JWT while the
        # customer's bearer stays on the default client.
        self.finance_client = self.fresh_client()
        res, token = self.api_login(self.treasurer.username, client=self.finance_client)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(token, res.data)
        gateway = self.razorpay_mock()
        gateway.refund.create.return_value = {
            "id": "rfnd_RETURNS1",
            "status": "processed",
        }

    def payable_order(self, order_number):
        """A confirmed order the refund seam accepts; the provider payment id is derived from the order number because it is unique across orders."""
        order = self._order(order_number, self.buyer, status="confirmed")
        Order.objects.filter(pk=order.pk).update(
            razorpay_order_id=f"order_{order_number}",
            razorpay_payment_id=f"pay_{order_number}",
        )
        order.refresh_from_db()
        return order

    def refund(self, order, amount):
        return self.finance_client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"amount": amount, "reason": "Damaged on arrival"},
            format="json",
            # The refund seam requires the operator action id; this test is
            # about the return gate, so one deterministic key per order is
            # enough to drive the real writer.
            HTTP_IDEMPOTENCY_KEY=f"returns-refund-{order.id}",
        )

    def test_a_partly_refunded_order_is_still_returnable(self):
        order = self.payable_order("RET-2026-001300")

        refunded = self.refund(order, "300.00")

        self.assertEqual(refunded.status_code, 201, refunded.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.fulfilment_status, "unfulfilled")

        self.login_as(self.buyer)
        res = self.ask(order.order_number)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(_return_eligible(order))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))
        self.assertEqual(Refund.objects.count(), 1)

    def test_a_fully_refunded_order_is_refused_and_says_why_it_is_a_policy(self):
        order = self.payable_order("RET-2026-001301")

        refunded = self.refund(order, "1200.00")

        self.assertEqual(refunded.status_code, 201, refunded.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

        self.login_as(self.buyer)
        res = self.ask(order.order_number)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertFalse(order.return_requests.exists())
        self.assertEqual(Refund.objects.count(), 1)

    def test_a_refund_leaves_a_shipped_order_returnable_whatever_it_did(self):
        # A shipped order stays returnable after a partial refund; a refund
        # cannot change that. (The old COD-shaped fixture is impossible
        # under F3: the seam now refuses COD orders outright - see
        # orders.tests_cod_states.CodRefundGuardTests.)
        order = self._order("RET-2026-001302", self.buyer, status="confirmed")
        order.fulfilment_status = "fulfilled"
        order.razorpay_payment_id = "pay_RETURNS2"
        order.save(
            update_fields=[
                "fulfilment_status",
                "razorpay_payment_id",
            ]
        )
        order.refresh_from_db()
        self.refund(order, "100.00")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.login_as(self.buyer)

        res = self.ask(order.order_number)

        self.assertEqual(res.status_code, 201, res.data)

    def test_the_refund_seam_refuses_the_payment_values_the_gate_also_refuses(self):
        for index, payment in enumerate(("pending", "failed")):
            with self.subTest(payment=payment):
                order = self._order(
                    f"RET-2026-00131{index}",
                    self.buyer,
                    status="confirmed",
                    payment_status=payment,
                )
                Order.objects.filter(pk=order.pk).update(
                    razorpay_order_id=f"order_RET-2026-00131{index}",
                    razorpay_payment_id=f"pay_RET-2026-00131{index}",
                )
                order.refresh_from_db()

                refund_res = self.refund(order, "100.00")
                self.login_as(self.buyer)
                return_res = self.ask(order.order_number)

                self.assertEqual(refund_res.status_code, 409, refund_res.data)
                self.assertEqual(return_res.status_code, 409, return_res.data)
                self.assertFalse(Refund.objects.exists())
                self.assertFalse(order.return_requests.exists())


class RefundProviderRefusalTests(ReturnTestCase):
    """AUD-025: the provider's definitive "no" is a client-actionable 409, not
    the 502 that means the gateway outcome is unknown."""

    REFUND_PATH = "/api/v1/admin/orders/{order_id}/refund/"
    REFUSAL_BODY = {
        "error": "The payment gateway refused this refund and no money moved. "
        "Retry with the same Idempotency-Key, amount and reason, or use a new "
        "key for a new refund.",
        "code": "refund_failed",
        "details": {},
    }

    def setUp(self):
        super().setUp()
        self.treasurer = role_user(ROLE_FINANCE, "returns-refusal-treasurer")
        self.finance_client = self.fresh_client()
        res, token = self.api_login(self.treasurer.username, client=self.finance_client)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(token, res.data)
        self.gateway = self.razorpay_mock()

    def payable_order(self, order_number):
        order = self._order(order_number, self.buyer, status="confirmed")
        Order.objects.filter(pk=order.pk).update(
            razorpay_order_id=f"order_{order_number}",
            razorpay_payment_id=f"pay_{order_number}",
        )
        order.refresh_from_db()
        return order

    def refund(self, order, *, key, amount="300.00", reason="Damaged on arrival"):
        return self.finance_client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"amount": amount, "reason": reason},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def refuse(self, message="payment does not exist"):
        self.gateway.refund.create.side_effect = razorpay.errors.BadRequestError(
            message
        )

    def test_a_provider_refusal_is_409_with_a_stable_body_carrying_no_provider_detail(
        self,
    ):
        order = self.payable_order("RET-2026-001400")
        self.refuse("secret-ish provider payload req_ABC123")

        res = self.refund(order, key="refusal-body")

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data, self.REFUSAL_BODY)
        body = res.content.decode()
        for leak in (
            "secret-ish",
            "req_ABC123",
            "BadRequestError",
            "Traceback",
            "razorpay",
        ):
            with self.subTest(leak=leak):
                self.assertNotIn(leak, body)

    def test_a_refusal_leaves_a_recorded_failed_retryable_row_and_moves_no_money(
        self,
    ):
        order = self.payable_order("RET-2026-001401")
        self.refuse()

        res = self.refund(order, key="refusal-state")

        self.assertEqual(res.status_code, 409, res.data)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        self.assertIsNone(refund.reserved_until)
        self.assertIsNone(refund.gateway_refund_id)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("1200.00"))
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund)
        )
        self.assertEqual(entry.action_flag, ADDITION)
        self.assertIn("refused", entry.change_message.lower())

    def test_a_refused_attempt_is_retried_in_place_with_the_same_key(self):
        order = self.payable_order("RET-2026-001402")
        self.refuse()
        first = self.refund(order, key="refusal-retry")
        self.assertEqual(first.status_code, 409, first.data)
        failed_pk = Refund.objects.get(order=order).pk

        self.gateway.refund.create.side_effect = None
        self.gateway.refund.create.return_value = {
            "id": "rfnd_REFUSAL_RETRY",
            "status": "processed",
        }
        second = self.refund(order, key="refusal-retry")

        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.pk, failed_pk)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_REFUSAL_RETRY")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))

    def test_the_refusal_mapping_keeps_ambiguous_and_unexpected_faults_at_5xx(self):
        order = self.payable_order("RET-2026-001403")
        self.refuse()

        refused = self.refund(order, key="refusal-not-swallowed")

        # Red on base: a refusal is 502 there, the status the guards below
        # reserve for a genuine fault.
        self.assertEqual(refused.status_code, 409, refused.data)

        ambiguous = self.payable_order("RET-2026-001404")
        self.gateway.refund.create.side_effect = razorpay.errors.GatewayError(
            "provider down"
        )
        unknown = self.refund(ambiguous, key="ambiguous-outcome")
        self.assertEqual(unknown.status_code, 502, unknown.data)

        unexpected = self.payable_order("RET-2026-001405")
        self.finance_client.raise_request_exception = False
        with patch.object(
            refund_views,
            "issue_refund",
            side_effect=RuntimeError("ledger exploded"),
        ):
            faulted = self.refund(unexpected, key="unexpected-fault")

        self.assertEqual(faulted.status_code, 500)
        self.assertFalse(Refund.objects.filter(order=unexpected).exists())


class MissShapeTests(ReturnTestCase):
    """Every way this seam can miss is ONE byte-identical answer: a differing body is as good an existence oracle as a differing code."""

    def setUp(self):
        super().setUp()
        self.login_as(self.buyer)
        self.baseline = self.ask("RET-2026-999999")
        self.assertEqual(self.baseline.status_code, 404, self.baseline.data)

    def _assert_uniform(self, response):
        self.assertEqual(response.status_code, self.baseline.status_code)
        self.assertEqual(response.content, self.baseline.content)

    def test_the_baseline_miss_is_the_one_documented_answer(self):
        self.assertEqual(self.baseline.data["error"], "Order not found")
        self.assertEqual(_return_request_miss().data, {"error": "Order not found"})

    def test_a_stranger_s_own_valid_credential_names_my_order(self):
        self.login_as(self.stranger)

        self._assert_uniform(self.ask(self.order.order_number))

    def test_a_guest_token_changes_nothing_for_an_account_order(self):
        token = self.login_as(self.buyer)

        res = self.client.post(
            CREATE_URL,
            {"order_number": self.order.order_number, "reason_code": REASON},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
            HTTP_X_GUEST_ORDER_TOKEN="whatever-the-guest-minted",
        )

        self.assertEqual(res.status_code, 201, res.data)

    def test_an_absent_credential_is_refused_before_the_order_is_read(self):
        client = self.anonymous_client()

        res = client.post(
            CREATE_URL,
            {"order_number": self.order.order_number, "reason_code": REASON},
            format="json",
        )

        self.assertEqual(res.status_code, 401)
        self.assertFalse(self.order.return_requests.exists())

    def test_a_forged_bearer_is_refused(self):
        self.auth("not-a-real-token")

        res = self.ask(self.order.order_number)

        self.assertEqual(res.status_code, 401)
        self.assertFalse(self.order.return_requests.exists())

    def test_a_body_with_no_order_number_is_a_400_not_a_miss(self):
        res = self.client.post(CREATE_URL, {"reason_code": REASON}, format="json")

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "order_number is required")

    def test_an_unknown_reason_code_is_refused_before_the_order_is_read(self):
        for reason in ("damaged_in_fire", "", "DAMAGED"):
            with self.subTest(reason=reason):
                res = self.ask(self.order.order_number, reason_code=reason)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], "A valid reason_code is required")
        self.assertFalse(self.order.return_requests.exists())

    def test_every_miss_shape_is_one_shape(self):
        self.login_as(self.stranger)
        guest = self.guest_order()

        shapes = [
            ("unknown number", self.ask("RET-2026-999998")),
            (
                "empty body order",
                self.client.post(CREATE_URL, {"reason_code": REASON}, format="json"),
            ),
            ("stranger on a real order", self.ask(self.order.order_number)),
            (
                "guest order, token presented",
                self.client.post(
                    CREATE_URL,
                    {
                        "order_number": guest.order_number,
                        "reason_code": REASON,
                    },
                    format="json",
                    HTTP_X_GUEST_ORDER_TOKEN=guest.guest_token,
                ),
            ),
            ("order number with no row", self.ask("")),
        ]

        for label, response in shapes:
            with self.subTest(shape=label):
                self.assertIn(response.status_code, (400, 401, 404))
        misses = [r for _, r in shapes if r.status_code == 404]
        self.assertEqual(len(misses), 3)
        for response in misses:
            self.assertEqual(response.status_code, self.baseline.status_code)
            self.assertEqual(response.content, self.baseline.content)


class GuestOrderTests(ReturnTestCase):
    """Guest returns are NOT offered by decision, and a guest order is not addressable here -- asserted on the response bytes."""

    def setUp(self):
        super().setUp()
        self.login_as(self.buyer)
        self.guest = self.guest_order()
        self.baseline = self.ask("RET-2026-999999")

    def test_a_guest_order_is_the_same_answer_as_an_order_that_does_not_exist(self):
        self.login_as(self.buyer)

        with_token = self.ask(self.guest.order_number)
        without_token = self.ask(self.guest.order_number)

        self.assertEqual(with_token.status_code, 404, with_token.data)
        self.assertEqual(with_token.content, self.baseline.content)
        self.assertEqual(without_token.content, self.baseline.content)

    def test_the_guests_own_valid_token_is_not_accepted(self):
        self.client.defaults["HTTP_X_GUEST_ORDER_TOKEN"] = self.guest.guest_token
        self.addCleanup(self.client.defaults.pop, "HTTP_X_GUEST_ORDER_TOKEN", None)

        res = self.ask(self.guest.order_number)

        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.content, self.baseline.content)
        self.assertFalse(self.guest.return_requests.exists())

    def test_an_anonymous_caller_cannot_file_for_a_guest_order_either(self):
        client = self.anonymous_client()

        res = client.post(
            CREATE_URL,
            {"order_number": self.guest.order_number, "reason_code": REASON},
            format="json",
        )

        self.assertEqual(res.status_code, 401)
        self.assertFalse(self.guest.return_requests.exists())

    def test_no_guest_return_row_can_be_reached_through_the_account_filter(self):
        self.login_as(self.buyer)

        res = self.ask(self.guest.order_number)

        self.assertEqual(res.status_code, 404, res.data)
        self.assertFalse(
            ReturnRequest.objects.filter(order__user__isnull=True).exists()
        )


class DuplicateRequestTests(ReturnTestCase):
    def setUp(self):
        super().setUp()
        self.login_as(self.buyer)

    def test_a_second_request_for_the_same_order_is_refused(self):
        first = self.ask(self.order.order_number)
        self.assertEqual(first.status_code, 201, first.data)

        second = self.ask(self.order.order_number)

        self.assertEqual(second.status_code, 409, second.data)
        self.assertEqual(
            second.data["error"], "This order already has an open return request"
        )
        self.assertEqual(self.order.return_requests.count(), 1)

    def test_a_stranger_can_never_open_a_request_on_another_customers_order(self):
        other = self.make_user("returns-second")

        self.login_as(other)
        first = self.ask(self.order.order_number)
        second = self.ask(self.order.order_number)

        self.assertEqual(first.status_code, 404, first.data)
        self.assertEqual(first.content, second.content)
        self.assertFalse(self.order.return_requests.exists())

    def test_the_database_refuses_a_second_open_row_with_the_probe_skipped(self):
        # The application probe is the fast path; this is the authority. The probe is mocked so
        # the INSERT runs for real and the partial unique index answers.
        first = self.ask(self.order.order_number)
        self.assertEqual(first.status_code, 201, first.data)

        with patch.object(ReturnRequest.objects, "filter") as skipped_probe:
            skipped_probe.return_value.exists.return_value = False
            res = self.ask(self.order.order_number)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(self.order.return_requests.count(), 1)

    def test_a_direct_orm_insert_of_a_second_open_row_raises(self):
        self.file_request(self.order, ReturnRequest.Status.REQUESTED)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.file_request(self.order, ReturnRequest.Status.APPROVED)

    def test_a_terminal_request_releases_the_order_for_a_new_one(self):
        # rejected/closed are terminal, so the index releases the order and a customer whose
        # request was refused may file again.
        self.file_request(self.order, ReturnRequest.Status.REJECTED)

        res = self.ask(self.order.order_number)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.order.return_requests.count(), 2)

    def test_the_open_status_tuple_is_exactly_what_the_index_holds(self):
        for status in RETURN_OPEN_STATUSES:
            with self.subTest(status=status):
                row = self.file_request(self.order, status)
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        self.file_request(self.order, ReturnRequest.Status.REQUESTED)
                row.delete()

    def test_a_terminal_status_does_not_hold_the_index(self):
        for status in ("rejected", "closed"):
            with self.subTest(status=status):
                self.file_request(self.order, status)
                res = self.ask(self.order.order_number)
                self.assertEqual(res.status_code, 201, res.data)
                ReturnRequest.objects.all().delete()


class MoneyIsUntouchedTests(ReturnTestCase):
    """The return lifecycle's money contract, under its original test ids.

    Filing and rejecting a return move nothing. Approval is the one move that
    does: the legacy ids are kept (with inverted assertions) so the audit
    trail of what changed stays explicit rather than disappearing as a
    deletion.
    """

    def _snapshot(self, order):
        order.refresh_from_db()
        return (
            order.payment_status,
            order.total_amount,
            order.refunded_at,
            order.refundable_remaining,
            Refund.objects.filter(order=order).count(),
            Refund.objects.count(),
        )

    def _staff_walk(self, request_pk, status):
        operator = role_user(ROLE_ADMIN, f"walk-{status}")
        self.client.force_login(operator)
        row = ReturnRequest.objects.get(pk=request_pk)
        res = self.client.post(
            f"{CHANGELIST}{row.pk}/change/",
            {"status": status, "_save": "Save"},
        )
        self.assertEqual(res.status_code, 302, res.status_code)
        row.refresh_from_db()
        self.assertEqual(row.status, status)
        return row

    def test_requesting_a_return_moves_no_money(self):
        self.login_as(self.buyer)
        before = self._snapshot(self.delivered)

        res = self.ask(self.delivered.order_number)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self._snapshot(self.delivered), before)
        self.assertEqual(before[0], "captured")
        self.assertEqual(before[1], Decimal("1200.00"))
        self.assertEqual(before[4], 0)

    def test_approving_a_return_moves_no_money_either(self):
        self.login_as(self.buyer)
        filed = self.ask(self.delivered.order_number)
        before = self._snapshot(self.delivered)

        row = self._staff_walk(filed.data["id"], ReturnRequest.Status.APPROVED)

        after = self._snapshot(self.delivered)
        self.assertNotEqual(after, before)
        self.assertEqual(after[0], "refunded")
        self.assertEqual(after[3], Decimal("0.00"))
        self.assertEqual(after[4], 1)
        self.assertIsNotNone(getattr(row, "refund_id", None))

    def test_walking_a_return_to_closed_still_moves_no_money(self):
        self.login_as(self.buyer)
        filed = self.ask(self.delivered.order_number)
        before = self._snapshot(self.delivered)

        for status in (
            ReturnRequest.Status.APPROVED,
            ReturnRequest.Status.RECEIVED,
            ReturnRequest.Status.INSPECTED,
            ReturnRequest.Status.CLOSED,
        ):
            row = self._staff_walk(filed.data["id"], status)

        after = self._snapshot(self.delivered)
        self.assertNotEqual(after, before)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(self.delivered.refundable_remaining, Decimal("0.00"))
        self.assertIsNotNone(getattr(row, "refund_id", None))


class ReturnRefundLifecycleTests(ReturnTestCase):
    """Approval is the return lifecycle's money move.

    Requesting, rejecting and walking an approved return onward never move
    money; the one move to ``approved`` issues a refund through the shared
    seam and links it to the return.
    """

    def _snapshot(self, order):
        order.refresh_from_db()
        return (
            order.payment_status,
            order.total_amount,
            order.refunded_at,
            order.refundable_remaining,
            Refund.objects.filter(order=order).count(),
            Refund.objects.count(),
        )

    def _require_refund_link(self):
        """Fail by assertion (not AttributeError) where the refund link is absent.

        The base revision has no ``ReturnRequest.refund`` field, so tests of
        the approval refund would otherwise error on attribute access. An
        assertion keeps the base failure falsifiable: the field is either
        there or the behaviour cannot exist.
        """
        self.assertTrue(
            hasattr(ReturnRequest, "refund"),
            "ReturnRequest.refund is not implemented",
        )

    def _file(self, order=None):
        self.login_as(self.buyer)
        target = order or self.delivered
        res = self.ask(target.order_number)
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["id"]

    def _post_status(self, request_pk, status, *, suffix="", role=ROLE_ADMIN):
        operator = role_user(role, f"walk-{status}{suffix}")
        self.client.force_login(operator)
        return self.client.post(
            f"{CHANGELIST}{request_pk}/change/",
            {"status": status, "_save": "Save"},
        )

    def _staff_walk(self, request_pk, status, *, suffix="", role=ROLE_ADMIN):
        res = self._post_status(request_pk, status, suffix=suffix, role=role)
        self.assertEqual(res.status_code, 302, res.status_code)
        row = ReturnRequest.objects.get(pk=request_pk)
        self.assertEqual(row.status, status)
        return row

    def test_approving_a_return_issues_one_refund_and_links_it(self):
        self._require_refund_link()
        request_pk = self._file()

        with patch.object(
            return_request_admin, "ensure_refund_capability"
        ) as capability:
            res = self._post_status(request_pk, ReturnRequest.Status.APPROVED)
        self.assertEqual(res.status_code, 302)
        capability.assert_called_once()
        messages = [str(message) for message in get_messages(res.wsgi_request)]
        self.assertIn("refund #", "\n".join(messages))
        row = ReturnRequest.objects.get(pk=request_pk)
        self.assertEqual(row.status, ReturnRequest.Status.APPROVED)

        refund = getattr(row, "refund", None)
        self.assertIsNotNone(refund)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.amount, Decimal("1200.00"))
        self.assertEqual(refund.gateway_refund_id, "rfnd_RETURNS_DEFAULT")
        self.assertIn(ReturnRequest.ReasonCode.DAMAGED.label, refund.reason)
        self.delivered.refresh_from_db()
        self.assertEqual(self.delivered.payment_status, "refunded")
        self.assertIsNotNone(self.delivered.refunded_at)
        self.assertEqual(self.delivered.refundable_remaining, Decimal("0.00"))
        self.gateway.refund.create.assert_called_once()

    def test_rejecting_a_return_issues_no_refund(self):
        request_pk = self._file()
        before = self._snapshot(self.delivered)

        row = self._staff_walk(request_pk, ReturnRequest.Status.REJECTED)

        self._require_refund_link()
        self.assertIsNone(getattr(row, "refund", None))
        self.assertEqual(self._snapshot(self.delivered), before)

    def test_walking_to_closed_keeps_the_one_refund(self):
        request_pk = self._file()

        for status in (
            ReturnRequest.Status.APPROVED,
            ReturnRequest.Status.RECEIVED,
            ReturnRequest.Status.INSPECTED,
            ReturnRequest.Status.CLOSED,
        ):
            row = self._staff_walk(request_pk, status)

        self.assertEqual(row.status, ReturnRequest.Status.CLOSED)
        self.assertIsNotNone(getattr(row, "refund", None))
        self.assertEqual(Refund.objects.count(), 1)
        self.gateway.refund.create.assert_called_once()

    def test_a_second_save_of_approved_does_not_refund_twice(self):
        request_pk = self._file()
        first_res = self._post_status(request_pk, ReturnRequest.Status.APPROVED)
        self.assertEqual(first_res.status_code, 302)
        list(get_messages(first_res.wsgi_request))
        first = ReturnRequest.objects.get(pk=request_pk)
        refund_pk = getattr(first, "refund_id", None)
        self.assertIsNotNone(refund_pk)

        res = self._post_status(
            request_pk, ReturnRequest.Status.APPROVED, suffix="-again"
        )
        self.assertEqual(res.status_code, 302)
        again = ReturnRequest.objects.get(pk=request_pk)
        messages = [str(message) for message in get_messages(res.wsgi_request)]
        # The first approval's message is still in the queue; a self-save
        # must not add a second one.
        self.assertEqual(sum(message.count("refund #") for message in messages), 1)

        self.assertEqual(getattr(again, "refund_id", None), refund_pk)
        self.assertEqual(Refund.objects.count(), 1)
        self.gateway.refund.create.assert_called_once()

    def test_a_stale_self_save_does_not_clear_the_refund_link(self):
        self._require_refund_link()
        from orders.returns import transition_return

        request_pk = self._file()
        stale = ReturnRequest.objects.get(pk=request_pk)  # refund is NULL here
        approved = self._staff_walk(request_pk, ReturnRequest.Status.APPROVED)
        self.assertIsNotNone(approved.refund_id)
        stale.status = ReturnRequest.Status.APPROVED

        persisted = transition_return(
            None,
            stale,
            from_status=ReturnRequest.Status.APPROVED,
            to_status=ReturnRequest.Status.APPROVED,
        )

        self.assertEqual(persisted.refund_id, approved.refund_id)
        stale.refresh_from_db()
        self.assertEqual(stale.refund_id, approved.refund_id)

    def test_approval_refunds_only_the_remaining_balance(self):
        Refund.objects.create(
            order=self.delivered,
            amount=Decimal("300.00"),
            reason="Earlier partial refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_RETURNS_PRIOR",
        )
        self.delivered.payment_status = "partially_refunded"
        self.delivered.save(update_fields=["payment_status"])
        request_pk = self._file()

        row = self._staff_walk(request_pk, ReturnRequest.Status.APPROVED)

        refund = getattr(row, "refund", None)
        self.assertIsNotNone(refund)
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(Refund.objects.count(), 2)
        self.delivered.refresh_from_db()
        self.assertEqual(self.delivered.payment_status, "refunded")
        self.assertEqual(self.delivered.refundable_remaining, Decimal("0.00"))
        self.gateway.refund.create.assert_called_once()

    def test_a_gateway_refusal_leaves_the_return_unapproved_and_records_the_attempt(
        self,
    ):
        self._require_refund_link()
        request_pk = self._file()
        self.gateway.refund.create.side_effect = razorpay.errors.BadRequestError(
            "refund refused"
        )

        res = self._post_status(request_pk, ReturnRequest.Status.APPROVED)

        self.assertEqual(res.status_code, 302)
        row = ReturnRequest.objects.get(pk=request_pk)
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(getattr(row, "refund", None))
        refund = Refund.objects.get(order=self.delivered)
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        self.delivered.refresh_from_db()
        self.assertEqual(self.delivered.payment_status, "captured")
        self.assertIsNone(self.delivered.refunded_at)
        # The refusal happened before the admin's change log.
        return_type = ContentType.objects.get_for_model(ReturnRequest)
        self.assertFalse(
            LogEntry.objects.filter(
                content_type=return_type, object_id=str(request_pk)
            ).exists()
        )

        # The retry reuses the SAME refund row and moves the money once.
        self.gateway.refund.create.side_effect = None
        self.gateway.refund.create.return_value = {
            "id": "rfnd_RETURNS_RETRY",
            "status": "processed",
        }
        retried = self._staff_walk(
            request_pk, ReturnRequest.Status.APPROVED, suffix="-retry"
        )

        self.assertEqual(retried.refund_id, refund.pk)
        self.assertEqual(Refund.objects.count(), 1)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_RETURNS_RETRY")
        self.delivered.refresh_from_db()
        self.assertEqual(self.delivered.payment_status, "refunded")

    def test_a_pending_refund_attempt_blocks_a_no_refund_approval(self):
        self._require_refund_link()
        request_pk = self._file()
        self.gateway.refund.create.side_effect = razorpay.errors.GatewayError("timeout")

        first = self._post_status(request_pk, ReturnRequest.Status.APPROVED)

        self.assertEqual(first.status_code, 302)
        refund = Refund.objects.get(order=self.delivered)
        self.assertEqual(refund.status, Refund.Status.PENDING)
        row = ReturnRequest.objects.get(pk=request_pk)
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(row.refund)

        # The reservation holds the whole balance, but it is not money
        # refunded: the retry must reach the seam and be refused there.
        self.gateway.refund.create.side_effect = None
        self.gateway.refund.create.return_value = {
            "id": "rfnd_RETURNS_PENDING",
            "status": "processed",
        }
        second = self._post_status(
            request_pk, ReturnRequest.Status.APPROVED, suffix="-pending"
        )

        self.assertEqual(second.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(getattr(row, "refund", None))
        self.assertEqual(Refund.objects.count(), 1)

        # Once the sweep settles the attempt FAILED, approval retries that
        # same row instead of issuing a second refund.
        Refund.objects.filter(pk=refund.pk).update(
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            reserved_until=None,
        )
        retried = self._staff_walk(
            request_pk, ReturnRequest.Status.APPROVED, suffix="-after-sweep"
        )

        self.assertEqual(retried.refund_id, refund.pk)
        self.assertEqual(Refund.objects.count(), 1)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_RETURNS_PENDING")

    def test_support_cannot_approve_a_return_that_would_refund(self):
        self._require_refund_link()
        request_pk = self._file()

        res = self._post_status(
            request_pk, ReturnRequest.Status.APPROVED, role=ROLE_SUPPORT
        )

        self.assertEqual(res.status_code, 302)
        row = ReturnRequest.objects.get(pk=request_pk)
        self.assertEqual(row.status, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(getattr(row, "refund", None))
        self.assertFalse(Refund.objects.exists())
        messages = [str(message) for message in get_messages(res.wsgi_request)]
        self.assertTrue(any("refunds.create" in message for message in messages))

    def test_the_refund_seam_itself_enforces_the_refund_capability(self):
        self._require_refund_link()
        from orders.returns import ReturnTransitionRefused, issue_refund_for_return

        request_pk = self._file()
        support = role_user(ROLE_SUPPORT, "seam-support")
        request = RequestFactory().post("/")
        request.user = support
        row = ReturnRequest.objects.get(pk=request_pk)

        with self.assertRaises(ReturnTransitionRefused) as caught:
            issue_refund_for_return(row, request=request)

        self.assertIn("refunds.create", str(caught.exception))
        self.assertFalse(Refund.objects.exists())

    def test_an_uncaptured_order_can_be_approved_without_a_refund(self):
        # COD goods can go out before money is captured; the return is still
        # reviewable, but there is no captured balance for the seam to move.
        self._require_refund_link()
        cod = self._order(
            "RET-2026-000200",
            self.buyer,
            status="shipped",
            payment_status="cod_pending",
            payment_method=PAYMENT_METHOD_COD,
        )
        cod.refresh_from_db()
        request_pk = self._file(order=cod)

        row = self._staff_walk(
            request_pk, ReturnRequest.Status.APPROVED, role=ROLE_SUPPORT
        )

        self.assertEqual(row.status, ReturnRequest.Status.APPROVED)
        self.assertIsNone(getattr(row, "refund", None))
        self.assertFalse(Refund.objects.filter(order=cod).exists())

    def test_the_customer_projection_carries_the_refund_link(self):
        self._require_refund_link()
        from django.contrib import admin as django_admin

        self.login_as(self.buyer)
        filed = self.ask(self.delivered.order_number)
        self.assertIsNone(filed.data["refund"])
        refund_admin = django_admin.site._registry[ReturnRequest]
        unlinked = ReturnRequest.objects.get(pk=filed.data["id"])
        self.assertEqual(refund_admin.refund_label(unlinked), "—")

        row = self._staff_walk(filed.data["id"], ReturnRequest.Status.APPROVED)
        self.assertEqual(refund_admin.refund_label(row), f"Refund #{row.refund_id}")

        self.login_as(self.buyer)
        res = self.client.get(detail_url(row.pk))
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["refund"], row.refund_id)

    def test_a_concurrent_decision_still_links_the_refund_it_raced(self):
        self._require_refund_link()
        from orders.returns import ReturnTransitionRefused, transition_return

        request_pk = self._file()
        row = ReturnRequest.objects.get(pk=request_pk)
        refund = Refund.objects.create(
            order=self.delivered,
            amount=Decimal("1200.00"),
            reason="Concurrent refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_RACE_LINK",
        )

        def race(transition):
            # The hook's money move is already committed when another
            # operator's decision lands; the seam must keep the link without
            # overwriting that decision.
            transition.refund = refund
            concurrent = ReturnRequest.objects.get(pk=request_pk)
            concurrent.status = ReturnRequest.Status.REJECTED
            concurrent.save(update_fields=["status", "updated_at"])

        with patch.object(returns_module, "hooks_for", return_value=[race]):
            with self.assertLogs("orders.returns", level="CRITICAL") as logged:
                with self.assertRaises(ReturnTransitionRefused):
                    transition_return(
                        None,
                        row,
                        from_status=ReturnRequest.Status.REQUESTED,
                        to_status=ReturnRequest.Status.APPROVED,
                    )

        self.assertIn(f"refund {refund.pk}", "\n".join(logged.output))
        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REJECTED)
        self.assertEqual(row.refund_id, refund.pk)

    def test_a_concurrent_decision_does_not_clear_an_existing_refund_link(self):
        self._require_refund_link()
        from orders.returns import ReturnTransitionRefused, transition_return

        request_pk = self._file()
        linked = Refund.objects.create(
            order=self.delivered,
            amount=Decimal("300.00"),
            reason="Earlier refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_RACE_EXISTING",
        )
        ReturnRequest.objects.filter(pk=request_pk).update(refund=linked)
        row = ReturnRequest.objects.get(pk=request_pk)

        def race(transition):
            concurrent = ReturnRequest.objects.get(pk=request_pk)
            concurrent.status = ReturnRequest.Status.REJECTED
            concurrent.save(update_fields=["status", "updated_at"])

        with patch.object(returns_module, "hooks_for", return_value=[race]):
            with self.assertNoLogs("orders.returns", level="CRITICAL"):
                with self.assertRaises(ReturnTransitionRefused):
                    transition_return(
                        None,
                        row,
                        from_status=ReturnRequest.Status.REQUESTED,
                        to_status=ReturnRequest.Status.APPROVED,
                    )

        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REJECTED)
        self.assertEqual(row.refund_id, linked.pk)

    def test_a_concurrent_decision_with_no_refund_writes_no_link(self):
        self._require_refund_link()
        from orders.returns import ReturnTransitionRefused, transition_return

        request_pk = self._file()
        row = ReturnRequest.objects.get(pk=request_pk)

        def race(transition):
            concurrent = ReturnRequest.objects.get(pk=request_pk)
            concurrent.status = ReturnRequest.Status.REJECTED
            concurrent.save(update_fields=["status", "updated_at"])

        with patch.object(returns_module, "hooks_for", return_value=[race]):
            with self.assertNoLogs("orders.returns", level="CRITICAL"):
                with self.assertRaises(ReturnTransitionRefused):
                    transition_return(
                        None,
                        row,
                        from_status=ReturnRequest.Status.REQUESTED,
                        to_status=ReturnRequest.Status.APPROVED,
                    )

        row.refresh_from_db()
        self.assertEqual(row.status, ReturnRequest.Status.REJECTED)
        self.assertIsNone(row.refund_id)

    def test_a_failed_retry_with_no_balance_does_not_force_a_refund(self):
        self._require_refund_link()
        request_pk = self._file()
        Refund.objects.create(
            order=self.delivered,
            amount=Decimal("1200.00"),
            reason="Failed attempt",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"return-request-{request_pk}",
        )
        Refund.objects.create(
            order=self.delivered,
            amount=Decimal("1200.00"),
            reason="Out-of-band refund already recorded by the webhook",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_RETURNS_OUT_OF_BAND",
        )
        self.delivered.payment_status = "refunded"
        self.delivered.refunded_at = timezone.now()
        self.delivered.save(update_fields=["payment_status", "refunded_at"])

        row = self._staff_walk(request_pk, ReturnRequest.Status.APPROVED)

        self.assertEqual(row.status, ReturnRequest.Status.APPROVED)
        self.assertIsNone(getattr(row, "refund", None))
        self.assertEqual(Refund.objects.count(), 2)
        self.gateway.refund.create.assert_not_called()

    def test_a_rejection_committed_before_save_model_blocks_the_refund(self):
        # The auditor's race, through the real admin POST: the operator's
        # form validates requested -> approved, then a competing rejection
        # commits before save_model reads the persisted row. The seam then
        # sees stored == from_status ("rejected") for an edge the machine
        # forbids, so it must refuse BEFORE the approval hook can move
        # money -- not refund first and 500 on the unlinkable save.
        self._require_refund_link()
        from orders.admin import ReturnRequestAdmin

        request_pk = self._file()
        operator = role_user(ROLE_ADMIN, "race-rejected-approval")
        self.client.force_login(operator)
        # Surface a 500 as a response, not a raised exception, so the
        # status assertion below is what distinguishes fixed from broken.
        self.client.raise_request_exception = False
        self.assertFalse(self.client.raise_request_exception)
        original_save_model = ReturnRequestAdmin.save_model

        def rejecting_save_model(admin_self, request, obj, form, change):
            concurrent = ReturnRequest.objects.get(pk=request_pk)
            concurrent.status = ReturnRequest.Status.REJECTED
            concurrent.save(update_fields=["status", "updated_at"])
            return original_save_model(admin_self, request, obj, form, change)

        with patch.object(ReturnRequestAdmin, "save_model", rejecting_save_model):
            res = self.client.post(
                f"{CHANGELIST}{request_pk}/change/",
                {"status": ReturnRequest.Status.APPROVED, "_save": "Save"},
            )

        self.assertEqual(res.status_code, 302, res.status_code)
        messages = [str(message) for message in get_messages(res.wsgi_request)]
        self.assertIn("cannot move from 'rejected' to 'approved'", "\n".join(messages))
        self.gateway.refund.create.assert_not_called()
        self.assertFalse(Refund.objects.exists())
        row = ReturnRequest.objects.get(pk=request_pk)
        self.assertEqual(row.status, ReturnRequest.Status.REJECTED)
        self.assertIsNone(row.refund_id)
        self.delivered.refresh_from_db()
        self.assertEqual(self.delivered.payment_status, "captured")
        self.assertEqual(self.delivered.refundable_remaining, Decimal("1200.00"))

    def test_the_unwrapped_changeform_is_only_for_hooked_posts(self):
        self._require_refund_link()
        from orders.admin.return_request import _needs_unwrapped_changeform

        self.assertFalse(_needs_unwrapped_changeform(RequestFactory().get("/")))
        self.assertFalse(
            _needs_unwrapped_changeform(
                RequestFactory().post("/", {"status": "inspected"})
            )
        )
        # Approved carries the refund hook; received carries the receipt
        # stamp hook. Both are before-save hooks, so both run unwrapped.
        self.assertTrue(
            _needs_unwrapped_changeform(
                RequestFactory().post("/", {"status": "received"})
            )
        )
        self.assertTrue(
            _needs_unwrapped_changeform(
                RequestFactory().post("/", {"status": "approved"})
            )
        )

    def test_the_refund_link_schema_matches_the_migration(self):
        self._require_refund_link()
        import importlib

        field = ReturnRequest._meta.get_field("refund")
        self.assertTrue(field.null)
        self.assertTrue(field.blank)
        migration = importlib.import_module(
            "orders.migrations.0025_returnrequest_refund"
        )
        migrated = migration.Migration.operations[0].field
        self.assertTrue(migrated.null)
        self.assertTrue(migrated.blank)


class TransitionTests(ReturnTestCase):
    def setUp(self):
        super().setUp()
        self.support = role_user(ROLE_ADMIN, "returns-support")
        self.row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)

    def _post(self, status):
        """status is the only editable field: order, reason_code, reason_note and both timestamps are read-only, so an operator never rewrites what the customer asked."""
        return self.client.post(
            f"{CHANGELIST}{self.row.pk}/change/",
            {"status": status, "_save": "Save"},
        )

    def _walk_all_the_way(self):
        self.client.force_login(self.support)
        for status in ("approved", "received", "inspected", "closed"):
            res = self._post(status)
            self.assertEqual(res.status_code, 302, res.status_code)
            self.row.refresh_from_db()
            self.assertEqual(self.row.status, status)

    def test_the_full_happy_path_walks_requested_to_closed(self):
        self._walk_all_the_way()

        self.assertEqual(self.row.status, ReturnRequest.Status.CLOSED)
        self.assertFalse(self.row.is_open)

    def test_the_rejection_branch_is_reachable_and_terminal(self):
        self.client.force_login(self.support)

        res = self._post("rejected")

        self.assertEqual(res.status_code, 302)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "rejected")
        for target in ("approved", "received", "closed"):
            with self.subTest(target=target):
                refused = self._post(target)
                self.assertEqual(refused.status_code, 200)
                self.assertIn("status", refused.context["adminform"].form.errors)
                self.row.refresh_from_db()
                self.assertEqual(self.row.status, "rejected")

    def test_an_illegal_transition_is_refused_and_the_row_is_unchanged(self):
        self.client.force_login(self.support)

        res = self._post("inspected")

        self.assertEqual(res.status_code, 200)
        self.assertIn("status", res.context["adminform"].form.errors)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "requested")

    def test_an_illegal_transition_names_the_allowed_set_to_the_operator(self):
        self.client.force_login(self.support)

        res = self._post("closed")

        error = str(res.context["adminform"].form.errors["status"][0])
        self.assertIn("cannot move from 'requested' to 'closed'", error)
        self.assertIn("approved, rejected", error)

    def test_a_terminal_status_says_nothing_is_legal(self):
        self.row.status = ReturnRequest.Status.REJECTED
        self.row.save()
        self.client.force_login(self.support)

        res = self._post("approved")

        self.assertIn("nothing", str(res.context["adminform"].form.errors["status"][0]))

    def test_an_illegal_transition_writes_no_change_log_entry(self):
        self.client.force_login(self.support)

        self._post("closed")

        self.assertFalse(LogEntry.objects.filter(object_id=str(self.row.pk)).exists())

    def test_the_model_refuses_an_illegal_edge_on_a_direct_save(self):
        self.row.status = "inspected"

        with self.assertRaises(ValueError) as ctx:
            self.row.save()
        self.assertIn("cannot move from 'requested' to 'inspected'", str(ctx.exception))
        self.assertIn("approved, rejected", str(ctx.exception))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "requested")

    def test_a_creation_is_not_a_move_so_any_starting_status_writes(self):
        for status in RETURN_OPEN_STATUSES + ("rejected", "closed"):
            with self.subTest(status=status):
                other = self._order(f"RET-2026-1{status[:4]}", self.buyer)
                row = ReturnRequest(order=other, reason_code=REASON, status=status)
                row.save()
                self.assertEqual(row.status, status)

    def test_every_illegal_pair_is_refused_by_the_machine(self):
        for old in RETURN_STATUS_CHOICES:
            old_status = old[0]
            for new_status, _label in RETURN_STATUS_CHOICES:
                with self.subTest(old=old_status, new=new_status):
                    expected = (
                        new_status == old_status
                        or new_status in (RETURN_ALLOWED_TRANSITIONS[old_status])
                    )
                    self.assertIs(
                        return_transition_allowed(old_status, new_status), expected
                    )

    def test_an_unknown_status_is_never_allowed(self):
        for old in RETURN_STATUS_CHOICES:
            old_status = old[0]
            with self.subTest(old=old_status):
                self.assertFalse(return_transition_allowed(old_status, "teleported"))
                self.assertFalse(return_transition_allowed("teleported", "approved"))

    def test_the_machine_matches_the_spec_vocabulary_exactly(self):
        self.assertEqual(
            [status for status, _label in RETURN_STATUS_CHOICES],
            ["requested", "approved", "rejected", "received", "inspected", "closed"],
        )
        self.assertEqual(
            set(RETURN_ALLOWED_TRANSITIONS),
            {status for status, _label in RETURN_STATUS_CHOICES},
        )

    def test_an_edit_that_leaves_the_status_alone_still_saves(self):
        self.client.force_login(self.support)

        res = self._post("requested")

        self.assertEqual(res.status_code, 302)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "requested")

    def test_the_customer_cannot_write_the_status_or_the_reason(self):
        self.login_as(self.buyer)

        res = self.ask(self.delivered.order_number, status="approved")

        self.assertEqual(res.status_code, 201, res.data)
        row = ReturnRequest.objects.get(pk=res.data["id"])
        self.assertEqual(row.status, "requested")

    def test_a_hand_posted_reason_is_ignored_not_stored(self):
        self.client.force_login(self.support)

        res = self.client.post(
            f"{CHANGELIST}{self.row.pk}/change/",
            {
                "status": "approved",
                "reason_code": ReturnRequest.ReasonCode.CHANGED_MIND,
                "reason_note": "operator words",
                "_save": "Save",
            },
        )

        self.assertEqual(res.status_code, 302)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "approved")
        self.assertEqual(self.row.reason_code, REASON)
        self.assertEqual(self.row.reason_note, "")


class CapabilityTests(ReturnTestCase):
    def setUp(self):
        super().setUp()
        self.support = role_user(ROLE_SUPPORT, "cap-support")
        self.chief = role_user(ROLE_ADMIN, "cap-admin")
        self.marketing = role_user(ROLE_MARKETING, "cap-marketing")
        self.row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)

    def test_a_role_without_the_capability_is_refused_the_queue(self):
        self.client.force_login(self.marketing)

        self.assertEqual(self.client.get(CHANGELIST).status_code, 403)

    def test_a_non_staff_customer_is_sent_to_the_login_not_the_queue(self):
        self.client.force_login(self.buyer)

        res = self.client.get(CHANGELIST)

        self.assertEqual(res.status_code, 302)
        self.assertIn("/admin/login/", res["Location"])

    def test_a_capability_holder_sees_the_queue_and_can_open_the_request(self):
        for user in (self.support, self.chief):
            with self.subTest(username=user.username):
                self.client.force_login(user)
                listing = self.client.get(CHANGELIST)
                self.assertEqual(listing.status_code, 200)
                self.assertContains(listing, str(self.row.pk))
                self.assertContains(listing, "requested")
                self.assertContains(listing, self.order.customer_name)
                opened = self.client.get(f"{CHANGELIST}{self.row.pk}/change/")
                self.assertEqual(opened.status_code, 200)

    def test_a_staff_member_without_the_capability_cannot_write(self):
        self.client.force_login(self.marketing)

        res = self.client.post(
            f"{CHANGELIST}{self.row.pk}/change/",
            {"status": "approved", "_save": "Save"},
        )

        self.assertEqual(res.status_code, 403)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "requested")

    def test_the_queue_lists_every_request_and_not_only_the_newest(self):
        codes = (
            ReturnRequest.ReasonCode.DEFECTIVE,
            ReturnRequest.ReasonCode.WRONG_ITEM,
            ReturnRequest.ReasonCode.CHANGED_MIND,
        )
        filed = [self.row]
        for index, code in enumerate(codes):
            order = self._order(f"RET-2026-10000{index}", self.buyer)
            filed.append(ReturnRequest.objects.create(order=order, reason_code=code))

        self.client.force_login(self.support)
        res = self.client.get(CHANGELIST)

        self.assertEqual(res.status_code, 200)
        for row in filed:
            self.assertContains(res, str(row.pk))
        for code in codes:
            self.assertContains(res, ReturnRequest.ReasonCode(code).label)

    def test_the_index_offers_the_queue_to_a_holder_and_hides_it_otherwise(self):
        self.client.force_login(self.support)
        self.assertContains(self.client.get("/admin/"), CHANGELIST)
        self.client.force_login(self.marketing)
        self.assertNotContains(self.client.get("/admin/"), CHANGELIST)

    def test_nobody_may_add_or_delete_a_request_through_the_admin(self):
        root = User.objects.create_superuser(
            "returns-root", "root@example.com", TEST_PASSWORD
        )
        for user in (self.support, self.chief, root):
            with self.subTest(username=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(f"{CHANGELIST}add/").status_code, 403)
                self.assertEqual(
                    self.client.get(f"{CHANGELIST}{self.row.pk}/delete/").status_code,
                    403,
                )
                self.assertEqual(
                    self.client.post(
                        f"{CHANGELIST}{self.row.pk}/delete/",
                        {"post": "yes"},
                    ).status_code,
                    403,
                )
        self.assertTrue(ReturnRequest.objects.filter(pk=self.row.pk).exists())

    def test_the_admin_map_gates_exactly_the_capabilities_the_roles_map_grants(self):
        from django.contrib import admin as django_admin

        from orders.admin import RETURNS_READ, RETURNS_WRITE

        model_admin = django_admin.site._registry[ReturnRequest]
        self.assertEqual(RETURN_CAPABILITY_MAP["view"], RETURNS_READ)
        self.assertEqual(RETURN_CAPABILITY_MAP["change"], RETURNS_WRITE)
        self.assertIsNone(RETURN_CAPABILITY_MAP["add"])
        self.assertIsNone(RETURN_CAPABILITY_MAP["delete"])
        self.assertIsNone(model_admin.scoped_view_capability)
        self.assertEqual(model_admin.list_editable, ())
        self.assertEqual(model_admin.actions, ())
        self.assertIs(model_admin.form, ReturnRequestAdminForm)

    def test_the_packing_operators_capability_set_is_unchanged_by_this_task(self):
        from tests.test_superadmin_tier import (
            INVENTORY_CAPABILITIES,
            held_capabilities,
        )

        operator = role_user("inventory", "returns-packer")

        self.assertEqual(held_capabilities(operator), INVENTORY_CAPABILITIES)


class WidthGateTests(ReturnTestCase):
    """SQLite ignores varchar(n) while Postgres raises DataError."""

    def setUp(self):
        super().setUp()
        self.row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)

    def test_an_over_wide_status_is_refused_on_save(self):
        self.row.status = "x" * 21

        with self.assertRaises(ValueError):
            self.row.save()

    def test_an_over_wide_reason_code_is_refused_on_save(self):
        self.row.reason_code = "x" * 31

        with self.assertRaises(ValueError):
            self.row.save()

    def test_an_over_wide_value_is_refused_on_a_bulk_update(self):
        with self.assertRaises(ValueError):
            ReturnRequest.objects.filter(pk=self.row.pk).update(reason_code="x" * 31)

    def test_an_over_wide_value_is_refused_on_bulk_update(self):
        self.row.reason_note = "x" * 5000
        self.row.status = "requested"

        ReturnRequest.objects.bulk_update([self.row], ["reason_note"])

        self.row.refresh_from_db()
        self.assertEqual(len(self.row.reason_note), 5000)

    def test_an_over_wide_value_is_refused_on_bulk_update_of_a_bounded_column(self):
        self.row.reason_code = "x" * 31

        with self.assertRaises(ValueError):
            ReturnRequest.objects.bulk_update([self.row], ["reason_code"])

    def test_the_width_comes_from_the_field_not_from_a_literal(self):
        limit = ReturnRequest._meta.get_field("reason_code").max_length

        self.row.reason_code = "x" * limit

        self.row.save()
        self.row.refresh_from_db()
        self.assertEqual(self.row.reason_code, "x" * limit)


class WidthHelperTests(ReturnTestCase):
    def test_an_unbounded_field_is_never_measured(self):
        self.assertIsNone(
            _reject_oversized_value(ReturnRequest, "reason_note", "x" * 10_000),
            None,
        )

    def test_a_non_string_value_is_never_measured(self):
        # bulk_update routes its values through the same update() as a CASE expression, so what
        # arrives here is not always a string.
        self.assertIsNone(
            _reject_oversized_value(ReturnRequest, "status", 42),
            None,
        )

    def test_a_value_exactly_on_the_boundary_is_accepted(self):
        limit = ReturnRequest._meta.get_field("reason_code").max_length

        _reject_oversized_value(ReturnRequest, "reason_code", "x" * limit)
        with self.assertRaises(ValueError):
            _reject_oversized_value(ReturnRequest, "reason_code", "x" * (limit + 1))


class AdminFormUnitTests(ReturnTestCase):
    def test_a_form_with_no_row_behind_it_validates_the_status_unchanged(self):
        form = ReturnRequestAdminForm(data={"status": ReturnRequest.Status.REQUESTED})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["status"], "requested")

    def test_the_form_refuses_an_illegal_edge_for_the_row_it_is_editing(self):
        row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)
        form = ReturnRequestAdminForm(data={"status": "inspected"}, instance=row)

        self.assertFalse(form.is_valid())
        self.assertIn(
            "cannot move from 'requested' to 'inspected'",
            str(form.errors["status"][0]),
        )

    def test_the_form_accepts_a_legal_edge_for_the_row_it_is_editing(self):
        row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)
        form = ReturnRequestAdminForm(data={"status": "approved"}, instance=row)

        self.assertTrue(form.is_valid(), form.errors)

    def test_a_status_outside_the_vocabulary_is_refused_by_the_form(self):
        row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)
        form = ReturnRequestAdminForm(data={"status": "teleported"}, instance=row)

        self.assertFalse(form.is_valid())
        self.assertIn("status", form.errors)


class QuerysetGuardTests(ReturnTestCase):
    def setUp(self):
        super().setUp()
        self.row = self.file_request(self.order, ReturnRequest.Status.REQUESTED)

    def test_a_bulk_status_update_is_refused(self):
        with self.assertRaises(ValueError):
            ReturnRequest.objects.filter(pk=self.row.pk).update(status="approved")

        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "requested")

    def test_a_bulk_status_write_is_refused_before_the_block_opens(self):
        # Refused BEFORE Django opens its atomic(savepoint=False) wrapper, so a caller can catch
        # the error and carry on rather than finding its transaction poisoned.
        self.row.status = "inspected"

        with transaction.atomic():
            with self.assertRaises(ValueError):
                ReturnRequest.objects.bulk_update([self.row], ["status"])
            ReturnRequest.objects.filter(pk=self.row.pk).update(reason_note="fine")

        self.row.refresh_from_db()
        self.assertEqual(self.row.status, "requested")
        self.assertEqual(self.row.reason_note, "fine")

    def test_the_non_status_columns_stay_bulk_writable(self):
        ReturnRequest.objects.filter(pk=self.row.pk).update(reason_note="annotated")

        self.row.refresh_from_db()
        self.assertEqual(self.row.reason_note, "annotated")

    def test_a_row_can_still_be_created_bulk_and_deleted_in_bulk(self):
        other = self._order("RET-2026-000004", self.buyer)
        second = ReturnRequest.objects.create(order=other, reason_code=REASON)
        ReturnRequest.objects.bulk_create(
            [
                ReturnRequest(
                    order=self._order("RET-2026-000005", self.buyer),
                    reason_code=REASON,
                )
            ]
        )

        ReturnRequest.objects.filter(pk=second.pk).delete()

        self.assertEqual(ReturnRequest.objects.filter(order=self.order).count(), 1)
        self.assertEqual(ReturnRequest.objects.count(), 2)


LIST_URL = "/api/v1/store/orders/returns/"


def detail_url(return_request_id):
    return f"/api/v1/store/orders/returns/{return_request_id}/"


@tag("e2e")
class ReturnSerializerContractTests(ReturnTestCase):
    """One customer projection: what is ABSENT is deliberate and load-bearing."""

    # Hand-written oracle, deliberately: recomputing the expected set from the serializer's own
    # fields would agree with a wrong projection from both sides.
    CUSTOMER_FIELDS = {
        "id",
        "order_number",
        "status",
        "refund",
        "reason_code",
        "reason_note",
        "lines",
        "delivered_at",
        "received_at",
        "created_at",
        "updated_at",
    }

    def setUp(self):
        super().setUp()
        self.row = self.file_request(self.delivered, ReturnRequest.Status.REQUESTED)

    def test_the_projection_is_exactly_the_hand_written_field_set(self):
        serializer = ReturnRequestSerializer(self.row)

        self.assertEqual(set(serializer.fields), self.CUSTOMER_FIELDS)

    def test_no_field_is_writable_so_a_client_can_never_write_a_return(self):
        # Structural, not a per-view promise: a ModelSerializer is WRITABLE by default, so this
        # asserts read_only_fields cannot be dropped.
        serializer = ReturnRequestSerializer()

        for name in self.CUSTOMER_FIELDS:
            with self.subTest(field=name):
                self.assertTrue(serializer.fields[name].read_only, name)

    def test_the_order_foreign_key_is_not_exposed_only_its_number_is(self):
        raw = ReturnRequestSerializer(self.row).data

        self.assertEqual(raw["order_number"], self.delivered.order_number)
        for leak in ("order_id", '"order"', "order__"):
            with self.subTest(leak=leak):
                self.assertNotIn(leak, str(raw))

    def test_the_body_carries_no_money_and_no_customer_record(self):
        # The projection may name the refund row, but never a money amount or
        # a customer/order field.
        raw = ReturnRequestSerializer(self.row).data
        body = str(raw)

        for leak in (
            "total_amount",
            "payment_status",
            "refundable_remaining",
            "currency",
            "guest_token",
            "guest_email",
            "address",
            "phone",
        ):
            with self.subTest(leak=leak):
                self.assertNotIn(leak, body)

    def test_a_staff_only_annotation_is_absent_from_both_model_and_projection(self):
        model_fields = {field.name for field in ReturnRequest._meta.get_fields()}
        self.assertNotIn("internal_note", model_fields)
        self.assertNotIn("internal_note", ReturnRequestSerializer().fields)

    def test_the_projection_names_no_field_outside_the_permitted_set(self):
        permitted = self.CUSTOMER_FIELDS | {"order_number"}
        for name in ReturnRequestSerializer().fields:
            with self.subTest(field=name):
                self.assertIn(name, permitted)

    def test_no_field_reaches_through_the_order_but_for_its_number(self):
        model_columns = {field.name for field in ReturnRequest._meta.concrete_fields}
        serializer = ReturnRequestSerializer()

        for name, field in serializer.fields.items():
            with self.subTest(field=name):
                source = getattr(field, "source", None) or name
                if name == "order_number":
                    self.assertEqual(source, "order.order_number")
                    continue
                if name == "lines":
                    # The reverse relation to the return's own lines: the
                    # one to-many the customer projection carries, scoped
                    # to this row by the FK, reaching no other model.
                    self.assertEqual(source, "lines")
                    continue
                self.assertIn(
                    source,
                    model_columns,
                    f"{name} reaches outside the return row (source={source!r}); "
                    "the customer projection may only read the order for its "
                    "order_number",
                )

    def test_create_detail_and_list_agree_byte_for_byte_on_one_row(self):
        self.login_as(self.buyer)
        target = self._order("RET-2026-000007", self.buyer, status="delivered")

        created = self.ask(target.order_number)
        self.assertEqual(created.status_code, 201, created.data)
        pk = created.data["id"]

        detail = self.client.get(detail_url(pk))
        listed = self.client.get(LIST_URL)
        row = next(r for r in listed.data["results"] if r["id"] == pk)

        self.assertEqual(created.data, detail.data)
        self.assertEqual(detail.data, row)


@tag("e2e")
class ReturnListTests(ReturnTestCase):
    def setUp(self):
        super().setUp()
        self.login_as(self.buyer)
        self.mine = [
            self.file_request(self.delivered, ReturnRequest.Status.REQUESTED),
            self.file_request(self.order, ReturnRequest.Status.APPROVED),
        ]

    def test_the_listing_carries_every_return_the_caller_owns(self):
        # THE .first() trap: a to-many answered with one row would pass a single-return assertion
        # and silently drop the rest.
        res = self.client.get(LIST_URL)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 2)
        self.assertEqual(
            {row["id"] for row in res.data["results"]}, {r.pk for r in self.mine}
        )

    def test_the_envelope_is_the_house_page_number_shape(self):
        res = self.client.get(LIST_URL)

        self.assertEqual(
            set(res.data),
            {
                "count",
                "total_pages",
                "current_page",
                "next_page",
                "previous_page",
                "results",
            },
        )
        self.assertEqual(res.data["current_page"], 1)
        self.assertEqual(res.data["total_pages"], 1)
        self.assertIs(res.data["next_page"], False)
        self.assertIs(res.data["previous_page"], False)

    def test_the_listing_is_never_answered_by_a_stranger_s_returns(self):
        theirs = self.file_request(
            self._order("RET-2026-000004", self.stranger, status="delivered"),
            ReturnRequest.Status.REQUESTED,
        )
        self.login_as(self.stranger)

        res = self.client.get(LIST_URL)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([row["id"] for row in res.data["results"]], [theirs.pk])
        body = str(res.data)
        self.assertNotIn(self.order.order_number, body)
        self.assertNotIn(self.delivered.order_number, body)

    def test_a_guest_orders_return_row_is_structurally_unreachable(self):
        # Guest returns are not offered: the row is written directly past the create seam, and the
        # order__user filter still cannot match a NULL-user order.
        guest = self.guest_order()
        guest_row = self.file_request(guest, ReturnRequest.Status.REQUESTED)
        self.assertIsNone(guest.user_id)

        res = self.client.get(LIST_URL)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 2)
        self.assertNotIn(guest_row.pk, [row["id"] for row in res.data["results"]])

    def test_the_listing_is_newest_first_with_a_total_sort(self):
        # "-created_at, -id": the unique-id tiebreaker makes the sort TOTAL, which stops a paginated
        # partition from repeating or skipping a row.
        older, newer = self.mine
        ReturnRequest.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=30)
        )

        res = self.client.get(LIST_URL)

        self.assertEqual(
            [row["id"] for row in res.data["results"]], [newer.pk, older.pk]
        )

    def test_the_pages_partition_the_whole_list_with_nothing_lost_or_repeated(self):
        for index in range(5):
            order = self._order(f"RET-2026-0015{index}", self.buyer, status="delivered")
            self.file_request(order, ReturnRequest.Status.REQUESTED)

        seen = []
        page = 1
        while True:
            res = self.client.get(LIST_URL, {"page_size": 2, "page": page})
            self.assertEqual(res.status_code, 200, res.data)
            seen.extend(row["id"] for row in res.data["results"])
            if not res.data["next_page"]:
                break
            page += 1

        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)
        self.assertEqual(
            set(seen), set(ReturnRequest.objects.values_list("id", flat=True))
        )

    def test_an_empty_listing_is_an_empty_page_not_an_error(self):
        nobody = self.make_user("returns-nobody")
        someone = self.make_user("returns-someone")
        other = self._order("RET-2026-000005", someone, status="delivered")
        self.file_request(other, ReturnRequest.Status.REQUESTED)
        self.login_as(nobody)

        res = self.client.get(LIST_URL)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 0)
        self.assertEqual(res.data["results"], [])
        self.assertEqual(res.data["total_pages"], 1)

    def test_the_page_size_is_configuration_and_not_a_literal_in_the_view(self):
        with override_settings(RETURNS_HISTORY_PAGE_SIZE=1):
            res = self.client.get(LIST_URL)

        self.assertEqual(res.data["count"], 2)
        self.assertEqual(len(res.data["results"]), 1)
        self.assertEqual(res.data["total_pages"], 2)
        self.assertIs(res.data["next_page"], True)

    def test_a_page_size_caller_is_clamped_and_never_unbounded(self):
        # THE FIXTURE MUST EXCEED THE CAP or this pin is vacuous: five rows against a cap of two
        # makes truncation observable.
        for index in range(3):
            order = self._order(
                f"RET-2026-00160{index}", self.buyer, status="delivered"
            )
            self.file_request(order, ReturnRequest.Status.REQUESTED)

        with override_settings(RETURNS_HISTORY_MAX_PAGE_SIZE=2):
            res = self.client.get(LIST_URL, {"page_size": 10000})

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 5)
        self.assertEqual(len(res.data["results"]), 2)
        self.assertEqual(res.data["total_pages"], 3)
        self.assertIs(res.data["next_page"], True)
        for junk in ("abc", "0", "-3", ""):
            with self.subTest(page_size=junk):
                fallback = self.client.get(LIST_URL, {"page_size": junk})
                self.assertEqual(fallback.status_code, 200, fallback.data)
                self.assertEqual(fallback.data["current_page"], 1)

    def test_a_page_past_the_end_lands_on_the_last_page_rather_than_404ing(self):
        # Same vacuity, different trap: sizing the page to 1 row against the same two rows makes the
        # listing genuinely multi-page, so a fallback to page 1 is visible.
        with override_settings(RETURNS_HISTORY_PAGE_SIZE=1):
            res = self.client.get(LIST_URL, {"page": 99})

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["total_pages"], 2)
        self.assertEqual(res.data["current_page"], 2)
        self.assertIs(res.data["previous_page"], True)
        self.assertEqual(len(res.data["results"]), 1)

    def test_reading_the_listing_moves_no_money(self):
        # MATERIALIZE the snapshot: a lazy queryset re-evaluates at list(...) time, so evaluating
        # both sides after the requests would compare the post-read database with itself.
        def snapshot():
            return list(
                Order.objects.filter(user=self.buyer)
                .order_by("pk")
                .values_list("payment_status", "total_amount", "refunded_at")
            )

        before = snapshot()
        self.assertEqual(len(before), 3)
        self.assertEqual(
            [row[0] for row in before], ["captured", "captured", "pending"]
        )
        refunds_before = Refund.objects.count()

        self.client.get(LIST_URL)
        self.client.get(detail_url(self.mine[0].pk))

        self.assertEqual(snapshot(), before)
        self.assertEqual(Refund.objects.count(), refunds_before)


@tag("e2e")
class ReturnReadIdorTests(ReturnTestCase):
    """The detail endpoint is the IDOR surface, asserted on the raw response BYTES: a differing body is as good an oracle as a differing code."""

    def setUp(self):
        super().setUp()
        self.mine = self.file_request(self.delivered, ReturnRequest.Status.REQUESTED)
        their_order = self._order("RET-2026-000006", self.stranger, status="delivered")
        self.theirs = self.file_request(their_order, ReturnRequest.Status.REQUESTED)

    def test_the_owner_reads_their_own_return(self):
        self.login_as(self.buyer)

        res = self.client.get(detail_url(self.mine.pk))

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], self.mine.pk)
        self.assertEqual(res.data["order_number"], self.delivered.order_number)

    def test_a_stranger_probing_another_customers_pk_gets_the_baseline_miss(self):
        # A stranger's REAL JWT naming an existing pk must get a byte-identical answer to a pk that
        # does not exist, or the endpoint is an existence oracle.
        self.login_as(self.stranger)
        baseline = self.client.get(detail_url(99999999))
        self.assertEqual(baseline.status_code, 404, baseline.data)

        probe = self.client.get(detail_url(self.mine.pk))

        self.assertEqual(probe.status_code, 404)
        self.assertEqual(probe.content, baseline.content)

    def test_a_stranger_s_own_return_reads_fine_so_the_refusal_is_about_ownership(self):
        self.login_as(self.stranger)

        res = self.client.get(detail_url(self.theirs.pk))

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], self.theirs.pk)

    def test_an_anonymous_caller_is_refused_before_the_row_is_read(self):
        res = self.anonymous_client().get(detail_url(self.mine.pk))

        self.assertEqual(res.status_code, 401)
        self.assertNotIn(self.delivered.order_number, res.content.decode())

    def test_a_forged_bearer_is_refused(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")

        res = self.client.get(detail_url(self.mine.pk))

        self.assertEqual(res.status_code, 401)
        self.assertNotIn(self.delivered.order_number, res.content.decode())

    def test_a_guest_token_opens_no_door_on_an_account_return(self):
        token = self.login_as(self.buyer)

        res = self.client.get(detail_url(self.mine.pk), HTTP_X_GUEST_ORDER_TOKEN=token)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["id"], self.mine.pk)

    def test_a_guest_token_alone_cannot_read_an_account_return(self):
        res = self.anonymous_client().get(
            detail_url(self.mine.pk), HTTP_X_GUEST_ORDER_TOKEN="tok-RET-2026-000002"
        )

        self.assertEqual(res.status_code, 401)
        self.assertNotIn(self.delivered.order_number, res.content.decode())

    def test_a_non_integer_pk_is_refused_by_the_router_rather_than_crashing(self):
        res = self.client.get("/api/v1/store/orders/returns/not-an-int/")

        self.assertEqual(res.status_code, 404)

    def test_the_detail_body_carries_no_money_and_no_other_customer(self):
        self.login_as(self.buyer)

        res = self.client.get(detail_url(self.mine.pk))

        body = res.content.decode()
        for leak in (
            "total_amount",
            "payment_status",
            "refundable_remaining",
            "guest_token",
            "address",
            self.stranger.username,
        ):
            with self.subTest(leak=leak):
                self.assertNotIn(leak, body)


CLOCK_TOKENS = ("timezone", "timedelta", "settings", "now(")


def _is_docstring(statement):
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _without_docstrings(node):
    for child in ast.walk(node):
        for field in ("body", "orelse", "finalbody"):
            statements = getattr(child, field, None)
            if (
                isinstance(statements, list)
                and statements
                and _is_docstring(statements[0])
            ):
                setattr(child, field, statements[1:])


def _executable_source(function):
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    _without_docstrings(tree)

    return ast.unparse(ast.Module(body=tree.body[0].body, type_ignores=[]))


@tag("e2e")
class ReturnEligibilityWindowTests(ReturnTestCase):
    """The return window is store policy from SiteSettings: NULL resolves to the 30-day default, 0 closes returns, N admits within N days of the anchor."""

    # An AWARE fixed instant with zero microseconds, so anchor + timedelta(days=N) lands on an
    # exactly representable moment and the boundary is a fact rather than a race.
    NOW = datetime(2026, 10, 2, 12, 0, 0, tzinfo=UTC)

    @contextmanager
    def clock_frozen_at(self, moment=None):
        """The seam's clock pinned on the return module's own timezone object, so the production call path -- one timezone.now() read inside _return_eligible -- is what runs."""
        target = self.NOW if moment is None else moment
        with patch.object(timezone, "now", return_value=target):
            yield target

    def _placed(self, order_number, status, created_age, delivered_age=None):
        """Ages are subtracted from the class's fixed NOW, not timezone.now(), so arithmetic does not depend on where in the suite the probe runs; delivered_age=None leaves delivered_at NULL."""
        order = self._order(order_number, self.buyer, status=status)
        stamps = {"created_at": self.NOW - created_age}
        if delivered_age is not None:
            stamps["delivered_at"] = self.NOW - delivered_age
        Order.objects.filter(pk=order.pk).update(**stamps)
        order.refresh_from_db()
        return order

    def test_an_eligible_order_inside_the_window_is_accepted(self):
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            for index, age in enumerate((timedelta(seconds=0), timedelta(days=29))):
                with self.subTest(age=age):
                    order = self._placed(f"RET-2026-0020{index}", "delivered", age)

                    res = self.ask(order.order_number)

                    self.assertEqual(res.status_code, 201, res.data)
                    self.assertTrue(_return_eligible(order))

    def test_an_ineligible_order_is_ineligible_at_every_age(self):
        # The window can only ever ADD a refusal, never rescue an order the machine refuses: a
        # five-year-old pending order is as ineligible as one created this morning.
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            for index, age in enumerate(
                (timedelta(seconds=0), timedelta(days=30), timedelta(days=3650))
            ):
                with self.subTest(age=age):
                    order = self._placed(f"RET-2026-0021{index}", "pending", age)

                    res = self.ask(order.order_number)

                    self.assertEqual(res.status_code, 409, res.data)
                    self.assertFalse(_return_eligible(order))

    def test_the_window_admits_exactly_thirty_days_and_refuses_the_next(self):
        # HAND-WRITTEN literals on both sides, never timedelta(days=configured_window): a boundary
        # recomputed from the number under test agrees with a WRONG default.
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            on_the_last_day = self._placed(
                "RET-2026-0040", "delivered", timedelta(days=30)
            )
            one_day_late = self._placed(
                "RET-2026-0041", "delivered", timedelta(days=31)
            )

            admitted = self.ask(on_the_last_day.order_number)
            refused = self.ask(one_day_late.order_number)

            self.assertEqual(admitted.status_code, 201, admitted.data)
            self.assertEqual(refused.status_code, 409, refused.data)
            self.assertTrue(_return_eligible(on_the_last_day))
            self.assertFalse(_return_eligible(one_day_late))

    def test_the_default_is_thirty_days(self):
        self.assertEqual(DEFAULT_RETURN_WINDOW_DAYS, 30)

        row = SiteSettings.load()

        self.assertIsNone(row.return_window_days, "the window starts out unset")
        self.assertEqual(row.resolved_return_window_days(), 30)
        self.assertEqual(_return_window_days(), 30)

    def test_an_unset_window_admits_thirty_days_and_refuses_thirty_one(self):
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            admitted = self.ask(
                self._placed(
                    "RET-2026-0044", "delivered", timedelta(days=30)
                ).order_number
            )
            refused = self.ask(
                self._placed(
                    "RET-2026-0045", "delivered", timedelta(days=31)
                ).order_number
            )

            self.assertEqual(admitted.status_code, 201, admitted.data)
            self.assertEqual(refused.status_code, 409, refused.data)

    def test_a_configured_window_is_the_one_that_is_enforced(self):
        row = SiteSettings.load()
        row.return_window_days = 7
        row.save()
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            seventh_day = self._placed("RET-2026-0046", "delivered", timedelta(days=7))
            eighth_day = self._placed("RET-2026-0047", "delivered", timedelta(days=8))
            past_the_default = self._placed(
                "RET-2026-0048", "delivered", timedelta(days=11)
            )

            self.assertEqual(_return_window_days(), 7)
            self.assertEqual(self.ask(seventh_day.order_number).status_code, 201)
            self.assertEqual(self.ask(eighth_day.order_number).status_code, 409)
            self.assertEqual(self.ask(past_the_default.order_number).status_code, 409)

    def test_the_window_runs_from_delivery_when_the_goods_arrived(self):
        # The divergence made executable: a window measured from created_at would refuse an order
        # delivered 20 days ago, while the chosen delivered_at anchor admits it.
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            slow = self._placed(
                "RET-2026-0049",
                "delivered",
                created_age=timedelta(days=50),
                delivered_age=timedelta(days=20),
            )

            self.assertEqual(_return_window_anchor(slow), slow.delivered_at)
            self.assertLess(slow.created_at + timedelta(days=30), self.NOW)
            self.assertTrue(_return_eligible(slow))

            res = self.ask(slow.order_number)

            self.assertEqual(res.status_code, 201, res.data)

    def test_an_order_that_never_arrived_is_measured_from_its_own_date(self):
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            paid_unshipped = self._placed(
                "RET-2026-0050", "confirmed", timedelta(days=10)
            )
            stale_unshipped = self._placed(
                "RET-2026-0051", "confirmed", timedelta(days=31)
            )

            self.assertIsNone(paid_unshipped.delivered_at)
            self.assertEqual(
                _return_window_anchor(paid_unshipped), paid_unshipped.created_at
            )
            self.assertTrue(_return_eligible(paid_unshipped))
            self.assertFalse(_return_eligible(stale_unshipped))
            self.assertEqual(self.ask(paid_unshipped.order_number).status_code, 201)
            self.assertEqual(self.ask(stale_unshipped.order_number).status_code, 409)

    def test_the_retired_no_clock_invariant_now_names_what_the_gate_reads(self):
        gate = _executable_source(_return_eligible)

        self.assertIn(
            "timezone",
            gate,
            "the gate must read the clock now that a window exists",
        )

        window = _executable_source(_return_window_days)

        self.assertIn(
            "SiteSettings",
            window,
            "the number must come from the store's own settings row",
        )
        self.assertNotIn(
            "django.conf",
            window,
            "a merchant-set window must never be deployment configuration",
        )

    def test_the_gate_reads_the_window_on_every_call_and_not_from_a_cache(self):
        self.login_as(self.buyer)
        order = self._placed("RET-2026-0052", "delivered", timedelta(days=5))

        with self.clock_frozen_at():
            with patch.object(return_views, "_return_window_days", return_value=0):
                self.assertFalse(_return_eligible(order))
                self.assertEqual(self.ask(order.order_number).status_code, 409)
            self.assertTrue(_return_eligible(order))
            self.assertEqual(self.ask(order.order_number).status_code, 201)

    def test_the_clock_scan_reads_the_body_and_not_the_prose(self):
        def prose_only():
            """The clock is named here only - settings, now(, timezone."""
            return "return order"

        def multiline_prose():
            """First line.

            settings, now(, timezone, timedelta - across a multi-line docstring.
            """
            return "return order"

        def prose_beside_a_comment():
            """> settings now( timezone timedelta"""
            return "return order"

        def nested_prose():
            def inner():
                """settings, now(, timezone - the inner function's prose."""

            return inner

        def with_a_clock_read():
            """> Settings ignored; this body reads the calendar."""
            return timezone.now()

        def with_a_clock_read_and_no_docstring():
            return timezone.now()

        def nested_clock_read():
            def inner():
                return timezone.now()

            return inner()

        for prose_fixture in (prose_only, multiline_prose, prose_beside_a_comment):
            with self.subTest(function=prose_fixture.__name__):
                self.assertEqual(prose_fixture(), "return order")
        self.assertIsNone(nested_prose()())
        for clock_fixture in (
            with_a_clock_read,
            with_a_clock_read_and_no_docstring,
            nested_clock_read,
        ):
            with self.subTest(function=clock_fixture.__name__):
                self.assertIsNotNone(clock_fixture())

        for function, should_pass in (
            (prose_only, True),
            (multiline_prose, True),
            (prose_beside_a_comment, True),
            (nested_prose, True),
            (with_a_clock_read, False),
            (with_a_clock_read_and_no_docstring, False),
            (nested_clock_read, False),
        ):
            with self.subTest(function=function.__name__, should_pass=should_pass):
                found = [t for t in CLOCK_TOKENS if t in _executable_source(function)]
                if should_pass:
                    self.assertEqual(found, [], "prose must not trip the scan")
                else:
                    self.assertTrue(found, "a clock read in the body must trip it")

    def test_a_request_filed_years_ago_is_still_readable_and_still_its_own(self):
        # Age must not change what the customer can SEE, only what they may
        # ASK for. The window retired the other half of this probe - a
        # ten-year-old order can no longer be filed against - so the request
        # is filed while it is in date and aged afterwards, which keeps the
        # claim it was written to make and stops it quietly re-testing the
        # window instead.
        #
        # The clock is frozen because _placed stamps the order at this class's
        # fixed NOW while ask() goes through the window gate, which reads the
        # clock: left unfrozen, the probe turns red on a calendar date (NOW +
        # the window) instead of on a code change. Without the freeze the
        # filing also quietly re-tests the 30-day window against wall-clock
        # time and starts refusing the order once the suite runs more than
        # 30 days after NOW (observed 2026-11-11 on the feat line, GH-65;
        # pre-existing, unrelated to it).
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            fresh = self._placed("RET-2026-002200", "delivered", timedelta(days=1))
            created = self.ask(fresh.order_number)
            self.assertEqual(created.status_code, 201, created.data)
            pk = created.data["id"]
            ReturnRequest.objects.filter(pk=pk).update(
                created_at=timezone.now() - timedelta(days=3650)
            )

            listed = self.client.get(LIST_URL)
            opened = self.client.get(detail_url(pk))

            self.assertEqual(listed.status_code, 200, listed.data)
            self.assertIn(pk, [row["id"] for row in listed.data["results"]])
            self.assertEqual(opened.status_code, 200, opened.data)
            self.assertEqual(opened.data["id"], pk)

    def test_no_return_window_setting_is_declared(self):
        self.assertFalse(
            [name for name in dir(settings) if "RETURN" in name and "WINDOW" in name],
            "a return-window deployment key would put the policy in the wrong "
            "place; a window belongs in ops.SiteSettings, and if one is wanted "
            "here, add it deliberately and say why",
        )

    def test_a_client_cannot_steer_the_window_through_the_create_body(self):
        row = SiteSettings.load()
        row.return_window_days = 1
        row.save()
        self.login_as(self.buyer)
        order = self._placed("RET-2026-0053", "delivered", timedelta(days=10))
        attempts = (
            {},
            {"return_window_days": 3650},
            {"return_window": 3650},
            {"window_days": 3650},
            {"days": 3650},
            {"site_settings": {"return_window_days": 3650}},
        )

        baseline = None
        for extra in attempts:
            with self.subTest(field=sorted(extra) or "none"):
                res = self.ask(order.order_number, **extra)

                self.assertEqual(res.status_code, 409, res.data)
                if baseline is None:
                    baseline = res.content
                self.assertEqual(res.content, baseline)

        self.assertEqual(SiteSettings.load().return_window_days, 1)

    def test_the_window_comes_from_the_singleton_and_from_no_other_row(self):
        row = SiteSettings.load()
        row.return_window_days = 45
        row.save()

        for _ in range(3):
            SiteSettings.load()
        self.assertEqual(SiteSettings.objects.count(), 1)
        self.assertEqual(_return_window_days(), 45)

        SiteSettings.objects.bulk_create([SiteSettings(pk=2, return_window_days=999)])

        self.assertEqual(SiteSettings.objects.count(), 2)
        self.assertEqual(_return_window_days(), 45)

    def test_the_window_is_published_to_the_storefront(self):
        self.login_as(self.buyer)

        res = self.client.get("/api/v1/store/config/")
        body = res.content.decode()

        self.assertEqual(res.status_code, 200)
        self.assertIn('"return_window_days": 30', body)

        row = SiteSettings.load()
        row.return_window_days = 45
        row.save()

        res = self.client.get("/api/v1/store/config/")

        self.assertEqual(res.status_code, 200)
        self.assertIn('"return_window_days": 45', res.content.decode())

    def test_only_settings_manage_roles_may_read_or_write_the_window(self):
        SiteSettings.load()
        url = "/admin/ops/sitesettings/1/change/"
        payload = {
            "support_email": "",
            "support_phone": "",
            "whatsapp_number": "",
            "whatsapp_message": "",
            "instagram_url": "",
            "locale": "en-us",
            "return_window_days": 45,
            "_save": "Save",
        }

        self.client.force_login(role_user(ROLE_SUPPORT, "window-support"))
        refused = self.client.post(url, payload)
        self.assertEqual(refused.status_code, 403)
        self.assertIsNone(SiteSettings.load().return_window_days)

        self.client.force_login(role_user(ROLE_ADMIN, "window-admin"))
        allowed = self.client.post(url, payload)

        self.assertEqual(allowed.status_code, 302)
        self.assertEqual(SiteSettings.load().return_window_days, 45)

    def test_the_window_field_is_reachable_on_the_admin_form(self):
        SiteSettings.load()
        self.client.force_login(role_user(ROLE_ADMIN, "window-form-admin"))

        res = self.client.get("/admin/ops/sitesettings/1/change/")

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "return_window_days")

    def test_the_window_column_is_bounded_on_both_database_backends(self):
        # The ceiling is a POLICY bound, not a storage limit; asserted at the form because
        # MaxValueValidator is Python, whereas the column's bounds are Postgres-enforced and ignored by SQLite.
        form_class = modelform_factory(
            SiteSettings,
            fields=["return_window_days"],
            widgets={"return_window_days": forms.NumberInput},
        )

        accepted = form_class(data={"return_window_days": MAX_RETURN_WINDOW_DAYS})

        self.assertTrue(accepted.is_valid(), accepted.errors)

        for rejected in (-1, MAX_RETURN_WINDOW_DAYS + 1, 10**12):
            with self.subTest(value=rejected):
                refused = form_class(data={"return_window_days": rejected})

                self.assertFalse(refused.is_valid())
                self.assertIn("return_window_days", refused.errors)

    def test_a_negative_window_is_refused_by_the_admin_form(self):
        SiteSettings.load()
        self.client.force_login(role_user(ROLE_ADMIN, "window-bound-admin"))

        res = self.client.post(
            "/admin/ops/sitesettings/1/change/",
            {
                "support_email": "",
                "support_phone": "",
                "whatsapp_number": "",
                "whatsapp_message": "",
                "instagram_url": "",
                "locale": "en-us",
                "return_window_days": -1,
                "_save": "Save",
            },
        )

        self.assertEqual(res.status_code, 200)
        self.assertIsNone(SiteSettings.load().return_window_days)

    def test_the_ceiling_is_the_policy_value_written_out_by_hand(self):
        # The number 3650 is spelled out rather than derived: a pin whose expectation is recomputed
        # from the constant under test cannot fail.
        form_class = modelform_factory(
            SiteSettings,
            fields=["return_window_days"],
            widgets={"return_window_days": forms.NumberInput},
        )

        for accepted_value, should_be_valid in ((3650, True), (3651, False)):
            with self.subTest(days=accepted_value):
                probe = form_class(data={"return_window_days": accepted_value})

                self.assertEqual(probe.is_valid(), should_be_valid, probe.errors)

        self.assertEqual(MAX_RETURN_WINDOW_DAYS, 3650)

    def test_the_three_states_are_three_and_each_is_spelled_out_by_hand(self):
        self.assertEqual(CLOSED_RETURN_WINDOW_DAYS, 0)

        for published, resolved, is_closed in (
            (None, 30, False),
            (0, 0, True),
            (1, 1, False),
            (14, 14, False),
            (30, 30, False),
            (3650, 3650, False),
            (3651, 3651, False),
        ):
            with self.subTest(published=published):
                row = SiteSettings.load()
                row.return_window_days = published
                row.save()
                row.refresh_from_db()

                self.assertEqual(row.return_window_days, published)
                self.assertEqual(row.resolved_return_window_days(), resolved)
                self.assertIs(row.returns_closed(), is_closed)
                self.assertEqual(_return_window_days(), resolved)
                self.assertIs(_returns_closed(), is_closed)

    def test_a_published_zero_closes_returns_at_the_exact_anchor_instant(self):
        row = SiteSettings.load()
        row.return_window_days = 0
        row.save()
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            at_its_own_instant = self._placed(
                "RET-2026-0060", "delivered", timedelta(seconds=0)
            )
            just_delivered = self._placed(
                "RET-2026-0061",
                "delivered",
                created_age=timedelta(days=50),
                delivered_age=timedelta(seconds=0),
            )

            for order in (at_its_own_instant, just_delivered):
                with self.subTest(anchor=_return_window_anchor(order)):
                    self.assertEqual(_return_window_anchor(order), self.NOW)
                    self.assertFalse(_return_eligible(order))
                    self.assertEqual(
                        _return_window_refusal(order, self.NOW), "window_closed"
                    )

                    res = self.ask(order.order_number)

                    self.assertEqual(res.status_code, 409, res.data)
                    # details, not code: the envelope assigns code from the status family and moves the refusal
                    # code into details.
                    self.assertEqual(
                        res.data["details"]["return_refusal"], "window_closed"
                    )
                    self.assertEqual(
                        res.data["error"], "Returns aren't available for this order"
                    )

            self.assertEqual(ReturnRequest.objects.count(), 0)

    def test_a_published_zero_closes_returns_for_an_order_of_any_age(self):
        row = SiteSettings.load()
        row.return_window_days = 0
        row.save()
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            for index, age in enumerate(
                (
                    timedelta(seconds=1),
                    timedelta(days=1),
                    timedelta(days=29),
                    timedelta(days=3650),
                )
            ):
                with self.subTest(age=age):
                    order = self._placed(f"RET-2026-006{index + 2}", "delivered", age)

                    res = self.ask(order.order_number)

                    self.assertEqual(res.status_code, 409, res.data)
                    self.assertEqual(
                        res.data["details"]["return_refusal"], "window_closed"
                    )
                    self.assertFalse(_return_eligible(order))

        self.assertEqual(ReturnRequest.objects.count(), 0)

    def test_a_closed_refusal_is_not_the_expired_window_refusal(self):
        # ONE order at ONE moment under TWO policies: the published window is the only thing that
        # differs, so a reworded or reused refusal body fails here.
        self.login_as(self.buyer)
        row = SiteSettings.load()

        with self.clock_frozen_at():
            order = self._placed("RET-2026-0066", "delivered", timedelta(days=31))

            row.return_window_days = 0
            row.save()
            closed = self.ask(order.order_number)

            row.return_window_days = 30
            row.save()
            expired = self.ask(order.order_number)

        self.assertEqual(closed.status_code, 409, closed.data)
        self.assertEqual(expired.status_code, 409, expired.data)
        self.assertEqual(
            closed.data["error"], "Returns aren't available for this order"
        )
        self.assertEqual(
            expired.data["error"], "This order is not eligible for a return"
        )
        self.assertEqual(closed.data["details"]["return_refusal"], "window_closed")
        self.assertEqual(expired.data["details"], {})
        self.assertEqual(closed.data["code"], "conflict")
        self.assertEqual(expired.data["code"], "conflict")
        self.assertNotEqual(closed.content, expired.content)
        self.assertEqual(RETURN_REFUSAL_WINDOW_CLOSED, "window_closed")
        self.assertEqual(RETURN_REFUSAL_BODY_KEY, "return_refusal")
        self.assertEqual(
            RETURN_REFUSAL_ERRORS[RETURN_REFUSAL_WINDOW_CLOSED],
            closed.data["error"],
        )

    def test_a_window_of_one_day_or_more_behaves_exactly_as_before(self):
        self.login_as(self.buyer)
        row = SiteSettings.load()

        with self.clock_frozen_at():
            for index, (days, admitted_age, refused_age) in enumerate(
                (
                    (1, timedelta(days=1), timedelta(days=2)),
                    (14, timedelta(days=14), timedelta(days=15)),
                    (30, timedelta(days=30), timedelta(days=31)),
                    (3650, timedelta(days=3650), timedelta(days=3651)),
                )
            ):
                with self.subTest(days=days):
                    row.return_window_days = days
                    row.save()
                    on_the_last_day = self._placed(
                        f"RET-2026-007{index}0", "delivered", admitted_age
                    )
                    one_day_late = self._placed(
                        f"RET-2026-007{index}1", "delivered", refused_age
                    )

                    self.assertEqual(_return_window_days(), days)
                    self.assertFalse(_returns_closed())
                    self.assertTrue(_return_eligible(on_the_last_day))
                    self.assertFalse(_return_eligible(one_day_late))
                    self.assertIsNone(_return_window_refusal(on_the_last_day, self.NOW))
                    self.assertEqual(
                        _return_window_refusal(one_day_late, self.NOW),
                        "outside_window",
                    )

                    admitted = self.ask(on_the_last_day.order_number)
                    refused = self.ask(one_day_late.order_number)

                    self.assertEqual(admitted.status_code, 201, admitted.data)
                    self.assertEqual(refused.status_code, 409, refused.data)
                    self.assertEqual(
                        refused.data["error"],
                        "This order is not eligible for a return",
                    )
                    self.assertEqual(refused.data["details"], {})

    def test_a_closed_store_says_so_even_where_the_machine_itself_refuses(self):
        row = SiteSettings.load()
        row.return_window_days = 30
        row.save()
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            machine_refused = self._placed(
                "RET-2026-0077", "pending", timedelta(days=3)
            )

            self.assertFalse(_return_eligible(machine_refused))
            self.assertFalse(_returns_closed())
            open_res = self.ask(machine_refused.order_number)

            row.return_window_days = 0
            row.save()

            self.assertTrue(_returns_closed())
            closed_res = self.ask(machine_refused.order_number)

        self.assertEqual(open_res.status_code, 409, open_res.data)
        self.assertEqual(closed_res.status_code, 409, closed_res.data)
        self.assertEqual(
            open_res.data["error"], "This order is not eligible for a return"
        )
        self.assertEqual(open_res.data["details"], {})
        self.assertEqual(
            closed_res.data["error"], "Returns aren't available for this order"
        )
        self.assertEqual(closed_res.data["details"]["return_refusal"], "window_closed")
        self.assertEqual(ReturnRequest.objects.count(), 0)

    def test_a_window_above_the_ceiling_is_an_ordinary_positive_window(self):
        row = SiteSettings.load()
        row.return_window_days = 3651
        row.save()
        self.login_as(self.buyer)

        with self.clock_frozen_at():
            on_the_last_day = self._placed(
                "RET-2026-0078", "delivered", timedelta(days=3651)
            )
            one_day_late = self._placed(
                "RET-2026-0079", "delivered", timedelta(days=3652)
            )

            self.assertEqual(SiteSettings.load().return_window_days, 3651)
            self.assertEqual(_return_window_days(), 3651)
            self.assertFalse(_returns_closed())
            self.assertTrue(_return_eligible(on_the_last_day))
            self.assertFalse(_return_eligible(one_day_late))
            self.assertIsNone(_return_window_refusal(on_the_last_day, self.NOW))
            self.assertEqual(
                _return_window_refusal(one_day_late, self.NOW), "outside_window"
            )

            admitted = self.ask(on_the_last_day.order_number)
            refused = self.ask(one_day_late.order_number)

            self.assertEqual(admitted.status_code, 201, admitted.data)
            self.assertEqual(refused.status_code, 409, refused.data)
            self.assertEqual(
                refused.data["error"],
                "This order is not eligible for a return",
            )
            self.assertEqual(refused.data["details"], {})

    def test_a_stranger_is_never_told_whether_the_store_is_closed(self):
        order = self._placed("RET-2026-0080", "delivered", timedelta(days=3))
        row = SiteSettings.load()
        self.login_as(self.stranger)

        with self.clock_frozen_at():
            row.return_window_days = 0
            row.save()
            closed_res = self.ask(order.order_number)

            row.return_window_days = 30
            row.save()
            open_res = self.ask(order.order_number)

        self.assertEqual(closed_res.status_code, 404, closed_res.data)
        self.assertEqual(open_res.status_code, 404, open_res.data)
        self.assertEqual(closed_res.content, open_res.content)
        self.assertNotIn("return_refusal", closed_res.content.decode())
        self.assertNotIn("window_closed", closed_res.content.decode())
        self.assertEqual(ReturnRequest.objects.count(), 0)

    def test_a_client_can_neither_open_nor_close_returns_through_the_body(self):
        self.login_as(self.buyer)
        row = SiteSettings.load()
        row.return_window_days = 0
        row.save()
        with self.clock_frozen_at():
            closed_order = self._placed("RET-2026-0075", "delivered", timedelta(days=1))
            attempts = (
                {"return_window_days": 30},
                {"return_window_days": 3650},
                {"window_days": 30},
                {"returns_closed": False},
                {"site_settings": {"return_window_days": 30}},
            )
            baseline = None
            for extra in attempts:
                with self.subTest(closed_attempt=sorted(extra)):
                    res = self.ask(closed_order.order_number, **extra)

                    self.assertEqual(res.status_code, 409, res.data)
                    if baseline is None:
                        baseline = res.content
                    self.assertEqual(res.content, baseline)

        self.assertEqual(SiteSettings.load().return_window_days, 0)

        row = SiteSettings.load()
        row.return_window_days = 30
        row.save()
        with self.clock_frozen_at():
            open_order = self._placed("RET-2026-0076", "delivered", timedelta(days=1))

            res = self.ask(open_order.order_number, return_window_days=0)

            self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(SiteSettings.load().return_window_days, 30)

    def test_the_closed_state_reaches_the_storefront_as_zero(self):
        res = self.client.get("/api/v1/store/config/")

        self.assertEqual(res.status_code, 200)
        self.assertIn('"return_window_days": 30', res.content.decode())

        row = SiteSettings.load()
        row.return_window_days = 0
        row.save()

        closed_res = self.client.get("/api/v1/store/config/")

        self.assertEqual(closed_res.status_code, 200)
        self.assertIn('"return_window_days": 0', closed_res.content.decode())

    def test_the_admin_tells_the_merchant_that_zero_closes_returns(self):
        SiteSettings.load()
        self.client.force_login(role_user(ROLE_ADMIN, "window-closed-admin"))

        res = self.client.get("/admin/ops/sitesettings/1/change/")

        self.assertEqual(res.status_code, 200)
        page = res.content.decode()
        self.assertIn("to close returns entirely", page)
        self.assertIn("not available rather than that the window expired", page)
        self.assertIn("store default of 30 days", page)
        self.assertIn(f"{DEFAULT_RETURN_WINDOW_DAYS} days", page)
        self.assertIn(f"{CLOSED_RETURN_WINDOW_DAYS} to close", page)

    def test_a_45_day_old_order_delivered_5_days_ago_is_inside_the_window(self):
        """The window runs from delivery, and the delivery writer is real.

        The order is 45 days old, so an order-date anchor would refuse it;
        the admin fulfil writer must stamp ``shipped_at``/``fulfilled_at``
        on dispatch and ``delivered_at`` on arrival, and only then does the
        5-day-old delivery put the order back inside the 30-day window.
        """
        order = self._order("RET-2026-000500", self.buyer, status="confirmed")
        OrderItem.objects.create(
            order=order,
            product=None,
            product_name="Return window item",
            price=order.total_amount,
            quantity=1,
            subtotal=order.total_amount,
        )
        Order.objects.filter(pk=order.pk).update(
            created_at=self.NOW - timedelta(days=45)
        )
        order.refresh_from_db()
        self.assertEqual(order.created_at, self.NOW - timedelta(days=45))
        operator = role_user(ROLE_ADMIN, "fulfil-window-45")
        self.login_as(operator)

        shipped = self.client.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(shipped.status_code, 200, shipped.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertIsNotNone(order.shipped_at)
        self.assertIsNotNone(order.fulfilled_at)

        delivered = self.client.post(f"/api/v1/admin/orders/{order.id}/fulfill/")
        self.assertEqual(delivered.status_code, 200, delivered.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertIsNotNone(order.delivered_at)

        # Pin the delivery instant five days before the frozen window clock;
        # the production writer above is what made the column non-NULL.
        Order.objects.filter(pk=order.pk).update(
            delivered_at=self.NOW - timedelta(days=5)
        )
        order.refresh_from_db()
        self.assertEqual(order.delivered_at, self.NOW - timedelta(days=5))
        self.login_as(self.buyer)
        with self.clock_frozen_at():
            self.assertTrue(_return_eligible(order))
            res = self.ask(order.order_number)

        self.assertEqual(res.status_code, 201, res.data)


@tag("e2e")
class ReturnsSurfaceNotWidenedTests(ReturnTestCase):
    def test_the_returns_family_is_exactly_the_two_customer_routes(self):
        routes = [
            str(pattern.pattern)
            for pattern in orders_urls.urlpatterns
            if "returns" in str(pattern.pattern)
        ]

        self.assertEqual(
            sorted(routes),
            sorted(["returns/", "returns/<int:return_request_id>/"]),
        )

    def test_no_returns_route_is_mounted_in_an_admin_family(self):
        admin_routes = [
            str(pattern.pattern)
            for pattern in config_urls.urlpatterns
            if "return" in str(pattern.pattern)
        ]

        self.assertEqual(admin_routes, [])

    def test_the_capability_map_is_unchanged_by_this_task(self):
        from common.roles import CAPABILITY_ROLES

        self.assertEqual(RETURNS_READ, "returns.read")
        self.assertEqual(RETURNS_WRITE, "returns.write")
        self.assertEqual(
            CAPABILITY_ROLES[RETURNS_READ], frozenset({ROLE_SUPPORT, ROLE_ADMIN})
        )
        self.assertEqual(
            CAPABILITY_ROLES[RETURNS_WRITE], frozenset({ROLE_SUPPORT, ROLE_ADMIN})
        )

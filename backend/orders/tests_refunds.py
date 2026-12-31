"""SPEC-1-05 (spec section 1, lines 29-151, [1.14]): refunds.

A paid order must be refundable in full or in part, the money must go back
through the payment gateway, and the attempt must be atomic and auditable.
Razorpay is mocked at the SDK boundary (``razorpay.Client``), which both
``orders.refunds`` and ``orders.views.payment`` call, through the shared
``razorpay_mock`` helper, so no test here touches the network or the real
keys from ``.env`` (V-01 containment).

What is pinned is behaviour, not prose: the balance gate can never be passed
twice (a second attempt for the same money is refused whether or not it
carries an ``Idempotency-Key``), a PENDING reservation is committed before
the gateway call and reduces the balance while it lives, a gateway failure
leaves an honest FAILED row that releases its reservation, the money reaching
the gateway is quantized the way the codebase quantizes money everywhere
else, and authority is ``refunds.create`` — a support agent who may read and
fulfil orders still cannot move money.
"""

import itertools
import uuid
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

import razorpay
import requests
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.test import (
    RequestFactory,
    SimpleTestCase,
    TransactionTestCase,
    override_settings,
    tag,
)
from django.utils import timezone

from common.money import UnsupportedCurrencyError
from common.roles import ROLE_FINANCE, ROLE_SUPPORT
from common.testing import (
    TEST_RAZORPAY_KEY_ID,
    TEST_RAZORPAY_KEY_SECRET,
    ApiTestCase,
    refund_answer,
)
from orders.models import Order, OrderItem, Refund
from orders.provider import (
    ProviderRefundNotFound,
    ProviderUnavailable,
    RefundRecord,
)
from orders.refunds import (
    RefundGatewayError,
    RefundGatewayRefused,
    RefundRefused,
    issue_refund,
    parse_amount,
    refund_payment,
    reserve_refund,
)
from orders.refunds import audit as refund_audit
from orders.refunds import gateway as refund_gateway
from orders.returns import _exact_return_amount


@tag("orders")
class RefundGatewaySeamTests(SimpleTestCase):
    @staticmethod
    def _patched_client(**response):
        patcher = mock.patch.object(razorpay, "Client")
        client_cls = patcher.start()
        client = client_cls.return_value
        client.refund.create.return_value = response or {
            "id": "rfnd_ENV1",
            "status": "processed",
        }
        return patcher, client_cls, client

    def test_the_client_is_built_from_the_env_backed_settings(self):
        patcher, client_cls, _ = self._patched_client()
        self.addCleanup(patcher.stop)

        # Distinct from the ambient test keys, composed from the suite's documented dummy
        # credentials so the secret scan never sees a new key-shaped literal.
        with override_settings(
            RAZORPAY_KEY_ID=f"seam-{TEST_RAZORPAY_KEY_ID}",
            RAZORPAY_KEY_SECRET=f"seam-{TEST_RAZORPAY_KEY_SECRET}",
        ):
            refund_id = refund_payment(
                payment_id="pay_1",
                amount=Decimal("10.00"),
                idempotency_key="k-seam-test",
            )

        # The SDK reads __init__(self, session=None, auth=None, **options): the keyword form is
        # the point, because passing the pair positionally binds the key id to session.
        client_cls.assert_called_once_with(
            auth=(f"seam-{TEST_RAZORPAY_KEY_ID}", f"seam-{TEST_RAZORPAY_KEY_SECRET}")
        )
        self.assertEqual(refund_id.id, "rfnd_ENV1")

    def test_the_real_sdk_client_receives_the_credentials_as_its_auth(self):
        """The construction path with razorpay.Client NOT mocked: the credentials must arrive as the keyword auth argument, since the SDK's first positional slot is session."""
        response = mock.Mock(status_code=200)
        response.json.return_value = {"id": "rfnd_REALSESSION", "status": "processed"}

        with mock.patch.object(requests, "Session") as session_cls:
            session_cls.return_value.post.return_value = response

            with override_settings(
                RAZORPAY_KEY_ID=f"seam-{TEST_RAZORPAY_KEY_ID}",
                RAZORPAY_KEY_SECRET=f"seam-{TEST_RAZORPAY_KEY_SECRET}",
                RAZORPAY_TIMEOUT=7,
            ):
                refund_id = refund_payment(
                    payment_id="pay_1",
                    amount=Decimal("10.00"),
                    idempotency_key="k-seam-test",
                )

            post = session_cls.return_value.post

        self.assertEqual(refund_id.id, "rfnd_REALSESSION")
        self.assertEqual(
            post.call_args.kwargs["auth"],
            (f"seam-{TEST_RAZORPAY_KEY_ID}", f"seam-{TEST_RAZORPAY_KEY_SECRET}"),
        )
        self.assertEqual(post.call_args.kwargs["timeout"], 7)
        # The idempotency key rides THIS call as the provider's header, so a
        # retry after a lost response cannot move the same money twice. The
        # SDK adds Content-type/User-Agent beside it, so assert the key.
        self.assertEqual(
            post.call_args.kwargs["headers"]["X-Refund-Idempotency"],
            "k-seam-test",
        )

    def test_the_money_reaches_the_gateway_in_the_currencies_minor_units(self):
        patcher, _, client = self._patched_client()
        self.addCleanup(patcher.stop)

        refund_payment(
            payment_id="pay_1",
            amount=Decimal("10.00"),
            idempotency_key="k-seam-test",
        )

        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_1",
                "amount": 1000,
                "notes": {"refund_attempt": "k-seam-test"},
            },
            headers={"X-Refund-Idempotency": "k-seam-test"},
            timeout=10,
        )

    def test_the_gateway_amount_uses_the_supplied_currency_exponent(self):
        patcher, _, client = self._patched_client()
        self.addCleanup(patcher.stop)

        refund_payment(
            payment_id="pay_1",
            amount=Decimal("1000.00"),
            idempotency_key="k-seam-test",
            currency="JPY",
        )

        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_1",
                "amount": 1000,
                "notes": {"refund_attempt": "k-seam-test"},
            },
            headers={"X-Refund-Idempotency": "k-seam-test"},
            timeout=10,
        )

    def test_a_half_paise_amount_is_quantized_before_it_is_scaled(self):
        patcher, _, client = self._patched_client()
        self.addCleanup(patcher.stop)

        # 0.015 rounds HALF_EVEN to 0.02 (the rounding common.money applies
        # everywhere in this codebase), so the provider is asked for 2 units
        # and never for a half-paise it would reject.
        refund_payment(
            payment_id="pay_1",
            amount=Decimal("0.015"),
            idempotency_key="k-seam-test",
        )

        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_1",
                "amount": 2,
                "notes": {"refund_attempt": "k-seam-test"},
            },
            headers={"X-Refund-Idempotency": "k-seam-test"},
            timeout=10,
        )

    def test_a_missing_payment_reference_is_a_typed_error(self):
        patcher, _, client = self._patched_client()
        self.addCleanup(patcher.stop)

        with self.assertRaises(RefundGatewayError):
            refund_payment(
                payment_id="",
                amount=Decimal("10.00"),
                idempotency_key="k-seam-test",
            )

        client.refund.create.assert_not_called()

    def test_a_provider_error_becomes_a_typed_error_naming_it(self):
        patcher, _, client = self._patched_client()
        self.addCleanup(patcher.stop)
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "The payment id provided does not exist"
        )

        with self.assertRaises(RefundGatewayError) as caught:
            refund_payment(
                payment_id="pay_gone",
                amount=Decimal("10.00"),
                idempotency_key="k-seam-test",
            )

        self.assertIn("BadRequestError", str(caught.exception))

    def test_a_response_without_a_refund_id_is_a_typed_error(self):
        patcher, _, _ = self._patched_client(**{"status": "processed"})
        self.addCleanup(patcher.stop)

        with self.assertRaises(RefundGatewayError):
            refund_payment(
                payment_id="pay_1",
                amount=Decimal("10.00"),
                idempotency_key="k-seam-test",
            )

    def test_an_unscalable_currency_is_ambiguous_never_raw(self):
        # The conversion runs inside the try (P3 follow-up on #169): an
        # unsupported currency must surface as the ambiguous gateway error,
        # exactly as the pre-adapter except-Exception mapping did — never
        # as a raw UnsupportedCurrencyError escaping the seam (500 vs 502).
        patcher, _, client = self._patched_client()
        self.addCleanup(patcher.stop)

        with self.assertRaises(RefundGatewayError) as caught:
            refund_payment(
                payment_id="pay_1",
                amount=Decimal("10.00"),
                idempotency_key="k-seam-test",
                currency="XAG",
            )

        self.assertNotIsInstance(caught.exception, RefundGatewayRefused)
        self.assertNotIsInstance(caught.exception, UnsupportedCurrencyError)
        self.assertEqual(
            str(caught.exception),
            "UnsupportedCurrencyError: XAG has no minor unit",
        )
        client.refund.create.assert_not_called()

    def test_an_unexpected_adapter_failure_is_ambiguous(self):
        # An adapter bug/outage shape the core taxonomy does not name is
        # still ambiguous (money state unknown), never definitive and
        # never raw: the reservation must stay untouched downstream.
        with mock.patch.object(refund_gateway, "get_provider_adapter") as resolve:
            resolve.return_value.create_refund.side_effect = RuntimeError("boom")

            with self.assertRaises(RefundGatewayError) as caught:
                refund_payment(
                    payment_id="pay_1",
                    amount=Decimal("10.00"),
                    idempotency_key="k-seam-test",
                )

        self.assertNotIsInstance(caught.exception, RefundGatewayRefused)
        self.assertEqual(str(caught.exception), "RuntimeError: boom")


@tag("orders")
class RefundTestBase(ApiTestCase):
    REFUND_PATH = "/api/v1/admin/orders/{order_id}/refund/"

    def setUp(self):
        self.buyer = self.make_user("buyer")
        self.finance = self.user_with_role("finmgr", ROLE_FINANCE, staff=True)
        self.client.force_authenticate(self.finance)

    @staticmethod
    def user_with_role(username, role, staff=False):
        user = User.objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        if staff:
            user.is_staff = True
            user.save(update_fields=["is_staff"])
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user

    def captured_order(
        self, total="900.00", payment_id="pay_CAPTURED1", payment_status="captured"
    ):
        return Order.objects.create(
            user=self.buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status=payment_status,
            total_amount=Decimal(total),
            paid_at=timezone.now(),
            razorpay_order_id=f"order_{payment_id or 'NONE'}",
            razorpay_payment_id=payment_id,
        )

    def with_items(self, order, product=None, quantity=1):
        product = product or self.make_product(name="Rose Aurum", price="900.00")
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=quantity,
            subtotal=product.price * quantity,
        )
        return order

    def gateway(self, prefix="rfnd_TEST"):
        """Each call answers with its own gateway refund id the way the provider does, so issuing several refunds exercises the real unique-column behaviour."""
        client = self.razorpay_mock()
        counter = itertools.count(1)
        client.refund.create.side_effect = lambda *_args, **_kwargs: {
            "id": f"{prefix}{next(counter)}",
            "status": "processed",
        }
        return client

    def refund(self, order, amount=None, reason="Damaged in transit", **extra):
        payload = {"reason": reason}
        if amount is not None:
            payload["amount"] = amount
        payload.update(extra)
        return self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            payload,
            format="json",
            # Every production attempt names one operator action; the tests
            # use a fresh literal per call unless a replay test supplies its
            # own header explicitly.
            HTTP_IDEMPOTENCY_KEY=f"test-refund-{uuid.uuid4().hex}",
        )

    def assert_gateway_call(self, client, *, payment_id, minor_units, refund):
        """Pin the one provider call this attempt made.

        The per-attempt idempotency header belongs beside the payload and the
        env-driven timeout: an unkeyed refund is the hole this writer now
        closes, so a test that only pins the amount would not miss it. Under
        the reservation writer the key is derived from the attempt's row
        (`refund-<pk>`) and rides the provider's `X-Refund-Idempotency` header.
        """
        self.assertEqual(client.refund.create.call_count, 1)
        args, kwargs = client.refund.create.call_args
        self.assertEqual(kwargs["timeout"], 10)
        header = kwargs["headers"]["X-Refund-Idempotency"]
        self.assertRegex(header, r"^[A-Za-z0-9_-]{10,}$")
        self.assertEqual(header, f"refund-{refund.pk}-order-{refund.order_id}")
        self.assertEqual(
            args,
            (
                {
                    "payment_id": payment_id,
                    "amount": minor_units,
                    "notes": {"refund_attempt": header},
                },
            ),
        )

    def request_by(self, user):
        """A request-shaped object for driving the writer core directly."""
        request = RequestFactory().post("/")
        request.user = user
        return request


@tag("orders")
class FullRefundTests(RefundTestBase):
    def test_a_full_refund_returns_every_paisa_and_closes_the_payment(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 201, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(Decimal(res.data["refunded_total"]), Decimal("900.00"))
        self.assertEqual(Decimal(res.data["refundable_remaining"]), Decimal("0.00"))
        self.assertIsNotNone(order.refunded_at)
        body = res.json()
        for value in (
            body["refunded_total"],
            body["refundable_remaining"],
            body["refund"]["amount"],
        ):
            self.assertIsInstance(value, float)

        refund = Refund.objects.get()
        self.assertEqual(refund.order_id, order.id)
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(refund.kind, Refund.Kind.FULL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_TEST1")
        self.assertEqual(refund.actor_id, self.finance.pk)
        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_CAPTURED1",
                "amount": 90000,
                "notes": {
                    "refund_attempt": f"refund-{refund.pk}-order-{refund.order_id}"
                },
            },
            headers={
                "X-Refund-Idempotency": f"refund-{refund.pk}-order-{refund.order_id}"
            },
            timeout=10,
        )

    def test_a_full_refund_uses_the_order_currency_minor_unit(self):
        order = self.captured_order(total="1000.00")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        client = self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 201, res.data)
        refund = Refund.objects.get(order=order)
        self.assert_gateway_call(
            client,
            payment_id="pay_CAPTURED1",
            minor_units=1000,
            refund=refund,
        )

    def test_a_legacy_non_two_decimal_capture_is_refused_for_reconciliation(self):
        order = self.captured_order(total="1000.00")
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        order.refresh_from_db()
        client = self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_fractional_zero_decimal_refund_is_refused_before_money_moves(self):
        order = self.captured_order(total="1000.00")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        client = self.gateway()

        res = self.refund(order, amount="0.60")

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_the_privileged_action_is_audited_against_the_refund(self):
        order = self.captured_order()
        self.gateway()

        self.refund(order)

        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund)
        )
        self.assertEqual(entry.user_id, self.finance.pk)
        self.assertEqual(entry.action_flag, ADDITION)
        self.assertIn(f"order #{order.id}", entry.change_message)
        self.assertIn("900.00", entry.change_message)

    def test_a_second_full_refund_finds_no_balance_left(self):
        order = self.captured_order()
        client = self.gateway()
        self.refund(order)

        res = self.refund(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "Order has no refundable balance left")
        self.assertEqual(Refund.objects.count(), 1)
        client.refund.create.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")


@tag("orders")
class CurrencyExponentParseTests(SimpleTestCase):
    """#114 slice 2 literal oracles for the threaded refund parse."""

    def test_the_pinned_two_decimal_rounding_is_unchanged(self):
        self.assertEqual(parse_amount("0.015", "INR"), Decimal("0.02"))
        self.assertEqual(parse_amount("10.00", "USD"), Decimal("10.00"))

    def test_amounts_exact_in_minor_units_and_storage_are_accepted(self):
        for value, currency, expected in (
            ("1000.00", "JPY", Decimal("1000.00")),
            ("1.000", "KWD", Decimal("1.00")),
            ("1.02", "KWD", Decimal("1.02")),
            ("1.20", "CLF", Decimal("1.20")),
        ):
            with self.subTest(value=value, currency=currency):
                self.assertEqual(parse_amount(value, currency), expected)

    def test_amounts_not_exact_end_to_end_are_refused(self):
        for value, currency, message in (
            ("1.005", "KWD", "not exactly representable"),
            ("1.2345", "CLF", "not exactly representable"),
            ("0.60", "JPY", "not an exact number of JPY minor units"),
            ("1000.60", "JPY", "not an exact number of JPY minor units"),
        ):
            with self.subTest(value=value, currency=currency):
                with self.assertRaises(RefundRefused) as caught:
                    parse_amount(value, currency)
                self.assertEqual(caught.exception.code, "invalid")
                self.assertIn(message, caught.exception.message)

    def test_a_currency_with_no_minor_unit_is_refused(self):
        with self.assertRaises(RefundRefused) as caught:
            parse_amount("1.00", "XAU")
        self.assertEqual(caught.exception.code, "invalid")
        self.assertIn("has no minor unit", caught.exception.message)

    def test_a_return_amount_without_currency_keeps_legacy_quantize(self):
        # The orderless defensive branch of the return gross: no currency
        # known, so the historical 2-dp quantization applies unchanged.
        self.assertEqual(_exact_return_amount(Decimal("1.005"), None), Decimal("1.00"))

    def test_a_return_amount_without_minor_unit_is_refused(self):
        with self.assertRaises(RefundRefused) as caught:
            _exact_return_amount(Decimal("1.00"), "XAU")
        self.assertEqual(caught.exception.code, "invalid")
        self.assertIn("has no minor unit", caught.exception.message)


@tag("orders")
class CurrencyExponentRefundTests(RefundTestBase):
    """#114 slice 2: refusals land before any refund row or gateway call."""

    def test_a_kwd_sub_cent_amount_is_refused_before_money_moves(self):
        order = self.captured_order(total="2.00")
        Order.objects.filter(pk=order.pk).update(
            currency="KWD", razorpay_order_minor_units=2000
        )
        order.refresh_from_db()
        client = self.gateway()

        res = self.refund(order, amount="1.005")

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("not exactly representable", res.data["error"])
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.refundable_remaining, Decimal("2.00"))
        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))

    def test_a_kwd_storage_exact_amount_pays_its_fils(self):
        order = self.captured_order(total="2.00")
        Order.objects.filter(pk=order.pk).update(
            currency="KWD", razorpay_order_minor_units=2000
        )
        order.refresh_from_db()
        client = self.gateway(prefix="rfnd_KWD")

        res = self.refund(order, amount="1.02")

        self.assertEqual(res.status_code, 201, res.data)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.amount, Decimal("1.02"))
        self.assert_gateway_call(
            client, payment_id="pay_CAPTURED1", minor_units=1020, refund=refund
        )
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("0.98"))

    def test_a_legacy_fractional_jpy_balance_is_not_rounded_up(self):
        # Gate decision (Devin#1): balances are sums of stored (10, 2)
        # values and are deliberately NOT exponent-quantized — threading
        # the currency there silently rounded this legacy fractional-JPY
        # total to 1000. The stored 999.60 stays the balance, and a sweep
        # refund of it is refused by the seam's minor-unit guard instead
        # of paying a rounded-up 1000.
        order = self.captured_order(total="999.60")
        Order.objects.filter(pk=order.pk).update(
            currency="JPY", razorpay_order_minor_units=1000
        )
        order.refresh_from_db()
        client = self.gateway()

        self.assertEqual(order.refundable_remaining, Decimal("999.60"))
        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))

        res = self.refund(order)

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("not an exact number of JPY minor units", res.data["error"])
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("999.60"))


@tag("orders")
class PartialRefundTests(RefundTestBase):
    def test_a_partial_refund_keeps_the_order_partially_refunded(self):
        order = self.captured_order()
        client = self.gateway(prefix="rfnd_PART")

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 201, res.data)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(Decimal(res.data["refunded_total"]), Decimal("300.00"))
        self.assertEqual(Decimal(res.data["refundable_remaining"]), Decimal("600.00"))
        refund = Refund.objects.get()
        self.assertEqual(refund.kind, Refund.Kind.PARTIAL)
        self.assertEqual(refund.amount, Decimal("300.00"))
        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_CAPTURED1",
                "amount": 30000,
                "notes": {
                    "refund_attempt": f"refund-{refund.pk}-order-{refund.order_id}"
                },
            },
            headers={
                "X-Refund-Idempotency": f"refund-{refund.pk}-order-{refund.order_id}"
            },
            timeout=10,
        )

    def test_partials_accumulate_and_the_last_one_closes_the_order(self):
        order = self.captured_order()
        self.gateway()

        for amount, expected_status in (
            ("100.00", "partially_refunded"),
            ("200.00", "partially_refunded"),
            ("600.00", "refunded"),
        ):
            res = self.refund(order, amount=amount)
            self.assertEqual(res.status_code, 201, res.data)
            order.refresh_from_db()
            self.assertEqual(order.payment_status, expected_status)

        self.assertEqual(Refund.refunded_total(order), Decimal("900.00"))
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))
        self.assertEqual(Refund.objects.count(), 3)

    def test_an_omitted_amount_refunds_exactly_what_is_left(self):
        order = self.captured_order()
        self.gateway()
        self.refund(order, amount="700.00")

        res = self.refund(order)

        self.assertEqual(res.status_code, 201, res.data)
        refund = Refund.objects.order_by("id").last()
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.kind, Refund.Kind.FULL)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_the_first_refund_stamps_refunded_at_and_later_ones_do_not_move_it(self):
        order = self.captured_order()
        self.gateway()

        self.refund(order, amount="100.00")
        order.refresh_from_db()
        first_stamp = order.refunded_at
        self.assertIsNotNone(first_stamp)

        self.refund(order, amount="100.00")

        order.refresh_from_db()
        self.assertEqual(order.refunded_at, first_stamp)

    def test_a_half_paise_amount_is_quantized_before_it_moves_any_money(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.refund(order, amount="0.015")

        self.assertEqual(res.status_code, 201, res.data)
        # HALF_EVEN, the rounding the database adapter would apply anyway:
        # 0.015 -> 0.02, and 2 minor units reach the provider.
        refund = Refund.objects.get()
        self.assertEqual(refund.amount, Decimal("0.02"))
        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_CAPTURED1",
                "amount": 2,
                "notes": {
                    "refund_attempt": f"refund-{refund.pk}-order-{refund.order_id}"
                },
            },
            headers={
                "X-Refund-Idempotency": f"refund-{refund.pk}-order-{refund.order_id}"
            },
            timeout=10,
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("899.98"))


@tag("orders")
class OverRefundTests(RefundTestBase):
    def test_refunding_more_than_the_captured_amount_is_refused(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.refund(order, amount="900.01")

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)

    def test_a_partial_beyond_the_remaining_balance_is_refused(self):
        order = self.captured_order()
        self.gateway()
        self.refund(order, amount="700.00")

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(Refund.refunded_total(order), Decimal("700.00"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")

    def test_amounts_that_are_not_money_are_refused(self):
        order = self.captured_order()
        client = self.gateway()

        # NaN/Infinity parse as Decimals but are not money, and a value too large for 2-dp money
        # cannot be quantized: both are 400s, never a 500 out of the arithmetic.
        for amount in ("ten", "12,50", True, "", "NaN", "1e30"):
            with self.subTest(amount=amount):
                res = self.refund(order, amount=amount)
                self.assertEqual(res.status_code, 400, res.data)

        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_non_positive_amount_is_refused(self):
        order = self.captured_order()
        client = self.gateway()

        for amount in ("0.00", "-50.00", "0"):
            with self.subTest(amount=amount):
                res = self.refund(order, amount=amount)
                self.assertEqual(res.status_code, 400, res.data)

        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_refund_without_a_reason_is_refused(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY="no-reason-key",
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()


@tag("orders")
class RefundEligibilityTests(RefundTestBase):
    def test_an_unpaid_order_cannot_be_refunded(self):
        order = self.captured_order(payment_status="pending", payment_id=None)
        client = self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_failed_payment_cannot_be_refunded(self):
        order = self.captured_order(payment_status="failed")
        client = self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_captured_order_with_no_gateway_payment_is_refused(self):
        # A cash-on-delivery order has no provider payment to reverse: the seam refuses before
        # it writes anything.
        order = self.captured_order(payment_id=None)
        client = self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_an_unknown_order_is_a_uniform_404(self):
        self.gateway()

        res = self.client.post(
            self.REFUND_PATH.format(order_id=999999),
            {"reason": "x"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="unknown-order-key",
        )

        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Order not found")


@tag("orders")
class GatewayFailureTests(RefundTestBase):
    def test_a_gateway_failure_is_recorded_as_failed_and_releases_the_reservation(
        self,
    ):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "The payment id provided does not exist"
        )

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 409, res.data)
        # The attempt is durable and honest: one FAILED row, its reservation
        # released, the payment dimension untouched, no timestamp stamped.
        refund = Refund.objects.get()
        self.assertEqual(refund.amount, Decimal("300.00"))
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        self.assertIsNone(refund.reserved_until)
        self.assertIsNone(refund.gateway_refund_id)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))
        # A money attempt leaves its trail even when the provider refuses.
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund)
        )
        self.assertEqual(entry.action_flag, ADDITION)
        self.assertIn(f"order #{order.id}", entry.change_message)
        self.assertIn("300.00", entry.change_message)
        self.assertIn("refused", entry.change_message.lower())
        client.refund.create.assert_called_once()

    def test_a_gateway_response_without_a_refund_id_is_ambiguous(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = None
        client.refund.create.return_value = {"status": "processed"}

        res = self.refund(order)

        # A 2xx with no id may or may not have moved money. The reservation
        # stays held exactly as committed; nothing silently releases it.
        self.assertEqual(res.status_code, 502, res.data)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertIsNone(refund.failure_code)
        self.assertIsNotNone(refund.reserved_until)
        self.assertGreater(refund.reserved_until, timezone.now())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))
        self.assertIsNone(order.refunded_at)

    def test_the_provider_message_stays_out_of_the_response(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "secret-ish provider internals"
        )

        res = self.refund(order)

        self.assertNotIn("secret-ish", str(res.data))
        # ...and the audit trail records the fact without the provider text.
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund)
        )
        self.assertNotIn("secret-ish", entry.change_message)


@tag("orders")
class RefundFailureTaxonomyTests(RefundTestBase):
    """Definitive refusal vs ambiguous outcome, and the required action key.

    A provider BadRequest is the provider saying no before money moved, so the
    reservation is released and the row records ``provider_refused``. Every
    other failure - transport timeout, gateway/server error, a 2xx without an
    id - is ambiguous: the row stays PENDING with its reservation held
    exactly as committed, and only reconciliation or the sweep may release it.
    """

    def writer_request(self):
        request = RequestFactory().post("/api/v1/admin/orders/1/refund/")
        request.user = self.finance
        return request

    def test_a_provider_bad_request_is_refused_and_the_row_records_why(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "payment does not exist"
        )

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 409, res.data)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        self.assertIsNone(refund.reserved_until)
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))

    def test_the_refusal_log_record_formats_with_every_logged_field(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "provider refused"
        )

        try:
            with self.assertLogs("orders.refunds", level="WARNING") as captured:
                res = self.refund(order, amount="300.00")
        except TypeError:
            self.fail("refund failure log raised TypeError")

        # getMessage() is what a logging handler eventually calls; the base
        # tree's three-placeholder/four-argument call raises here.
        record = captured.records[0]
        try:
            message = record.getMessage()
        except TypeError:
            self.fail("refund failure log raised TypeError")

        self.assertEqual(res.status_code, 409, res.data)
        refund = Refund.objects.get()
        self.assertIn("refund gateway refusal", message.lower())
        self.assertIn(f"refund {refund.pk}", message)
        self.assertIn(f"order {order.id}", message)
        self.assertIn("300.00", message)
        self.assertIn("BadRequestError", message)

    def test_a_transport_timeout_is_ambiguous_and_holds_the_reservation(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = requests.exceptions.Timeout("slow")

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 502, res.data)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertIsNone(refund.failure_code)
        self.assertIsNotNone(refund.reserved_until)
        self.assertGreater(refund.reserved_until, timezone.now())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund)
        )
        self.assertIn("unknown gateway outcome", entry.change_message)
        self.assertIn("reservation held", entry.change_message)

    def test_a_gateway_server_error_is_ambiguous_too(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.ServerError("5xx")

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 502, res.data)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertIsNone(refund.failure_code)
        self.assertIsNotNone(refund.reserved_until)

    def test_a_response_without_an_id_is_ambiguous_and_holds_the_reservation(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = None
        client.refund.create.return_value = {"status": "processed"}

        res = self.refund(order)

        self.assertEqual(res.status_code, 502, res.data)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertIsNone(refund.failure_code)
        self.assertIsNotNone(refund.reserved_until)

    def test_a_missing_header_is_a_400_before_any_core_call(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Idempotency-Key header is required")
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_blank_header_is_also_refused(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="   ",
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_issue_refund_without_a_key_is_a_programming_error(self):
        order = self.captured_order()
        client = self.gateway()

        for key in (None, "", "   "):
            with self.subTest(key=key):
                with self.assertRaisesMessage(
                    ValueError,
                    "issue_refund requires an operator action id (idempotency_key)",
                ):
                    issue_refund(
                        self.writer_request(),
                        order_id=order.id,
                        reason="Damaged in transit",
                        idempotency_key=key,
                    )

        # Refused before any database work: no row and no gateway call.
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_the_seam_only_calls_a_bad_request_a_definitive_refusal(self):
        client = self.gateway()

        client.refund.create.side_effect = razorpay.errors.BadRequestError("no")
        with self.assertRaises(RefundGatewayRefused):
            refund_payment(
                payment_id="pay_CAPTURED1",
                amount=Decimal("10.00"),
                idempotency_key="seam-refused",
            )

        client.refund.create.side_effect = razorpay.errors.GatewayError("unknown")
        with self.assertRaises(RefundGatewayError) as caught:
            refund_payment(
                payment_id="pay_CAPTURED1",
                amount=Decimal("10.00"),
                idempotency_key="seam-ambiguous",
            )
        self.assertNotIsInstance(caught.exception, RefundGatewayRefused)


@tag("orders")
class RefundTwoPhaseTests(RefundTestBase):
    """The attempt is decided and committed BEFORE the provider is called.

    These drive the shared writer directly, so what is observed is the
    writer's lifecycle rather than a transport shape; the endpoint's own
    201/409/502 responses are pinned by the classes around this one.
    """

    def test_a_gateway_failure_leaves_exactly_one_pending_row_and_raises(self):
        order = self.captured_order()

        with mock.patch.object(
            refund_gateway,
            "refund_payment",
            side_effect=RefundGatewayError("gateway down"),
        ):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.request_by(self.finance),
                    order_id=order.pk,
                    amount=Decimal("300.00"),
                    reason="Damaged in transit",
                    source="test",
                    # Required by the reservation writer: the key names the
                    # operator action this attempt belongs to.
                    idempotency_key="refund-test-attempt-1",
                )

        self.assertEqual(Refund.objects.count(), 1)
        trace = Refund.objects.get()
        self.assertEqual(trace.order_id, order.id)
        self.assertEqual(trace.amount, Decimal("300.00"))
        self.assertEqual(trace.status, Refund.Status.PENDING)
        self.assertIsNone(trace.gateway_refund_id)
        # Not provider-confirmed means not refunded money: the balance gate
        # must not be told that this attempt returned anything.
        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))

    def test_a_retry_with_the_same_key_does_not_call_the_gateway_twice(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.GatewayError(
            "provider unavailable"
        )
        headers = {"HTTP_IDEMPOTENCY_KEY": "refund-attempt-1"}

        failed = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            **headers,
        )
        retried = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            **headers,
        )

        self.assertEqual(failed.status_code, 502, failed.data)
        # The reservation writer refuses a keyed retry while the row is still
        # PENDING (an unknown provider outcome is never resurrected): the
        # retry moves no money and calls the gateway no second time, which is
        # the invariant this pin has always carried.
        self.assertEqual(retried.status_code, 409, retried.data)
        self.assertIn("already in progress", retried.data["error"])
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(Refund.objects.get().status, Refund.Status.PENDING)
        client.refund.create.assert_called_once()

    def test_a_successful_attempt_finalizes_processed_with_the_provider_id(self):
        order = self.captured_order()
        client = self.gateway(prefix="rfnd_FINAL")

        res = self.refund(order, amount="300.00")

        self.assertEqual(res.status_code, 201, res.data)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_FINAL1")
        self.assert_gateway_call(
            client, payment_id="pay_CAPTURED1", minor_units=30000, refund=refund
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(Refund.refunded_total(order), Decimal("300.00"))


@tag("orders")
class TwoPhaseGatewayIsolationTests(TransactionTestCase):
    """Nothing the store needs is still held while the provider is called.

    A ``TestCase`` wraps its test in one transaction, so the writer's blocks
    would be savepoints and ``in_atomic_block`` could never be false. This
    class commits for real, which is what makes the observation mean "the
    phase-1 transaction had already ended when the provider was reached".
    """

    def setUp(self):
        self.buyer = User.objects.create_user(
            "twophase-buyer", "twophase-buyer@example.com", "S3cure-Passphrase!"
        )
        self.finance = User.objects.create_user(
            "twophase-finance", "twophase-finance@example.com", "S3cure-Passphrase!"
        )
        self.order = self.captured_order()

    def captured_order(self):
        return Order.objects.create(
            user=self.buyer,
            full_name="Two Phase Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("900.00"),
            paid_at=timezone.now(),
            razorpay_order_id="order_TWOPHASE",
            razorpay_payment_id="pay_TWOPHASE",
        )

    def test_the_gateway_is_called_with_no_transaction_and_no_order_lock(self):
        seen = {}

        def fake_refund_payment(*, payment_id, amount, idempotency_key, currency=None):
            # A row lock cannot outlive its transaction, so an open block here
            # would BE the parked-order defect. This connection is in
            # autocommit, so the PENDING row being visible proves phase 1
            # committed before this call rather than after it.
            seen["in_atomic_block"] = connection.in_atomic_block
            seen["autocommit"] = connection.get_autocommit()
            seen["statuses"] = list(
                Refund.objects.filter(order=self.order).values_list("status", flat=True)
            )
            seen["key"] = idempotency_key
            return refund_answer("rfnd_TWOPHASE")

        request = RequestFactory().post("/")
        request.user = self.finance

        with mock.patch.object(
            refund_gateway, "refund_payment", side_effect=fake_refund_payment
        ):
            receipt = issue_refund(
                request,
                order_id=self.order.pk,
                amount=Decimal("300.00"),
                reason="Damaged in transit",
                source="test",
                # Required by the reservation writer: the key names the
                # operator action this attempt belongs to.
                idempotency_key="refund-isolation-test",
            )

        self.assertIs(seen["in_atomic_block"], False)
        self.assertIs(seen["autocommit"], True)
        self.assertEqual(seen["statuses"], [Refund.Status.PENDING])
        self.assertRegex(seen["key"], r"^[A-Za-z0-9_-]{10,}$")
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_TWOPHASE")


class _ReopenStubAdapter:
    """Counts the verification lookup and any new gateway refund call."""

    def __init__(self, *, record=None, fetch_error=None):
        self.record = record
        self.fetch_error = fetch_error
        self.fetch_calls = []
        self.create_calls = []

    def fetch_refund(self, payment_id, refund_id):
        self.fetch_calls.append((payment_id, refund_id))
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.record

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        self.create_calls.append((payment_id, amount_minor, idempotency_key))
        return refund_answer("rfnd_REOPENED1")


@tag("orders")
class RefundExpiredReopenTests(RefundTestBase):
    """B (#86/#115 deferral): a reservation_expired row is verified at the
    provider OUTSIDE the lock before it may reopen — ['lost response may
    have moved money' is proved, never assumed either way]."""

    KEY = "expired-attempt-1"

    def expired_row(self, order, *, gateway_refund_id="rfnd_EXPIRED1"):
        return Refund.objects.create(
            order=order,
            amount=Decimal("900.00"),
            reason="Damaged in transit",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
            gateway_refund_id=gateway_refund_id,
            actor=self.finance,
            idempotency_key=self.KEY,
        )

    def record(self, order, **overrides):
        fields = {
            "id": "rfnd_EXPIRED1",
            "payment_id": order.razorpay_payment_id,
            "amount_minor": 90000,
            "currency": "INR",
            "status": "processed",
            "raw": {},
        }
        fields.update(overrides)
        return RefundRecord(**fields)

    def attempt(self, adapter, order):
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            return issue_refund(
                self.request_by(self.finance),
                order_id=order.pk,
                reason="Damaged in transit",
                source="test",
                idempotency_key=self.KEY,
            )

    def assert_blocked_audit(self, order, row, detail):
        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund),
            object_id=str(row.pk),
        )
        self.assertEqual(entry.action_flag, ADDITION)
        self.assertEqual(
            entry.change_message,
            f"Refund {row.amount} {order.currency} for order #{order.id} "
            f"was not reopened from reservation_expired: {detail}.",
        )

    def assert_not_reopened(self, adapter, order, row):
        self.assertEqual(adapter.create_calls, [])
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertEqual(row.failure_code, Refund.FailureCode.RESERVATION_EXPIRED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))

    def test_gateway_refund_exists_processed_settles_without_a_new_call(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(record=self.record(order))

        receipt = self.attempt(adapter, order)

        self.assertEqual(adapter.fetch_calls, [("pay_CAPTURED1", "rfnd_EXPIRED1")])
        self.assertEqual(adapter.create_calls, [])
        self.assertFalse(receipt.replayed)
        self.assertEqual(receipt.refund.pk, row.pk)
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_EXPIRED1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def recover(self, order, adapter, **request):
        with mock.patch.object(
            refund_gateway, "get_provider_adapter", return_value=adapter
        ):
            return issue_refund(
                self.request_by(self.finance),
                order_id=order.pk,
                idempotency_key=self.KEY,
                source="test",
                **{"reason": "Damaged in transit", **request},
            )

    def test_another_request_is_refused_only_after_paid_money_is_recorded(self):
        for request in ({"reason": "Goodwill"}, {"amount": "1.00"}):
            with self.subTest(request=request):
                order = self.captured_order(payment_id=f"pay_{next(iter(request))}")
                row = self.expired_row(order, gateway_refund_id=None)
                row.idempotency_key = self.KEY
                adapter = _ReopenStubAdapter(
                    record=self.record(order, id=f"rfnd_{next(iter(request))}")
                )
                Refund.objects.filter(pk=row.pk).update(
                    gateway_refund_id=adapter.record.id
                )

                with self.assertRaises(RefundRefused) as caught:
                    self.recover(order, adapter, **request)

                self.assertEqual(caught.exception.code, "conflict")
                self.assertIn("new Idempotency-Key", caught.exception.message)
                self.assertEqual(adapter.create_calls, [])
                row.refresh_from_db()
                self.assertEqual(row.status, Refund.Status.PROCESSED)
                # The same refusal again, and the original request still replays.
                with self.assertRaises(RefundRefused):
                    self.recover(order, adapter, **request)
                self.assertTrue(self.recover(order, adapter).replayed)

    def test_a_paid_refund_the_ledger_cannot_absorb_outranks_a_mismatch(self):
        order = self.captured_order()
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Booked since",
            status=Refund.Status.PROCESSED,
        )
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(record=self.record(order))

        with self.assertRaisesMessage(RefundGatewayError, "settle_overdrawn"):
            self.recover(order, adapter, reason="Goodwill")

        self.assertEqual(adapter.create_calls, [])
        row.refresh_from_db()
        self.assertEqual(row.failure_code, Refund.FailureCode.SETTLE_OVERDRAWN)

    def test_a_row_derived_key_recovers_whatever_it_recomputes(self):
        order = self.captured_order()
        self.expired_row(order)
        adapter = _ReopenStubAdapter(record=self.record(order))

        receipt = self.recover(
            order, adapter, reason="Recomputed", amount="1.00", key_is_identity=True
        )

        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(adapter.create_calls, [])

    def test_gateway_refund_pending_is_held_with_no_new_call(self):
        order = self.captured_order()
        row = self.expired_row(order, gateway_refund_id=None)
        adapter = _ReopenStubAdapter(record=self.record(order, status="pending"))

        receipt = self.attempt(adapter, order)

        self.assertEqual(len(adapter.fetch_calls), 1)
        self.assertEqual(adapter.create_calls, [])
        self.assertTrue(receipt.refund.awaits_gateway)
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.PENDING)
        self.assertEqual(row.gateway_refund_id, "rfnd_EXPIRED1")

    def test_processed_but_amount_mismatch_is_not_cleanly_settled(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(record=self.record(order, amount_minor=1))

        with self.assertRaises(RefundGatewayError):
            self.attempt(adapter, order)

        self.assert_not_reopened(adapter, order, row)
        self.assertEqual(row.gateway_refund_id, "rfnd_EXPIRED1")

    def test_provider_not_found_allows_the_existing_reopen(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(
            fetch_error=ProviderRefundNotFound("rfnd_EXPIRED1")
        )

        with self.assertLogs("orders.refunds", level="INFO") as logs:
            receipt = self.attempt(adapter, order)
        self.assertTrue(
            any("verified absent at provider" in line for line in logs.output)
        )

        self.assertEqual(adapter.fetch_calls, [("pay_CAPTURED1", "rfnd_EXPIRED1")])
        self.assertEqual(len(adapter.create_calls), 1)
        self.assertEqual(receipt.refund.pk, row.pk)
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_REOPENED1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_lookup_unavailable_fails_closed_no_reopen_no_new_call(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(fetch_error=ProviderUnavailable("gateway down"))

        with self.assertRaises(RefundGatewayError) as caught:
            self.attempt(adapter, order)

        self.assertNotIsInstance(caught.exception, RefundGatewayRefused)
        self.assertEqual(adapter.fetch_calls, [("pay_CAPTURED1", "rfnd_EXPIRED1")])
        self.assert_not_reopened(adapter, order, row)
        self.assert_blocked_audit(
            order, row, "provider refund lookup unavailable (gateway down)"
        )

    def test_processed_for_another_payment_is_not_cleanly_settled(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(record=self.record(order, payment_id="pay_OTHER"))

        with self.assertRaises(RefundGatewayError):
            self.attempt(adapter, order)

        self.assert_not_reopened(adapter, order, row)

    def test_an_unexpected_lookup_failure_is_ambiguous_with_audit(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(fetch_error=RuntimeError("boom"))

        with self.assertRaises(RefundGatewayError) as caught:
            self.attempt(adapter, order)

        self.assertEqual(str(caught.exception), "RuntimeError: boom")
        self.assertNotIsInstance(caught.exception, RefundGatewayRefused)
        self.assert_not_reopened(adapter, order, row)
        self.assert_blocked_audit(
            order, row, "provider refund lookup failed (RuntimeError: boom)"
        )

    def test_audit_failure_does_not_unblock_the_reopen(self):
        order = self.captured_order()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(fetch_error=ProviderUnavailable("gateway down"))

        with (
            mock.patch.object(
                refund_audit,
                "log_api_action",
                side_effect=RuntimeError("audit down"),
            ),
            self.assertLogs("orders.refunds", level="WARNING") as logs,
        ):
            with self.assertRaises(RefundGatewayError):
                self.attempt(adapter, order)

        self.assertTrue(
            any(
                line.split("orders.refunds:", 1)[-1].startswith(
                    f"Failed to record audit trail for blocked refund reopen {row.pk}."
                )
                for line in logs.output
            )
        )
        self.assert_not_reopened(adapter, order, row)

    def test_unscalable_order_currency_never_settles_clean(self):
        order = self.captured_order()
        Order.objects.filter(pk=order.pk).update(currency="XAG")
        order.refresh_from_db()
        row = self.expired_row(order)
        adapter = _ReopenStubAdapter(record=self.record(order, currency="XAG"))

        with self.assertRaises(RefundGatewayError):
            self.attempt(adapter, order)

        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertEqual(adapter.create_calls, [])

    def test_gateway_id_owned_by_another_row_is_never_stolen(self):
        order = self.captured_order()
        row = self.expired_row(order, gateway_refund_id=None)
        Refund.objects.create(
            order=order,
            amount=Decimal("10.00"),
            reason="Other refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OWNED",
            idempotency_key="other-attempt-1",
        )
        adapter = _ReopenStubAdapter(
            record=self.record(order, id="rfnd_OWNED", status="pending")
        )

        with self.assertRaises(RefundGatewayError):
            self.attempt(adapter, order)

        self.assertEqual(adapter.create_calls, [])
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertIsNone(row.gateway_refund_id)

    def test_no_gateway_id_recorded_reopens_under_the_derived_key(self):
        # The lost-response shape: no gateway id was ever recorded, so the
        # lookup answer is NotFound (nothing to find) and the existing
        # reopen proceeds under the row-derived X-Refund-Idempotency key
        # the provider dedupes on (P1) - the returns-lifecycle pin.
        order = self.captured_order()
        row = self.expired_row(order, gateway_refund_id=None)
        adapter = _ReopenStubAdapter(fetch_error=ProviderRefundNotFound(None))

        receipt = self.attempt(adapter, order)

        self.assertEqual(adapter.fetch_calls, [("pay_CAPTURED1", None)])
        self.assertEqual(len(adapter.create_calls), 1)
        self.assertEqual(receipt.refund.pk, row.pk)
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_REOPENED1")


@tag("orders")
class RefundReplayTests(RefundTestBase):
    def test_a_replayed_key_returns_the_original_refund_and_calls_the_gateway_once(
        self,
    ):
        order = self.captured_order()
        client = self.gateway(prefix="rfnd_REPLAY")
        headers = {"HTTP_IDEMPOTENCY_KEY": "refund-attempt-1"}

        first = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            **headers,
        )
        second = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            **headers,
        )

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data["refund"]["id"], first.data["refund"]["id"])
        self.assertEqual(Refund.objects.count(), 1)
        client.refund.create.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(Refund.refunded_total(order), Decimal("300.00"))

    def test_a_failed_attempts_key_refuses_another_reason_without_a_call(self):
        order = self.captured_order()
        client = self.gateway()
        row = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="Damaged in transit",
            idempotency_key="refund-attempt-1",
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )

        def refund(reason, **extra):
            return issue_refund(
                self.request_by(self.finance),
                order_id=order.pk,
                reason=reason,
                idempotency_key="refund-attempt-1",
                **extra,
            )

        with self.assertRaises(RefundRefused) as caught:
            refund("Goodwill")
        self.assertIn("different reason", caught.exception.message)
        client.refund.create.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)

        receipt = refund("Goodwill", key_is_identity=True)
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        client.refund.create.assert_called_once()

    def test_a_still_overdrawn_attempts_key_refuses_another_request(self):
        order = self.captured_order()
        client = self.gateway()
        Refund.objects.create(
            order=order,
            amount=order.total_amount + Decimal("1.00"),
            reason="Damaged in transit",
            idempotency_key="refund-attempt-1",
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.SETTLE_OVERDRAWN,
        )

        def refund(reason, **extra):
            return issue_refund(
                self.request_by(self.finance),
                order_id=order.pk,
                reason=reason,
                idempotency_key="refund-attempt-1",
                **extra,
            )

        with self.assertRaises(RefundRefused) as caught:
            refund("Goodwill")
        self.assertIn("different reason", caught.exception.message)
        self.assertTrue(refund("Damaged in transit").replayed)
        self.assertTrue(refund("Goodwill", key_is_identity=True).replayed)
        client.refund.create.assert_not_called()

    def test_an_issued_attempt_finishes_for_a_row_derived_key(self):
        order = self.captured_order()
        client = self.gateway()
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="Damaged in transit",
            idempotency_key="refund-attempt-1",
            status=Refund.Status.PENDING,
            gateway_refund_id="rfnd_ISSUED1",
        )
        client.refund.fetch.return_value = {
            "id": "rfnd_ISSUED1",
            "payment_id": order.razorpay_payment_id,
            "amount": 30000,
            "currency": "INR",
            "status": "processed",
        }

        receipt = issue_refund(
            self.request_by(self.finance),
            order_id=order.pk,
            reason="Note reworded since",
            idempotency_key="refund-attempt-1",
            key_is_identity=True,
        )

        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        client.refund.create.assert_not_called()

    def test_a_settled_key_refuses_another_amount_or_reason(self):
        order = self.captured_order()
        client = self.gateway()

        def refund(**body):
            return self.client.post(
                self.REFUND_PATH.format(order_id=order.id),
                {"reason": "Damaged in transit", **body},
                format="json",
                HTTP_IDEMPOTENCY_KEY="refund-attempt-1",
            ).status_code

        self.assertEqual(refund(amount="300.00"), 201)
        self.assertEqual(refund(amount="300.01"), 409)
        self.assertEqual(refund(amount="300.00", reason="Goodwill"), 409)
        self.assertEqual(refund(reason="Goodwill"), 409)
        # The same request, written differently.
        self.assertEqual(refund(amount="300", reason=" Damaged in transit "), 200)
        self.assertEqual(refund(), 200)

        client.refund.create.assert_called_once()
        self.assertEqual(Refund.refunded_total(order), Decimal("300.00"))
        # A caller that says nothing about its key gets the strict rule.
        with self.assertRaises(RefundRefused):
            reserve_refund(
                self.request_by(self.finance),
                order_id=order.pk,
                reason="Goodwill",
                idempotency_key="refund-attempt-1",
            )

    def test_an_oversized_idempotency_key_is_refused(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="k" * 129,
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_the_same_key_on_another_order_is_an_independent_refund(self):
        # Replay identity is scoped per order: one operator key must not collapse the second
        # order's refund onto the first.
        first = self.captured_order(payment_id="pay_CAPTURED1")
        second = self.captured_order(payment_id="pay_CAPTURED2")
        self.gateway()

        for order in (first, second):
            res = self.client.post(
                self.REFUND_PATH.format(order_id=order.id),
                {"reason": "Damaged in transit"},
                format="json",
                HTTP_IDEMPOTENCY_KEY="queue-key",
            )
            self.assertEqual(res.status_code, 201, res.data)

        self.assertEqual(Refund.objects.count(), 2)
        self.assertEqual(
            set(Refund.objects.values_list("order_id", flat=True)),
            {first.id, second.id},
        )

    def test_a_keyed_retry_while_pending_is_refused_without_a_gateway_call(self):
        order = self.captured_order()
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="first attempt still in flight",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            actor=self.finance,
            idempotency_key="in-flight-key",
            reserved_until=timezone.now() + timedelta(minutes=5),
        )
        client = self.gateway()

        res = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="in-flight-key",
        )

        self.assertEqual(res.status_code, 409, res.data)
        self.assertIn("already in progress", res.data["error"])
        # No second row and no second gateway call: the first reservation is
        # still the one promise on that money.
        self.assertEqual(Refund.objects.count(), 1)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))

    def test_a_keyed_retry_after_failed_reuses_the_same_row(self):
        order = self.captured_order()
        client = self.gateway(prefix="rfnd_RETRY")
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "provider was sad"
        )

        first = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="retry-in-place",
        )
        self.assertEqual(first.status_code, 409, first.data)
        failed = Refund.objects.get()
        failed_pk = failed.pk
        self.assertEqual(failed.status, Refund.Status.FAILED)

        client.refund.create.side_effect = None
        client.refund.create.return_value = {
            "id": "rfnd_RETRY_OK",
            "status": "processed",
        }
        second = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="retry-in-place",
        )

        self.assertEqual(second.status_code, 201, second.data)
        # One row, the SAME row: the unique index owns the key, so the retry
        # resets it instead of appending a second attempt.
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.pk, failed_pk)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_RETRY_OK")
        self.assertIsNone(refund.reserved_until)
        self.assertEqual(Refund.refunded_total(order), Decimal("300.00"))
        self.assertEqual(client.refund.create.call_count, 2)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")

    def test_the_same_key_with_a_different_amount_is_refused(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "provider was sad"
        )
        first = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "300.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="different-amount",
        )
        self.assertEqual(first.status_code, 409, first.data)

        second = self.client.post(
            self.REFUND_PATH.format(order_id=order.id),
            {"reason": "Damaged in transit", "amount": "200.00"},
            format="json",
            HTTP_IDEMPOTENCY_KEY="different-amount",
        )

        self.assertEqual(second.status_code, 409, second.data)
        self.assertIn("different amount", second.data["error"])
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(Refund.objects.get().status, Refund.Status.FAILED)
        client.refund.create.assert_called_once()


@tag("orders")
class ReservationBalanceTests(RefundTestBase):
    """A PENDING row is a reservation; only PROCESSED money is "refunded"."""

    def _refund(self, order, *, amount, status, reserved_until):
        return Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="reservation fixture",
            kind=Refund.Kind.PARTIAL,
            status=status,
            actor=self.finance,
            reserved_until=reserved_until,
        )

    def test_a_pending_reservation_reduces_the_balance_not_the_refunded_total(self):
        order = self.captured_order()

        self._refund(
            order,
            amount="600.00",
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=5),
        )

        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))
        self.assertEqual(Refund.reserved_total(order), Decimal("600.00"))
        self.assertEqual(order.refundable_remaining, Decimal("300.00"))

    def test_reserved_total_counts_only_pending_rows(self):
        order = self.captured_order()
        future = timezone.now() + timedelta(minutes=5)

        self._refund(
            order,
            amount="100.00",
            status=Refund.Status.PENDING,
            reserved_until=future,
        )
        self._refund(
            order,
            amount="200.00",
            status=Refund.Status.PROCESSED,
            reserved_until=None,
        )
        self._refund(
            order,
            amount="50.00",
            status=Refund.Status.FAILED,
            reserved_until=None,
        )

        self.assertEqual(Refund.reserved_total(order), Decimal("100.00"))
        self.assertEqual(Refund.refunded_total(order), Decimal("200.00"))
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))

    def test_an_expired_pending_reservation_stops_reducing_the_balance(self):
        order = self.captured_order()

        self._refund(
            order,
            amount="600.00",
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() - timedelta(seconds=1),
        )

        self.assertEqual(Refund.reserved_total(order), Decimal("0.00"))
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))
        # Still a row, still forensic: lapsing is not deletion.
        self.assertEqual(Refund.objects.count(), 1)

    def test_a_null_reserved_until_is_held_indefinitely(self):
        order = self.captured_order()

        self._refund(
            order,
            amount="600.00",
            status=Refund.Status.PENDING,
            reserved_until=None,
        )

        self.assertEqual(Refund.reserved_total(order), Decimal("600.00"))
        self.assertEqual(order.refundable_remaining, Decimal("300.00"))

    def test_a_failed_row_does_not_reduce_the_balance(self):
        order = self.captured_order()

        self._refund(
            order,
            amount="600.00",
            status=Refund.Status.FAILED,
            reserved_until=None,
        )

        self.assertEqual(Refund.reserved_total(order), Decimal("0.00"))
        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))


@tag("orders")
class RefundReservationSweepTests(RefundTestBase):
    """The expiry sweep settles lapsed reservations visibly, never silently."""

    def _refund(
        self,
        order,
        *,
        amount="600.00",
        status=Refund.Status.PENDING,
        reserved_until=None,
    ):
        return Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="sweep fixture",
            kind=Refund.Kind.PARTIAL,
            status=status,
            actor=self.finance,
            reserved_until=reserved_until,
        )

    def run_sweep(self, *args):
        out = StringIO()
        call_command("sweep_refund_reservations", *args, stdout=out)
        return out.getvalue()

    def test_an_expired_reservation_is_swept_and_the_balance_restored(self):
        order = self.captured_order()
        row = self._refund(order, reserved_until=timezone.now() - timedelta(seconds=1))

        with self.assertLogs(
            "orders.management.commands.sweep_refund_reservations",
            level="WARNING",
        ) as logs:
            output = self.run_sweep()

        self.assertIn("swept 1 expired refund reservation(s)", output)
        self.assertIn(f"swept refund {row.pk}", output)
        self.assertIn(f"order {order.pk}", output)
        self.assertIn("600.00", output)
        self.assertIn("failure_code=reservation_expired", logs.output[0])
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertEqual(row.failure_code, Refund.FailureCode.RESERVATION_EXPIRED)
        self.assertIsNone(row.reserved_until)
        # Still visible as forensic evidence, never deleted.
        self.assertTrue(Refund.objects.filter(pk=row.pk).exists())
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))

    def test_a_non_expired_reservation_is_untouched(self):
        order = self.captured_order()
        future = timezone.now() + timedelta(minutes=5)
        row = self._refund(order, reserved_until=future)

        output = self.run_sweep()

        self.assertIn("swept 0 expired refund reservation(s)", output)
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.PENDING)
        self.assertIsNone(row.failure_code)
        self.assertEqual(row.reserved_until, future)
        self.assertEqual(order.refundable_remaining, Decimal("300.00"))

    def test_a_null_expiry_is_held_indefinitely_and_never_swept(self):
        order = self.captured_order()
        row = self._refund(order, reserved_until=None)

        output = self.run_sweep()

        self.assertIn("swept 0 expired refund reservation(s)", output)
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.PENDING)
        self.assertIsNone(row.failure_code)
        self.assertIsNone(row.reserved_until)
        self.assertEqual(order.refundable_remaining, Decimal("300.00"))

    def test_dry_run_reports_the_candidate_and_changes_nothing(self):
        order = self.captured_order()
        row = self._refund(order, reserved_until=timezone.now() - timedelta(seconds=1))

        output = self.run_sweep("--dry-run")

        self.assertIn(f"would sweep refund {row.pk}", output)
        self.assertIn("swept 0 expired refund reservation(s)", output)
        self.assertIn("1 would be swept", output)
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.PENDING)
        self.assertIsNone(row.failure_code)
        self.assertIsNotNone(row.reserved_until)
        # An expired reservation already stopped reducing the balance; the
        # dry run only reports it, the row and the balance are unchanged.
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))

    def test_the_sweep_is_idempotent(self):
        order = self.captured_order()
        row = self._refund(order, reserved_until=timezone.now() - timedelta(seconds=1))

        first = self.run_sweep()
        second = self.run_sweep()

        self.assertIn("swept 1 expired refund reservation(s)", first)
        self.assertIn("swept 0 expired refund reservation(s)", second)
        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.FAILED)
        self.assertEqual(row.failure_code, Refund.FailureCode.RESERVATION_EXPIRED)
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))


@tag("orders")
class SettlementSavepointTests(RefundTestBase):
    """SQL failures in settle-path guards must never undo a settlement.

    PostgreSQL aborts the whole transaction on a SQL error, so every guard on
    the success and FAILED paths runs under an inner ``transaction.atomic()``
    SAVEPOINT. These pins hold that contract on every engine.
    """

    INVALID_SQL = "SELECT 1 FROM this_table_definitely_does_not_exist"

    def failing_sql(self):
        with connection.cursor() as cursor:
            cursor.execute(self.INVALID_SQL)

    def writer_request(self):
        request = RequestFactory().post("/api/v1/admin/orders/1/refund/")
        request.user = self.finance
        return request

    def test_sql_failure_in_on_settled_does_not_roll_back_settlement(self):
        order = self.captured_order()
        client = self.gateway()

        def boom(_receipt):
            self.failing_sql()

        receipt = issue_refund(
            self.writer_request(),
            order_id=order.id,
            reason="Damaged in transit",
            idempotency_key="savepoint-settle-hook",
            on_settled=boom,
        )

        # The hook's SQL error was contained; the provider's money move and
        # the PROCESSED row survive it.
        self.assertFalse(receipt.replayed)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertIsNone(refund.reserved_until)
        self.assertEqual(refund.gateway_refund_id, "rfnd_TEST1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertIsNotNone(order.refunded_at)
        client.refund.create.assert_called_once()

    def test_sql_failure_in_success_audit_does_not_roll_back_settlement(self):
        order = self.captured_order()
        client = self.gateway()

        def bad_audit(*_args, **_kwargs):
            self.failing_sql()

        with mock.patch.object(refund_audit, "log_api_action", bad_audit):
            receipt = issue_refund(
                self.writer_request(),
                order_id=order.id,
                reason="Damaged in transit",
                idempotency_key="savepoint-success-audit",
            )

        # The audit insert died with its savepoint; the settlement did not.
        self.assertFalse(receipt.replayed)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertIsNone(refund.reserved_until)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertFalse(
            LogEntry.objects.filter(
                content_type=ContentType.objects.get_for_model(Refund)
            ).exists()
        )
        client.refund.create.assert_called_once()

    def test_sql_failure_in_failed_flip_audit_keeps_failed_row(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError("boom")

        def bad_audit(*_args, **_kwargs):
            self.failing_sql()

        with mock.patch.object(refund_audit, "log_api_action", bad_audit):
            with self.assertRaises(RefundGatewayError):
                issue_refund(
                    self.writer_request(),
                    order_id=order.id,
                    amount="300.00",
                    reason="Damaged in transit",
                    idempotency_key="savepoint-failed-audit",
                )

        # The audit failure did not turn the FAILED flip back into a live
        # reservation, and it did not touch the payment dimension.
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertIsNone(refund.reserved_until)
        self.assertIsNone(refund.gateway_refund_id)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))
        client.refund.create.assert_called_once()


@tag("orders")
class RefundRaceTests(RefundTestBase):
    def test_two_full_refunds_cannot_both_succeed(self):
        order = self.captured_order()
        client = self.gateway()

        first = self.refund(order)
        second = self.refund(order)

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 409, second.data)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(Refund.refunded_total(order), Decimal("900.00"))
        client.refund.create.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_two_partials_that_would_exceed_the_order_cannot_both_succeed(self):
        order = self.captured_order()
        client = self.gateway()

        first = self.refund(order, amount="600.00")
        second = self.refund(order, amount="600.00")

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 409, second.data)
        self.assertEqual(Refund.refunded_total(order), Decimal("600.00"))
        client.refund.create.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("300.00"))


@tag("orders")
class RefundPermissionTests(RefundTestBase):
    def test_a_support_agent_cannot_refund(self):
        support = self.user_with_role("supp", ROLE_SUPPORT)
        order = self.captured_order()
        client = self.gateway()
        self.client.force_authenticate(support)

        res = self.refund(order)

        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual(res.data["code"], "permission_denied")
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_a_customer_cannot_refund_their_own_order(self):
        order = self.captured_order()
        client = self.gateway()
        self.client.force_authenticate(self.buyer)

        res = self.refund(order)

        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_an_anonymous_caller_gets_the_uniform_403(self):
        order = self.captured_order()
        client = self.gateway()
        self.client.force_authenticate(None)

        res = self.refund(order)

        self.assertEqual(res.status_code, 403, res.data)
        self.assertEqual(res.data["code"], "permission_denied")
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_the_finance_role_is_the_authorized_writer(self):
        order = self.captured_order()
        self.gateway()

        res = self.refund(order)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Refund.objects.get().actor_id, self.finance.pk)


@tag("orders")
class RefundAdminSurfaceTests(RefundTestBase):
    def test_finance_sees_the_refund_changelist(self):
        self.client.force_login(self.finance)

        res = self.client.get("/admin/orders/refund/")

        self.assertEqual(res.status_code, 200)

    def test_support_gets_403_on_the_refund_changelist(self):
        support = self.user_with_role("supp", ROLE_SUPPORT, staff=True)

        self.client.force_login(support)

        self.assertEqual(self.client.get("/admin/orders/refund/").status_code, 403)

    def test_the_admin_surface_refuses_to_write_a_refund(self):
        # Refunds are issued by the API seam, the only writer that calls the gateway; a hand-written
        # admin row would be money movement with no payment behind it.
        self.client.force_login(self.finance)

        self.assertEqual(self.client.get("/admin/orders/refund/add/").status_code, 403)

    def test_the_change_view_is_a_read_and_a_posted_save_is_refused(self):
        order = self.captured_order()
        self.gateway()
        self.refund(order)
        refund = Refund.objects.get()
        self.client.force_login(self.finance)

        page = self.client.get(f"/admin/orders/refund/{refund.id}/change/")
        self.assertEqual(page.status_code, 200)

        denied = self.client.post(
            f"/admin/orders/refund/{refund.id}/change/",
            {
                "order": order.id,
                "amount": "1.00",
                "reason": "rewritten by hand",
                "kind": Refund.Kind.FULL,
                "status": Refund.Status.PROCESSED,
                "gateway_refund_id": "rfnd_FAKED",
                "actor": self.finance.id,
                "_save": "Save",
            },
        )
        self.assertEqual(denied.status_code, 403)
        refund.refresh_from_db()
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(refund.reason, "Damaged in transit")


@tag("orders")
class PartiallyRefundedShipmentTests(RefundTestBase):
    """A partially-refunded order stays shippable: the shipped precondition admits captured and partially_refunded payment, so a refund cannot strand a paid order."""

    FULFIL_PATH = "/api/v1/admin/orders/{order_id}/fulfill/"

    def partially_refunded_order(self):
        order = self.captured_order()
        product = self.make_product(name="Rose Aurum", price="900.00")
        self.with_items(order, product=product)
        # Sold shape (#158): a captured+bound+paid_at row with no SALE
        # movement and no CONVERTED hold is a HELD capture and must not
        # ship; a genuinely sold order carries the sale evidence its
        # capture writer left behind.
        from products.models import StockMovement, StockReservation

        StockReservation.objects.create(
            product=product,
            order=order,
            quantity=1,
            status=StockReservation.Status.CONVERTED,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        StockMovement.objects.create(
            product=product,
            order=order,
            delta=-1,
            reason=StockMovement.Reason.SALE,
            stock_after=product.stock - 1,
            note=f"Order #{order.pk}",
        )
        self.gateway()
        self.refund(order, amount="100.00")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        return order

    def _support_client(self, username="supp"):
        client = self.fresh_client()
        client.force_authenticate(self.user_with_role(username, ROLE_SUPPORT))
        return client

    def _run_admin_action(self, action, orders):
        User.objects.create_superuser(
            "refundboss", "refundboss@example.com", "S3cure-Passphrase!"
        )
        admin_client = self.fresh_client()
        self.assertTrue(
            admin_client.login(username="refundboss", password="S3cure-Passphrase!")
        )
        return admin_client.post(
            "/admin/orders/order/",
            {
                "action": action,
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=True,
        )

    def test_a_partially_refunded_order_ships_through_the_fulfil_seam(self):
        order = self.partially_refunded_order()

        res = self._support_client().post(
            self.FULFIL_PATH.format(order_id=order.id), {}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.fulfilment_status, "fulfilled")
        self.assertEqual(Refund.refunded_total(order), Decimal("100.00"))
        self.assertEqual(order.refundable_remaining, Decimal("800.00"))

    def test_a_partially_refunded_order_ships_through_the_admin_bulk_action(self):
        order = self.partially_refunded_order()

        res = self._run_admin_action("mark_shipped", [order])

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")

    def test_payment_states_that_are_not_captured_money_still_cannot_ship(self):
        for payment_status in ("pending", "failed"):
            with self.subTest(payment_status=payment_status):
                order = self.captured_order(
                    payment_id=f"pay_{payment_status}",
                    payment_status=payment_status,
                )
                self.with_items(order)

                res = self._support_client(f"supp-{payment_status}").post(
                    self.FULFIL_PATH.format(order_id=order.id), {}, format="json"
                )

                self.assertEqual(res.status_code, 409, res.data)
                order.refresh_from_db()
                self.assertEqual(order.status, "confirmed")


@tag("orders")
class RefundAdminActionTests(RefundTestBase):
    CHANGELIST = "/admin/orders/order/"
    REFUND_PAGE = "/admin/orders/order/{order_id}/issue-refund/"

    def admin_post(self, order, data, user=None, action_id=None):
        self.client.force_login(user or self.finance)
        data = {"action_id": action_id or uuid.uuid4().hex, **data}
        return self.client.post(
            self.REFUND_PAGE.format(order_id=order.id), data, follow=True
        )

    def run_action(self, user, orders, follow=False):
        self.client.force_login(user)
        return self.client.post(
            self.CHANGELIST,
            {
                "action": "issue_refund",
                "_selected_action": [str(order.id) for order in orders],
                "select_across": "0",
            },
            follow=follow,
        )

    def test_the_action_is_visible_to_a_finance_operator(self):
        # A row is needed: Django hides the action bar on an empty changelist.
        self.captured_order()
        self.client.force_login(self.finance)

        res = self.client.get(self.CHANGELIST)

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Issue a refund for the selected order")

    def test_the_action_routes_the_selected_order_to_the_input_page(self):
        order = self.captured_order()

        res = self.run_action(self.finance, [order])

        self.assertEqual(res.status_code, 302)
        self.assertTrue(
            res.headers["Location"].endswith(
                self.REFUND_PAGE.format(order_id=order.id)
            ),
            res.headers["Location"],
        )

    def test_the_input_page_renders_the_balance_and_both_fields(self):
        order = self.captured_order()
        self.client.force_login(self.finance)

        page = self.client.get(self.REFUND_PAGE.format(order_id=order.id))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Refundable balance")
        self.assertContains(page, "900.00")
        self.assertContains(page, 'name="amount"')
        self.assertContains(page, 'name="reason"')
        # The action identity is required on POST and rides the form as a
        # hidden field, so the existing per-field template needs no edit.
        self.assertContains(page, 'name="action_id"')
        self.assertContains(page, 'type="hidden"')
        self.assertRegex(
            page.content.decode(),
            r'name="action_id"[^>]*value="[0-9a-f]{32}"',
        )

    def test_a_finance_operator_issues_a_full_refund_with_a_blank_amount(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.admin_post(order, {"reason": "Damaged in transit"})

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Refund #")
        self.assertContains(res, "900.00")
        refund = Refund.objects.get()
        self.assertEqual(refund.amount, Decimal("900.00"))
        self.assertEqual(refund.kind, Refund.Kind.FULL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.actor_id, self.finance.pk)
        self.assertEqual(refund.gateway_refund_id, "rfnd_TEST1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))
        self.assertIsNotNone(order.refunded_at)
        client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_CAPTURED1",
                "amount": 90000,
                "notes": {
                    "refund_attempt": f"refund-{refund.pk}-order-{refund.order_id}"
                },
            },
            headers={
                "X-Refund-Idempotency": f"refund-{refund.pk}-order-{refund.order_id}"
            },
            timeout=10,
        )

    def test_a_post_without_an_action_id_is_a_form_error_and_issues_nothing(self):
        order = self.captured_order()
        client = self.gateway()
        self.client.force_login(self.finance)

        res = self.client.post(
            self.REFUND_PAGE.format(order_id=order.id),
            {"amount": "100.00", "reason": "No action identity"},
        )

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "This field is required.")
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_the_same_action_id_replays_instead_of_paying_twice(self):
        order = self.captured_order()
        client = self.gateway()
        action_id = uuid.uuid4().hex

        first = self.admin_post(
            order,
            {"amount": "300.00", "reason": "Damaged in transit"},
            action_id=action_id,
        )
        second = self.admin_post(
            order,
            {"amount": "300.00", "reason": "Damaged in transit"},
            action_id=action_id,
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.idempotency_key, f"admin-refund-{action_id}")
        client.refund.create.assert_called_once()

    def test_an_edited_form_under_a_spent_action_id_is_refused(self):
        order = self.captured_order()
        client = self.gateway()
        action_id = uuid.uuid4().hex
        self.admin_post(
            order, {"amount": "300.00", "reason": "Damaged"}, action_id=action_id
        )

        edited = self.admin_post(
            order, {"amount": "400.00", "reason": "Damaged"}, action_id=action_id
        )

        self.assertContains(edited, "used with a different amount")
        self.assertNotContains(edited, "issued for order")
        client.refund.create.assert_called_once()
        self.assertEqual(Refund.refunded_total(order), Decimal("300.00"))

    def test_the_admin_refund_is_audited_against_the_refund(self):
        order = self.captured_order()
        self.gateway()

        self.admin_post(order, {"amount": "300.00", "reason": "Goodwill"})

        entry = LogEntry.objects.get(
            content_type=ContentType.objects.get_for_model(Refund)
        )
        self.assertEqual(entry.user_id, self.finance.pk)
        self.assertEqual(entry.action_flag, ADDITION)
        self.assertIn(f"order #{order.id}", entry.change_message)
        self.assertIn("300.00", entry.change_message)
        self.assertIn("via admin", entry.change_message)

    def test_a_partial_refund_leaves_the_rest_refundable(self):
        order = self.captured_order()
        self.gateway()

        res = self.admin_post(
            order, {"amount": "300.00", "reason": "One item returned"}
        )

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "300.00")
        refund = Refund.objects.get()
        self.assertEqual(refund.kind, Refund.Kind.PARTIAL)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))

    def test_a_superuser_sees_the_action_and_can_issue_a_refund(self):
        root = User.objects.create_superuser(
            "refundroot", "refundroot@example.com", "S3cure-Passphrase!"
        )
        order = self.captured_order()
        self.gateway()
        self.client.force_login(root)

        grid = self.client.get(self.CHANGELIST)
        self.assertContains(grid, "Issue a refund for the selected order")

        res = self.admin_post(order, {"reason": "Superuser correction"}, user=root)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Refund.objects.get().actor_id, root.pk)

    def test_support_gets_no_action_and_cannot_reach_the_input_page(self):
        support = self.user_with_role("supp-refund", ROLE_SUPPORT, staff=True)
        order = self.captured_order()
        client = self.gateway()

        grid = self.run_action(support, [order], follow=True)
        self.assertEqual(grid.status_code, 200)
        self.assertNotContains(grid, "Issue a refund for the selected order")

        page = self.client.get(self.REFUND_PAGE.format(order_id=order.id))
        posted = self.client.post(
            self.REFUND_PAGE.format(order_id=order.id),
            {"reason": "Support should not move money"},
        )
        self.assertEqual(page.status_code, 403)
        self.assertEqual(posted.status_code, 403)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_a_blank_reason_is_refused_as_an_admin_error(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.admin_post(order, {"amount": "100.00", "reason": ""})

        self.assertContains(res, "A refund reason is required")
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)

    def test_an_over_refund_is_refused_as_an_admin_error(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.admin_post(order, {"amount": "900.01", "reason": "Too much"})

        self.assertContains(
            res, "Refund of 900.01 exceeds the refundable balance of 900.00"
        )
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_a_gateway_failure_leaves_a_failed_refund_row(self):
        order = self.captured_order()
        client = self.gateway()
        client.refund.create.side_effect = razorpay.errors.BadRequestError(
            "provider internals"
        )

        res = self.admin_post(order, {"amount": "300.00", "reason": "Damaged"})

        self.assertContains(res, "The payment gateway could not complete this refund")
        self.assertNotContains(res, "provider internals")
        # The attempt is durable: the reservation was released, the payment
        # dimension did not move, and the row records what happened.
        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertIsNone(refund.reserved_until)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("900.00"))

    def test_a_non_numeric_amount_is_a_form_error_not_a_refund(self):
        order = self.captured_order()
        client = self.gateway()

        res = self.admin_post(order, {"amount": "ten", "reason": "Damaged"})

        self.assertEqual(res.status_code, 200)
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_selecting_several_orders_refuses_to_issue_anything(self):
        first = self.captured_order(payment_id="pay_CAPTURED1")
        second = self.captured_order(payment_id="pay_CAPTURED2")
        client = self.gateway()

        res = self.run_action(self.finance, [first, second], follow=True)

        self.assertContains(res, "Select exactly one order to refund")
        self.assertEqual(Refund.objects.count(), 0)
        client.refund.create.assert_not_called()

    def test_an_unknown_order_is_a_404_on_the_input_page(self):
        self.client.force_login(self.finance)

        res = self.client.get(self.REFUND_PAGE.format(order_id=999999))

        self.assertEqual(res.status_code, 404)

    def test_the_existing_keyed_retry_still_calls_the_gateway_once(self):
        order = self.captured_order()
        client = self.gateway(prefix="rfnd_RETRY")
        headers = {"HTTP_IDEMPOTENCY_KEY": "admin-refactor-key"}

        for _ in range(2):
            res = self.client.post(
                self.REFUND_PATH.format(order_id=order.id),
                {"reason": "Damaged in transit", "amount": "300.00"},
                format="json",
                **headers,
            )
            self.assertIn(res.status_code, (200, 201), res.data)

        self.assertEqual(Refund.objects.count(), 1)
        client.refund.create.assert_called_once()

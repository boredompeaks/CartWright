"""P1 provider-adapter conformance kit + P5 boot checks.

Two halves, deliberately independent:

* Core-side validation is proven against a minimal in-test fake adapter, so
  the binding rules (int-only amount, captured-only, id/currency binding)
  are shown to live in the core, not in RazorpayAdapter's translation.
* RazorpayAdapter is proven against a fake SDK (``razorpay.Client``
  patched), including the contract the refund seam was wrong about:
  Razorpay dedupes refunds on the ``X-Refund-Idempotency`` header
  (docs/changes.md NEW-P0-1a), pinned here off the real SDK's wire call
  against a stubbed session — the fake gateway.

The boot-check half pins that a bogus or non-conforming
``PAYMENT_PROVIDER_ADAPTER`` fails the system check (orders.E001/E002).
"""

import hashlib
import hmac
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError
from unittest import mock

import razorpay
import requests
from django.conf import settings
from django.core.checks import run_checks
from django.core.checks.registry import registry
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.test import SimpleTestCase, TestCase, override_settings, tag

from common.testing import TEST_RAZORPAY_KEY_ID, TEST_RAZORPAY_KEY_SECRET, refund_answer
from orders import checks as orders_checks
from orders import provider, webhooks
from orders.provider import (
    PaymentRecord,
    ProviderAdapter,
    ProviderMismatch,
    ProviderPaymentNotFound,
    ProviderRefundNotFound,
    ProviderRefundRefused,
    ProviderSignatureRejected,
    ProviderUnavailable,
    RazorpayAdapter,
    RefundRecord,
    confirm_payment,
    get_provider_adapter,
    list_payments_for_order,
    list_refunds_for_payment,
    validate_payment,
)
from orders.tests import OrderTestBase

EXPECTATIONS = {
    "claimed_payment_id": "pay_TEST1",
    "expected_order_id": "order_TEST1",
    "expected_minor_units": 1000,
    "expected_currency": "INR",
}


def _record(**overrides):
    fields = {
        "id": "pay_TEST1",
        "gateway_order_id": "order_TEST1",
        "amount_minor": 1000,
        "currency": "INR",
        "status": "captured",
        "raw": {"id": "pay_TEST1"},
    }
    fields.update(overrides)
    return PaymentRecord(**fields)


class FakeAdapter:
    """A minimal conforming adapter: returns one canned record, records calls."""

    record = None
    calls = []

    def verify_payment_signature(self, payload):
        type(self).calls.append(("verify_payment_signature", payload))

    def fetch_payment_record(self, payment_id):
        type(self).calls.append(("fetch_payment_record", payment_id))
        return type(self).record

    def create_order_intent(self, amount_minor, currency, receipt):
        type(self).calls.append(
            ("create_order_intent", amount_minor, currency, receipt)
        )
        return "order_FAKE1"

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        type(self).calls.append(
            ("create_refund", payment_id, amount_minor, idempotency_key)
        )
        return refund_answer("rfnd_FAKE1")

    def fetch_refund(self, payment_id, refund_id):
        type(self).calls.append(("fetch_refund", payment_id, refund_id))
        return type(self).record

    def verify_webhook_signature(self, raw_body, signature):
        type(self).calls.append(("verify_webhook_signature", raw_body, signature))
        return signature == "good-sig"


class UninstantiableAdapter:
    """Conforming shape, but construction itself fails."""

    def __init__(self):
        raise RuntimeError("cannot build")

    def verify_payment_signature(self, payload):
        pass

    def fetch_payment_record(self, payment_id):
        return _record()

    def create_order_intent(self, amount_minor, currency, receipt):
        return "order_FAKE1"

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        return refund_answer("rfnd_FAKE1")

    def fetch_refund(self, payment_id, refund_id):
        return _record()

    def verify_webhook_signature(self, raw_body, signature):
        return True


class TwoMethodMissingAdapter:
    """Non-conforming: create_order_intent and create_refund are missing."""

    def verify_payment_signature(self, payload):
        pass

    def fetch_payment_record(self, payment_id):
        return _record()

    def fetch_refund(self, payment_id, refund_id):
        return _record()

    def verify_webhook_signature(self, raw_body, signature):
        return True


class PartialAdapter:
    """Non-conforming: create_refund is missing entirely."""

    def verify_payment_signature(self, payload):
        pass

    def fetch_payment_record(self, payment_id):
        return _record()

    def create_order_intent(self, amount_minor, currency, receipt):
        return "order_FAKE1"

    def fetch_refund(self, payment_id, refund_id):
        return _record()

    def verify_webhook_signature(self, raw_body, signature):
        return True


@tag("orders")
class AdapterResolutionTests(SimpleTestCase):
    def test_the_default_setting_names_the_razorpay_adapter(self):
        self.assertEqual(
            settings.PAYMENT_PROVIDER_ADAPTER, "orders.provider.RazorpayAdapter"
        )

    def test_the_default_adapter_is_the_razorpay_adapter_and_is_cached(self):
        adapter = get_provider_adapter()
        self.assertIsInstance(adapter, RazorpayAdapter)
        self.assertIs(adapter, get_provider_adapter())

    def test_the_adapter_surface_is_exactly_the_six_methods(self):
        self.assertEqual(
            provider.PROVIDER_ADAPTER_METHODS,
            (
                "verify_payment_signature",
                "fetch_payment_record",
                "create_order_intent",
                "create_refund",
                "fetch_refund",
                "verify_webhook_signature",
            ),
        )
        self.assertIsInstance(RazorpayAdapter(), ProviderAdapter)
        self.assertIsInstance(FakeAdapter(), ProviderAdapter)
        self.assertNotIsInstance(PartialAdapter(), ProviderAdapter)

    def test_an_override_resolves_its_own_adapter_by_path(self):
        with override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.FakeAdapter"):
            adapter = get_provider_adapter()
            self.assertIsInstance(adapter, FakeAdapter)
            self.assertIs(adapter, get_provider_adapter())
        # Leaving the override returns the (separately cached) default, not
        # the fake the cache last served.
        self.assertIsInstance(get_provider_adapter(), RazorpayAdapter)

    def test_a_bogus_path_raises_at_resolution_not_at_settings_import(self):
        with override_settings(
            PAYMENT_PROVIDER_ADAPTER="orders.provider.NoSuchAdapter"
        ):
            with self.assertRaises(ImportError):
                get_provider_adapter()


@tag("orders")
class CoreValidationAgainstFakeAdapterTests(SimpleTestCase):
    """The core binds records; no Razorpay type is involved anywhere here."""

    def setUp(self):
        FakeAdapter.calls = []
        FakeAdapter.record = _record()
        self.adapter = FakeAdapter()

    def _confirm(self, **expectations):
        merged = {**EXPECTATIONS, **expectations}
        return confirm_payment(self.adapter, "pay_TEST1", **merged)

    def test_a_bound_record_passes_and_is_returned(self):
        result = self._confirm()
        self.assertIs(result, FakeAdapter.record)
        self.assertEqual(FakeAdapter.calls, [("fetch_payment_record", "pay_TEST1")])

    def test_the_record_is_frozen(self):
        with self.assertRaises(FrozenInstanceError):
            _record().status = "authorized"

    def test_a_mismatch_carries_its_reason_as_its_message_and_not_terminal(self):
        mismatch = ProviderMismatch("amount_mismatch")
        self.assertEqual(str(mismatch), "amount_mismatch")
        self.assertEqual(mismatch.reason, "amount_mismatch")
        self.assertFalse(mismatch.terminal)

    def test_a_float_amount_is_refused_never_rounded(self):
        FakeAdapter.record = _record(amount_minor=1000.0)
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm()
        self.assertEqual(caught.exception.reason, "amount_mismatch")
        self.assertFalse(caught.exception.terminal)

    def test_a_string_amount_is_refused(self):
        FakeAdapter.record = _record(amount_minor="1000")
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm()
        self.assertEqual(caught.exception.reason, "amount_mismatch")

    def test_a_bool_amount_is_refused_even_when_it_equals_the_expectation(self):
        # True == 1 in Python: only the explicit bool check refuses this.
        FakeAdapter.record = _record(amount_minor=True)
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm(expected_minor_units=1)
        self.assertEqual(caught.exception.reason, "amount_mismatch")

    def test_a_missing_expectation_refuses_any_amount(self):
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm(expected_minor_units=None)
        self.assertEqual(caught.exception.reason, "amount_mismatch")

    def test_wrong_currency_and_non_string_currency_are_refused(self):
        for currency in ("USD", None, 123):
            with self.subTest(currency=currency):
                FakeAdapter.record = _record(currency=currency)
                with self.assertRaises(ProviderMismatch) as caught:
                    self._confirm()
                self.assertEqual(caught.exception.reason, "currency_mismatch")

    def test_currency_compare_is_case_insensitive_on_both_sides(self):
        FakeAdapter.record = _record(currency="inr")
        self.assertIs(self._confirm(), FakeAdapter.record)

    def test_a_missing_expected_currency_refuses(self):
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm(expected_currency=None)
        self.assertEqual(caught.exception.reason, "currency_mismatch")

    def test_a_blank_expected_currency_falls_back_to_empty_not_to_the_record(self):
        # The fallback for a blank expectation is "", so no present currency
        # can match it — including one that happens to read "XXXX".
        for blank in (None, ""):
            with self.subTest(blank=blank):
                FakeAdapter.record = _record(currency="XXXX")
                with self.assertRaises(ProviderMismatch) as caught:
                    self._confirm(expected_currency=blank)
                self.assertEqual(caught.exception.reason, "currency_mismatch")

    def test_non_captured_statuses_are_refused_with_their_terminal_flag(self):
        cases = [
            ("authorized", False),
            ("created", False),
            ("failed", True),
            ("refunded", True),
            ("partially_refunded", True),
            (None, False),
        ]
        for status_value, terminal in cases:
            with self.subTest(status=status_value):
                FakeAdapter.record = _record(status=status_value)
                with self.assertRaises(ProviderMismatch) as caught:
                    self._confirm()
                self.assertEqual(caught.exception.reason, "status_not_captured")
                self.assertEqual(caught.exception.terminal, terminal)

    def test_id_mismatches_are_refused_in_binding_order(self):
        FakeAdapter.record = _record(id="pay_OTHER", amount_minor=1)
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm()
        self.assertEqual(caught.exception.reason, "payment_id_mismatch")

        FakeAdapter.record = _record(gateway_order_id="order_OTHER")
        with self.assertRaises(ProviderMismatch) as caught:
            self._confirm()
        self.assertEqual(caught.exception.reason, "order_id_mismatch")

    def test_a_raw_dict_is_translated_verbatim_and_still_bound(self):
        raw = {
            "id": "pay_TEST1",
            "order_id": "order_TEST1",
            "amount": 1000.0,
            "currency": "INR",
            "status": "captured",
        }
        with self.assertRaises(ProviderMismatch) as caught:
            validate_payment(raw, **EXPECTATIONS)
        self.assertEqual(caught.exception.reason, "amount_mismatch")

        raw["amount"] = 1000
        record = validate_payment(raw, **EXPECTATIONS)
        self.assertIsInstance(record, PaymentRecord)
        self.assertIs(record.raw, raw)
        self.assertEqual(record.amount_minor, 1000)


@tag("orders")
class RazorpayAdapterFakeSdkTests(SimpleTestCase):
    def setUp(self):
        patcher = mock.patch.object(razorpay, "Client")
        self.client_cls = patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.client_cls.return_value
        self.adapter = RazorpayAdapter()

    def test_the_client_is_built_with_keyword_auth_from_settings(self):
        # Composed from the suite's dummy credentials (the secret scan must
        # never see a new key-shaped literal), distinct from the ambient ones.
        auth = (
            f"adapter-{TEST_RAZORPAY_KEY_ID}",
            f"adapter-{TEST_RAZORPAY_KEY_SECRET}",
        )
        with override_settings(RAZORPAY_KEY_ID=auth[0], RAZORPAY_KEY_SECRET=auth[1]):
            self.client.order.create.return_value = {"id": "order_SDK1"}
            result = self.adapter.create_order_intent(500, "INR", "order_9")
        self.client_cls.assert_called_once_with(auth=auth)
        self.assertEqual(self.client_cls.call_args.args, ())
        self.assertEqual(result, "order_SDK1")
        self.client.order.create.assert_called_once_with(
            {"amount": 500, "currency": "INR", "receipt": "order_9"},
            timeout=settings.RAZORPAY_TIMEOUT,
        )

    def test_create_order_intent_propagates_a_missing_id_like_the_sdk_call_did(self):
        self.client.order.create.return_value = {"status": "created"}
        with self.assertRaises(KeyError):
            self.adapter.create_order_intent(500, "INR", "order_9")

    def test_verify_payment_signature_passes_the_payload_verbatim(self):
        payload = {
            "razorpay_order_id": "order_1",
            "razorpay_payment_id": "pay_1",
            "razorpay_signature": "sig",
        }
        self.assertIsNone(self.adapter.verify_payment_signature(payload))
        self.client.utility.verify_payment_signature.assert_called_once_with(payload)

    def test_a_bad_signature_becomes_the_core_rejection(self):
        self.client.utility.verify_payment_signature.side_effect = (
            razorpay.errors.SignatureVerificationError("bad sig")
        )
        with self.assertRaises(ProviderSignatureRejected) as caught:
            self.adapter.verify_payment_signature({})
        self.assertIn("bad sig", str(caught.exception))
        self.assertNotIsInstance(
            caught.exception, razorpay.errors.SignatureVerificationError
        )

    def test_other_signature_failures_are_not_translated(self):
        self.client.utility.verify_payment_signature.side_effect = (
            razorpay.errors.ServerError("down")
        )
        with self.assertRaises(razorpay.errors.ServerError):
            self.adapter.verify_payment_signature({})

    def test_fetch_translates_the_raw_object_without_coercing_it(self):
        raw = {
            "id": "pay_1",
            "order_id": "order_1",
            "amount": "1000",
            "currency": "INR",
            "status": "captured",
            "extra": {"kept": True},
        }
        self.client.payment.fetch.return_value = raw
        with override_settings(RAZORPAY_TIMEOUT=7):
            record = self.adapter.fetch_payment_record("pay_1")
        self.client.payment.fetch.assert_called_once_with("pay_1", timeout=7)
        self.assertEqual(record.id, "pay_1")
        self.assertEqual(record.gateway_order_id, "order_1")
        # The string amount rides through verbatim: coercion here would hide
        # the malformed claim validate_payment exists to refuse.
        self.assertEqual(record.amount_minor, "1000")
        self.assertIs(record.raw, raw)
        with self.assertRaises(ProviderMismatch) as caught:
            validate_payment(
                record,
                claimed_payment_id="pay_1",
                expected_order_id="order_1",
                expected_minor_units=1000,
                expected_currency="INR",
            )
        self.assertEqual(caught.exception.reason, "amount_mismatch")

    def test_fetch_not_found_and_unavailable_keep_the_core_taxonomy(self):
        self.client.payment.fetch.side_effect = razorpay.errors.BadRequestError("no")
        with self.assertRaises(ProviderPaymentNotFound):
            self.adapter.fetch_payment_record("pay_gone")

        self.client.payment.fetch.side_effect = razorpay.errors.ServerError("boom")
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.fetch_payment_record("pay_1")
        self.assertEqual(str(caught.exception), "ServerError: boom")

    def test_fetch_a_non_object_answer_is_unavailable(self):
        self.client.payment.fetch.side_effect = None
        self.client.payment.fetch.return_value = ["not", "a", "payment"]
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.fetch_payment_record("pay_1")
        self.assertEqual(str(caught.exception), "non-object payment response for pay_1")

    def test_create_refund_sends_the_razorpay_idempotency_header(self):
        self.client.refund.create.return_value = {"id": "rfnd_1", "status": "processed"}
        with override_settings(RAZORPAY_TIMEOUT=7):
            result = self.adapter.create_refund("pay_1", 1000, "refund-1-order-1")
        self.assertEqual(result.id, "rfnd_1")
        self.client.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_1",
                "amount": 1000,
                # The same key rides the body as a note, so reconciliation can
                # attribute the provider refund to its attempt.
                "notes": {"refund_attempt": "refund-1-order-1"},
            },
            headers={"X-Refund-Idempotency": "refund-1-order-1"},
            timeout=7,
        )
        headers = self.client.refund.create.call_args.kwargs["headers"]
        self.assertNotIn("Idempotency-Key", headers)

    def test_create_refund_refusal_and_ambiguity_keep_their_shapes(self):
        self.client.refund.create.side_effect = razorpay.errors.BadRequestError("no")
        with self.assertRaises(ProviderRefundRefused) as caught:
            self.adapter.create_refund("pay_1", 1000, "k-1234567890")
        self.assertEqual(str(caught.exception), "BadRequestError: no")

        self.client.refund.create.side_effect = razorpay.errors.GatewayError("down")
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.create_refund("pay_1", 1000, "k-1234567890")
        self.assertEqual(str(caught.exception), "GatewayError: down")

    def test_the_refund_record_is_frozen(self):
        record = RefundRecord(
            id="rfnd_1",
            payment_id="pay_1",
            amount_minor=1000,
            currency="INR",
            status="processed",
            raw={},
        )
        with self.assertRaises(FrozenInstanceError):
            record.status = "pending"

    def test_fetch_refund_translates_the_raw_object_verbatim(self):
        raw = {
            "id": "rfnd_1",
            "payment_id": "pay_1",
            "amount": 1000,
            "currency": "INR",
            "status": "processed",
        }
        self.client.refund.fetch.return_value = raw
        with override_settings(RAZORPAY_TIMEOUT=7):
            record = self.adapter.fetch_refund("pay_1", "rfnd_1")
        self.client.refund.fetch.assert_called_once_with("rfnd_1", timeout=7)
        self.assertEqual(record.id, "rfnd_1")
        self.assertEqual(record.payment_id, "pay_1")
        self.assertEqual(record.amount_minor, 1000)
        self.assertEqual(record.currency, "INR")
        self.assertEqual(record.status, "processed")
        self.assertIs(record.raw, raw)

    def test_fetch_refund_taxonomy_not_found_unavailable_and_no_id(self):
        self.client.refund.fetch.side_effect = razorpay.errors.BadRequestError("no")
        with self.assertRaises(ProviderRefundNotFound):
            self.adapter.fetch_refund("pay_1", "rfnd_gone")

        self.client.refund.fetch.side_effect = razorpay.errors.ServerError("boom")
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.fetch_refund("pay_1", "rfnd_1")
        self.assertEqual(str(caught.exception), "ServerError: boom")

        self.client.refund.fetch.side_effect = None
        self.client.refund.fetch.return_value = ["not", "a", "refund"]
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.fetch_refund("pay_1", "rfnd_1")
        self.assertEqual(str(caught.exception), "non-object refund response for rfnd_1")

        # No id recorded is NotFound verbatim (nothing to find); the SDK is
        # not asked about an id that does not exist.
        self.client.refund.fetch.reset_mock()
        for refund_id in (None, ""):
            with self.subTest(refund_id=refund_id):
                with self.assertRaises(ProviderRefundNotFound):
                    self.adapter.fetch_refund("pay_1", refund_id)
        self.client.refund.fetch.assert_not_called()

    def test_create_refund_without_a_refund_id_is_unavailable(self):
        for response in ({}, None, {"id": ""}, {"id": None}):
            with self.subTest(response=response):
                self.client.refund.create.side_effect = None
                self.client.refund.create.return_value = response
                with self.assertRaises(ProviderUnavailable) as caught:
                    self.adapter.create_refund("pay_1", 1000, "k-1234567890")
                self.assertEqual(
                    str(caught.exception), "gateway refund response carried no id"
                )

    def test_list_refunds_for_payment_pages_until_a_short_page(self):
        first_page = [
            {
                "id": f"rfnd_{index:03d}",
                "payment_id": "pay_1",
                "amount": 100,
                "currency": "INR",
                "status": "processed",
            }
            for index in range(100)
        ]
        last = {
            "id": "rfnd_last",
            "payment_id": "pay_1",
            "amount": 100,
            "currency": "INR",
            "status": "processed",
        }
        self.client.payment.fetch_multiple_refund.side_effect = [
            {"items": first_page},
            {"items": [last]},
        ]
        with override_settings(RAZORPAY_TIMEOUT=7):
            records = self.adapter.list_refunds_for_payment("pay_1")
        self.assertEqual(len(records), 101)
        self.assertEqual(records[0].id, "rfnd_000")
        self.assertEqual(records[-1].id, "rfnd_last")
        self.assertEqual(
            self.client.payment.fetch_multiple_refund.call_args_list,
            [
                mock.call("pay_1", {"count": 100, "skip": 0}, timeout=7),
                mock.call("pay_1", {"count": 100, "skip": 100}, timeout=7),
            ],
        )

    def test_list_refunds_for_payment_fails_closed_on_unreadable_answers(self):
        for response in ({}, {"items": "nope"}, ["not", "a", "dict"]):
            with self.subTest(response=response):
                self.client.payment.fetch_multiple_refund.side_effect = None
                self.client.payment.fetch_multiple_refund.return_value = response
                with self.assertRaises(ProviderUnavailable) as caught:
                    self.adapter.list_refunds_for_payment("pay_1")
                self.assertEqual(
                    str(caught.exception), "non-list gateway refunds response"
                )
        self.client.payment.fetch_multiple_refund.return_value = {"items": [{}]}
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.list_refunds_for_payment("pay_1")
        self.assertEqual(
            str(caught.exception),
            "gateway refund listing carried an item without an id",
        )

    def test_list_refunds_for_payment_translates_sdk_errors(self):
        self.client.payment.fetch_multiple_refund.side_effect = (
            razorpay.errors.ServerError("boom")
        )
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.list_refunds_for_payment("pay_1")
        self.assertEqual(str(caught.exception), "ServerError: boom")

    def test_list_refunds_for_payment_refuses_an_endless_listing(self):
        self.client.payment.fetch_multiple_refund.return_value = {
            "items": [{"id": "rfnd_x", "status": "processed"}] * 100
        }
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.list_refunds_for_payment("pay_1")
        self.assertEqual(
            str(caught.exception), "gateway refund listing exceeded the page cap"
        )
        self.assertEqual(self.client.payment.fetch_multiple_refund.call_count, 50)

    def test_list_helper_fails_closed_without_the_optional_seam(self):
        class _NoList:
            pass

        with self.assertRaises(ProviderUnavailable) as caught:
            list_refunds_for_payment(_NoList(), "pay_1")
        self.assertEqual(
            str(caught.exception), "adapter cannot list refunds for a payment"
        )

    def test_list_payments_for_order_pages_until_a_short_page(self):
        first_page = [
            {
                "id": f"pay_{index:03d}",
                "order_id": "order_1",
                "amount": 100,
                "currency": "INR",
                "status": "captured",
            }
            for index in range(100)
        ]
        last = {
            "id": "pay_last",
            "order_id": "order_1",
            "amount": 100,
            "currency": "INR",
            "status": "captured",
        }
        self.client.order.payments.side_effect = [
            {"items": first_page},
            {"items": [last]},
        ]
        with override_settings(RAZORPAY_TIMEOUT=7):
            records = self.adapter.list_payments_for_order("order_1")
        self.assertEqual(len(records), 101)
        self.assertEqual(records[0].id, "pay_000")
        self.assertEqual(records[-1].id, "pay_last")
        self.assertEqual(records[-1].gateway_order_id, "order_1")
        self.assertEqual(
            self.client.order.payments.call_args_list,
            [
                mock.call("order_1", {"count": 100, "skip": 0}, timeout=7),
                mock.call("order_1", {"count": 100, "skip": 100}, timeout=7),
            ],
        )

    def test_list_payments_for_order_fails_closed_on_unreadable_answers(self):
        for response in ({}, {"items": "nope"}, ["not", "a", "dict"]):
            with self.subTest(response=response):
                self.client.order.payments.side_effect = None
                self.client.order.payments.return_value = response
                with self.assertRaises(ProviderUnavailable) as caught:
                    self.adapter.list_payments_for_order("order_1")
                self.assertEqual(
                    str(caught.exception), "non-list gateway order payments response"
                )
        self.client.order.payments.return_value = {"items": [{}]}
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.list_payments_for_order("order_1")
        self.assertEqual(
            str(caught.exception),
            "gateway payment listing carried an item without an id",
        )

    def test_list_payments_for_order_translates_sdk_errors(self):
        self.client.order.payments.side_effect = razorpay.errors.ServerError("boom")
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.list_payments_for_order("order_1")
        self.assertEqual(str(caught.exception), "ServerError: boom")

        self.client.order.payments.side_effect = razorpay.errors.BadRequestError(
            "unknown order"
        )
        with self.assertRaises(ProviderPaymentNotFound):
            self.adapter.list_payments_for_order("order_1")

    def test_list_payments_for_order_refuses_an_endless_listing(self):
        self.client.order.payments.return_value = {"items": [{"id": "pay_x"}] * 100}
        with self.assertRaises(ProviderUnavailable) as caught:
            self.adapter.list_payments_for_order("order_1")
        self.assertEqual(
            str(caught.exception), "gateway payment listing exceeded the page cap"
        )
        self.assertEqual(self.client.order.payments.call_count, 5)

    def test_payments_list_helper_fails_closed_without_the_optional_seam(self):
        class _NoList:
            pass

        with self.assertRaises(ProviderUnavailable) as caught:
            list_payments_for_order(_NoList(), "order_1")
        self.assertEqual(
            str(caught.exception), "adapter cannot list payments for an order"
        )

    def test_verify_webhook_signature_accepts_only_the_exact_digest(self):
        body = b'{"event":"payment.captured"}'
        secret = "whsec-for-test"
        good = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        with override_settings(RAZORPAY_WEBHOOK_SECRET=secret):
            self.assertTrue(self.adapter.verify_webhook_signature(body, good))
            self.assertFalse(self.adapter.verify_webhook_signature(body, "0" * 64))
            self.assertFalse(self.adapter.verify_webhook_signature(body, good.upper()))
            self.assertFalse(self.adapter.verify_webhook_signature(b"other body", good))
            self.assertFalse(self.adapter.verify_webhook_signature(body, "short"))
            self.assertFalse(self.adapter.verify_webhook_signature(body, ""))
            self.assertFalse(self.adapter.verify_webhook_signature(body, None))
            self.assertFalse(self.adapter.verify_webhook_signature(body, "é" * 64))


@tag("orders")
class RazorpayAdapterWireTests(SimpleTestCase):
    """No ``razorpay.Client`` patch here: the real SDK constructs requests."""

    def test_create_refund_on_the_wire_against_a_stubbed_session(self):
        """The fake-gateway pin: the real SDK boots a Client and posts; the
        header Razorpay dedupes refunds on must be on that wire call."""
        response = mock.Mock(status_code=200)
        response.json.return_value = {"id": "rfnd_WIRE1", "status": "processed"}
        # Composed from the suite's dummy credentials: the secret scan must
        # never see a new key-shaped literal (gitleaks generic-api-key).
        wire_auth = (f"wire-{TEST_RAZORPAY_KEY_ID}", f"wire-{TEST_RAZORPAY_KEY_SECRET}")
        with mock.patch.object(requests, "Session") as session_cls:
            session_cls.return_value.post.return_value = response
            with override_settings(
                RAZORPAY_KEY_ID=wire_auth[0], RAZORPAY_KEY_SECRET=wire_auth[1]
            ):
                result = RazorpayAdapter().create_refund(
                    "pay_1", 250, "refund-9-order-3"
                )
        post = session_cls.return_value.post
        self.assertEqual(result.id, "rfnd_WIRE1")
        self.assertEqual(
            post.call_args.kwargs["headers"]["X-Refund-Idempotency"],
            "refund-9-order-3",
        )
        self.assertNotIn("Idempotency-Key", post.call_args.kwargs["headers"])
        self.assertEqual(post.call_args.kwargs["auth"], wire_auth)


@tag("orders")
class PaymentIntentReceiptTests(OrderTestBase):
    """The intent create the view asks the adapter for, pinned at the SDK."""

    def test_order_intent_carries_amount_currency_and_the_order_receipt(self):
        self.make_user("receiptbuyer")
        self.api_login("receiptbuyer")
        product = self.make_product(
            name="Receipt Rose", price="500.00", stock=10, category="Floral"
        )
        self.seed_session_cart([(product, 2)])
        client_mock = self.razorpay_mock(order_id="order_RECEIPT1")
        order = self.create_order()

        res = self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )

        self.assertEqual(res.status_code, 200, res.data)
        client_mock.order.create.assert_called_once_with(
            {
                "amount": 100000,
                "currency": order.currency,
                "receipt": f"order_{order.id}_100000",
            },
            timeout=settings.RAZORPAY_TIMEOUT,
        )


@tag("orders")
class SettingsEnvTests(SimpleTestCase):
    """The settings assignment reads its env var by name, in a fresh process."""

    def test_the_env_var_reaches_the_setting(self):
        env = {
            **os.environ,
            "DJANGO_DEBUG": "true",
            "DJANGO_ENV": "local",
            "PAYMENT_PROVIDER_ADAPTER": "orders.tests_provider_adapter.FakeAdapter",
        }
        code = (
            "import django; django.setup();"
            "from django.conf import settings;"
            "print(repr(settings.PAYMENT_PROVIDER_ADAPTER))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(settings.BASE_DIR),
            timeout=120,
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("'orders.tests_provider_adapter.FakeAdapter'", out.stdout)


@tag("orders")
class ProviderBootCheckTests(SimpleTestCase):
    def test_the_check_is_registered(self):
        checks = registry.get_checks()
        self.assertEqual(checks.count(orders_checks._provider_adapter_check), 1)

    def test_the_boot_message_joins_every_error_with_its_id(self):
        from django.core.checks import Error

        errors = [
            Error("first problem", id="orders.E001"),
            Error("second problem", id="orders.E003"),
        ]
        self.assertEqual(
            orders_checks.format_boot_errors(errors),
            "Payment provider preflight failed: orders.E001: first problem; "
            "orders.E003: second problem",
        )

    def test_the_default_configuration_is_clean(self):
        self.assertEqual(orders_checks._provider_adapter_check(None), [])

    def test_a_bogus_adapter_path_fails_the_boot_check(self):
        with override_settings(PAYMENT_PROVIDER_ADAPTER="orders.provider.BogusAdapter"):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E001"])
        self.assertEqual(
            errors[0].msg,
            "PAYMENT_PROVIDER_ADAPTER='orders.provider.BogusAdapter' could not "
            'be loaded (ImportError: Module "orders.provider" does not '
            'define a "BogusAdapter" attribute/class); no payment can be '
            "taken until it resolves to a conforming adapter class.",
        )
        self.assertEqual(
            errors[0].hint,
            "Point PAYMENT_PROVIDER_ADAPTER at a zero-argument class "
            "implementing orders.provider.ProviderAdapter (the default is "
            "orders.provider.RazorpayAdapter).",
        )

    def test_a_deleted_setting_fails_e001_on_the_empty_path(self):
        # The getattr default is "": with the setting itself gone the check
        # must still fail closed (E001 on ''), never silently pass.
        original = settings.PAYMENT_PROVIDER_ADAPTER
        del settings.PAYMENT_PROVIDER_ADAPTER
        try:
            errors = orders_checks._provider_adapter_check(None)
        finally:
            settings.PAYMENT_PROVIDER_ADAPTER = original
        self.assertEqual([error.id for error in errors], ["orders.E001"])
        self.assertIn("PAYMENT_PROVIDER_ADAPTER=''", errors[0].msg)

    def test_an_unresolvable_module_path_also_fails_e001(self):
        with override_settings(PAYMENT_PROVIDER_ADAPTER="no_such_module.SomeAdapter"):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E001"])

    def test_a_non_conforming_adapter_fails_e002_naming_only_the_gaps(self):
        with override_settings(PAYMENT_PROVIDER_ADAPTER=f"{__name__}.PartialAdapter"):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E002"])
        self.assertEqual(
            errors[0].msg,
            f"PAYMENT_PROVIDER_ADAPTER='{__name__}.PartialAdapter' does not "
            "conform to ProviderAdapter; missing or non-callable: "
            "create_refund.",
        )
        self.assertEqual(
            errors[0].hint,
            "Implement every method in "
            "orders.provider.PROVIDER_ADAPTER_METHODS, or point "
            "PAYMENT_PROVIDER_ADAPTER at a conforming adapter (the default "
            "is orders.provider.RazorpayAdapter).",
        )

    def test_an_uninstantiable_adapter_fails_e001_not_e002(self):
        with override_settings(
            PAYMENT_PROVIDER_ADAPTER=f"{__name__}.UninstantiableAdapter"
        ):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E001"])

    def test_two_missing_methods_are_named_in_conformance_order(self):
        with override_settings(
            PAYMENT_PROVIDER_ADAPTER=f"{__name__}.TwoMethodMissingAdapter"
        ):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E002"])
        self.assertEqual(
            errors[0].msg,
            f"PAYMENT_PROVIDER_ADAPTER='{__name__}.TwoMethodMissingAdapter' "
            "does not conform to ProviderAdapter; missing or non-callable: "
            "create_order_intent, create_refund.",
        )

    def test_two_missing_webhook_builtins_are_named_in_builtin_order(self):
        with (
            mock.patch.object(webhooks, "_apply_event", None),
            mock.patch.object(webhooks, "_apply_captured", None),
        ):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E003"])
        self.assertEqual(
            errors[0].msg,
            "The existing webhook builtins are missing: _apply_event, "
            "_apply_captured; webhook deliveries cannot be verified or "
            "applied until they are restored.",
        )

    def test_a_missing_webhook_builtin_fails_e003(self):
        with mock.patch.object(webhooks, "_apply_captured", None):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E003"])
        self.assertEqual(
            errors[0].msg,
            "The existing webhook builtins are missing: _apply_captured; "
            "webhook deliveries cannot be verified or applied until they "
            "are restored.",
        )
        self.assertEqual(
            errors[0].hint, "Restore the named callables in orders.webhooks."
        )

    def test_adapter_and_webhook_failures_report_together(self):
        with (
            override_settings(PAYMENT_PROVIDER_ADAPTER="orders.provider.BogusAdapter"),
            mock.patch.object(webhooks, "_signature_matches", None),
        ):
            errors = orders_checks._provider_adapter_check(None)
        self.assertEqual([error.id for error in errors], ["orders.E001", "orders.E003"])


@tag("orders")
class WsgiPreflightTests(SimpleTestCase):
    """A direct WSGI boot runs no system checks, so config.wsgi preflights.

    Proven in a subprocess (a bogus adapter must refuse the boot, not 500
    mid-checkout), the way the settings env test reads its own process.
    """

    def _boot_wsgi(self, adapter_path):
        env = {**os.environ, "DJANGO_DEBUG": "true", "DJANGO_ENV": "local"}
        env.pop("PAYMENT_PROVIDER_ADAPTER", None)
        if adapter_path is not None:
            env["PAYMENT_PROVIDER_ADAPTER"] = adapter_path
        return subprocess.run(
            [sys.executable, "-c", "import config.wsgi; print('WSGI_OK')"],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(settings.BASE_DIR),
            timeout=120,
            check=False,
        )

    def test_a_resolvable_adapter_boots(self):
        out = self._boot_wsgi(None)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("WSGI_OK", out.stdout)

    def test_an_unresolvable_adapter_refuses_the_boot(self):
        out = self._boot_wsgi("orders.provider.RazorpaAdapter")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(
            "Payment provider preflight failed: orders.E001: "
            "PAYMENT_PROVIDER_ADAPTER='orders.provider.RazorpaAdapter' could "
            'not be loaded (ImportError: Module "orders.provider" does not '
            'define a "RazorpaAdapter" attribute/class)',
            out.stderr,
        )

    def test_a_non_conforming_adapter_refuses_the_boot(self):
        out = self._boot_wsgi(f"{__name__}.PartialAdapter")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("orders.E002", out.stderr)

    def test_a_silenced_check_does_not_block_the_boot(self):
        # SILENCED_SYSTEM_CHECKS is the documented operator override (the
        # ops.E001 precedent): `manage.py check` accepts a silenced error,
        # so the preflight must too — otherwise `runserver` (which loads
        # this WSGI app after its own checks) would fail where check passed.
        env = {
            **os.environ,
            "DJANGO_DEBUG": "true",
            "DJANGO_ENV": "local",
            "PAYMENT_PROVIDER_ADAPTER": "orders.provider.RazorpaAdapter",
        }
        code = (
            "from django.conf import settings;"
            "settings.SILENCED_SYSTEM_CHECKS = ['orders.E001'];"
            "import config.wsgi; print('WSGI_OK')"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(settings.BASE_DIR),
            timeout=120,
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("WSGI_OK", out.stdout)


@tag("orders")
class ProviderBootCommandTests(TestCase):
    """The registered check through Django's own boot paths (needs a DB)."""

    def test_the_default_configuration_is_clean_under_run_checks(self):
        self.assertEqual(run_checks(databases={"default"}), [])

    def test_a_bogus_adapter_path_fails_manage_check(self):
        with override_settings(PAYMENT_PROVIDER_ADAPTER="orders.provider.BogusAdapter"):
            with self.assertRaises(SystemCheckError) as caught:
                call_command("check")
        self.assertIn("orders.E001", str(caught.exception))

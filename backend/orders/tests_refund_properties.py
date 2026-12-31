"""Property-based tests for the refund rules.

Inputs are generated from fixed seeds (or enumerated, where the space is
finite), so a failure reproduces exactly.
"""

import contextlib
import itertools
import random
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, tag

from common.money import is_exact_minor_units
from common.testing import refund_answer
from orders.management.commands.reconcile_refund_attempts import _classify
from orders.models import REFUND_ALLOWED_TRANSITIONS, Refund
from orders.provider import REFUND_ATTEMPT_NOTE
from orders.refunds import (
    RefundGatewayError,
    RefundGatewayRefused,
    RefundRefused,
    issue_refund,
    parse_amount,
)
from orders.refunds import gateway as refund_gateway
from orders.refunds.fsm import _check_edge
from orders.tests_refunds import RefundTestBase

PENDING = Refund.Status.PENDING
PROCESSED = Refund.Status.PROCESSED
FAILED = Refund.Status.FAILED

ATTESTATIONS = (
    None,
    "provider_refused_locked_retry",
    "expired_reopen_verified",
    "sweep",
    "coalesce_restore",
    "force_settle",
    "reconcile_verified_absent",
    "unknown",
)


def _edge_is_legal(target, source, attestation, failure_code):
    """The FSM written out as a specification, independent of the code."""
    if (source, target) == (FAILED, PENDING):
        return attestation in (
            "provider_refused_locked_retry",
            "expired_reopen_verified",
        )
    if (
        target == FAILED
        and failure_code == Refund.FailureCode.RESERVATION_EXPIRED
        and attestation != "sweep"
    ):
        return False
    return (
        target in REFUND_ALLOWED_TRANSITIONS[source]
        or (attestation, source, target) == ("coalesce_restore", PROCESSED, PENDING)
        or (attestation == "force_settle" and target == PROCESSED)
        or (attestation, source, target)
        == ("reconcile_verified_absent", FAILED, FAILED)
    )


@tag("orders")
class RefundStateMachineProperties(SimpleTestCase):
    def test_every_combination_matches_the_specification(self):
        statuses = (PENDING, PROCESSED, FAILED)
        codes = (None, *Refund.FailureCode.values)
        for case in itertools.product(statuses, statuses, ATTESTATIONS, codes):
            target, source, attestation, code = case
            with self.subTest(case=case):
                try:
                    _check_edge(target, source, attestation, code)
                    allowed = True
                except ValueError:
                    allowed = False
                self.assertEqual(allowed, _edge_is_legal(*case))


@tag("orders")
class RefundAmountProperties(SimpleTestCase):
    def test_an_accepted_amount_is_positive_storable_and_stable(self):
        rng = random.Random(20261228)
        for _ in range(2000):
            currency = rng.choice(("INR", "USD", "JPY", "KWD"))
            raw = str(
                Decimal(rng.randint(-10_000, 10_000_000)).scaleb(-rng.randint(0, 4))
            )
            with self.subTest(raw=raw, currency=currency):
                try:
                    amount = parse_amount(raw, currency)
                except RefundRefused:
                    continue
                self.assertGreater(amount, 0)
                self.assertEqual(amount.as_tuple().exponent, -2)
                self.assertTrue(is_exact_minor_units(amount, currency))
                self.assertEqual(parse_amount(amount, currency), amount)


@tag("orders")
class ReconcileClassificationProperties(SimpleTestCase):
    def test_only_a_fully_matching_record_is_ever_adopted(self):
        cases = itertools.product(
            (None, "mine", "other"),
            (500, 501, True, None),
            ("INR", "inr", "USD", None),
            (False, True),
        )
        for note, minor, currency, is_bound in cases:
            record = SimpleNamespace(
                id="rfnd_1",
                raw={} if note is None else {"notes": {REFUND_ATTEMPT_NOTE: note}},
                amount_minor=minor,
                currency=currency,
            )
            with self.subTest(
                note=note, minor=minor, currency=currency, bound=is_bound
            ):
                candidate, why = _classify(
                    record,
                    currency="INR",
                    expected_minor=500,
                    expected_note="mine",
                    bound={"rfnd_1"} if is_bound else set(),
                )
                matches = minor == 500 and currency in ("INR", "inr")
                self.assertEqual(candidate, note == "mine" and matches and not is_bound)
                readable = minor in (500, 501) and minor is not True and currency
                excluded = note == "other" or (
                    note is None and bool(readable) and not matches
                )
                self.assertEqual(why is None, candidate or excluded)


@tag("orders")
class RefundBalanceProperties(RefundTestBase):
    def test_no_sequence_of_outcomes_overdraws_an_order(self):
        rng = random.Random(20261228)
        request = SimpleNamespace(user=self.finance)
        total = Decimal("500.00")
        for run in range(25):
            order = self.captured_order(total=str(total), payment_id=f"pay_P{run}")
            done = held = Decimal("0.00")
            for step in range(8):
                amount = Decimal(rng.randint(1, 30_000)).scaleb(-2)
                outcome = rng.choice(("paid", "paid", "refused", "unknown"))
                gateway_effect = {
                    "paid": [refund_answer(f"rfnd_P{run}_{step}")],
                    "refused": RefundGatewayRefused("no"),
                    "unknown": RefundGatewayError("timeout"),
                }[outcome]
                fits = amount <= total - done - held
                with self.subTest(run=run, step=step, amount=amount, outcome=outcome):
                    with mock.patch.object(
                        refund_gateway, "refund_payment", side_effect=gateway_effect
                    ) as call:
                        with contextlib.suppress(RefundRefused, RefundGatewayError):
                            issue_refund(
                                request,
                                order_id=order.pk,
                                amount=amount,
                                reason="property",
                                idempotency_key=f"prop-{run}-{step}",
                            )
                    self.assertEqual(call.call_count, int(fits))
                    if fits and outcome == "paid":
                        done += amount
                    if fits and outcome == "unknown":
                        held += amount
                    order.refresh_from_db()
                    self.assertEqual(Refund.refunded_total(order), done)
                    self.assertEqual(Refund.reserved_total(order), held)
                    self.assertEqual(order.refundable_remaining, total - done - held)

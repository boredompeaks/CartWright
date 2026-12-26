"""NEW-P1-1a: the read-only local-vs-gateway payment reconciliation.

Every test drives the command with the razorpay client patched by the
shared ``razorpay_mock`` fixture, so no test can reach the network. The
divergence classes are the ones the requirement names: a local capture the
gateway does not have, a gateway capture no local captured order records,
an amount/currency disagreement, and a refund disagreement in either
direction. The alert channel is ``ops.alerts`` (the existing admin alert
path); a run with divergences exits non-zero and a clean run exits zero.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

import razorpay
from django.conf import settings
from django.core import mail
from django.core.cache import caches
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from common import notifications
from common.models import AuditEvent
from common.testing import ApiTestCase
from ops.management.commands import reconcile_payments as command_module
from orders.models import Order, Refund
from orders.state import CAPTURED_SALE_PAYMENT_STATUSES
from orders.webhooks import CAPTURED_PAYMENT_STATES


def alert_recipients(value="staff@x.com"):
    return override_settings(ALERT_RECIPIENTS=value)


def fetch_by_id(mapping):
    """A `fetch` side effect keyed by object id, raising configured errors."""

    def fetch(object_id, **_kwargs):
        result = mapping[object_id]
        if isinstance(result, Exception):
            raise result
        return result

    return fetch


@tag("ops")
class ReconcilePaymentsBase(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")

    def gateway(self):
        client = self.razorpay_mock()
        client.payment.all.return_value = {"items": []}
        client.refund.all.return_value = {"items": []}
        return client

    def order(
        self,
        *,
        payment_id="pay_TEST1",
        gateway_order_id="order_TEST1",
        total="900.00",
        status="confirmed",
        payment_status="captured",
        payment_method="prepaid",
        paid_at=None,
    ):
        return Order.objects.create(
            user=self.buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            total_amount=Decimal(total),
            paid_at=timezone.now() if paid_at is None else paid_at,
            razorpay_order_id=gateway_order_id,
            razorpay_payment_id=payment_id,
        )

    def refund(self, order, *, gateway_refund_id=None, amount="100.00", status=None):
        return Refund.objects.create(
            order=order,
            amount=Decimal(amount),
            reason="Damaged in transit",
            kind=Refund.Kind.PARTIAL,
            status=status or Refund.Status.PROCESSED,
            gateway_refund_id=gateway_refund_id,
        )

    def gateway_payment(self, **overrides):
        payload = {
            "id": "pay_TEST1",
            "order_id": "order_TEST1",
            "status": "captured",
            "amount": 90000,
            "currency": "INR",
        }
        payload.update(overrides)
        return payload

    def run_command(self, **options):
        options.setdefault("stdout", StringIO())
        return call_command("reconcile_payments", **options)

    def reset_alert_channel(self):
        """Clear the outbox AND the per-class cooldown between matrix rows.

        The cooldown is a production property (pinned in the alert tests), but
        one test method walking several rows of a classification matrix must
        not let row N's mail suppress row N+1's and then read the suppression
        as a classification bug.
        """
        mail.outbox.clear()
        caches["alerts"].clear()

    def assert_divergence(self, fragment, **options):
        with alert_recipients(), self.assertRaises(CommandError):
            self.run_command(**options)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(fragment, mail.outbox[0].subject.lower())
        return mail.outbox[0]


@tag("ops")
class CapturedVocabularyTests(ReconcilePaymentsBase):
    def test_the_reconciled_vocabulary_matches_the_webhook_reconciler(self):
        # Two readers of the same provider vocabulary: the webhook reconciler
        # knows which payment states mean "the money is in", and this command
        # must not hold a narrower answer -- a narrower one reports every
        # refunded gateway payment as a capture the provider never made.
        # Hand-written literal AND value-equality, never identity: the gateway
        # set stays provider-side (#66 S1 pins it, does not alias it to the
        # local captured-sale constant), so a machine edit on either side
        # fails here rather than silently moving both.
        self.assertEqual(
            command_module.GATEWAY_CAPTURED_STATUSES,
            frozenset({"captured", "partially_refunded", "refunded"}),
        )
        self.assertEqual(
            command_module.GATEWAY_CAPTURED_STATUSES,
            frozenset(CAPTURED_PAYMENT_STATES),
        )
        self.assertEqual(
            set(command_module.GATEWAY_CAPTURED_STATUSES),
            set(CAPTURED_SALE_PAYMENT_STATUSES),
        )
        self.assertIsNot(
            command_module.GATEWAY_CAPTURED_STATUSES,
            CAPTURED_SALE_PAYMENT_STATUSES,
        )


@tag("ops")
class CleanWindowTests(ReconcilePaymentsBase):
    def test_clean_window_exits_zero_with_no_alert(self):
        client = self.gateway()
        order = self.order()
        client.payment.fetch.return_value = self.gateway_payment()
        refund = self.refund(order, gateway_refund_id="rfnd_TEST1")
        client.refund.fetch.return_value = {
            "id": "rfnd_TEST1",
            "amount": 10000,
            "currency": "INR",
        }
        client.refund.all.return_value = {
            "items": [
                {
                    "id": "rfnd_TEST1",
                    "payment_id": "pay_TEST1",
                    "amount": 10000,
                    "currency": "INR",
                }
            ]
        }
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])
        client.payment.fetch.assert_called_once_with(
            "pay_TEST1", timeout=settings.RAZORPAY_TIMEOUT
        )
        client.refund.fetch.assert_called_once_with(
            refund.gateway_refund_id, timeout=settings.RAZORPAY_TIMEOUT
        )

    def test_zero_decimal_currency_reconciles_in_its_own_minor_unit(self):
        client = self.gateway()
        order = self.order(total="1000.00")
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        client.payment.fetch.return_value = self.gateway_payment(
            amount=1000, currency="JPY"
        )

        with alert_recipients():
            self.run_command()

        self.assertEqual(mail.outbox, [])

    def test_three_decimal_currency_reconciles_in_its_own_minor_unit(self):
        client = self.gateway()
        order = self.order(total="1.00")
        Order.objects.filter(pk=order.pk).update(currency="KWD")
        client.payment.fetch.return_value = self.gateway_payment(
            amount=1000, currency="KWD"
        )

        with alert_recipients():
            self.run_command()

        self.assertEqual(mail.outbox, [])

    def test_default_window_is_the_last_24_hours(self):
        client = self.gateway()
        self.order(paid_at=timezone.now() - timedelta(hours=25))
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])
        client.payment.fetch.assert_not_called()

    def test_since_until_narrow_the_window(self):
        client = self.gateway()
        self.order()
        now = timezone.now()
        with alert_recipients():
            self.run_command(
                since=(now - timedelta(hours=3)).isoformat(),
                until=(now - timedelta(hours=2)).isoformat(),
            )
        self.assertEqual(mail.outbox, [])
        client.payment.fetch.assert_not_called()

    def test_the_local_and_gateway_captured_vocabularies_reconcile(self):
        # The reconciled captured family is the same three values on both
        # sides: captured, partially_refunded and refunded. A payment the
        # customer has partially or fully had refunded is still a capture the
        # two sides must agree on, so no cell of this matrix is a divergence.
        statuses = ("captured", "partially_refunded", "refunded")
        client = self.gateway()
        payments = {}
        index = 0
        for local_status in statuses:
            for gateway_status in statuses:
                payment_id = f"pay_MATRIX{index}"
                gateway_order_id = f"order_MATRIX{index}"
                self.order(
                    payment_id=payment_id,
                    gateway_order_id=gateway_order_id,
                    payment_status=local_status,
                )
                payments[payment_id] = self.gateway_payment(
                    id=payment_id,
                    order_id=gateway_order_id,
                    status=gateway_status,
                )
                index += 1
        client.payment.fetch.side_effect = fetch_by_id(payments)
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])

    def test_the_razorpay_client_is_constructed_with_auth_as_a_keyword(self):
        # POSITIONAL AUTH IS THE REFUND-SEAM FAILURE: the SDK then reads the
        # tuple as base_url and every call dies on an AttributeError. The
        # keyword form is part of the construction contract, not a style
        # choice, so the call shape is pinned rather than assumed.
        self.gateway()
        with alert_recipients():
            self.run_command()
        client_class = razorpay.Client
        self.assertIsInstance(client_class, mock.MagicMock)
        client_class.assert_called_once_with(
            auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
        )
        self.assertEqual(client_class.call_args.args, ())

    def test_client_is_built_from_settings_and_the_window_is_passed_to_the_gateway(
        self,
    ):
        real_client = razorpay.Client
        client = self.gateway()
        with alert_recipients():
            self.run_command(
                since="2026-11-01T00:00:00+00:00",
                until="2026-11-02T00:00:00+00:00",
            )
        self.assertIsNot(razorpay.Client, real_client)
        self.assertIsInstance(razorpay.Client, mock.MagicMock)
        # The main listing, after one listing per day of the second-capture
        # lookback (7 days back from --until).
        calls = client.payment.all.call_args_list
        self.assertEqual(
            [(c.args[0]["from"], c.args[0]["to"]) for c in calls],
            [(1793577600 - 86400 * (n + 1), 1793577600 - 86400 * n) for n in range(7)]
            + [(1793491200, 1793577600)],
        )
        self.assertEqual(
            calls[-1],
            mock.call(
                {
                    "from": 1793491200,
                    "to": 1793577600,
                    "count": command_module.PAGE_SIZE,
                    "skip": 0,
                },
                timeout=settings.RAZORPAY_TIMEOUT,
            ),
        )


@tag("ops")
class LocalCaptureTests(ReconcilePaymentsBase):
    def test_local_capture_with_no_gateway_payment_alerts(self):
        client = self.gateway()
        order = self.order()
        client.payment.fetch.side_effect = razorpay.errors.BadRequestError(
            "The payment id provided does not exist"
        )
        message = self.assert_divergence("local capture without gateway payment")
        self.assertIn(f"order #{order.id}", message.body)

    def test_local_capture_without_a_payment_reference_alerts(self):
        client = self.gateway()
        order = self.order(payment_id=None, gateway_order_id=None)
        message = self.assert_divergence("local capture without gateway payment")
        self.assertIn(f"order #{order.id}", message.body)
        client.payment.fetch.assert_not_called()

    def test_local_capture_the_gateway_has_not_captured_alerts(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.return_value = self.gateway_payment(status="authorized")
        message = self.assert_divergence("local capture without gateway payment")
        self.assertIn("authorized", message.body)

    # One row per gateway status this class can meet. `diverges` is the
    # classification the captured vocabulary implies: the three captured-family
    # values reconcile, and only a payment the provider has NOT captured --
    # absent, merely authorized, or failed -- is a local capture the gateway
    # has no captured payment for.
    GATEWAY_STATUS_MATRIX = (
        ("captured", False),
        ("partially_refunded", False),
        ("refunded", False),
        ("authorized", True),
        ("failed", True),
        (None, True),
    )

    def test_each_gateway_payment_status_is_classified_against_a_local_capture(
        self,
    ):
        client = self.gateway()
        order = self.order()
        for gateway_status, diverges in self.GATEWAY_STATUS_MATRIX:
            with self.subTest(gateway_status=gateway_status):
                self.reset_alert_channel()
                payment = self.gateway_payment()
                if gateway_status is None:
                    payment.pop("status")
                else:
                    payment["status"] = gateway_status
                client.payment.fetch.return_value = payment
                if diverges:
                    message = self.assert_divergence(
                        "local capture without gateway payment"
                    )
                    self.assertIn(f"order #{order.id}", message.body)
                    # The template HTML-escapes quotes, so pin the status word
                    # itself rather than its repr.
                    self.assertIn(str(gateway_status), message.body)
                else:
                    with alert_recipients():
                        self.run_command()
                    self.assertEqual(mail.outbox, [])

    def test_a_fully_refunded_local_capture_is_still_reconciled(self):
        client = self.gateway()
        self.order(payment_status="refunded")
        client.payment.fetch.side_effect = razorpay.errors.BadRequestError("gone")
        self.assert_divergence("local capture without gateway payment")

    def test_a_cod_capture_with_no_gateway_payment_is_not_a_divergence(self):
        client = self.gateway()
        self.order(payment_id=None, gateway_order_id=None, payment_method="cod")
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])
        client.payment.fetch.assert_not_called()

    def test_gateway_listing_failure_aborts_without_a_divergence_alert(self):
        client = self.gateway()
        client.payment.all.side_effect = razorpay.errors.ServerError("gateway 500")
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("gateway read failed", str(caught.exception))
        self.assertEqual(mail.outbox, [])

    def test_gateway_fetch_failure_aborts_without_a_divergence_alert(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.side_effect = razorpay.errors.GatewayError("timed out")
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("gateway read failed", str(caught.exception))
        self.assertEqual(mail.outbox, [])

    def test_a_fetch_that_returns_no_object_is_refused(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.return_value = None
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("returned no object", str(caught.exception))
        self.assertEqual(mail.outbox, [])

    def test_a_fetch_that_returns_a_different_object_is_refused(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.return_value = self.gateway_payment(id="pay_OTHER")
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("mismatched object", str(caught.exception))
        self.assertEqual(mail.outbox, [])


@tag("ops")
class GatewayOnlyCaptureTests(ReconcilePaymentsBase):
    def test_gateway_capture_with_no_local_order_alerts(self):
        client = self.gateway()
        client.payment.all.return_value = {
            "items": [self.gateway_payment(id="pay_ORPHAN", order_id="order_ORPHAN")]
        }
        message = self.assert_divergence("gateway capture without local")
        self.assertIn("pay_ORPHAN", message.body)

    def test_gateway_capture_for_a_pending_local_order_alerts(self):
        # #86 N1 reclassification: a captured gateway payment matched to a
        # local order outside the captured-sale set (here a paid_at-NULL
        # pre-bind orphan) is a held capture still owed back, so it reports
        # HELD_CAPTURE_WITHOUT_REFUND rather than gateway-without-local.
        client = self.gateway()
        local = self.order(
            payment_id="pay_PENDING1",
            gateway_order_id="order_PENDING1",
            status="pending",
            payment_status="pending",
            paid_at=None,
        )
        client.payment.all.return_value = {
            "items": [
                self.gateway_payment(id="pay_PENDING1", order_id="order_PENDING1")
            ]
        }
        message = self.assert_divergence("held capture without refund")
        self.assertIn(f"order #{local.id}", message.body)
        self.assertIn("900.00", message.body)
        client.payment.fetch.assert_not_called()

    def test_gateway_capture_for_a_matching_captured_order_is_not_a_divergence(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.return_value = self.gateway_payment()
        client.payment.all.return_value = {"items": [self.gateway_payment()]}
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])

    def test_non_captured_gateway_payments_are_ignored(self):
        client = self.gateway()
        client.payment.all.return_value = {
            "items": [self.gateway_payment(id="pay_AUTH", status="authorized")]
        }
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])

    # The gateway-only class is fed by the same captured vocabulary: every
    # captured-family status is an orphan when no local order records it, and
    # only the not-captured values are ignored.
    GATEWAY_ONLY_STATUS_MATRIX = (
        ("captured", True),
        ("partially_refunded", True),
        ("refunded", True),
        ("authorized", False),
        ("failed", False),
        (None, False),
    )

    def test_each_gateway_payment_status_without_a_local_order_is_classified(self):
        client = self.gateway()
        for gateway_status, diverges in self.GATEWAY_ONLY_STATUS_MATRIX:
            with self.subTest(gateway_status=gateway_status):
                self.reset_alert_channel()
                payment = self.gateway_payment(id="pay_ORPHAN", order_id="order_ORPHAN")
                if gateway_status is None:
                    payment.pop("status")
                else:
                    payment["status"] = gateway_status
                client.payment.all.return_value = {"items": [payment]}
                if diverges:
                    message = self.assert_divergence("gateway capture without local")
                    self.assertIn("pay_ORPHAN", message.body)
                else:
                    with alert_recipients():
                        self.run_command()
                    self.assertEqual(mail.outbox, [])

    def test_each_captured_family_status_matching_a_pending_order_alerts(self):
        client = self.gateway()
        local = self.order(
            payment_id="pay_PENDING1",
            gateway_order_id="order_PENDING1",
            status="pending",
            payment_status="pending",
        )
        for gateway_status in ("captured", "partially_refunded", "refunded"):
            with self.subTest(gateway_status=gateway_status):
                self.reset_alert_channel()
                client.payment.all.return_value = {
                    "items": [
                        self.gateway_payment(
                            id="pay_PENDING1",
                            order_id="order_PENDING1",
                            status=gateway_status,
                        )
                    ]
                }
                # #86 N1: matched to a pending local order with the full
                # balance still locally outstanding, every captured-family
                # gateway status is the held class now (the local ledger,
                # not the gateway status word, decides what is owed).
                message = self.assert_divergence("held capture without refund")
                self.assertIn(f"order #{local.id}", message.body)
                self.assertIn("900.00", message.body)

    def test_gateway_listing_is_paginated(self):
        client = self.gateway()
        page = [
            self.gateway_payment(
                id=f"pay_AUTH{i}", order_id=f"order_AUTH{i}", status="authorized"
            )
            for i in range(command_module.PAGE_SIZE)
        ]
        lookback = [{"items": []}] * 7  # the second-capture listings, one a day
        client.payment.all.side_effect = [*lookback, {"items": page}, {"items": []}]
        with alert_recipients():
            self.run_command()
        # 7 lookback listings, then the two pages of the window.
        self.assertEqual(client.payment.all.call_count, 9)
        self.assertEqual(
            [c.args[0]["skip"] for c in client.payment.all.call_args_list[-2:]],
            [0, command_module.PAGE_SIZE],
        )
        self.assertEqual(mail.outbox, [])

    def test_a_listing_past_the_page_cap_is_refused_not_truncated(self):
        client = self.gateway()
        page = [
            self.gateway_payment(
                id=f"pay_AUTH{i}", order_id=f"order_AUTH{i}", status="authorized"
            )
            for i in range(command_module.PAGE_SIZE)
        ]
        client.payment.all.return_value = {"items": page}
        with mock.patch.object(command_module, "MAX_PAGES", 1):
            with alert_recipients(), self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("exceeded", str(caught.exception))
        self.assertEqual(mail.outbox, [])

    def test_a_listing_without_an_items_list_is_refused(self):
        client = self.gateway()
        client.payment.all.return_value = {"count": 0}
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("no items list", str(caught.exception))
        self.assertEqual(mail.outbox, [])

    def test_a_listing_with_a_malformed_item_is_refused(self):
        client = self.gateway()
        client.payment.all.return_value = {"items": ["not-a-payment"]}
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("without an id", str(caught.exception))
        self.assertEqual(mail.outbox, [])

    def test_a_listing_item_without_an_id_is_refused(self):
        client = self.gateway()
        client.refund.all.return_value = {"items": [{"payment_id": "pay_X"}]}
        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command()
        self.assertIn("without an id", str(caught.exception))
        self.assertEqual(mail.outbox, [])


@tag("ops")
class HeldCaptureTests(ReconcilePaymentsBase):
    def test_held_captures_alert_while_a_balance_remains_refundable(self):
        # task: T-20261210-006 — a held capture (order still pending, money
        # captured, no sale committed) must surface as a divergence until
        # its settled refund balance covers the total. Clean rows run
        # first because rows accumulate inside one test method.
        client = self.gateway()
        payments = {}
        refunds = {}

        def gateway_payment_for(payment_id, gateway_order_id, status="captured"):
            payment = self.gateway_payment(
                id=payment_id, order_id=gateway_order_id, status=status
            )
            payments[payment_id] = payment
            return payment

        # A successful capture (confirmed) is not a held capture.
        with self.subTest(case="successful capture is clean"):
            self.reset_alert_channel()
            self.order(
                payment_id="pay_OKHELD",
                gateway_order_id="order_OKHELD",
                status="confirmed",
                payment_status="captured",
            )
            gateway_payment_for("pay_OKHELD", "order_OKHELD")
            client.payment.fetch.side_effect = fetch_by_id(payments)
            client.payment.all.return_value = {"items": list(payments.values())}
            client.refund.all.return_value = {"items": []}
            with alert_recipients():
                self.run_command()
            self.assertEqual(mail.outbox, [])

        # A fully refunded hold has no outstanding compensation.
        with self.subTest(case="fully refunded hold is clean"):
            self.reset_alert_channel()
            held = self.order(
                payment_id="pay_HELDFULL",
                gateway_order_id="order_HELDFULL",
                status="pending",
                payment_status="refunded",
            )
            self.refund(
                held,
                gateway_refund_id="rfnd_HELDFULL",
                amount="900.00",
                status=Refund.Status.PROCESSED,
            )
            refunds["rfnd_HELDFULL"] = {
                "id": "rfnd_HELDFULL",
                "amount": 90000,
                "currency": "INR",
            }
            gateway_payment_for("pay_HELDFULL", "order_HELDFULL", status="refunded")
            client.payment.fetch.side_effect = fetch_by_id(payments)
            client.refund.fetch.side_effect = fetch_by_id(refunds)
            client.payment.all.return_value = {"items": list(payments.values())}
            client.refund.all.return_value = {"items": list(refunds.values())}
            with alert_recipients():
                self.run_command()
            self.assertEqual(mail.outbox, [])

        # A held capture with no refund alerts on the full balance.
        with self.subTest(case="held capture without a refund alerts"):
            self.reset_alert_channel()
            held = self.order(
                payment_id="pay_HELD900",
                gateway_order_id="order_HELD900",
                status="pending",
                payment_status="captured",
            )
            gateway_payment_for("pay_HELD900", "order_HELD900")
            client.payment.fetch.side_effect = fetch_by_id(payments)
            client.payment.all.return_value = {"items": list(payments.values())}
            message = self.assert_divergence("held capture without refund")
            self.assertIn(f"order #{held.id}", message.body)
            self.assertIn("900.00", message.body)

        # A partially refunded hold alerts on the settled remainder.
        with self.subTest(case="partially refunded hold alerts on the remainder"):
            self.reset_alert_channel()
            held = self.order(
                payment_id="pay_HELDPART",
                gateway_order_id="order_HELDPART",
                status="pending",
                payment_status="partially_refunded",
            )
            self.refund(
                held,
                gateway_refund_id="rfnd_HELDPART",
                amount="100.00",
                status=Refund.Status.PROCESSED,
            )
            refunds["rfnd_HELDPART"] = {
                "id": "rfnd_HELDPART",
                "amount": 10000,
                "currency": "INR",
            }
            gateway_payment_for(
                "pay_HELDPART", "order_HELDPART", status="partially_refunded"
            )
            client.payment.fetch.side_effect = fetch_by_id(payments)
            client.refund.fetch.side_effect = fetch_by_id(refunds)
            client.payment.all.return_value = {"items": list(payments.values())}
            client.refund.all.return_value = {"items": list(refunds.values())}
            message = self.assert_divergence("held capture without refund")
            self.assertIn(f"order #{held.id}", message.body)
            self.assertIn("800.00", message.body)

    def test_cancelled_held_capture_alerts_while_a_balance_remains(self):
        # #86 S2/G4: a transition-refused capture binds held on a cancelled
        # order; the retained held stamp keeps it in the held class until
        # settled refunds cover the total.
        client = self.gateway()
        held = self.order(
            payment_id="pay_G4HELD",
            gateway_order_id="order_G4HELD",
            status="cancelled",
            payment_status="captured",
        )
        Order.objects.filter(pk=held.pk).update(held_for_refund_at=timezone.now())
        payment = self.gateway_payment(
            id="pay_G4HELD", order_id="order_G4HELD", status="captured"
        )
        client.payment.fetch.side_effect = fetch_by_id({"pay_G4HELD": payment})
        client.payment.all.return_value = {"items": [payment]}
        client.refund.all.return_value = {"items": []}
        message = self.assert_divergence("held capture without refund")
        self.assertIn(f"order #{held.id}", message.body)
        self.assertIn("900.00", message.body)
        self.assertIn("cancelled", message.body)

    def test_fully_refunded_cancelled_held_capture_is_clean(self):
        # #86 S2/G4 stamp arm: once settled refunds cover the total the
        # payment dimension leaves the captured-money set, so a settled
        # cancelled hold alerts nowhere.
        client = self.gateway()
        held = self.order(
            payment_id="pay_G4DONE",
            gateway_order_id="order_G4DONE",
            status="cancelled",
            payment_status="refunded",
        )
        Order.objects.filter(pk=held.pk).update(held_for_refund_at=timezone.now())
        self.refund(
            held,
            gateway_refund_id="rfnd_G4DONE",
            amount="900.00",
            status=Refund.Status.PROCESSED,
        )
        payment = self.gateway_payment(
            id="pay_G4DONE", order_id="order_G4DONE", status="refunded"
        )
        refund_payload = {
            "id": "rfnd_G4DONE",
            "amount": 90000,
            "currency": "INR",
        }
        client.payment.fetch.side_effect = fetch_by_id({"pay_G4DONE": payment})
        client.refund.fetch.side_effect = fetch_by_id({"rfnd_G4DONE": refund_payload})
        client.payment.all.return_value = {"items": [payment]}
        client.refund.all.return_value = {"items": [refund_payload]}
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])

    def test_ic5_gateway_side_paid_at_null_orphan_reports_one_held_line(self):
        # #86 N1: the local window keys on paid_at, so a pre-bind orphan
        # (paid_at NULL, payment_status pending, matched only by the
        # gateway order id) is invisible locally; the gateway side reports
        # it held, exactly one line, and not also as gateway-without-local.
        client = self.gateway()
        orphan = self.order(
            payment_id=None,
            gateway_order_id="order_ORPHAN9",
            status="pending",
            payment_status="pending",
            paid_at=None,
        )
        client.payment.all.return_value = {
            "items": [self.gateway_payment(id="pay_ORPHAN9", order_id="order_ORPHAN9")]
        }
        message = self.assert_divergence("held capture without refund")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(message.body.count(f"order #{orphan.id}"), 1)
        self.assertIn("900.00", message.body)

    def test_ic5_two_gateway_payments_for_one_orphan_report_one_held_line(self):
        # Deduped by order id: two captured gateway payments naming the same
        # gateway order still produce exactly one held line for that order.
        client = self.gateway()
        orphan = self.order(
            payment_id=None,
            gateway_order_id="order_DUP9",
            status="pending",
            payment_status="pending",
            paid_at=None,
        )
        client.payment.all.return_value = {
            "items": [
                self.gateway_payment(id="pay_DUP9A", order_id="order_DUP9"),
                self.gateway_payment(id="pay_DUP9B", order_id="order_DUP9"),
            ]
        }
        message = self.assert_divergence("held capture without refund")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(message.body.count(f"order #{orphan.id}"), 1)

    def test_ic5_local_side_held_reports_exactly_one_line(self):
        # A locally bound held row (pending + captured + paid_at in window)
        # with its gateway payment present reports once, from the local
        # side; the gateway side must not add a second held line.
        client = self.gateway()
        held = self.order(
            payment_id="pay_LOCAL9",
            gateway_order_id="order_LOCAL9",
            status="pending",
            payment_status="captured",
        )
        client.payment.fetch.return_value = self.gateway_payment(
            id="pay_LOCAL9", order_id="order_LOCAL9"
        )
        client.payment.all.return_value = {
            "items": [self.gateway_payment(id="pay_LOCAL9", order_id="order_LOCAL9")]
        }
        message = self.assert_divergence("held capture without refund")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(message.body.count(f"order #{held.id}"), 1)
        self.assertIn("900.00", message.body)

    def test_ic5_gateway_orphan_outstanding_is_net_of_processed_refunds(self):
        client = self.gateway()
        orphan = self.order(
            payment_id="pay_NET9",
            gateway_order_id="order_NET9",
            status="pending",
            payment_status="pending",
            paid_at=None,
        )
        self.refund(
            orphan,
            gateway_refund_id="rfnd_NET9",
            amount="100.00",
            status=Refund.Status.PROCESSED,
        )
        client.payment.all.return_value = {
            "items": [
                self.gateway_payment(
                    id="pay_NET9",
                    order_id="order_NET9",
                    status="partially_refunded",
                )
            ]
        }
        client.refund.all.return_value = {
            "items": [{"id": "rfnd_NET9", "amount": 10000, "currency": "INR"}]
        }
        client.refund.fetch.side_effect = fetch_by_id(
            {
                "rfnd_NET9": {
                    "id": "rfnd_NET9",
                    "amount": 10000,
                    "currency": "INR",
                }
            }
        )
        message = self.assert_divergence("held capture without refund")
        self.assertIn(f"order #{orphan.id}", message.body)
        self.assertIn("800.00", message.body)

    def test_ic5_fully_settled_orphan_is_not_reported_held(self):
        # Outstanding zero (settled refunds cover the total): no held line;
        # the capture still has no locally captured order, so the
        # gateway-without-local class carries it.
        client = self.gateway()
        orphan = self.order(
            payment_id="pay_SETTLED9",
            gateway_order_id="order_SETTLED9",
            status="pending",
            payment_status="pending",
            paid_at=None,
        )
        self.refund(
            orphan,
            gateway_refund_id="rfnd_SETTLED9",
            amount="900.00",
            status=Refund.Status.PROCESSED,
        )
        client.payment.all.return_value = {
            "items": [
                self.gateway_payment(
                    id="pay_SETTLED9",
                    order_id="order_SETTLED9",
                    status="refunded",
                )
            ]
        }
        client.refund.all.return_value = {
            "items": [{"id": "rfnd_SETTLED9", "amount": 90000, "currency": "INR"}]
        }
        client.refund.fetch.side_effect = fetch_by_id(
            {
                "rfnd_SETTLED9": {
                    "id": "rfnd_SETTLED9",
                    "amount": 90000,
                    "currency": "INR",
                }
            }
        )
        message = self.assert_divergence("gateway capture without local")
        self.assertIn(f"order #{orphan.id}", message.body)
        self.assertEqual(len(mail.outbox), 1)

    def test_ic5_mismatched_gateway_capture_is_not_reported_held(self):
        # Amount the gateway actually charged (99999) is not this order's
        # 900.00, so the held balance must not be stated from the local
        # total; the gateway-without-local line carries the real figure.
        client = self.gateway()
        orphan = self.order(
            payment_id="pay_MISM9",
            gateway_order_id="order_MISM9",
            status="pending",
            payment_status="pending",
            paid_at=None,
        )
        client.payment.all.return_value = {
            "items": [
                self.gateway_payment(
                    id="pay_MISM9", order_id="order_MISM9", amount=99999
                )
            ]
        }
        message = self.assert_divergence("gateway capture without local")
        self.assertIn(f"order #{orphan.id}", message.body)
        self.assertIn("99999", message.body)
        self.assertEqual(len(mail.outbox), 1)

    def test_ic5_cod_order_matched_at_gateway_is_not_reported_held(self):
        # COD has no gateway money by construction: a captured gateway
        # payment naming a COD order stays gateway-without-local, never
        # held (there is no prepaid capture to refund).
        client = self.gateway()
        cod = self.order(
            payment_id="pay_COD9",
            gateway_order_id="order_COD9",
            status="pending",
            payment_status="pending",
            payment_method="cod",
            paid_at=None,
        )
        client.payment.all.return_value = {
            "items": [self.gateway_payment(id="pay_COD9", order_id="order_COD9")]
        }
        message = self.assert_divergence("gateway capture without local")
        self.assertIn(f"order #{cod.id}", message.body)
        self.assertEqual(len(mail.outbox), 1)


@tag("ops")
class AmountCurrencyTests(ReconcilePaymentsBase):
    def test_amount_mismatch_alerts(self):
        client = self.gateway()
        order = self.order()
        client.payment.fetch.return_value = self.gateway_payment(amount=89999)
        message = self.assert_divergence("amount or currency mismatch")
        self.assertIn(f"order #{order.id}", message.body)
        self.assertIn("89999", message.body)

    def test_currency_mismatch_alerts(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.return_value = self.gateway_payment(currency="USD")
        message = self.assert_divergence("amount or currency mismatch")
        self.assertIn("USD", message.body)

    def test_a_gateway_amount_that_is_not_integer_minor_units_alerts(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.return_value = self.gateway_payment(amount="90000")
        message = self.assert_divergence("amount or currency mismatch")
        self.assertIn("not integer minor units", message.body)

    def test_a_fractional_local_amount_is_reported_not_rounded(self):
        client = self.gateway()
        order = self.order(total="1000.60")
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        # 1001 is exactly what a silent HALF_EVEN conversion of 1000.60 JPY
        # would compare against; the guard must report the amount instead.
        client.payment.fetch.return_value = self.gateway_payment(
            amount=1001, currency="JPY"
        )
        message = self.assert_divergence("amount or currency mismatch")
        self.assertIn(f"order #{order.id}", message.body)
        self.assertIn("not a whole number of minor units", message.body)


@tag("ops")
class RefundDivergenceTests(ReconcilePaymentsBase):
    def test_processed_refund_without_a_gateway_id_alerts(self):
        client = self.gateway()
        refund = self.refund(self.order(payment_status="pending", status="pending"))
        message = self.assert_divergence("refund mismatch")
        self.assertIn(f"refund #{refund.id}", message.body)
        client.payment.fetch.assert_not_called()

    def test_local_refund_the_gateway_does_not_have_alerts(self):
        client = self.gateway()
        self.refund(
            self.order(payment_status="pending", status="pending"),
            gateway_refund_id="rfnd_GONE",
        )
        client.refund.fetch.side_effect = razorpay.errors.BadRequestError(
            "The refund id provided does not exist"
        )
        message = self.assert_divergence("refund mismatch")
        self.assertIn("rfnd_GONE", message.body)

    def test_gateway_refund_with_no_local_row_alerts(self):
        client = self.gateway()
        client.refund.all.return_value = {
            "items": [
                {
                    "id": "rfnd_ORPHAN",
                    "payment_id": "pay_ORPHAN",
                    "amount": 10000,
                    "currency": "INR",
                }
            ]
        }
        message = self.assert_divergence("refund mismatch")
        self.assertIn("rfnd_ORPHAN", message.body)

    def test_refund_amount_mismatch_alerts(self):
        client = self.gateway()
        refund = self.refund(
            self.order(payment_status="pending", status="pending"),
            gateway_refund_id="rfnd_TEST1",
        )
        client.refund.fetch.return_value = {
            "id": "rfnd_TEST1",
            "amount": 9999,
            "currency": "INR",
        }
        message = self.assert_divergence("refund mismatch")
        self.assertIn(f"refund #{refund.id}", message.body)
        self.assertIn("9999", message.body)

    def test_a_pending_refund_without_a_gateway_id_is_not_reported(self):
        self.gateway()
        self.refund(
            self.order(payment_status="pending", status="pending"),
            status=Refund.Status.PENDING,
        )
        with alert_recipients():
            self.run_command()
        self.assertEqual(mail.outbox, [])


@tag("ops")
class AlertChannelTests(ReconcilePaymentsBase):
    def _seed_all_classes(self):
        client = self.gateway()
        missing = self.order(payment_id="pay_MISSING", gateway_order_id="order_MISSING")
        mismatched = self.order(
            payment_id="pay_MISMATCH", gateway_order_id="order_MISMATCH"
        )
        client.payment.fetch.side_effect = fetch_by_id(
            {
                "pay_MISSING": razorpay.errors.BadRequestError("gone"),
                "pay_MISMATCH": self.gateway_payment(
                    id="pay_MISMATCH",
                    order_id="order_MISMATCH",
                    amount=1,
                ),
            }
        )
        client.payment.all.return_value = {
            "items": [self.gateway_payment(id="pay_ORPHAN", order_id="order_ORPHAN")]
        }
        self.refund(missing)
        return client, missing, mismatched

    def test_one_alert_per_divergence_class(self):
        self._seed_all_classes()
        with alert_recipients(), self.assertRaises(CommandError):
            self.run_command()
        self.assertEqual(len(mail.outbox), 4)
        subjects = sorted(message.subject for message in mail.outbox)
        self.assertEqual(len(set(subjects)), 4)
        self.assertEqual(
            subjects,
            [
                "Payment reconciliation divergence: amount or currency mismatch",
                "Payment reconciliation divergence: gateway capture without local "
                "captured order",
                "Payment reconciliation divergence: local capture without gateway "
                "payment",
                "Payment reconciliation divergence: refund mismatch",
            ],
        )

    def test_alerts_disabled_still_exits_nonzero(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.side_effect = razorpay.errors.BadRequestError("gone")
        with alert_recipients(""), self.assertRaises(CommandError):
            self.run_command()
        self.assertEqual(mail.outbox, [])

    def test_verbosity_zero_still_detects_and_exits_nonzero(self):
        client = self.gateway()
        self.order()
        client.payment.fetch.side_effect = razorpay.errors.BadRequestError("gone")
        with alert_recipients(), self.assertRaises(CommandError):
            self.run_command(verbosity=0)

    def test_no_writes_to_business_state(self):
        self._seed_all_classes()
        orders_before = list(
            Order.objects.values_list("id", "payment_status", "razorpay_payment_id")
        )
        refunds_before = list(
            Refund.objects.values_list("id", "status", "gateway_refund_id", "amount")
        )
        with alert_recipients():
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaises(CommandError):
                    self.run_command()
        writes = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"]
            .lstrip()
            .upper()
            .startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        ]
        self.assertEqual(writes, [])
        self.assertEqual(
            list(
                Order.objects.values_list("id", "payment_status", "razorpay_payment_id")
            ),
            orders_before,
        )
        self.assertEqual(
            list(
                Refund.objects.values_list(
                    "id", "status", "gateway_refund_id", "amount"
                )
            ),
            refunds_before,
        )


@tag("ops")
class ArgumentTests(ReconcilePaymentsBase):
    def test_invalid_since_is_refused_before_any_gateway_call(self):
        client = self.gateway()
        with self.assertRaises(CommandError):
            self.run_command(since="not-a-date")
        client.payment.all.assert_not_called()

    def test_inverted_window_is_refused_before_any_gateway_call(self):
        client = self.gateway()
        with self.assertRaises(CommandError):
            self.run_command(
                since="2026-11-02T00:00:00+00:00",
                until="2026-11-01T00:00:00+00:00",
            )
        client.payment.all.assert_not_called()

    @override_settings(RAZORPAY_KEY_ID=None, RAZORPAY_KEY_SECRET=None)
    def test_missing_credentials_are_refused_before_the_client_is_built(self):
        with mock.patch.object(razorpay, "Client") as client_class:
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        client_class.assert_not_called()
        self.assertIn("RAZORPAY_KEY_ID", str(caught.exception))

    def test_datetime_objects_are_accepted_as_window_bounds(self):
        self.gateway()
        now = timezone.now()
        with alert_recipients():
            self.run_command(
                since=now - timedelta(hours=1), until=now + timedelta(hours=1)
            )
        self.assertEqual(mail.outbox, [])

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_a_naive_window_bound_is_read_in_the_current_timezone(self):
        # The bounds below are wall-clock in Asia/Kolkata (UTC+05:30), so
        # 2026-11-01 00:00 naive is 2026-10-31 18:30 UTC. The inside row
        # (19:00 UTC) is therefore only selected when make_aware uses the
        # CURRENT timezone; read as UTC, the same bounds select neither row.
        # This is a real in/out classification, not just "nothing raised".
        client = self.gateway()
        inside = self.order(
            payment_id="pay_INSIDE",
            gateway_order_id="order_INSIDE",
            paid_at=datetime(2026, 10, 31, 19, 0, tzinfo=UTC),
        )
        outside = self.order(
            payment_id="pay_OUTSIDE",
            gateway_order_id="order_OUTSIDE",
            paid_at=datetime(2026, 10, 31, 17, 0, tzinfo=UTC),
        )
        client.payment.fetch.side_effect = razorpay.errors.BadRequestError("gone")
        naive_since = datetime(2026, 11, 1, 0, 0)
        naive_until = datetime(2026, 11, 2, 0, 0)

        message = self.assert_divergence(
            "local capture without gateway payment",
            since=naive_since,
            until=naive_until,
        )
        self.assertIn(f"order #{inside.id}", message.body)
        self.assertNotIn(f"order #{outside.id}", message.body)
        client.payment.fetch.assert_called_once_with(
            "pay_INSIDE", timeout=settings.RAZORPAY_TIMEOUT
        )

        # The same naive bounds resolved in UTC select no local row at all:
        # the timezone, not the wall clock, is what decides the window.
        self.reset_alert_channel()
        with override_settings(TIME_ZONE="UTC"), alert_recipients():
            self.run_command(since=naive_since, until=naive_until)
        self.assertEqual(mail.outbox, [])


@tag("ops")
class SecondCaptureTests(ReconcilePaymentsBase):
    """A second captured payment on an order already bound to another one."""

    SUBJECT = "was paid twice"

    def extra(self, payment_id="pay_EXTRA", **overrides):
        overrides.setdefault("created_at", self.ago(hours=1))
        return self.gateway_payment(id=payment_id, **overrides)

    def ago(self, **delta):
        return int((timezone.now() - timedelta(**delta)).timestamp())

    def paid_order_and_gateway(self, *extras):
        """One paid order; the gateway filters its listing by the window."""
        client = self.gateway()
        order = self.order()
        Order.objects.filter(pk=order.pk).update(order_number="ORD-2026-TWICE01")
        order.refresh_from_db()
        bound = self.gateway_payment(created_at=self.ago(hours=1))
        self.payments = [bound, *extras]

        def listing(params, **_kwargs):
            rows = [
                p
                for p in self.payments
                if params["from"] <= p["created_at"] <= params["to"]
            ]
            return {"items": rows[params["skip"] :][: params["count"]]}

        client.payment.all.side_effect = listing
        client.payment.fetch.return_value = bound
        return client, order

    def reconcile(self):
        """One run; the cooldown is cleared so only the durable record dedups."""
        self.reset_alert_channel()
        error = None
        with alert_recipients():
            try:
                self.run_command()
            except CommandError as exc:
                error = exc
        return [m for m in mail.outbox if self.SUBJECT in m.subject], error

    def told(self, order):
        return [
            e.detail["gateway_payment_id"]
            for e in AuditEvent.objects.filter(
                order=order, event_type="payment.second_capture_alerted"
            )
        ]

    def test_an_extra_capture_the_webhook_never_reported_alerts_once(self):
        self.buyer.email = "buyer.private@example.com"
        self.buyer.save(update_fields=["email"])
        _, order = self.paid_order_and_gateway(self.extra(amount=90000))
        before = Order.objects.filter(pk=order.pk).values().get()

        mails, error = self.reconcile()

        self.assertEqual(len(mails), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mails[0].to, ["staff@x.com"])
        for text in (
            order.order_number,
            "pay_TEST1",
            "pay_EXTRA",
            "900.00 INR",
            "docs/held-payments.md",
        ):
            self.assertIn(text, mails[0].body)
        for private in ("Buyer Person", "9876543210", "Rose Lane", "buyer.private@"):
            self.assertNotIn(private, mails[0].body + mails[0].subject)
        self.assertIn("1 payment reconciliation divergence", str(error))
        self.assertEqual(self.told(order), ["pay_EXTRA"])

        for _ in range(2):
            mails, error = self.reconcile()
            self.assertEqual(mails, [])
            # Still owed, so the run still does not read as clean.
            self.assertIn("1 payment reconciliation divergence", str(error))
        self.assertEqual(self.told(order), ["pay_EXTRA"])
        self.assertEqual(Order.objects.filter(pk=order.pk).values().get(), before)
        self.assertFalse(Refund.objects.exists())
        razorpay.Client.return_value.refund.create.assert_not_called()

    def test_each_extra_capture_gets_its_own_alert(self):
        _, order = self.paid_order_and_gateway(self.extra("pay_X1"))
        mails, _ = self.reconcile()
        self.assertEqual(len(mails), 1)

        self.payments.append(self.extra("pay_X2"))
        mails, _ = self.reconcile()

        self.assertEqual(len(mails), 1)
        self.assertIn("pay_X2", mails[0].body)
        self.assertNotIn("pay_X1", mails[0].body)
        self.assertEqual(sorted(self.told(order)), ["pay_X1", "pay_X2"])

    def test_only_money_still_held_on_a_second_payment_alerts(self):
        # The bound payment and its replay, a failed and an authorized attempt,
        # and two refunded extras are quiet; one held extra is the control.
        _, order = self.paid_order_and_gateway(
            self.gateway_payment(created_at=self.ago(hours=1)),
            self.extra("pay_FAILED", status="failed"),
            self.extra("pay_AUTH", status="authorized"),
            self.extra("pay_REFUNDED", status="refunded", amount_refunded=90000),
            self.extra("pay_FULL_BY_AMOUNT", amount_refunded=90000),
            self.extra("pay_HELD"),
        )

        mails, _ = self.reconcile()

        self.assertEqual(len(mails), 1)
        self.assertIn("pay_HELD", mails[0].body)
        self.assertEqual(self.told(order), ["pay_HELD"])

    def test_a_partly_refunded_extra_reports_what_is_still_held(self):
        self.paid_order_and_gateway(self.extra(amount_refunded=10000))

        mails, _ = self.reconcile()

        self.assertIn("800.00 INR", mails[0].body)

    def test_a_payment_bound_to_another_order_is_not_an_extra(self):
        self.order(payment_id="pay_OTHER", gateway_order_id="order_OTHER")
        _, order = self.paid_order_and_gateway(
            self.extra("pay_OTHER"), self.extra("pay_HELD")
        )

        self.reconcile()

        self.assertEqual(self.told(order), ["pay_HELD"])

    def test_an_order_with_no_bound_payment_has_no_second_one(self):
        unbound = self.order(
            payment_id=None,
            gateway_order_id="order_UNBOUND",
            status="pending",
            payment_status="pending",
        )
        _, order = self.paid_order_and_gateway(
            self.extra("pay_FIRST", order_id="order_UNBOUND"), self.extra("pay_HELD")
        )

        mails, _ = self.reconcile()

        self.assertEqual(len(mails), 1)
        self.assertEqual(self.told(unbound), [])
        self.assertEqual(self.told(order), ["pay_HELD"])

    def test_it_looks_back_seven_days_so_missed_runs_do_not_lose_it(self):
        _, order = self.paid_order_and_gateway(
            self.extra("pay_6D", created_at=self.ago(days=6, hours=23)),
            self.extra("pay_8D", created_at=self.ago(days=8)),
        )

        self.reconcile()

        self.assertEqual(self.told(order), ["pay_6D"])

    def test_every_page_of_a_busy_day_is_read(self):
        noise = [
            self.extra(f"pay_F{n}", status="failed")
            for n in range(command_module.PAGE_SIZE)
        ]
        _, order = self.paid_order_and_gateway(*noise, self.extra("pay_PAGE2"))

        self.reconcile()

        self.assertEqual(self.told(order), ["pay_PAGE2"])

    def test_an_alert_that_fails_to_send_is_retried_and_changes_nothing(self):
        _, order = self.paid_order_and_gateway(self.extra())
        before = Order.objects.filter(pk=order.pk).values().get()

        with mock.patch.object(
            notifications, "send_email", side_effect=OSError("smtp down")
        ):
            mails, error = self.reconcile()
        self.assertEqual(mails, [])
        self.assertIn("1 payment reconciliation divergence", str(error))
        self.assertEqual(self.told(order), [])
        self.assertEqual(Order.objects.filter(pk=order.pk).values().get(), before)

        mails, _ = self.reconcile()
        self.assertEqual(len(mails), 1)
        self.assertEqual(self.told(order), ["pay_EXTRA"])

    def test_no_recipients_records_nothing_so_the_alert_is_still_owed(self):
        _, order = self.paid_order_and_gateway(self.extra())
        with alert_recipients(""), self.assertRaises(CommandError):
            self.run_command()
        self.assertEqual(self.told(order), [])

        mails, _ = self.reconcile()

        self.assertEqual(len(mails), 1)

    def test_a_failure_elsewhere_in_the_run_does_not_silence_it(self):
        client, order = self.paid_order_and_gateway(self.extra())
        client.refund.all.side_effect = razorpay.errors.ServerError("gateway 500")

        mails, error = self.reconcile()

        self.assertEqual(len(mails), 1)
        self.assertIn("gateway read failed", str(error))

    def test_a_failed_older_day_keeps_newer_finds_and_the_other_checks(self):
        client, order = self.paid_order_and_gateway(self.extra())
        listing = client.payment.all.side_effect
        old = self.ago(days=3)

        def flaky(params, **kwargs):
            if params["to"] < old:
                raise razorpay.errors.ServerError("gateway 500")
            return listing(params, **kwargs)

        client.payment.all.side_effect = flaky
        Order.objects.filter(pk=order.pk).update(total_amount=Decimal("901.00"))
        out = StringIO()

        self.reset_alert_channel()
        with alert_recipients(), self.assertRaises(CommandError):
            self.run_command(stdout=out)

        subjects = " | ".join(m.subject for m in mail.outbox)
        self.assertIn(self.SUBJECT, subjects)
        self.assertIn("amount or currency mismatch", subjects)

    def test_an_incomplete_lookback_is_never_reported_clean(self):
        client, _ = self.paid_order_and_gateway()
        listing = client.payment.all.side_effect
        old = self.ago(days=3)

        def flaky(params, **kwargs):
            if params["to"] < old:
                raise razorpay.errors.ServerError("gateway 500")
            return listing(params, **kwargs)

        client.payment.all.side_effect = flaky
        out = StringIO()

        with alert_recipients(), self.assertRaises(CommandError) as caught:
            self.run_command(stdout=out)

        self.assertIn("gateway read failed", str(caught.exception))
        self.assertNotIn("no divergences found", out.getvalue())

    def test_an_order_without_a_number_is_named_by_its_id(self):
        _, order = self.paid_order_and_gateway(self.extra())
        Order.objects.filter(pk=order.pk).update(order_number=None)

        mails, _ = self.reconcile()

        self.assertIn(f"Order #{order.id} was paid twice", mails[0].subject)

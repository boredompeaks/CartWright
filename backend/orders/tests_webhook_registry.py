"""P3 webhook handler registry pins.

Core owns dedup/replay and the insert+apply transaction; a handler only
returns an Outcome. These pins prove the builtins are the registered
handlers, a novel type reaches a test-registered handler exactly once,
a raising handler rolls the delivery back for redelivery, an unknown
type stays recorded-only, and displacing a builtin trips orders.E003.
"""

from django.test import tag

from orders import checks as orders_checks
from orders import webhooks
from orders.models import PaymentEvent
from orders.tests_webhooks import WebhookTestCase

NOVEL_TYPE = "payment.authorized"


@tag("orders")
class WebhookRegistryTests(WebhookTestCase):
    def setUp(self):
        super().setUp()
        self._saved_handlers = dict(webhooks.WEBHOOK_HANDLERS)

    def tearDown(self):
        webhooks.WEBHOOK_HANDLERS.clear()
        webhooks.WEBHOOK_HANDLERS.update(self._saved_handlers)
        super().tearDown()

    def _body(self, event_type):
        return {
            "event": event_type,
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_REGISTRY1",
                        "order_id": "order_REGISTRY1",
                        "amount": 100,
                        "currency": "INR",
                    }
                }
            },
        }

    def test_core_builtins_are_registered_by_identity(self):
        self.assertIs(
            webhooks.WEBHOOK_HANDLERS["payment.captured"], webhooks._apply_captured
        )
        self.assertIs(
            webhooks.WEBHOOK_HANDLERS["payment.refunded"], webhooks._apply_refunded
        )
        self.assertIs(
            webhooks.WEBHOOK_HANDLERS["refund.processed"], webhooks._apply_refunded
        )
        self.assertIs(
            webhooks.WEBHOOK_HANDLERS["refund.failed"], webhooks._apply_refund_failed
        )
        self.assertEqual(
            set(webhooks._CORE_WEBHOOK_HANDLERS),
            {
                "payment.captured",
                "payment.refunded",
                "refund.processed",
                "refund.failed",
            },
        )

    def test_novel_handler_receives_delivery_once_on_duplicate(self):
        calls = []

        def handler(event, body):
            calls.append((event.event_id, event.event_type, body["event"]))
            return PaymentEvent.Outcome.APPLIED

        webhooks.register_webhook_handler(NOVEL_TYPE, handler)
        body = self._body(NOVEL_TYPE)

        first = self.deliver(body, event_id="evt_REGISTRY_NOVEL")
        second = self.deliver(body, event_id="evt_REGISTRY_NOVEL")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["outcome"], PaymentEvent.Outcome.APPLIED)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "duplicate")
        self.assertEqual(calls, [("evt_REGISTRY_NOVEL", NOVEL_TYPE, NOVEL_TYPE)])
        event = PaymentEvent.objects.get(event_id="evt_REGISTRY_NOVEL")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(PaymentEvent.objects.count(), 1)

    def test_raising_handler_rolls_back_and_redelivery_succeeds(self):
        def broken(event, body):
            raise RuntimeError("agency handler exploded")

        webhooks.register_webhook_handler(NOVEL_TYPE, broken)
        body = self._body(NOVEL_TYPE)
        self.client.raise_request_exception = False
        self.addCleanup(setattr, self.client, "raise_request_exception", True)

        response = self.deliver(body, event_id="evt_REGISTRY_RAISES")

        self.assertEqual(response.status_code, 500)
        self.assertFalse(
            PaymentEvent.objects.filter(event_id="evt_REGISTRY_RAISES").exists()
        )

        def fixed(event, body):
            return PaymentEvent.Outcome.APPLIED

        webhooks.register_webhook_handler(NOVEL_TYPE, fixed)
        self.client.raise_request_exception = True
        response = self.deliver(body, event_id="evt_REGISTRY_RAISES")

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_REGISTRY_RAISES")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)

    def test_unknown_type_stays_recorded_only(self):
        self.assertNotIn(NOVEL_TYPE, webhooks.WEBHOOK_HANDLERS)

        with self.assertLogs("orders.webhooks", level="INFO") as logs:
            response = self.deliver(
                self._body(NOVEL_TYPE), event_id="evt_REGISTRY_UNKNOWN"
            )

        self.assertIn(
            "INFO:orders.webhooks:Payment webhook evt_REGISTRY_UNKNOWN: "
            "event type 'payment.authorized' has no handler; recorded only",
            logs.output,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["outcome"], PaymentEvent.Outcome.RECORDED)
        event = PaymentEvent.objects.get(event_id="evt_REGISTRY_UNKNOWN")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)

    def test_displaced_core_handler_trips_e003(self):
        def fake(event, body):
            return PaymentEvent.Outcome.REFUSED

        for event_type in (
            "payment.captured",
            "payment.refunded",
            "refund.processed",
        ):
            with self.subTest(event_type=event_type):
                webhooks.register_webhook_handler(event_type, fake)
                errors = orders_checks._provider_adapter_check(None)
                self.assertEqual([error.id for error in errors], ["orders.E003"])
                self.assertEqual(
                    errors[0].msg,
                    "The core webhook handlers are displaced: "
                    f"{event_type}; webhook deliveries cannot be verified "
                    "or applied until they are restored.",
                )
                self.assertEqual(
                    errors[0].hint,
                    "Restore the core webhook handlers in orders.webhooks.",
                )
                webhooks.register_webhook_handler(
                    event_type, webhooks._CORE_WEBHOOK_HANDLERS[event_type]
                )

        self.assertEqual(orders_checks._provider_adapter_check(None), [])

    def test_two_displaced_core_handlers_are_named_in_core_order(self):
        def fake(event, body):
            return PaymentEvent.Outcome.REFUSED

        webhooks.register_webhook_handler("payment.captured", fake)
        webhooks.register_webhook_handler("payment.refunded", fake)

        errors = orders_checks._provider_adapter_check(None)

        self.assertEqual([error.id for error in errors], ["orders.E003"])
        self.assertEqual(
            errors[0].msg,
            "The core webhook handlers are displaced: payment.captured, "
            "payment.refunded; webhook deliveries cannot be verified or "
            "applied until they are restored.",
        )

    def test_missing_core_handler_trips_e003(self):
        del webhooks.WEBHOOK_HANDLERS["payment.captured"]

        errors = orders_checks._provider_adapter_check(None)

        self.assertEqual([error.id for error in errors], ["orders.E003"])
        self.assertEqual(
            errors[0].msg,
            "The core webhook handlers are displaced: payment.captured; "
            "webhook deliveries cannot be verified or applied until they "
            "are restored.",
        )

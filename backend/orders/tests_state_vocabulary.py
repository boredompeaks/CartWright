from django.test import SimpleTestCase, tag

from orders import state as order_state


@tag("orders")
class PaymentMethodWireLiteralTests(SimpleTestCase):
    def test_payment_method_wire_literals(self):
        # Hand-written, never order_state.PAYMENT_METHOD_*: migration 0014 hardcodes these values
        # in the model choices, so the constant is the only thing that may move.
        self.assertEqual(order_state.PAYMENT_METHOD_COD, "cod")
        self.assertEqual(order_state.PAYMENT_METHOD_PREPAID, "prepaid")
        self.assertEqual(
            [value for value, _label in order_state.PAYMENT_METHOD_CHOICES],
            ["prepaid", "cod"],
        )


@tag("orders")
class StatusEventTriggerWireLiteralTests(SimpleTestCase):
    def test_trigger_wire_literals(self):
        # Hand-written, never order_state.TRIGGER_*: a recomputed oracle agrees with a wrong constant
        # from both sides.
        self.assertEqual(order_state.TRIGGER_ORDER_CREATE, "order_create")
        self.assertEqual(order_state.TRIGGER_ADMIN_CHANGE_FORM, "admin_change_form")
        self.assertEqual(order_state.TRIGGER_ADMIN_BULK_ACTION, "admin_bulk_action")
        self.assertEqual(order_state.TRIGGER_PAYMENT_VERIFY, "payment_verify")
        self.assertEqual(order_state.TRIGGER_ADMIN_API_FULFIL, "admin_api_fulfil")
        self.assertEqual(order_state.TRIGGER_ADMIN_API_CANCEL, "admin_api_cancel")
        self.assertEqual(order_state.TRIGGER_PAYMENT_FAILED, "payment_failed")
        self.assertEqual(order_state.TRIGGER_PAYMENT_WEBHOOK, "payment_webhook")

    def test_registered_triggers_are_exactly_the_eight_migration_spellings(self):
        # Values are the migration-recorded contract; labels are display text and deliberately
        # not pinned. Order matters: it is the admin widget order.
        self.assertEqual(
            [value for value, _label in order_state.STATUS_EVENT_TRIGGERS],
            [
                "order_create",
                "admin_change_form",
                "admin_bulk_action",
                "payment_verify",
                "admin_api_fulfil",
                "admin_api_cancel",
                "payment_failed",
                "payment_webhook",
            ],
        )


@tag("orders")
class CapturedVocabularyPinTests(SimpleTestCase):
    """Hand-written literal pins for the derived captured-state sets (#66 S1).

    Every expected set below is written out by hand, never recomputed from
    ``orders.state``: the sets the writers now read (ship gate, coupon holds,
    refund eligibility) must equal the literals they replaced, and a machine
    edit that grows a derivation must fail here by name.
    """

    def test_payment_captured_literal(self):
        # Hand-written: the webhook entity-status gate compares the provider
        # value against this constant, so the spelling is the contract.
        self.assertEqual(order_state.PAYMENT_CAPTURED, "captured")

    def test_captured_money_is_captured_plus_partially_refunded(self):
        self.assertEqual(
            order_state.CAPTURED_MONEY_PAYMENT_STATUSES,
            frozenset({"captured", "partially_refunded"}),
        )

    def test_captured_sale_adds_only_refunded(self):
        self.assertEqual(
            order_state.CAPTURED_SALE_PAYMENT_STATUSES,
            frozenset({"captured", "partially_refunded", "refunded"}),
        )
        self.assertNotEqual(
            order_state.CAPTURED_MONEY_PAYMENT_STATUSES,
            order_state.CAPTURED_SALE_PAYMENT_STATUSES,
        )

    def test_cod_settled_is_the_two_terminal_cod_values(self):
        self.assertEqual(
            order_state.COD_SETTLED_PAYMENT_STATUSES,
            frozenset({"cod_collected", "cod_refused"}),
        )

    def test_refund_targets_are_the_two_post_capture_values(self):
        self.assertEqual(
            order_state.REFUND_TARGET_PAYMENT_STATUSES,
            frozenset({"refunded", "partially_refunded"}),
        )

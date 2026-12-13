"""F0 pins: a new event registers from a test module with zero core edits."""

from decimal import Decimal

from django.core import mail
from django.test import tag
from django.utils import timezone

from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from common.testing import ApiTestCase
from orders.models import Order


class _CaptureChannel:
    name = "capture"

    def __init__(self):
        self.captured = []
        self.failing = False

    def send(self, request):
        if self.failing:
            raise RuntimeError("capture down")
        self.captured.append(request)


@tag("notifications")
class SyntheticEventRegistrationTests(ApiTestCase):
    def test_synthetic_event_delivers_end_to_end(self):
        def handler(ctx):
            return [
                notifications.SendRequest(
                    "email",
                    ctx["recipient"],
                    "username_reminder",
                    f"Widget {ctx['username']} ready",
                    {"username": ctx["username"]},
                )
            ]

        notifications.register_notification_handler(
            "widget.created",
            handler,
            channels=("email",),
            category="catalogue",
            template="username_reminder",
        )
        self.addCleanup(notifications.unregister_notification_handler, "widget.created")

        intent = notifications.enqueue_durable(
            "widget.created",
            {"recipient": "synth@example.com", "username": "synthuser"},
        )
        self.assertIsNotNone(intent)
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)
        self.assertEqual(intent.channel, "email")
        self.assertEqual(len(mail.outbox), 0)
        rows = NotificationOutbox.objects.filter(event_type="widget.created")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().channel, "email")

        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["synth@example.com"])
        self.assertEqual(message.subject, "Widget synthuser ready")
        self.assertEqual(message.body, "Your username is: synthuser")

        # Registry-declared category makes the new event recordable with no
        # enum/choices edit.
        event = AuditEvent.record("widget.created", detail={"widget": "w1"})
        self.assertEqual(event.category, AuditEvent.Category.CATALOGUE)
        self.assertEqual(event.event_type, "widget.created")
        self.assertEqual(event.get_event_type_display(), "widget.created")

    def test_channel_dedup_and_failure_isolation(self):
        capture = _CaptureChannel()
        notifications.register_notification_channel(capture)
        self.addCleanup(notifications.unregister_notification_channel, "capture")

        def handler(ctx):
            return [
                notifications.SendRequest(
                    "email",
                    ctx["recipient"],
                    "username_reminder",
                    "Channel widget subject",
                    {"username": ctx["username"]},
                ),
                notifications.SendRequest(
                    "capture",
                    ctx["recipient"],
                    "username_reminder",
                    "Channel widget subject",
                    {"username": ctx["username"]},
                ),
            ]

        notifications.register_notification_handler(
            "widget.channelled",
            handler,
            channels=("email", "capture"),
            category="catalogue",
            template="username_reminder",
        )
        self.addCleanup(
            notifications.unregister_notification_handler, "widget.channelled"
        )

        ctx = {"recipient": "chan@example.com", "username": "chanuser"}
        notifications.enqueue_durable("widget.channelled", ctx)
        self.assertEqual(
            NotificationIntent.objects.filter(event_type="widget.channelled").count(),
            2,
        )
        rows = NotificationOutbox.objects.filter(event_type="widget.channelled")
        self.assertEqual(rows.count(), 2)
        self.assertEqual(
            set(rows.values_list("channel", flat=True)), {"email", "capture"}
        )
        self.assertEqual(len({row.dedup_key for row in rows}), 2)
        self.assertNotEqual(
            notifications._dedup_key("widget.channelled", ctx, channel="email"),
            notifications._dedup_key("widget.channelled", ctx, channel="capture"),
        )

        capture.failing = True
        result = notifications.drain_notifications()
        self.assertEqual((result.sent, result.failed), (1, 1))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["chan@example.com"])
        self.assertEqual(mail.outbox[0].subject, "Channel widget subject")
        self.assertEqual(capture.captured, [])
        by_channel = {row.channel: row.status for row in rows.order_by("channel")}
        self.assertEqual(
            by_channel,
            {
                "capture": NotificationOutbox.Status.FAILED,
                "email": NotificationOutbox.Status.SENT,
            },
        )

        # The failed channel alone is claimable again; email is never resent.
        capture.failing = False
        NotificationOutbox.objects.filter(channel="capture").update(
            next_attempt_at=timezone.now()
        )
        result = notifications.drain_notifications()
        self.assertEqual(result.sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(capture.captured), 1)
        self.assertEqual(capture.captured[0].recipient, "chan@example.com")
        self.assertEqual(capture.captured[0].template, "username_reminder")

    def test_handler_less_intent_dead_letters_loudly(self):
        intent = NotificationIntent.objects.create(
            event_type="widget.ghost", payload={}
        )
        for _ in range(5):
            notifications.replay_pending_notification_intents()
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DEAD)
        self.assertEqual(intent.attempts, 5)
        self.assertEqual(
            intent.last_error,
            "LookupError: no notification registered for 'widget.ghost'",
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_boot_check_templates_and_channels(self):
        from common.checks import _notification_registry_check

        self.assertEqual(_notification_registry_check(None), [])

        notifications.register_notification_handler(
            "widget.missing_template",
            lambda ctx: [],
            category="catalogue",
        )
        self.addCleanup(
            notifications.unregister_notification_handler, "widget.missing_template"
        )
        errors = _notification_registry_check(None)
        self.assertEqual([e.id for e in errors], ["common.E001"])
        self.assertIn("widget.missing_template", errors[0].msg)
        self.assertIn("widget_missing_template", errors[0].msg)

        notifications.unregister_notification_handler("widget.missing_template")
        notifications.register_notification_handler(
            "widget.bad_channel",
            lambda ctx: [],
            channels=("no-such-channel",),
            category="catalogue",
            template="username_reminder",
        )
        self.addCleanup(
            notifications.unregister_notification_handler, "widget.bad_channel"
        )
        errors = _notification_registry_check(None)
        self.assertEqual([e.id for e in errors], ["common.E002"])
        self.assertIn("no-such-channel", errors[0].msg)

    def test_template_convention_and_registration_forms(self):
        self.assertEqual(
            notifications.template_name_for_event("widget.created"), "widget_created"
        )
        self.assertEqual(
            notifications.template_name_for_event(AuditEvent.EventType.ORDER_SHIPPED),
            "order_shipped",
        )
        shipped = notifications.get_handler_registration("order.shipped")
        self.assertEqual(shipped.template_name, "order_shipped")
        paid = notifications.get_handler_registration("order.paid")
        self.assertEqual(paid.template_name, "order_confirmation")

        # Bare-string channels form.
        entry = notifications.register_notification_handler(
            "widget.strchan", lambda ctx: [], channels="email", category="catalogue"
        )
        self.addCleanup(notifications.unregister_notification_handler, "widget.strchan")
        self.assertEqual(entry.channels, ("email",))
        notifications.unregister_notification_handler("widget.strchan")

        # Channel-object forms (bare and in a tuple) register the adapter.
        capture = _CaptureChannel()
        capture.name = "captureobj"
        notifications.register_notification_channel(capture)
        self.addCleanup(notifications.unregister_notification_channel, "captureobj")

        def handler(ctx):
            return [
                notifications.SendRequest(
                    "captureobj",
                    "obj@example.com",
                    "username_reminder",
                    "Object channel subject",
                    {"username": "objuser"},
                )
            ]

        entry = notifications.register_notification_handler(
            "widget.objchan",
            handler,
            channels=capture,
            category="catalogue",
            template="username_reminder",
        )
        self.addCleanup(notifications.unregister_notification_handler, "widget.objchan")
        self.assertEqual(entry.channels, ("captureobj",))
        notifications.enqueue_durable("widget.objchan", {"username": "objuser"})
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(capture.captured), 1)
        self.assertEqual(capture.captured[0].recipient, "obj@example.com")
        self.assertEqual(capture.captured[0].subject, "Object channel subject")

        with self.assertRaises(ValueError):
            notifications.register_notification_handler("", lambda ctx: [])
        with self.assertRaises(TypeError):
            notifications.register_notification_handler(
                "widget.baditem", lambda ctx: [], channels=(object(),)
            )

    def test_non_email_intent_at_cap_stamps_done_from_its_channel_row(self):
        capture = _CaptureChannel()
        capture.name = "capturecap"
        notifications.register_notification_channel(capture)
        self.addCleanup(notifications.unregister_notification_channel, "capturecap")
        notifications.register_notification_handler(
            "widget.capchan",
            lambda ctx: [
                notifications.SendRequest(
                    "capturecap",
                    "cap@example.com",
                    "username_reminder",
                    "Cap channel subject",
                    {"username": "capuser"},
                )
            ],
            channels=("capturecap",),
            category="catalogue",
            template="username_reminder",
        )
        self.addCleanup(notifications.unregister_notification_handler, "widget.capchan")

        payload = notifications.serialize_context({"username": "capuser"})
        intent = NotificationIntent.objects.create(
            event_type="widget.capchan",
            channel="capturecap",
            dedup_key=notifications._dedup_key(
                "widget.capchan", payload, None, channel="capturecap"
            ),
            payload=payload,
            attempts=5,
            last_error="RuntimeError: down",
        )
        notifications.enqueue(
            "widget.capchan", {"username": "capuser"}, channel="capturecap"
        )
        result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (1, 1, 0))
        intent.refresh_from_db()
        self.assertEqual(intent.status, NotificationIntent.Status.DONE)

    def test_preupgrade_legacy_keys_replay_without_duplicate(self):
        # Literal pre-F0 key formula (no channel member), as written before
        # 0018: replay below and at the cap must match the existing row.
        import json

        def legacy_key(event_type, payload):
            identity = {
                "event_type": str(event_type),
                "payload": payload,
                "occurrence": None,
            }
            return json.dumps(
                identity, sort_keys=True, default=str, separators=(",", ":")
            )

        intents = []
        for attempts in (1, 5):
            payload = notifications.serialize_context({"note": f"legacy-{attempts}"})
            key = legacy_key("order.shipped", payload)
            NotificationOutbox.objects.create(
                event_type="order.shipped", dedup_key=key, payload=payload
            )
            intents.append(
                NotificationIntent.objects.create(
                    event_type="order.shipped",
                    dedup_key=key,
                    payload=payload,
                    attempts=attempts,
                    last_error="RuntimeError: down",
                )
            )
        result = notifications.replay_pending_notification_intents()
        self.assertEqual((result.examined, result.delivered, result.dead), (2, 2, 0))
        self.assertEqual(NotificationOutbox.objects.count(), 2)
        for intent in intents:
            intent.refresh_from_db()
            self.assertEqual(intent.status, NotificationIntent.Status.DONE)

    def test_channel_db_default_covers_inserts_omitting_channel(self):
        from django.db import connection
        from django.utils import timezone as tz

        now = tz.now()
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO common_notificationoutbox"
                " (event_type, dedup_key, payload, status, created_at,"
                " expires_at, attempts, next_attempt_at, last_error)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                [
                    "order.paid",
                    "dbdefault-outbox",
                    "{}",
                    "pending",
                    now,
                    now,
                    0,
                    now,
                    "",
                ],
            )
            cursor.execute(
                "INSERT INTO common_notificationintent"
                " (event_type, dedup_key, payload, status, attempts,"
                " last_error, created_at, updated_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                ["order.paid", "dbdefault-intent", "{}", "pending", 0, "", now, now],
            )
        self.assertEqual(
            NotificationOutbox.objects.get(dedup_key="dbdefault-outbox").channel,
            "email",
        )
        self.assertEqual(
            NotificationIntent.objects.get(dedup_key="dbdefault-intent").channel,
            "email",
        )

    def test_registration_cleanup_and_display_pins(self):
        with self.assertRaises(TypeError):
            notifications.register_notification_channel(object())
        pin_handler = lambda ctx: []  # noqa: E731
        notifications.register_notification_handler(
            "widget.pinchan", pin_handler, channels=("email",), category="catalogue"
        )
        self.assertIsNotNone(notifications._EVENT_HANDLERS.get("widget.pinchan"))
        self.assertIs(notifications.handler_for("widget.pinchan"), pin_handler)
        notifications.unregister_notification_handler("widget.pinchan")
        self.assertIsNone(notifications.get_handler_registration("widget.pinchan"))
        self.assertIsNone(notifications.handler_for("widget.pinchan"))
        self.assertIsNone(notifications._EVENT_HANDLERS.get("widget.pinchan"))
        derived = notifications.register_notification_handler(
            "order.pinmod", lambda ctx: []
        )
        self.assertEqual(derived.category, "order")
        notifications.unregister_notification_handler("order.pinmod")
        self.assertIsNotNone(notifications.get_notification_channel("email"))
        capture = _CaptureChannel()
        capture.name = "capturepin"
        notifications.register_notification_channel(capture)
        self.assertIs(notifications.get_notification_channel("capturepin"), capture)
        notifications.unregister_notification_channel("capturepin")
        self.assertIsNone(notifications.get_notification_channel("capturepin"))
        self.assertIsNone(notifications.unregister_notification_channel("capturepin"))
        self.assertEqual(
            AuditEvent(
                event_type=AuditEvent.EventType.ORDER_PAID, category="order"
            ).get_event_type_display(),
            "Order paid",
        )
        self.assertIn(
            '"channel":"capture"',
            notifications._dedup_key("widget.pinchan", {}, channel="capture"),
        )
        self.assertNotIn('"channel"', notifications._dedup_key("widget.pinchan", {}))

    def test_legacy_shim_handler_sends_with_the_given_context(self):
        user = self.make_user("shimbuyer")
        order = Order.objects.create(
            user=user,
            full_name="Shim Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("499.99"),
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        notifications._EVENT_HANDLERS["order.paid"]({"order": order})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])
        self.assertEqual(
            mail.outbox[0].subject,
            f"Your Perfume Store order {order.order_number} is confirmed",
        )

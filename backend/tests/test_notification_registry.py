"""F0 pins: a new event registers from a test module with zero core edits."""

from django.core import mail
from django.test import tag
from django.utils import timezone

from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from common.testing import ApiTestCase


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

"""Mark the existing accounts still awaiting their first verification.

An inactive account qualifies only with a sign-up event and no trace of use or
of a staff edit; any other is left for staff. Chunked and safe to re-run.
"""

from django.conf import settings
from django.db import migrations, router, transaction

CHUNK = 500
# Events an anonymous caller can cause without the account ever being active.
_UNUSED_ACCOUNT_EVENTS = ("auth.registered", "auth.login_failed", "auth.throttled")
# Rows that only a signed-in account can own.
_OWNED_BY_USE = (
    ("orders", "Order"),
    ("accounts", "Address"),
    ("accounts", "WishlistItem"),
    ("token_blacklist", "OutstandingToken"),
)


def _never_activated(apps, ids):
    User = apps.get_model("auth", "User")
    AuditEvent = apps.get_model("common", "AuditEvent")
    LogEntry = apps.get_model("admin", "LogEntry")
    events = AuditEvent.objects.filter(actor_id__in=ids)

    used = set(
        events.exclude(event_type__in=_UNUSED_ACCOUNT_EVENTS).values_list(
            "actor_id", flat=True
        )
    )
    for label, name in _OWNED_BY_USE:
        model = apps.get_model(label, name)
        used.update(
            model.objects.filter(user_id__in=ids).values_list("user_id", flat=True)
        )
    staff_edited = LogEntry.objects.filter(
        content_type__app_label="auth",
        content_type__model="user",
        object_id__in=[str(pk) for pk in ids],
    ).values_list("object_id", flat=True)
    used.update(int(pk) for pk in staff_edited)

    return (
        User.objects.filter(
            pk__in=events.filter(event_type="auth.registered").values("actor_id"),
            is_active=False,
            is_staff=False,
            is_superuser=False,
            last_login__isnull=True,
        )
        # An unusable password marks an erased account.
        .exclude(password__startswith="!")
        .exclude(pk__in=User.groups.through.objects.values("user_id"))
        .exclude(pk__in=User.user_permissions.through.objects.values("user_id"))
        .exclude(pk__in=used)
        .values_list("pk", flat=True)
    )


def backfill(apps, schema_editor):
    User = apps.get_model("auth", "User")
    Pending = apps.get_model("accounts", "PendingEmailVerification")
    inactive = User.objects.filter(is_active=False).order_by("pk")
    last = 0
    while ids := list(
        inactive.filter(pk__gt=last).values_list("pk", flat=True)[:CHUNK]
    ):
        last = ids[-1]
        with transaction.atomic(using=router.db_for_write(Pending)):
            # Locked first, so a concurrent activation lands either before the
            # evidence is read or after the row it must remove exists.
            list(
                User.objects.select_for_update(no_key=True)
                .filter(pk__in=ids)
                .values_list("pk", flat=True)
            )
            Pending.objects.bulk_create(
                [Pending(user_id=pk) for pk in _never_activated(apps, ids)],
                ignore_conflicts=True,
            )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0007_pendingemailverification"),
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("common", "0020_notificationdrainheartbeat"),
        ("orders", "0041_payment_event_capture_indexes"),
        ("token_blacklist", "0013_alter_blacklistedtoken_options_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]

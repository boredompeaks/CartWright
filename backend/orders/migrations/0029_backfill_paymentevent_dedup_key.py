# #113: backfill dedup_key on pre-#113 rows from their stored payload.

import logging

from django.db import migrations

logger = logging.getLogger(__name__)


def _backfill(apps, schema_editor):
    # Runtime computation, reused so a redelivery hashes to the same key.
    from orders.webhooks import _dedup_key

    PaymentEvent = apps.get_model("orders", "PaymentEvent")
    seen = set(
        PaymentEvent.objects.exclude(dedup_key__isnull=True).values_list(
            "dedup_key", flat=True
        )
    )
    backfilled = skipped = 0
    for event in PaymentEvent.objects.order_by("pk").iterator():
        if event.dedup_key:
            continue
        # Unhashable/taken keys stay NULL: a wrong key would merge deliveries.
        if not isinstance(event.payload, dict):
            skipped += 1
            continue
        try:
            key = _dedup_key(event.payload)
        except Exception:
            skipped += 1
            continue
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        event.dedup_key = key
        event.save(update_fields=["dedup_key"])
        backfilled += 1
    logger.info(
        "PaymentEvent dedup_key backfill (#113): backfilled %s, skipped %s",
        backfilled,
        skipped,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0028_paymentevent_dedup_key"),
    ]

    operations = [
        migrations.RunPython(_backfill, migrations.RunPython.noop),
    ]

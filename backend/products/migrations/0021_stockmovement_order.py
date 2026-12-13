# task: #66 slice — sale evidence moves from note matching to an FK.
# Backfill: SALE rows whose note is exactly "Order #<id>" (the sale writer's
# display text, canonical unpadded decimal) gain that order FK; unparseable,
# zero-padded, or dangling notes stay NULL. Fresh deploys backfill nothing.
# Reverse of the data step is a no-op: the schema reverse drops it either way.
# Runbook (#66 slice): pause capture writers (verify + webhooks + workers)
# while migrate runs, as with 0019 - rows the old backend writes after this
# backfill would carry note/audit evidence the new FK/ts columns cannot see.

import re

from django.db import migrations, models

_NOTE_RE = re.compile(r"Order #(\d+)")


def backfill_stockmovement_order(apps, schema_editor):
    alias = schema_editor.connection.alias
    StockMovement = apps.get_model("products", "StockMovement")
    Order = apps.get_model("orders", "Order")
    valid_ids = set(Order.objects.using(alias).values_list("pk", flat=True))
    movements = []
    rows = (
        StockMovement.objects.using(alias)
        .filter(reason="sale", order__isnull=True)
        .order_by("pk")
    )
    for movement in rows:
        match = _NOTE_RE.fullmatch(movement.note or "")
        if match is None:
            continue
        order_id = int(match.group(1))
        if order_id not in valid_ids or movement.note != f"Order #{order_id}":
            continue
        movement.order_id = order_id
        movements.append(movement)
    if movements:
        StockMovement.objects.using(alias).bulk_update(
            movements, ["order"], batch_size=500
        )


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0020_stockreservation_variant_unique"),
        ("orders", "0035_held_for_refund_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="stockmovement",
            name="order",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=models.deletion.SET_NULL,
                related_name="stock_movements",
                to="orders.order",
            ),
        ),
        migrations.RunPython(backfill_stockmovement_order, migrations.RunPython.noop),
    ]

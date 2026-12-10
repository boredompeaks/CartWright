# Generated for #113: signed-payload replay dedup key on PaymentEvent.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0025_returnrequest_refund"),
    ]

    operations = [
        migrations.AddField(
            model_name="paymentevent",
            name="dedup_key",
            field=models.CharField(
                blank=True,
                max_length=64,
                null=True,
                unique=True,
            ),
        ),
    ]

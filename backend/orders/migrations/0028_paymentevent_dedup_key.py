# #113: signed-payload replay dedup key; rechained on the 0027 leaf (#147).

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0027_merge_20261210_1111"),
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

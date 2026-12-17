from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("ops", "0006_telemetry_outbox"),
    ]

    operations = [
        migrations.AddField(
            model_name="deploymentidentity",
            name="telemetry_enqueued_period",
            field=models.CharField(blank=True, default="", max_length=7),
        ),
    ]

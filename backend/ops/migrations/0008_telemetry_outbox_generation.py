import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("ops", "0007_telemetry_enqueued_period"),
    ]

    operations = [
        migrations.AddField(
            model_name="telemetryoutbox",
            name="generation",
            field=models.UUIDField(default=uuid.uuid4, editable=False),
        ),
    ]

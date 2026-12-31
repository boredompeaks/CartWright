"""Track email verification separately from ``User.is_active``.

The trigger sits on ``auth_user`` so that bulk updates and raw SQL end the
pending state as well as ``save()`` does.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

_NAME = "accounts_end_pending_verification"
_DELETE = "DELETE FROM accounts_pendingemailverification WHERE user_id = NEW.id;"


def _install(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            f"CREATE OR REPLACE FUNCTION {_NAME}() RETURNS trigger "
            f"LANGUAGE plpgsql AS $body$ BEGIN {_DELETE} RETURN NULL; END; $body$;"
        )
        schema_editor.execute(
            f"CREATE TRIGGER {_NAME} AFTER UPDATE OF is_active ON auth_user "
            f"FOR EACH ROW WHEN (NEW.is_active) EXECUTE FUNCTION {_NAME}();"
        )
    else:
        schema_editor.execute(
            f"CREATE TRIGGER {_NAME} AFTER UPDATE OF is_active ON auth_user "
            f"WHEN NEW.is_active BEGIN {_DELETE} END;"
        )


def _uninstall(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {_NAME} ON auth_user;")
        schema_editor.execute(f"DROP FUNCTION IF EXISTS {_NAME}();")
    else:
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {_NAME};")


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0006_totpdevice_failed_attempts"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.CreateModel(
            name="PendingEmailVerification",
            fields=[
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="pending_email_verification",
                        serialize=False,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.RunPython(_install, _uninstall),
    ]

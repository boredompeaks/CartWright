"""Database-level append-only enforcement for ``common_auditevent``.

The queryset/instance guards in ``common.models`` cover every ORM write path,
but a raw ``UPDATE`` or ``DELETE`` (or a future code path that bypasses the
manager) could still rewrite the trail. On PostgreSQL - the authoritative
engine - a trigger closes that hole. SQLite keeps the ORM guard only: its
``sql_flush`` uses ``DELETE FROM``, so a delete trigger would break every
``TransactionTestCase`` teardown; production never runs on SQLite.

The trigger is deliberately narrow. The only UPDATE the schema itself issues
against this table is the ``ON DELETE SET_NULL`` maintenance of ``actor_id``
and ``order_id``, so those two columns may be cleared and nothing else may
change. Comparing ``to_jsonb`` minus those keys makes the rule cover every
current and future column without editing this function.
"""

from django.db import migrations

_FUNCTION = "common_auditevent_append_only"
_TRIGGER = "common_auditevent_append_only"


def _install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $body$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION
                    'AuditEvent rows are append-only: deleting an event is forbidden.';
            END IF;

            IF TG_OP = 'UPDATE' THEN
                IF (to_jsonb(NEW) - 'actor_id' - 'order_id')
                       IS DISTINCT FROM
                   (to_jsonb(OLD) - 'actor_id' - 'order_id')
                   OR (NEW.actor_id IS NOT NULL
                       AND NEW.actor_id IS DISTINCT FROM OLD.actor_id)
                   OR (NEW.order_id IS NOT NULL
                       AND NEW.order_id IS DISTINCT FROM OLD.order_id)
                THEN
                    RAISE EXCEPTION
                        'AuditEvent rows are append-only: updating an existing event is forbidden.';
                END IF;
                RETURN NEW;
            END IF;

            RETURN NEW;
        END;
        $body$;
        """
    )
    schema_editor.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON common_auditevent;")
    schema_editor.execute(
        f"""
        CREATE TRIGGER {_TRIGGER}
        BEFORE UPDATE OR DELETE ON common_auditevent
        FOR EACH ROW
        EXECUTE FUNCTION {_FUNCTION}();
        """
    )


def _uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON common_auditevent;")
    schema_editor.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}();")


class Migration(migrations.Migration):
    dependencies = [
        ("common", "0012_alter_auditevent_event_type"),
    ]

    operations = [
        migrations.RunPython(_install, _uninstall),
    ]

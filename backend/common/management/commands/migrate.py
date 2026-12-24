"""Django's ``migrate``, with short lock waits and retry on PostgreSQL."""

from django.core.management.commands import migrate
from django.db import connections

from common import lock_safe_migrate


class Command(migrate.Command):
    migration = None  # the one being applied or unapplied

    def migration_progress_callback(self, action, migration=None, fake=False):
        if action.endswith("_start") and migration is not None:
            self.migration = migration
        super().migration_progress_callback(action, migration, fake)

    def handle(self, *args, **options):
        connection = connections[options["database"]]
        parent = super().handle
        if connection.vendor != "postgresql":
            return parent(*args, **options)
        return lock_safe_migrate.run(
            connection,
            lambda: parent(*args, **options),
            self.stderr.write,
            replay_safe=lambda: self.migration is None or self.migration.atomic,
        )

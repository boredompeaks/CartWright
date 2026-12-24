"""Django's ``migrate``, with short lock waits and retry on PostgreSQL."""

from django.core.management.commands import migrate
from django.db import connections

from common import lock_safe_migrate


class Command(migrate.Command):
    migration = None  # the one in flight; kept when it fails

    def migration_progress_callback(self, action, migration=None, fake=False):
        if action in ("apply_start", "unapply_start"):
            self.migration = migration
        elif action in ("apply_success", "unapply_success"):
            self.migration = None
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

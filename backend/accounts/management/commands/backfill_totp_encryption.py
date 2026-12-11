"""Re-run migration 0004's encryption pass (legacy-window plaintext rows)."""

import importlib

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import connection


class Command(BaseCommand):
    help = (
        "Encrypt any TOTP secrets still stored as legacy plaintext "
        "(written by the old backend during the release window)."
    )

    def handle(self, *args, **options):
        migration = importlib.import_module(
            "accounts.migrations.0004_totpdevice_secret_encrypted"
        )
        # No schema-editor context: only its connection is used (raw SQL).
        migration.encrypt_existing_secrets(apps, connection.schema_editor())
        self.stdout.write("TOTP secrets encrypted (idempotent).")

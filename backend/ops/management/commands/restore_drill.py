"""A database-restore rehearsal in two modes, both exiting non-zero on failure.

Default (hermetic fixture rehearsal): snapshot with ``dumpdata``, restore into a
freshly migrated throwaway database, and compare per-model row counts. Refuses
to read a real database (only in-memory, temp-dir, non-configured, or test
databases). It proves Django's ORM round-trip, not that a backup file is usable.

``--from-backup`` (the real drill): take the ``pg_dump`` artifact ``backup_db``
wrote, restore it with ``pg_restore`` into an ephemeral database this command
creates, compare every table against the manifest written beside the dump, and
check every foreign key for existence and dangling rows. This is the mode that
fails when an archive is truncated, and it is the one the issue asks for.
"""

import os
import tempfile
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command
from django.db import connections
from django.db.backends.base.creation import TEST_DATABASE_PREFIX
from django.db.utils import ConnectionDoesNotExist, DatabaseError, load_backend

from ops import backup_artifact as artifact

# The scratch connection the restore lands in; the drill owns it and removes
# it again.
RESTORE_ALIAS = "restore_drill_scratch"

# Captured at import, before Django's test runner rewrites both
# settings.DATABASES[alias]["NAME"] and connection.settings_dict["NAME"] to the
# test database it creates -- which would make "other than the configured one"
# carry no information.
CONFIGURED_AT_IMPORT = {
    alias: {
        "NAME": str((config or {}).get("NAME") or ""),
        "TEST_NAME": str(((config or {}).get("TEST") or {}).get("NAME") or ""),
    }
    for alias, config in settings.DATABASES.items()
}


def _within(path, root):
    """True when ``path`` is ``root`` or lives under it."""
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root))
    return path == root or path.startswith(root + os.sep)


def is_rehearsal_safe(name, configured, start_name="", start_test_name=""):
    """Whether the drill may read from a database called ``name``: in-memory, under the system temp dir, not the configured database, or the test database the runner derives from the names captured at import."""
    if not name:
        return False
    if name == ":memory:" or "mode=memory" in name:
        return True
    if _within(name, tempfile.gettempdir()):
        return True
    if name != configured:
        return True
    if start_name and name == f"{TEST_DATABASE_PREFIX}{start_name}":
        return True
    return bool(start_test_name) and name == start_test_name


def _row_counts(alias):
    """Objects per model label on ``alias``, read through the app registry so a missing table surfaces as a failed comparison."""
    counts = {}
    for model in apps.get_models():
        counts[model._meta.label] = model.objects.using(alias).count()
    return counts


class Command(BaseCommand):
    help = (
        "Rehearse a database restore against a throwaway copy and verify it "
        "(hermetic: refuses to read a real database, never writes outside a "
        "temp directory it created)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--database",
            default="default",
            choices=tuple(connections),
            help="Connection alias to snapshot (default: default).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report the plan and exit without reading or writing.",
        )
        parser.add_argument(
            "--from-backup",
            metavar="DUMP",
            help=(
                "Verify a real pg_dump custom-format artifact instead of the "
                "hermetic fixture rehearsal: restore it into an ephemeral "
                "database this command creates and drops, compare every table "
                "against the manifest taken at backup time, and check foreign "
                "keys. Refuses a missing manifest, a non-custom-format file and "
                "any target that is not one of its own."
            ),
        )
        parser.add_argument(
            "--manifest",
            help=(
                "Manifest to compare a --from-backup restore against. Defaults "
                "to <DUMP>.manifest.json, which backup_db writes beside the dump."
            ),
        )
        parser.add_argument(
            "--keep-target",
            action="store_true",
            help=(
                "Leave the ephemeral restore database in place after a failed "
                "verification so it can be inspected; the name is printed. It "
                "is always dropped after a pass."
            ),
        )
        parser.add_argument(
            "--simulate-failure",
            action="store_true",
            help=(
                "Corrupt the restored copy after loading it (the fixture copy "
                "in the default mode, the pg_restore target with "
                "--from-backup), so the verification fails and the drill exits "
                "non-zero. This is how the failure path is exercised in CI."
            ),
        )

    def handle(self, *args, **options):
        if options.get("from_backup"):
            self._from_backup(options)
            return
        alias = options["database"]
        configured = str((settings.DATABASES.get(alias) or {}).get("NAME") or "")
        origin = CONFIGURED_AT_IMPORT.get(alias) or {}
        # Resolving the connection opens nothing, so the safety decision
        # costs no query and applies to --dry-run too.
        name = str(connections[alias].settings_dict.get("NAME") or "")

        if not is_rehearsal_safe(
            name, configured, origin.get("NAME", ""), origin.get("TEST_NAME", "")
        ):
            raise CommandError(
                f"restore_drill refuses to run: connection '{alias}' points at "
                f"'{name}', which is neither an in-memory database, a file "
                f"under the system temp directory, nor a database other than "
                f"the configured '{configured}', nor the test database derived "
                f"from it. The drill never reads a real database; point "
                f"--database at a test database."
            )

        if options["dry_run"]:
            self.stdout.write(
                f"DRY RUN: would dump connection '{alias}' ('{name}') to a "
                f"temp fixture, migrate an empty throwaway database, load "
                f"the dump into it, and compare per-model row counts. Nothing "
                f"was read or written."
            )
            return

        workdir = Path(tempfile.mkdtemp(prefix="restore-drill-"))
        try:
            snapshot = workdir / "snapshot.json"
            before = self._snapshot(alias, snapshot)
            after = self._restore(snapshot, workdir / "restored.sqlite3")
            if options["simulate_failure"]:
                self._corrupt_restored_copy()
                # the counts are re-read, not reused, so the corruption is
                # visible to the comparison
                after = _row_counts(RESTORE_ALIAS)
            self._verify(before, after, snapshot)
        except DatabaseError as exc:
            # An unmigrated or unreachable database is an operator mistake,
            # not a bug: say so plainly and still exit non-zero.
            raise CommandError(
                f"restore_drill could not run against connection '{alias}' "
                f"('{name}'): {exc}"
            ) from exc
        finally:
            self._discard_scratch_connection()
            self._remove_workdir(workdir)

    def _snapshot(self, alias, snapshot):
        """Dump the source into a fixture file (read-only on the source)."""
        before = _row_counts(alias)
        with snapshot.open("w", encoding="utf-8") as handle:
            call_command("dumpdata", database=alias, stdout=handle, verbosity=0)
        self.stdout.write(
            f"Snapshot: {sum(before.values())} objects across "
            f"{len(before)} models -> {snapshot.name}"
        )
        return before

    def _restore(self, snapshot, target):
        """Build an empty database from the migrations, then load the dump into it on a scratch connection the drill owns."""
        backend = load_backend("django.db.backends.sqlite3")
        # Registered only on the connection handler's thread-local store,
        # deliberately not in settings.DATABASES, so the alias cannot outlive
        # the command or be resolved elsewhere.
        connections[RESTORE_ALIAS] = backend.DatabaseWrapper(
            {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": str(target),
                "ATOMIC_REQUESTS": False,
                "AUTOCOMMIT": True,
                "CONN_MAX_AGE": 0,
                "CONN_HEALTH_CHECKS": False,
                "OPTIONS": {},
                "TIME_ZONE": None,
                "USER": "",
                "PASSWORD": "",
                "HOST": "",
                "PORT": "",
                "TEST": {},
            },
            RESTORE_ALIAS,
        )
        # The counts are read through the same alias, so the scratch
        # connection outlives this method; handle()'s finally closes it.
        call_command(
            "migrate",
            database=RESTORE_ALIAS,
            verbosity=0,
            interactive=False,
        )
        call_command("loaddata", str(snapshot), database=RESTORE_ALIAS, verbosity=0)
        after = _row_counts(RESTORE_ALIAS)
        self.stdout.write(
            f"Restore: {sum(after.values())} objects loaded into {target.name}"
        )
        return after

    def _corrupt_restored_copy(self):
        """Simulate the damage a real incident produces: the dump loads, but the restored copy is missing rows."""
        removed = None
        for model in apps.get_models():
            row = model.objects.using(RESTORE_ALIAS).order_by("pk").first()
            if row is not None:
                model.objects.using(RESTORE_ALIAS).filter(pk=row.pk).delete()
                removed = model._meta.label
                break
        # An empty copy has no row to drop, and comparing two empty counts is
        # a truthful pass, so it is reported plainly rather than as a failure.
        self.stdout.write(
            f"Simulated failure: removed one {removed} row from the restored copy"
            if removed
            else (
                "Simulated failure: the restored copy holds no rows, so there "
                "was nothing to remove; the comparison below is the real result"
            )
        )

    def _verify(self, before, after, snapshot):
        """Compare the snapshot against the restored copy model by model."""
        labels = sorted(set(before) | set(after))
        short = [
            f"{label}: snapshot {before.get(label, 0)} -> restored "
            f"{after.get(label, 0)}"
            for label in labels
            if before.get(label, 0) != after.get(label, 0)
        ]
        if short:
            raise CommandError(
                f"Restore verification FAILED for {len(short)} model(s): "
                + "; ".join(short)
                + f". The dump in {snapshot.name} did not round-trip."
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Restore drill PASSED: {sum(before.values())} objects across "
                f"{len(before)} models round-tripped and verified."
            )
        )

    def _discard_scratch_connection(self):
        """Close and forget the scratch alias so the process ends with the connections it started with."""
        try:
            connections[RESTORE_ALIAS].close()
        except ConnectionDoesNotExist:
            return
        del connections[RESTORE_ALIAS]

    def _remove_workdir(self, workdir):
        """Delete everything the drill wrote, including the sqlite file and its -wal/-shm siblings."""
        for leftover in sorted(workdir.glob("*")):
            leftover.unlink()
        workdir.rmdir()

    # -- real-artifact drill ------------------------------------------------

    def _from_backup(self, options):
        """Restore a real pg_dump artifact into an ephemeral database and verify it."""
        dump = Path(options["from_backup"]).expanduser()
        if not dump.exists():
            raise CommandError(
                f"restore_drill --from-backup: no artifact at '{dump}'. Point it "
                f"at a dump in BACKUP_DIR (ls -1t <BACKUP_DIR>/cartwright-*.dump "
                f"<BACKUP_DIR>/perfume-*.dump)."
            )
        config = self._pg_connection(options["database"])
        manifest_path = (
            Path(options["manifest"]).expanduser()
            if options.get("manifest")
            else artifact.default_manifest_path(dump)
        )
        try:
            # Refuse a non-custom-format or truncated file before anything
            # else, then require the manifest: a target database left behind by
            # a refused run is clutter an operator has to clean up by hand.
            artifact.sniff(dump)
            manifest = artifact.Manifest.load(manifest_path)
            self._check_manifest_binding(dump, manifest_path, manifest)
        except artifact.ArtifactError as exc:
            raise CommandError(str(exc)) from exc

        if options.get("dry_run"):
            self.stdout.write(
                f"DRY RUN: would restore '{dump.name}' "
                f"({dump.stat().st_size} bytes) into an ephemeral database named "
                f"'{artifact.target_name('*')}', compare {len(manifest.tables)} "
                f"table(s) against '{manifest_path.name}', check every foreign "
                f"key, then drop the database. Nothing was written; the dump "
                f"and its manifest were read to build this plan."
            )
            return

        stamp = self._drill_stamp(dump)
        target = None
        try:
            target, _ = artifact.restorable_target(config, stamp)
            self.stdout.write(f"Created ephemeral database '{target}'.")
            artifact.pg_restore_into(config, target, dump)
            self.stdout.write(f"Restored '{dump.name}' with pg_restore.")
            problems, counts, checked, _ = artifact.verify(config, target, manifest)
            if options.get("simulate_failure"):
                if problems:
                    self.stdout.write(
                        "Simulated failure: the restored copy already fails "
                        "verification, so no corruption was needed."
                    )
                elif self._remove_one_row(config, target, counts, manifest.fks):
                    # Re-read the counts: the corruption must be visible to
                    # the comparison, exactly as it is for the fixture drill.
                    problems, counts, checked, _ = artifact.verify(
                        config, target, manifest
                    )

            total = sum(counts.values())
            if problems:
                self.stdout.write(
                    self.style.ERROR(
                        f"Backup verification FAILED for {len(problems)} item(s) in "
                        f"'{dump.name}':"
                    )
                )
                for problem in problems:
                    self.stdout.write("  - " + problem)
                if options.get("keep_target"):
                    self.stdout.write(f"Left '{target}' in place for inspection.")
                    target = None
                else:
                    self._drop_quietly(config, target)
                    target = None
                raise CommandError(
                    f"'{dump.name}' did not restore into a copy that matches the "
                    f"manifest; treat this backup as unusable and take a new one."
                )

            dropped = artifact.drop_target(config, target)
            if not dropped:
                raise artifact.ArtifactError(
                    f"could not drop the drill's target database '{target}'; "
                    f"the restore verified, but the cleanup did not."
                )
            target = None
            self.stdout.write(
                self.style.SUCCESS(
                    f"Backup drill PASSED: {total} row(s) across {len(counts)} "
                    f"table(s) restored from '{dump.name}' match the manifest, and "
                    f"{checked} foreign key(s) exist and have no dangling row."
                )
            )
        except (artifact.ArtifactError, OSError) as exc:
            if target is not None:
                if options.get("keep_target"):
                    self.stdout.write(f"Left '{target}' in place for inspection.")
                    target = None
                else:
                    self._drop_quietly(config, target)
                    target = None
            raise CommandError(str(exc)) from exc
        finally:
            if target is not None:
                # KeyboardInterrupt/SystemExit: no verdict was reached, so the
                # target must not be left behind even with --keep-target.
                self._drop_quietly(config, target)

    def _drop_quietly(self, config, target):
        """Best-effort drop for paths that are already failing or interrupted."""
        try:
            artifact.drop_target(config, target)
        except artifact.ArtifactError as exc:
            # The caller is already reporting a failure or an interrupt; a
            # cleanup failure must not replace it.
            self.stderr.write(f"cleanup: {exc}")
            return False
        return True

    @staticmethod
    def _check_manifest_binding(dump, manifest_path, manifest):
        """Refuse a manifest whose content hash does not match the artifact.

        The manifest is bound to the dump's bytes, not its filename: a dump
        renamed together with its manifest still verifies, while a different
        file wearing the same name is refused. Manifests without a hash are
        refused at load time.
        """
        actual = artifact.file_sha256(dump)
        if actual != manifest.artifact_sha256:
            raise artifact.ArtifactError(
                f"manifest '{manifest_path}' describes '{manifest.artifact}' "
                f"with sha256 {manifest.artifact_sha256}, but '{dump.name}' "
                f"hashes to {actual}. The artifact is not the file this "
                f"manifest was written for."
            )

    def _remove_one_row(self, config, target, counts, foreign_keys=()):
        """Delete one row from the restored copy so the next verify fails.

        A populated parent table can sort first while a child still points at
        every row in it, so a plain delete is rejected and the mismatch is
        never exercised. Try tables nothing references first. If PostgreSQL
        still rejects a candidate, each ``psql`` call is its own transaction,
        so that rejection is already rolled back and the next candidate can be
        tried without poisoning the simulation.
        """
        parents = {fk.parent_table for fk in foreign_keys}
        attempted = False
        for table in sorted(counts, key=lambda name: (name in parents, name)):
            if counts[table] <= 0:
                continue
            attempted = True
            relation = artifact.quote_ident(table)
            try:
                deleted = artifact.psql_scalar(
                    config,
                    target,
                    f"DELETE FROM {relation} WHERE (tableoid, ctid) IN "
                    f"(SELECT tableoid, ctid FROM {relation} LIMIT 1) RETURNING 1",
                )
            except artifact.ArtifactError as exc:
                if "foreign key constraint" in str(exc).lower():
                    continue
                raise
            if deleted.strip() != "1":
                raise artifact.ArtifactError(
                    f"simulated failure could not delete a row from '{table}'."
                )
            self.stdout.write(
                f"Simulated failure: removed one row from '{table}' in the "
                f"restored copy"
            )
            return True
        if attempted:
            # Every populated table was still referenced. Reporting "nothing
            # to remove" here would let --simulate-failure print a pass
            # without ever creating the mismatch it exists to test.
            raise artifact.ArtifactError(
                "simulated failure could not delete any row: every populated "
                "table is still referenced by a foreign key."
            )
        self.stdout.write(
            "Simulated failure: the restored copy holds no rows, so there was "
            "nothing to remove; the comparison below is the real result"
        )
        return False

    def _pg_connection(self, alias):
        """The PostgreSQL ``DATABASES`` entry the drill may create a target from."""
        config = (getattr(settings, "DATABASES", {}) or {}).get(alias)
        if not config:
            raise CommandError(
                f"restore_drill --from-backup: unknown connection alias "
                f"'{alias}'. Configured aliases: "
                + (
                    ", ".join(sorted(getattr(settings, "DATABASES", {}) or {}))
                    or "none"
                )
                + "."
            )
        engine = config.get("ENGINE") or ""
        if engine != "django.db.backends.postgresql":
            raise CommandError(
                f"restore_drill --from-backup needs a PostgreSQL connection: "
                f"alias '{alias}' uses {engine!r}, and a pg_dump custom-format "
                f"archive can only be restored by a Postgres server. A sqlite "
                f"dump from the same backup command is a complete database file: "
                f"verify it by copying it into place on a stopped app (runbook "
                f"section 3a)."
            )
        return config

    @staticmethod
    def _drill_stamp(dump):
        """A filesystem-safe, collision-free stamp for this run's target name."""
        import secrets
        import time

        return (
            f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{secrets.token_hex(3)}"
        )

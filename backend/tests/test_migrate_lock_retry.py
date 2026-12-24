"""``migrate`` behind a real lock: others get through, it retries, or exits 1."""

import io
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import psycopg
from django.apps import apps
from django.core.management import call_command, get_commands, load_command_class
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.models.signals import post_migrate
from django.test import TransactionTestCase, override_settings

from common import lock_safe_migrate

MIGRATION = """
from django.db import migrations

STATEMENTS = {statements!r}
OPERATIONS = [migrations.RunSQL(sql) for sql in STATEMENTS]
if {inner_atomic}:
    OPERATIONS[-1] = migrations.RunPython(
        lambda apps, editor: editor.execute(STATEMENTS[-1]), atomic=True
    )


class Migration(migrations.Migration):
    atomic = {atomic}
    dependencies = [("common", "{leaf}")]
    operations = OPERATIONS
"""
ADD_COLUMN = "ALTER TABLE lock_probe ADD COLUMN extra int"
ADD_INDEX = "CREATE INDEX CONCURRENTLY lock_probe_side_idx ON lock_side (id)"
NAME = "9999_lock_probe"


@skipUnless(connection.vendor == "postgresql", "table locks are PostgreSQL's")
class MigrateLockRetryTests(TransactionTestCase):
    def setUp(self):
        self.execute("CREATE TABLE lock_probe (id int)")
        self.execute("CREATE TABLE lock_side (id int)")
        self.addCleanup(self.execute, "DROP TABLE lock_probe, lock_side")
        self.addCleanup(MigrationRecorder(connection).record_unapplied, "common", NAME)

    def execute(self, sql):
        with connection.cursor() as cursor:
            cursor.execute(sql)

    def connect(self, **kwargs):
        params = connection.get_connection_params()
        keep = ("dbname", "user", "password", "host", "port")
        conn = psycopg.connect(**{k: params[k] for k in keep if k in params}, **kwargs)
        self.addCleanup(conn.close)
        return conn

    def migration(self, *statements, atomic=True, inner_atomic=False):
        """Serve common's migrations plus one more from a throwaway package."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        package = root / f"probe_{root.name}"
        shutil.copytree(Path(lock_safe_migrate.__file__).parent / "migrations", package)
        leaf = MigrationLoader(None).graph.leaf_nodes("common")[0][1]
        (package / f"{NAME}.py").write_text(
            MIGRATION.format(
                atomic=atomic,
                leaf=leaf,
                statements=statements,
                inner_atomic=inner_atomic,
            )
        )
        sys.path.insert(0, str(root))
        self.addCleanup(sys.path.remove, str(root))
        override = override_settings(MIGRATION_MODULES={"common": package.name})
        override.enable()
        self.addCleanup(override.disable)

    def hold(self, sql, seconds=None):
        """An open transaction on a second session, ended after ``seconds``."""
        holder = self.connect()
        holder.execute(sql)
        if seconds:
            timer = threading.Timer(seconds, holder.rollback)
            timer.start()
            self.addCleanup(timer.join)

    def migrate(self):
        err = io.StringIO()
        call_command("migrate", "common", stdout=io.StringIO(), stderr=err)
        return err.getvalue()

    def column_exists(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'lock_probe' AND column_name = 'extra'"
            )
            return cursor.fetchone()[0] == 1

    def test_reads_get_through_while_the_migration_waits_and_retries(self):
        self.migration(ADD_COLUMN)
        self.hold("SELECT * FROM lock_probe", seconds=2)
        reader = self.connect(autocommit=True)
        reader.execute("SET lock_timeout = 250")  # the catalogue's cap
        stop, failures, reads = threading.Event(), [], []

        def read():
            while not stop.is_set():
                try:
                    reads.append(reader.execute("SELECT count(*) FROM lock_probe"))
                except psycopg.errors.LockNotAvailable as exc:
                    failures.append(exc)
                time.sleep(0.02)

        thread = threading.Thread(target=read)
        thread.start()
        try:
            output = self.migrate()
        finally:
            stop.set()
            thread.join()
        self.assertEqual(failures, [])
        self.assertGreater(len(reads), 20)
        self.assertIn("lock busy, retrying", output)
        self.assertTrue(self.column_exists())

    def test_giving_up_exits_non_zero_with_nothing_applied(self):
        self.migration(ADD_COLUMN)
        # Long enough to outlast the retries, short enough not to hang the suite.
        self.hold("SELECT * FROM lock_probe", seconds=15)
        command = load_command_class(get_commands()["migrate"], "migrate")
        command = type(command)(stdout=io.StringIO(), stderr=(err := io.StringIO()))
        with patch.object(lock_safe_migrate, "GIVE_UP_AFTER_SECONDS", 1):
            with self.assertRaises(SystemExit) as exit_:
                command.run_from_argv(["manage.py", "migrate", "common"])
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("migrate gave up", err.getvalue())
        self.assertFalse(self.column_exists())
        self.assertNotIn(
            ("common", NAME), MigrationRecorder(connection).applied_migrations()
        )

    def test_non_atomic_retries_only_the_statement_that_timed_out(self):
        # A replay of the first statement would fail: the column would exist.
        self.migration(
            "ALTER TABLE lock_side ADD COLUMN extra int", ADD_COLUMN, atomic=False
        )
        self.hold("SELECT * FROM lock_probe", seconds=1.5)
        self.assertIn("lock busy, retrying", self.migrate())
        self.assertTrue(self.column_exists())

    def test_non_atomic_with_an_atomic_step_is_not_replayed(self):
        self.migration(
            "ALTER TABLE lock_side ADD COLUMN extra int",
            ADD_COLUMN,
            atomic=False,
            inner_atomic=True,
        )
        self.hold("SELECT * FROM lock_probe", seconds=1.5)
        with self.assertRaisesMessage(CommandError, "non-atomic migration"):
            self.migrate()
        self.assertFalse(self.column_exists())

    def test_a_finished_non_atomic_migration_does_not_stop_later_work(self):
        def receiver(**kwargs):
            with transaction.atomic():
                self.execute("LOCK TABLE lock_probe")

        common = apps.get_app_config("common")
        post_migrate.connect(receiver, sender=common)
        self.addCleanup(post_migrate.disconnect, receiver, sender=common)
        self.migration("SELECT 1", atomic=False)
        self.hold("SELECT * FROM lock_probe", seconds=1.5)
        self.assertIn("lock busy, retrying", self.migrate())

    def test_unrecording_a_migration_restarts_the_lock_timer(self):
        self.hold("SELECT * FROM lock_probe", seconds=1.2)
        self.hold("SELECT * FROM lock_side", seconds=4.6)

        def roll_back_two():
            self.execute(ADD_COLUMN)
            MigrationRecorder(connection).record_unapplied("common", NAME)
            self.execute("ALTER TABLE lock_side ADD COLUMN extra int")

        MigrationRecorder(connection).record_applied("common", NAME)
        with patch.object(lock_safe_migrate, "GIVE_UP_AFTER_SECONDS", 3):
            lock_safe_migrate.run(
                connection, roll_back_two, lambda line: None, lambda: True
            )
        self.assertTrue(self.column_exists())

    def test_time_spent_redoing_work_counts_towards_giving_up(self):
        self.migration("SELECT pg_sleep(1.2)", ADD_COLUMN)
        self.hold("SELECT * FROM lock_probe", seconds=15)
        err = io.StringIO()
        with patch.object(lock_safe_migrate, "GIVE_UP_AFTER_SECONDS", 1):
            with self.assertRaisesMessage(CommandError, "migrate gave up"):
                call_command("migrate", "common", stdout=io.StringIO(), stderr=err)
        self.assertEqual(err.getvalue().count("retrying"), 1)

    def long_work_between_two_brief_locks(self, atomic):
        self.migration(
            ADD_COLUMN,
            "SELECT pg_sleep(3)",
            "ALTER TABLE lock_side ADD COLUMN extra int",
            atomic=atomic,
        )
        self.hold("SELECT * FROM lock_probe", seconds=1)
        self.hold("SELECT * FROM lock_side", seconds=5.6)
        with patch.object(lock_safe_migrate, "GIVE_UP_AFTER_SECONDS", 2):
            self.assertEqual(self.migrate().count("in 0.5s"), 2)
        self.assertTrue(self.column_exists())

    def test_long_work_between_two_brief_locks_does_not_count(self):
        self.long_work_between_two_brief_locks(atomic=False)

    def test_long_first_time_work_in_a_transaction_does_not_count(self):
        self.long_work_between_two_brief_locks(atomic=True)

    def test_the_wait_doubles_up_to_the_cap(self):
        calls, delays = [], []

        def busy_six_times():
            calls.append(None)
            if len(calls) <= 6:
                raise OperationalError from psycopg.errors.LockNotAvailable()

        with patch.object(lock_safe_migrate.time, "sleep", delays.append):
            lock_safe_migrate.run(
                connection, busy_six_times, lambda line: None, lambda: True
            )
        self.assertEqual(delays, [0.5, 1, 2, 4, 5, 5])

    def test_lock_timeout_is_short_during_the_run_and_restored_after(self):
        def show():
            with connection.cursor() as cursor:
                cursor.execute("SHOW lock_timeout")
                return cursor.fetchone()[0]

        self.execute("SET lock_timeout = '7s'")
        self.execute("RESET lock_timeout")
        before, during = show(), []
        lock_safe_migrate.run(
            connection, lambda: during.append(show()), lambda line: None, lambda: True
        )
        self.assertEqual(during, ["200ms"])
        self.assertEqual(show(), before)

    def test_only_a_concurrently_statement_waits_without_a_cap(self):
        def cap_seen(sql):
            seen = []

            def probe(execute, statement, params, many, context):
                if statement == sql:
                    context["cursor"].cursor.execute("SHOW lock_timeout")
                    seen.append(context["cursor"].cursor.fetchone()[0])
                    return None
                return execute(statement, params, many, context)

            def migrate():
                with connection.execute_wrapper(probe):  # inside the guard
                    self.execute(sql)

            lock_safe_migrate.run(connection, migrate, lambda line: None, lambda: True)
            return seen[0]

        capped = (
            "UPDATE lock_probe SET id = 1 WHERE 'concurrently' = ''",
            "ALTER TABLE lock_probe ADD COLUMN c int -- concurrently",
            "ALTER TABLE lock_probe ADD COLUMN concurrently_at int",
            "/* CREATE INDEX CONCURRENTLY */ DROP TABLE lock_probe",
            'DROP INDEX "drop index concurrently"',
        )
        uncapped = (
            "CREATE INDEX CONCURRENTLY i ON lock_probe (id)",
            "  -- why\n create unique index concurrently i on lock_probe (id)",
            "/* why */ DROP INDEX CONCURRENTLY IF EXISTS i",
            "REINDEX INDEX CONCURRENTLY i",
            "REINDEX (VERBOSE) TABLE CONCURRENTLY lock_probe",
            "REINDEX (CONCURRENTLY) TABLE lock_probe",
            "REFRESH MATERIALIZED VIEW CONCURRENTLY v",
            "ALTER TABLE p DETACH PARTITION c CONCURRENTLY",
        )
        for cap, statements in (("200ms", capped), ("0", uncapped)):
            for sql in statements:
                with self.subTest(sql=sql):
                    self.assertEqual(cap_seen(sql), cap)

    def test_a_dead_invalid_index_is_named_with_the_drop_advice(self):
        self.execute("INSERT INTO lock_side VALUES (1), (1)")
        with self.assertRaises(IntegrityError):
            self.execute(
                "CREATE UNIQUE INDEX CONCURRENTLY lock_side_dead_idx ON lock_side (id)"
            )
        lines = []
        lock_safe_migrate.run(connection, lambda: None, lines.append, lambda: True)
        self.assertIn("lock_side_dead_idx is INVALID", "".join(lines))
        self.assertIn("DROP INDEX CONCURRENTLY", "".join(lines))

    def test_a_running_index_build_is_not_offered_for_dropping(self):
        writer = self.connect()
        writer.execute("INSERT INTO lock_side VALUES (1)")
        builder = self.connect(autocommit=True)
        thread = threading.Thread(target=builder.execute, args=(ADD_INDEX,))
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not lock_safe_migrate.invalid_indexes(connection):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            lines = []
            lock_safe_migrate.run(connection, lambda: None, lines.append, lambda: True)
        finally:
            writer.rollback()
            thread.join()
        self.assertIn("lock_probe_side_idx is still being built", "".join(lines))
        self.assertNotIn("DROP INDEX", "".join(lines))

    def test_concurrent_index_build_waits_out_an_old_writer(self):
        self.migration(ADD_INDEX, atomic=False)
        self.hold("INSERT INTO lock_side VALUES (1)", seconds=1.5)
        output = self.migrate()
        self.assertNotIn("INVALID", output)
        self.assertNotIn("retrying", output)
        self.assertEqual(lock_safe_migrate.invalid_indexes(connection), [])

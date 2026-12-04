"""The real-artifact restore drill: manifest parsing, archive sniffing, target
safety, and the comparison that decides pass or fail.

Every test here is offline. The pg client binaries are replaced by fakes so the
suite stays network- and server-free, and the assertions are on the SQL and the
argv the drill *would* run plus the verdict it returns — the two places where a
wrong drill is dangerous.
"""

import io
import json
from pathlib import Path
from tempfile import mkdtemp

from django.core.management import CommandError
from django.test import SimpleTestCase, tag

from ops import backup_artifact as artifact
from ops.management.commands.restore_drill import Command


def _write(path, data):
    Path(path).write_bytes(data)
    return Path(path)


class SniffTests(SimpleTestCase):
    def setUp(self):
        self.dir = Path(mkdtemp(prefix="drill-artifact-"))
        self.addCleanup(
            lambda: [p.unlink() for p in self.dir.iterdir()] and self.dir.rmdir()
        )

    def test_refuses_a_zero_byte_file(self):
        """An empty file is the shape a failed copy leaves behind."""
        empty = self.dir / "cartwright-empty.dump"
        _write(empty, b"")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.sniff(empty)
        self.assertIn("zero-byte", str(caught.exception))

    def test_refuses_a_file_that_borrowed_the_name(self):
        """The suffix alone must not make a file a dump."""
        plain = self.dir / "cartwright-plain.dump"
        _write(plain, b"-- PostgreSQL database dump\n")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.sniff(plain)
        self.assertIn("not a pg_dump custom-format archive", str(caught.exception))

    def test_accepts_a_custom_format_header(self):
        dump = self.dir / "cartwright-real.dump"
        _write(dump, b"PGDMP" + bytes([1, 16, 0]) + b"\x00" * 32)
        self.assertIsNotNone(artifact.sniff(dump))

    def test_refuses_a_truncated_header(self):
        """Three of the five magic bytes is a copy that stopped mid-write."""
        short = self.dir / "cartwright-short.dump"
        _write(short, b"PGD")
        with self.assertRaises(artifact.ArtifactError):
            artifact.sniff(short)


class ManifestTests(SimpleTestCase):
    def setUp(self):
        self.dir = Path(mkdtemp(prefix="drill-manifest-"))
        self.addCleanup(
            lambda: [p.unlink() for p in self.dir.iterdir()] and self.dir.rmdir()
        )

    def test_missing_manifest_says_how_to_make_one(self):
        missing = self.dir / "absent.manifest.json"
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(missing)
        message = str(caught.exception)
        self.assertIn("backup_db", message)

    def test_manifest_with_no_tables_verifies_nothing(self):
        """An empty table set would pass every archive, so it is refused."""
        path = self.dir / "empty.manifest.json"
        path.write_text(json.dumps({"tables": {}}), encoding="utf-8")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("nothing to compare", str(caught.exception))

    def test_reads_counts_and_foreign_keys(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps(
                {
                    "tables": {"auth_user": 3, "orders_order": 7},
                    "foreign_keys": [
                        {
                            "name": "fk_coupon",
                            "child": "orders_order",
                            "parent": "orders_coupon",
                            "definition": "FOREIGN KEY (coupon_id) REFERENCES orders_coupon(id)",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        manifest = artifact.Manifest.load(path)
        self.assertEqual(manifest.tables, {"auth_user": 3, "orders_order": 7})
        self.assertEqual(len(manifest.fks), 1)
        self.assertEqual(manifest.fks[0].name, "fk_coupon")

    def test_default_manifest_sits_beside_the_dump(self):
        self.assertEqual(
            artifact.default_manifest_path("/b/cartwright-a.dump"),
            Path("/b/cartwright-a.dump.manifest.json"),
        )


class TargetNameTests(SimpleTestCase):
    def test_a_name_without_the_prefix_is_refused(self):
        """The one thing that must never happen is a restore over real data."""
        for name in ("cartwright_store", "postgres", "", "restore_drill_verify"):
            with self.assertRaises(artifact.ArtifactError):
                artifact.check_target_name(name)

    def test_its_own_name_is_accepted(self):
        name = artifact.target_name("20261204T000000Z_abc123")
        self.assertTrue(name.startswith(artifact.PREFIX))
        self.assertEqual(artifact.check_target_name(name), name)


class CompareTests(SimpleTestCase):
    def manifest(self, tables):
        return artifact.Manifest(tables=tables)

    def test_identical_counts_are_clean(self):
        problems = artifact.compare(
            self.manifest({"a": 1, "b": 2}), {"a": 1, "b": 2}, missing=set()
        )
        self.assertEqual(problems, [])

    def test_a_shorter_restore_is_reported_per_table(self):
        problems = artifact.compare(
            self.manifest({"orders_order": 7}), {"orders_order": 4}, missing=set()
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("had 7 row(s), restore has 4", problems[0])

    def test_a_table_absent_from_the_restore_is_reported_once(self):
        """A missing table must not also be reported as a count mismatch."""
        problems = artifact.compare(
            self.manifest({"orders_coupon": 1}), {}, missing={"orders_coupon"}
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("absent from the restore", problems[0])

    def test_a_taller_restore_is_also_a_failure(self):
        """Extra rows mean the manifest describes a different database."""
        problems = artifact.compare(
            self.manifest({"auth_user": 3}), {"auth_user": 4}, missing=set()
        )
        self.assertEqual(len(problems), 1)


class ForeignKeySqlTests(SimpleTestCase):
    def test_optional_relations_are_not_counted_as_violations(self):
        """MATCH SIMPLE: a NULL FK is satisfied, not dangling.

        Every guest order has a NULL user_id and most orders have no coupon, so
        without the NOT NULL guard the drill would fail almost every archive.
        """
        check = artifact.FkCheck(
            name="fk",
            child_table="orders_order",
            parent_table="orders_coupon",
            definition="FOREIGN KEY (coupon_id) REFERENCES orders_coupon(id)",
        )
        sql = check.violation_sql()
        self.assertIn('c."coupon_id" IS NOT NULL', sql)
        self.assertIn('"orders_coupon"', sql)

    def test_a_composite_key_requires_every_column(self):
        check = artifact.FkCheck(
            name="fk2",
            child_table="child",
            parent_table="parent",
            definition="FOREIGN KEY (a, b) REFERENCES parent(x, y)",
        )
        sql = check.violation_sql()
        self.assertIn('c."a" IS NOT NULL', sql)
        self.assertIn('c."b" IS NOT NULL', sql)

    def test_an_unparseable_definition_is_skipped_rather_than_guessed(self):
        check = artifact.FkCheck(
            name="fk3", child_table="c", parent_table="p", definition="something else"
        )
        self.assertIsNone(check.violation_sql())

    def test_identifiers_are_quoted(self):
        self.assertEqual(artifact.quote_ident('we"ird'), '"we""ird"')
        self.assertEqual(artifact.quote_ident("public.t"), '"public"."t"')
        self.assertEqual(artifact.quote_ident('"already"'), '"already"')


class CountsSqlTests(SimpleTestCase):
    def test_labels_are_the_plain_table_names(self):
        """The label must match the manifest key, not a quoted identifier."""
        sql = artifact.table_counts_sql(["auth_user"])
        self.assertIn("SELECT 'auth_user'", sql)
        self.assertIn('FROM "auth_user"', sql)

    def test_parse_round_trips(self):
        self.assertEqual(
            artifact.parse_counts("auth_user|3\norders_order|7\n"),
            {"auth_user": 3, "orders_order": 7},
        )

    def test_parse_ignores_noise(self):
        self.assertEqual(artifact.parse_counts("\n|bad\nx|notanint\n"), {})


class LibpqEnvTests(SimpleTestCase):
    def test_connection_travels_in_the_environment(self):
        env = artifact.libpq_env(
            {
                "NAME": "store",
                "USER": "u",
                "PASSWORD": "p",
                "HOST": "h",
                "PORT": "5433",
                "OPTIONS": {"sslmode": "require"},
            }
        )
        self.assertEqual(env["PGDATABASE"], "store")
        self.assertEqual(env["PGSSLMODE"], "require")
        self.assertEqual(env["PGPORT"], "5433")

    def test_an_override_reaches_the_maintenance_database(self):
        env = artifact.libpq_env({"NAME": "store"}, database="postgres")
        self.assertEqual(env["PGDATABASE"], "postgres")

    def test_redact_removes_the_identity(self):
        text = artifact.redact(
            "host h user u db store", {"HOST": "h", "USER": "u", "NAME": "store"}
        )
        self.assertNotIn("store", text)
        self.assertIn("***redacted***", text)


@tag("ops")
class FromBackupCommandTests(SimpleTestCase):
    def setUp(self):
        self.dir = Path(mkdtemp(prefix="drill-cmd-"))
        self.addCleanup(
            lambda: [p.unlink() for p in self.dir.iterdir()] and self.dir.rmdir()
        )
        self.dump = self.dir / "cartwright-x.dump"
        self.dump.write_bytes(b"PGDMP" + bytes([1, 16, 0]) + b"\x00" * 32)
        self.manifest = self.dir / "cartwright-x.dump.manifest.json"
        self.manifest.write_text(
            json.dumps({"tables": {"auth_user": 1}}), encoding="utf-8"
        )

    def run_command(self, **options):
        return Command().handle(
            database="default", from_backup=str(self.dump), keep_target=False, **options
        )

    def test_missing_artifact_is_named(self):
        with self.assertRaises(CommandError) as caught:
            Command().handle(
                database="default",
                from_backup=str(self.dir / "nope.dump"),
                keep_target=False,
            )
        self.assertIn("no artifact", str(caught.exception))

    def test_a_sqlite_alias_is_refused_with_the_reason(self):
        """A pg_dump archive can only be restored by a Postgres server."""
        with self.settings(
            DATABASES={
                "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
            }
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("needs a PostgreSQL connection", str(caught.exception))

    def test_dry_run_writes_nothing(self):
        """--dry-run reports the plan and returns before any server is touched.

        There is no PostgreSQL server in this suite, so reaching the create
        step would fail loudly; a clean return therefore proves the dry-run
        branch is what answered.
        """
        out = io.StringIO()
        with self.settings(
            DATABASES={
                "default": {"ENGINE": "django.db.backends.postgresql", "NAME": "store"}
            }
        ):
            Command(stdout=out).handle(
                database="default",
                from_backup=str(self.dump),
                keep_target=False,
                dry_run=True,
            )
        self.assertIn("DRY RUN", out.getvalue())
        self.assertIn("Nothing was read or written", out.getvalue())

    def test_a_manifest_the_archive_cannot_satisfy_fails_the_run(self):
        """The end-to-end verdict, with the pg clients faked."""
        calls = {"created": 0, "dropped": 0}

        def fake_createdb(config, stamp):
            calls["created"] += 1
            return artifact.target_name(stamp), True

        def fake_drop(config, name):
            calls["dropped"] += 1
            return True

        with (
            self.settings(
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.postgresql",
                        "NAME": "store",
                    }
                }
            ),
            self.subTest_case(),
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("did not restore into a copy that matches", str(caught.exception))
        self.assertEqual(calls["created"], calls["dropped"])

    def subTest_case(self):
        from unittest.mock import patch

        class _Ctx:
            def __enter__(inner):
                inner.stack = [
                    patch.object(
                        artifact,
                        "restorable_target",
                        side_effect=lambda c, s: (artifact.target_name(s), True),
                    ),
                    patch.object(artifact, "pg_restore_into"),
                    patch.object(
                        artifact,
                        "verify",
                        return_value=(
                            ["auth_user: backup had 1 row(s), restore has 0"],
                            {},
                            0,
                            {},
                        ),
                    ),
                    patch.object(artifact, "drop_target", return_value=True),
                ]
                for p in inner.stack:
                    p.start()
                return inner

            def __exit__(inner, *exc):
                for p in inner.stack:
                    p.stop()
                return False

        return _Ctx()

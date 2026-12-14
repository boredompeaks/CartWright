"""The real-artifact restore drill: manifest parsing, archive sniffing, target
safety, and the comparison that decides pass or fail.

Every test here is offline. The pg client binaries are replaced by fakes so the
suite stays network- and server-free, and the assertions are on the SQL and the
argv the drill *would* run plus the verdict it returns — the two places where a
wrong drill is dangerous.
"""

import hashlib
import io
import json
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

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
        empty = self.dir / "perfume-empty.dump"
        _write(empty, b"")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.sniff(empty)
        self.assertIn("zero-byte", str(caught.exception))

    def test_refuses_a_file_that_borrowed_the_name(self):
        """The suffix alone must not make a file a dump."""
        plain = self.dir / "perfume-plain.dump"
        _write(plain, b"-- PostgreSQL database dump\n")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.sniff(plain)
        self.assertIn("not a pg_dump custom-format archive", str(caught.exception))

    def test_accepts_a_custom_format_header(self):
        dump = self.dir / "perfume-real.dump"
        _write(dump, b"PGDMP" + bytes([1, 16, 0]) + b"\x00" * 32)
        self.assertIsNotNone(artifact.sniff(dump))

    def test_refuses_a_truncated_header(self):
        """Three of the five magic bytes is a copy that stopped mid-write."""
        short = self.dir / "perfume-short.dump"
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
                    "artifact": "perfume-a.dump",
                    "artifact_sha256": "a" * 64,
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
        self.assertEqual(manifest.artifact, "perfume-a.dump")
        self.assertEqual(len(manifest.fks), 1)
        self.assertEqual(manifest.fks[0].name, "fk_coupon")

    def test_a_manifest_that_names_no_artifact_is_refused(self):
        """A manifest is only valid for the dump it was written beside."""
        path = self.dir / "m.manifest.json"
        path.write_text(json.dumps({"tables": {"auth_user": 3}}), encoding="utf-8")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("does not name the artifact", str(caught.exception))

    def test_reads_the_artifact_sha256(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps(
                {
                    "artifact": "d.dump",
                    "artifact_sha256": "a" * 64,
                    "tables": {"auth_user": 3},
                }
            ),
            encoding="utf-8",
        )
        manifest = artifact.Manifest.load(path)
        self.assertEqual(manifest.artifact_sha256, "a" * 64)

    def test_a_malformed_artifact_sha256_is_refused(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps(
                {
                    "artifact": "d.dump",
                    "artifact_sha256": "not-a-digest",
                    "tables": {"auth_user": 3},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("artifact_sha256", str(caught.exception))

    def test_a_manifest_without_a_content_hash_is_refused(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps({"artifact": "d.dump", "tables": {"auth_user": 3}}),
            encoding="utf-8",
        )
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("no content hash", str(caught.exception))

    def test_a_manifest_with_a_non_integer_count_is_refused(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps({"artifact": "d.dump", "tables": {"auth_user": "many"}}),
            encoding="utf-8",
        )
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("not an integer", str(caught.exception))

    def test_a_manifest_whose_top_level_is_not_an_object_is_refused(self):
        path = self.dir / "m.manifest.json"
        path.write_text(json.dumps([{"tables": {"a": 1}}]), encoding="utf-8")
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("not a JSON object", str(caught.exception))

    def test_a_malformed_foreign_key_row_is_refused_not_skipped(self):
        """A manifest whose FK rows cannot be read must not silently verify zero."""
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps(
                {
                    "artifact": "d.dump",
                    "artifact_sha256": "a" * 64,
                    "tables": {"auth_user": 3},
                    "foreign_keys": [{"name": "fk_missing_columns"}],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("malformed", str(caught.exception))

    def test_an_unparseable_foreign_key_definition_is_refused(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps(
                {
                    "artifact": "d.dump",
                    "artifact_sha256": "a" * 64,
                    "tables": {"auth_user": 3},
                    "foreign_keys": [
                        {
                            "name": "fk",
                            "child": "auth_user",
                            "parent": "other",
                            "definition": "something else",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("cannot be checked", str(caught.exception))

    def test_foreign_keys_must_be_a_list(self):
        path = self.dir / "m.manifest.json"
        path.write_text(
            json.dumps(
                {
                    "artifact": "d.dump",
                    "artifact_sha256": "a" * 64,
                    "tables": {"auth_user": 3},
                    "foreign_keys": {"name": "fk"},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(artifact.ArtifactError) as caught:
            artifact.Manifest.load(path)
        self.assertIn("not a list", str(caught.exception))

    def test_default_manifest_sits_beside_the_dump(self):
        self.assertEqual(
            artifact.default_manifest_path("/b/perfume-a.dump"),
            Path("/b/perfume-a.dump.manifest.json"),
        )


class TargetNameTests(SimpleTestCase):
    def test_a_name_without_the_prefix_is_refused(self):
        """The one thing that must never happen is a restore over real data."""
        for name in ("perfume_store", "postgres", "", "restore_drill_verify"):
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


class DropTargetTests(SimpleTestCase):
    def test_a_failed_dropdb_raises(self):
        with (
            patch.object(artifact, "binary", return_value="/usr/bin/dropdb"),
            patch.object(artifact, "run_pg", return_value=(1, "", "boom")),
        ):
            with self.assertRaises(artifact.ArtifactError) as caught:
                artifact.drop_target({"NAME": "store"}, "restore_drill_verify_x")
        self.assertIn("could not drop", str(caught.exception))

    def test_a_successful_dropdb_returns_true(self):
        with (
            patch.object(artifact, "binary", return_value="/usr/bin/dropdb"),
            patch.object(artifact, "run_pg", return_value=(0, "", "")),
        ):
            self.assertTrue(
                artifact.drop_target({"NAME": "store"}, "restore_drill_verify_x")
            )


class VerifyTests(SimpleTestCase):
    def test_an_fk_check_that_cannot_run_fails_the_drill(self):
        check = artifact.FkCheck(
            name="fk",
            child_table="child",
            parent_table="parent",
            definition="FOREIGN KEY (parent_id) REFERENCES parent(id)",
        )
        manifest = artifact.Manifest(tables={"child": 1, "parent": 1}, fks=[check])

        def fake_psql(config, database, sql):
            if "UNION ALL" in sql:
                return "child|1\nparent|1"
            if "pg_constraint" in sql:
                return "fk|child|parent|FOREIGN KEY (parent_id) REFERENCES parent(id)"
            if "NOT EXISTS" in sql:
                raise artifact.ArtifactError("connection lost")
            raise AssertionError("unexpected query: " + sql[:80])

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            with self.assertRaises(artifact.ArtifactError) as caught:
                artifact.verify(None, "target", manifest)
        self.assertIn("connection lost", str(caught.exception))

    def test_a_connection_failure_is_not_reported_as_missing_tables(self):
        manifest = artifact.Manifest(tables={"a": 1, "b": 2})

        def fake_psql(config, database, sql):
            raise artifact.ArtifactError("connection refused")

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            with self.assertRaises(artifact.ArtifactError) as caught:
                artifact.verify(None, "target", manifest)
        self.assertIn("connection refused", str(caught.exception))

    def test_a_missing_table_is_still_reported_by_name(self):
        manifest = artifact.Manifest(tables={"a": 1, "b": 2})

        def fake_psql(config, database, sql):
            if "UNION ALL" in sql:
                raise artifact.ArtifactError("missing table")
            if "pg_tables" in sql:
                return "b"
            if 'FROM "b"' in sql:
                return "2"
            if 'FROM "a"' in sql:
                raise artifact.ArtifactError("missing table")
            raise AssertionError("unexpected query: " + sql[:80])

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            problems, counts, _, _ = artifact.verify(None, "target", manifest)
        self.assertEqual(problems, ["a: in the manifest but absent from the restore"])
        self.assertEqual(counts, {"b": 2})

    def test_an_fk_whose_table_is_absent_is_not_counted_as_checked(self):
        check = artifact.FkCheck(
            name="fk",
            child_table="a",
            parent_table="b",
            definition="FOREIGN KEY (b_id) REFERENCES b(id)",
        )
        manifest = artifact.Manifest(tables={"a": 1, "b": 2}, fks=[check])

        def fake_psql(config, database, sql):
            if "UNION ALL" in sql:
                raise artifact.ArtifactError("missing table")
            if "pg_tables" in sql:
                return "b"
            if 'FROM "b"' in sql:
                return "2"
            if 'FROM "a"' in sql:
                raise artifact.ArtifactError("missing table")
            if "pg_constraint" in sql:
                return ""
            if "NOT EXISTS" in sql:
                raise artifact.ArtifactError("missing child")
            raise AssertionError("unexpected query: " + sql[:80])

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            problems, _, checked, _ = artifact.verify(None, "target", manifest)
        self.assertEqual(checked, 0)
        self.assertIn("a: in the manifest but absent from the restore", problems)

    def test_an_fk_missing_from_the_restore_is_a_problem(self):
        check = artifact.FkCheck(
            name="fk",
            child_table="child",
            parent_table="parent",
            definition="FOREIGN KEY (parent_id) REFERENCES parent(id)",
        )
        manifest = artifact.Manifest(tables={"child": 1, "parent": 1}, fks=[check])

        def fake_psql(config, database, sql):
            if "UNION ALL" in sql:
                return "child|1\nparent|1"
            if "pg_constraint" in sql:
                return ""
            if "NOT EXISTS" in sql:
                return "0"
            raise AssertionError("unexpected query: " + sql[:80])

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            problems, _, _, _ = artifact.verify(None, "target", manifest)
        self.assertTrue(
            any("missing from the restore" in problem for problem in problems)
        )

    def test_an_fk_with_a_different_definition_is_a_problem(self):
        check = artifact.FkCheck(
            name="fk",
            child_table="child",
            parent_table="parent",
            definition="FOREIGN KEY (parent_id) REFERENCES parent(id)",
        )
        manifest = artifact.Manifest(tables={"child": 1, "parent": 1}, fks=[check])

        def fake_psql(config, database, sql):
            if "UNION ALL" in sql:
                return "child|1\nparent|1"
            if "pg_constraint" in sql:
                return "fk|child|parent|FOREIGN KEY (other_id) REFERENCES parent(id)"
            if "NOT EXISTS" in sql:
                return "0"
            raise AssertionError("unexpected query: " + sql[:80])

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            problems, _, _, _ = artifact.verify(None, "target", manifest)
        self.assertTrue(any("different definition" in problem for problem in problems))

    def test_an_fk_present_with_the_manifest_definition_is_clean(self):
        definition = "FOREIGN KEY (parent_id) REFERENCES parent(id)"
        check = artifact.FkCheck(
            name="fk",
            child_table="child",
            parent_table="parent",
            definition=definition,
        )
        manifest = artifact.Manifest(tables={"child": 1, "parent": 1}, fks=[check])

        def fake_psql(config, database, sql):
            if "UNION ALL" in sql:
                return "child|1\nparent|1"
            if "pg_constraint" in sql:
                return f"fk|child|parent|{definition}"
            if "NOT EXISTS" in sql:
                return "0"
            raise AssertionError("unexpected query: " + sql[:80])

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            problems, _, checked, _ = artifact.verify(None, "target", manifest)
        self.assertEqual(problems, [])
        self.assertEqual(checked, 1)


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
        self.dump = self.dir / "perfume-x.dump"
        self.dump.write_bytes(b"PGDMP" + bytes([1, 16, 0]) + b"\x00" * 32)
        self.manifest = self.dir / "perfume-x.dump.manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "artifact": self.dump.name,
                    "artifact_sha256": hashlib.sha256(
                        self.dump.read_bytes()
                    ).hexdigest(),
                    "tables": {"auth_user": 1},
                }
            ),
            encoding="utf-8",
        )

    def run_command(self, **options):
        return Command().handle(
            database="default", from_backup=str(self.dump), keep_target=False, **options
        )

    def write_manifest(self, *, artifact_name, sha256=None, path=None):
        if sha256 is None:
            sha256 = hashlib.sha256(self.dump.read_bytes()).hexdigest()
        payload = {
            "artifact": artifact_name,
            "artifact_sha256": sha256,
            "tables": {"auth_user": 1},
        }
        (path or self.manifest).write_text(json.dumps(payload), encoding="utf-8")

    def test_missing_artifact_is_named(self):
        with self.assertRaises(CommandError) as caught:
            Command().handle(
                database="default",
                from_backup=str(self.dir / "nope.dump"),
                keep_target=False,
            )
        self.assertIn("no artifact", str(caught.exception))
        self.assertIn("cartwright-*.dump", str(caught.exception))
        self.assertIn("perfume-*.dump", str(caught.exception))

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
        self.assertIn("Nothing was written", out.getvalue())
        self.assertIn("dump and its manifest were read", out.getvalue())

    def test_a_failed_verification_drops_the_target_it_created(self):
        """The end-to-end verdict, with the pg clients faked.

        The fakes are the ones the command actually calls; the old test patched
        lambdas that never touched its counters, so its 0 == 0 assertion pinned
        nothing.
        """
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
            patch.object(artifact, "restorable_target", side_effect=fake_createdb),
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
            patch.object(artifact, "drop_target", side_effect=fake_drop),
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("did not restore into a copy that matches", str(caught.exception))
        self.assertEqual(calls, {"created": 1, "dropped": 1})

    def test_a_manifest_for_a_different_dump_is_refused(self):
        self.write_manifest(
            artifact_name="perfume-other.dump",
            sha256=hashlib.sha256(b"a different artifact").hexdigest(),
        )
        with (
            self.settings(
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.postgresql",
                        "NAME": "store",
                    }
                }
            ),
            patch.object(artifact, "restorable_target") as createdb,
            patch.object(artifact, "pg_restore_into"),
            patch.object(
                artifact,
                "verify",
                return_value=([], {"auth_user": 1}, 0, {}),
            ),
            patch.object(artifact, "drop_target", return_value=True),
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("describes 'perfume-other.dump'", str(caught.exception))
        self.assertIn("hashes to", str(caught.exception))
        self.assertIn(self.dump.name, str(caught.exception))
        createdb.assert_not_called()

    def test_a_manifest_with_a_mismatched_content_hash_is_refused(self):
        self.write_manifest(artifact_name=self.dump.name, sha256="0" * 64)
        with (
            self.settings(
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.postgresql",
                        "NAME": "store",
                    }
                }
            ),
            patch.object(artifact, "restorable_target") as createdb,
            patch.object(artifact, "pg_restore_into"),
            patch.object(
                artifact,
                "verify",
                return_value=([], {"auth_user": 1}, 0, {}),
            ),
            patch.object(artifact, "drop_target", return_value=True),
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("hashes to", str(caught.exception))
        createdb.assert_not_called()

    def test_a_renamed_dump_verifies_when_its_bytes_match_the_manifest(self):
        renamed = self.dir / "renamed.dump"
        renamed.write_bytes(self.dump.read_bytes())
        self.write_manifest(
            artifact_name=self.dump.name,
            sha256=hashlib.sha256(self.dump.read_bytes()).hexdigest(),
            path=self.dir / "renamed.dump.manifest.json",
        )
        calls = {"dropped": 0}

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
            patch.object(
                artifact,
                "restorable_target",
                side_effect=lambda c, s: (artifact.target_name(s), True),
            ),
            patch.object(artifact, "pg_restore_into"),
            patch.object(
                artifact,
                "verify",
                return_value=([], {"auth_user": 1}, 0, {}),
            ),
            patch.object(artifact, "drop_target", side_effect=fake_drop),
        ):
            Command().handle(
                database="default",
                from_backup=str(renamed),
                keep_target=False,
            )
        self.assertEqual(calls["dropped"], 1)

    def test_simulate_failure_corrupts_the_real_restore(self):
        calls = {"verify": 0, "deleted": False, "dropped": 0}

        def fake_verify(config, target, manifest):
            calls["verify"] += 1
            if calls["verify"] == 1:
                return [], {"auth_user": 1}, 0, {}
            return (
                ["auth_user: backup had 1 row(s), restore has 0"],
                {"auth_user": 0},
                0,
                {},
            )

        def fake_psql(config, database, sql):
            if sql.startswith("DELETE FROM"):
                calls["deleted"] = True
                return "1"
            raise AssertionError("unexpected SQL: " + sql[:80])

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
            patch.object(
                artifact,
                "restorable_target",
                side_effect=lambda c, s: (artifact.target_name(s), True),
            ),
            patch.object(artifact, "pg_restore_into"),
            patch.object(artifact, "verify", side_effect=fake_verify),
            patch.object(artifact, "psql_scalar", side_effect=fake_psql),
            patch.object(artifact, "drop_target", side_effect=fake_drop),
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command(simulate_failure=True)
        self.assertTrue(calls["deleted"])
        self.assertEqual(calls["verify"], 2)
        self.assertEqual(calls["dropped"], 1)
        self.assertIn("did not restore into a copy that matches", str(caught.exception))

    def test_simulate_failure_prefers_a_child_over_a_populated_parent(self):
        """A parent table can sort first while a child still references it."""
        calls = []

        def fake_psql(config, database, sql):
            calls.append(sql)
            if "auth_group" in sql:
                raise artifact.ArtifactError(
                    'psql failed: ERROR: update or delete on table "auth_group" '
                    "violates foreign key constraint"
                )
            return "1"

        foreign_keys = [
            artifact.FkCheck(
                name="fk_user_group_group",
                child_table="auth_user_groups",
                parent_table="auth_group",
                definition=(
                    "FOREIGN KEY (group_id) REFERENCES auth_group(id) "
                    "DEFERRABLE INITIALLY DEFERRED"
                ),
            )
        ]
        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            removed = Command(stdout=io.StringIO())._remove_one_row(
                None,
                "restore_drill_verify_test",
                {"auth_group": 1, "auth_user_groups": 1},
                foreign_keys,
            )

        self.assertTrue(removed)
        self.assertIn("auth_user_groups", calls[0])
        self.assertNotIn("auth_group", calls[0])

    def test_simulate_failure_continues_after_a_foreign_key_rejection(self):
        calls = []

        def fake_psql(config, database, sql):
            calls.append(sql)
            if "auth_permission" in sql:
                raise artifact.ArtifactError(
                    "psql failed: ERROR: update or delete on table "
                    '"auth_permission" violates foreign key constraint'
                )
            return "1"

        foreign_keys = [
            artifact.FkCheck(
                name="fk_permission_group",
                child_table="auth_permission",
                parent_table="auth_group",
                definition="FOREIGN KEY (group_id) REFERENCES auth_group(id)",
            )
        ]
        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            removed = Command(stdout=io.StringIO())._remove_one_row(
                None,
                "restore_drill_verify_test",
                {"auth_group": 1, "auth_permission": 1},
                foreign_keys,
            )

        self.assertTrue(removed)
        self.assertEqual(len(calls), 2)
        self.assertIn("auth_permission", calls[0])
        self.assertIn("auth_group", calls[1])

    def test_simulate_failure_fails_when_no_row_can_be_deleted(self):
        def fake_psql(config, database, sql):
            raise artifact.ArtifactError(
                "psql failed: ERROR: update or delete violates foreign key constraint"
            )

        with patch.object(artifact, "psql_scalar", side_effect=fake_psql):
            with self.assertRaises(artifact.ArtifactError) as caught:
                Command(stdout=io.StringIO())._remove_one_row(
                    None,
                    "restore_drill_verify_test",
                    {"auth_group": 1},
                    [],
                )
        self.assertIn("could not delete any row", str(caught.exception))

    def test_a_manifest_without_a_content_hash_is_refused(self):
        self.manifest.write_text(
            json.dumps({"artifact": self.dump.name, "tables": {"auth_user": 1}}),
            encoding="utf-8",
        )
        with self.settings(
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.postgresql",
                    "NAME": "store",
                }
            }
        ):
            with self.assertRaises(CommandError) as caught:
                self.run_command()
        self.assertIn("no content hash", str(caught.exception))

    def test_a_failed_drop_fails_the_drill_instead_of_passing(self):
        out = io.StringIO()
        drops = []

        def fake_drop(config, name):
            drops.append(name)
            return False

        with (
            self.settings(
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.postgresql",
                        "NAME": "store",
                    }
                }
            ),
            patch.object(
                artifact,
                "restorable_target",
                side_effect=lambda c, s: (artifact.target_name(s), True),
            ),
            patch.object(artifact, "pg_restore_into"),
            patch.object(
                artifact,
                "verify",
                return_value=([], {"auth_user": 1}, 0, {}),
            ),
            patch.object(artifact, "drop_target", side_effect=fake_drop),
        ):
            with self.assertRaises(CommandError) as caught:
                Command(stdout=out).handle(
                    database="default",
                    from_backup=str(self.dump),
                    keep_target=False,
                )
        self.assertIn("cleanup did not", str(caught.exception))
        self.assertNotIn("PASSED", out.getvalue())
        self.assertTrue(drops)

    def test_an_interrupt_drops_the_target(self):
        calls = {"dropped": 0}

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
            patch.object(
                artifact,
                "restorable_target",
                side_effect=lambda c, s: (artifact.target_name(s), True),
            ),
            patch.object(artifact, "pg_restore_into", side_effect=KeyboardInterrupt),
            patch.object(artifact, "drop_target", side_effect=fake_drop),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.run_command()
        self.assertEqual(calls["dropped"], 1)

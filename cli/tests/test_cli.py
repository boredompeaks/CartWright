import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from cartwright import cli


def _fake_run(*, config_rc=0, fresh="fresh", migrate_rc=0):
    # PR201-delta3: dispatch on argv so config/probe/migrate/up keep order.
    def run(cmd, **kwargs):
        if "config" in cmd:
            return mock.Mock(
                returncode=config_rc, stdout="backend\nredis\nworker\nbeat\ndb\n"
            )
        if "shell" in cmd:
            if fresh == "fresh":
                return mock.Mock(returncode=0, stdout="CARTWRIGHT_DB_FRESH\n")
            if fresh == "existing":
                return mock.Mock(returncode=0, stdout="CARTWRIGHT_DB_EXISTING\n")
            return mock.Mock(returncode=1, stdout="")
        if cmd[-1] == "migrate":
            return mock.Mock(returncode=migrate_rc, stdout="")
        return mock.Mock(returncode=0, stdout="")

    return run


def _calls(run):
    return [c.args[0] for c in run.call_args_list]


CONFIG_CALL = ["docker", "compose", "-f", "c.yml", "config", "--services"]
MIGRATE_CALL = (
    "docker compose -f c.yml run --rm backend python manage.py migrate".split()
)


class ImageRefTests(unittest.TestCase):
    def test_defaults(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(
                cli.image_ref(),
                "ghcr.io/boredompeaks/perfume-store-backend-backend:latest",
            )

    def test_default_image_matches_published_ghcr_name(self):
        # PR201-delta1: ghcr-publish computes ghcr.io/<repo>-backend.
        self.assertEqual(cli.DEFAULT_IMAGE_NAME, "perfume-store-backend-backend")
        self.assertEqual(cli.DEFAULT_REGISTRY, "ghcr.io/boredompeaks")

    def test_explicit_version_beats_env(self):
        with mock.patch.dict("os.environ", {"CARTWRIGHT_VERSION": "latest"}):
            self.assertEqual(
                cli.image_ref(version="v0.1.0"),
                "ghcr.io/boredompeaks/perfume-store-backend-backend:v0.1.0",
            )

    def test_full_image_wins(self):
        self.assertEqual(
            cli.image_ref(image="example.test/core:1", version="v9.9.9"),
            "example.test/core:1",
        )


class CommandTests(unittest.TestCase):
    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_pins_image_and_passes_services(self, run):
        run.side_effect = _fake_run(fresh="fresh")
        rc = cli.main(["up", "--compose", "c.yml", "--tag", "v0.1.0", "backend"])
        self.assertEqual(rc, 0)
        # PR201-delta3: validate, probe fresh, migrate, then up.
        calls = _calls(run)
        self.assertEqual(calls[0], CONFIG_CALL)
        self.assertIn("shell", calls[1])
        self.assertEqual(calls[2], MIGRATE_CALL)
        self.assertEqual(
            calls[3], ["docker", "compose", "-f", "c.yml", "up", "-d", "backend"]
        )
        self.assertEqual(len(calls), 4)
        self.assertEqual(
            run.call_args_list[3].kwargs["env"]["CARTWRIGHT_IMAGE"],
            "ghcr.io/boredompeaks/perfume-store-backend-backend:v0.1.0",
        )

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_migrate_failure_starts_nothing(self, run):
        run.side_effect = _fake_run(fresh="fresh", migrate_rc=1)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["up", "--compose", "c.yml"])
        self.assertEqual(rc, 1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(_calls(run)[1], MIGRATE_CALL)
        self.assertIn("migration failed", err.getvalue())

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_without_backend_skips_migrate(self, run):
        run.side_effect = _fake_run()
        rc = cli.main(["up", "--compose", "c.yml", "redis"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            _calls(run),
            [CONFIG_CALL, ["docker", "compose", "-f", "c.yml", "up", "-d", "redis"]],
        )

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_existing_database_skips_migrate_and_warns(self, run):
        # PR201-delta3: existing DB must not auto-migrate under live writers.
        run.side_effect = _fake_run(fresh="existing")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["up", "--compose", "c.yml", "backend"])
        self.assertEqual(rc, 0)
        calls = _calls(run)
        self.assertNotIn(MIGRATE_CALL, calls)
        self.assertEqual(
            calls[-1], ["docker", "compose", "-f", "c.yml", "up", "-d", "backend"]
        )
        self.assertIn("existing database", err.getvalue())
        self.assertIn("--migrate", err.getvalue())

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_unknown_database_skips_migrate_and_warns(self, run):
        run.side_effect = _fake_run(fresh="unknown")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["up", "--compose", "c.yml", "backend"])
        self.assertEqual(rc, 0)
        self.assertNotIn(MIGRATE_CALL, _calls(run))
        self.assertIn("could not verify", err.getvalue())

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_migrate_flag_forces_migrate_on_existing_database(self, run):
        run.side_effect = _fake_run(fresh="existing")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["up", "--compose", "c.yml", "--migrate", "backend"])
        self.assertEqual(rc, 0)
        calls = _calls(run)
        self.assertEqual(
            calls,
            [
                CONFIG_CALL,
                MIGRATE_CALL,
                ["docker", "compose", "-f", "c.yml", "up", "-d", "backend"],
            ],
        )
        self.assertIn("Pause capture writers", err.getvalue())

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_invalid_service_fails_before_migrate(self, run):
        # PR201-delta3: a typo must fail validation before any migrate/up.
        run.side_effect = _fake_run(fresh="fresh")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["up", "--compose", "c.yml", "backend", "wroker"])
        self.assertEqual(rc, 2)
        self.assertEqual(_calls(run), [CONFIG_CALL])
        self.assertIn("wroker", err.getvalue())

    @mock.patch("cartwright.cli.subprocess.run")
    def test_up_config_failure_starts_nothing(self, run):
        run.side_effect = _fake_run(config_rc=1)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["up", "--compose", "c.yml", "--migrate", "backend"])
        self.assertEqual(rc, 1)
        self.assertEqual(_calls(run), [CONFIG_CALL])
        self.assertIn("could not list compose services", err.getvalue())

    @mock.patch("cartwright.cli.subprocess.run")
    def test_pull(self, run):
        run.return_value = mock.Mock(returncode=0)
        cli.main(["pull", "--image", "ghcr.io/acme/core:v1"])
        self.assertEqual(
            run.call_args.args[0], ["docker", "pull", "ghcr.io/acme/core:v1"]
        )

    @mock.patch("cartwright.cli.subprocess.run")
    def test_logs_follows(self, run):
        run.return_value = mock.Mock(returncode=0)
        cli.main(["logs", "--compose", "c.yml", "worker"])
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "compose", "-f", "c.yml", "logs", "-f", "worker"],
        )


class PackagingTests(unittest.TestCase):
    def test_cli_license_matches_root_and_is_referenced_in_tree(self):
        # PR201-delta2: ../LICENSE is outside the sdist root, so cli/ carries a synced copy.
        cli_dir = Path(__file__).resolve().parents[1]
        self.assertEqual((cli_dir / "LICENSE").read_bytes(), (cli_dir.parent / "LICENSE").read_bytes())
        pyproject = (cli_dir / "pyproject.toml").read_text()
        self.assertIn('license-files = ["LICENSE"]', pyproject)
        self.assertNotIn('"../LICENSE"', pyproject)


if __name__ == "__main__":
    unittest.main()

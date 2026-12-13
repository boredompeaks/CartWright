import unittest
from unittest import mock

from cartwright import cli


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
        run.return_value = mock.Mock(returncode=0)
        rc = cli.main(["up", "--compose", "c.yml", "--tag", "v0.1.0", "backend"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "compose", "-f", "c.yml", "up", "-d", "backend"],
        )
        self.assertEqual(
            run.call_args.kwargs["env"]["CARTWRIGHT_IMAGE"],
            "ghcr.io/boredompeaks/perfume-store-backend-backend:v0.1.0",
        )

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


if __name__ == "__main__":
    unittest.main()

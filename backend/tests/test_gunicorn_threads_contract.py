from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]

# Issue #64: 3 sync workers serve only 3 concurrent requests; gthread keeps
# the same worker count but lets each worker serve --threads requests at
# once (3 * 4 = 12 slots), sane for one container against Postgres'
# default 100 max_connections.
WORKERS = "3"
THREADS = "4"
WORKER_CLASS = "gthread"


def gunicorn_argv(text):
    line = next(
        ln
        for ln in text.splitlines()
        if "gunicorn" in ln and not ln.strip().startswith("#")
    )
    tokens = line.split()
    return tokens[tokens.index("gunicorn") :]


class GunicornThreadsContractTests(SimpleTestCase):
    def setUp(self):
        self.dockerfile_argv = gunicorn_argv(
            (REPO_ROOT / "backend/Dockerfile").read_text(encoding="utf-8")
        )
        self.procfile_argv = gunicorn_argv(
            (REPO_ROOT / "Procfile").read_text(encoding="utf-8")
        )

    def test_both_entrypoints_use_gthread_with_explicit_threads(self):
        for label, argv in (
            ("Dockerfile", self.dockerfile_argv),
            ("Procfile", self.procfile_argv),
        ):
            with self.subTest(entrypoint=label):
                self.assertIn("--worker-class", argv)
                self.assertEqual(argv[argv.index("--worker-class") + 1], WORKER_CLASS)
                self.assertIn("--threads", argv)
                self.assertEqual(argv[argv.index("--threads") + 1], THREADS)
                self.assertIn("--workers", argv)
                self.assertEqual(argv[argv.index("--workers") + 1], WORKERS)

    def test_entrypoints_stay_identical(self):
        dockerfile = [t.strip('"]') for t in self.dockerfile_argv]
        self.assertEqual(dockerfile, self.procfile_argv)

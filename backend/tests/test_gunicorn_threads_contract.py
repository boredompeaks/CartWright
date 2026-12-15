from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]

# Issue #64: workers/threads are env-tunable (no rebuild/redeploy of code);
# the committed defaults stay 3 workers x 4 threads = 12 slots. Each web
# thread can hold one pooled DB connection (DB_CONN_MAX_AGE=60 default), so
# 3 x 4 = 12 is also the web tier's max DB-connection demand
# against Postgres' default 100 max_connections (97 non-superuser), leaving
# headroom for the Celery worker/beat and one-off admin/migrate sessions.
# Hand-written literals: changing a default here must be a deliberate edit
# of this pin plus the runbook arithmetic, never a silent drift.
WORKERS = "${GUNICORN_WORKERS:-3}"
THREADS = "${GUNICORN_THREADS:-4}"
WORKER_CLASS = "gthread"
WORKERS_FRAGMENT = "--workers ${GUNICORN_WORKERS:-3}"
THREADS_FRAGMENT = "--threads ${GUNICORN_THREADS:-4}"
DEFAULT_WORKERS = 3
DEFAULT_THREADS = 4
POSTGRES_DEFAULT_MAX_CONNECTIONS = 100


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
        self.dockerfile_text = (REPO_ROOT / "backend/Dockerfile").read_text(
            encoding="utf-8"
        )
        self.procfile_text = (REPO_ROOT / "Procfile").read_text(encoding="utf-8")
        self.dockerfile_argv = gunicorn_argv(self.dockerfile_text)
        self.procfile_argv = gunicorn_argv(self.procfile_text)

    def test_both_entrypoints_use_env_tunable_gthread_with_explicit_threads(self):
        for label, argv, text in (
            ("Dockerfile", self.dockerfile_argv, self.dockerfile_text),
            ("Procfile", self.procfile_argv, self.procfile_text),
        ):
            with self.subTest(entrypoint=label):
                self.assertIn("--worker-class", argv)
                self.assertEqual(argv[argv.index("--worker-class") + 1], WORKER_CLASS)
                self.assertIn("--threads", argv)
                self.assertEqual(argv[argv.index("--threads") + 1], THREADS)
                self.assertIn("--workers", argv)
                self.assertEqual(argv[argv.index("--workers") + 1], WORKERS)
                # Literal config lines, hand-written (deployment-contract style).
                self.assertIn(WORKERS_FRAGMENT, text)
                self.assertIn(THREADS_FRAGMENT, text)
                self.assertIn("--worker-class gthread", text)

    def test_committed_defaults_fit_the_db_connection_budget(self):
        # The literals above carry the defaults; parse them out of the pin
        # constants themselves so a changed default cannot pass silently.
        workers = int(WORKERS.rsplit(":-", 1)[1].rstrip("}"))
        threads = int(THREADS.rsplit(":-", 1)[1].rstrip("}"))
        self.assertEqual(workers, DEFAULT_WORKERS)
        self.assertEqual(threads, DEFAULT_THREADS)
        web_connections = workers * threads
        self.assertEqual(web_connections, 12)
        # 12 web + Celery/admin headroom must fit the default budget; the
        # runbook keeps web at under half of it on a default Postgres.
        self.assertLessEqual(web_connections, POSTGRES_DEFAULT_MAX_CONNECTIONS // 2)

    def test_entrypoints_stay_identical(self):
        dockerfile = [t.strip('"]') for t in self.dockerfile_argv]
        self.assertEqual(dockerfile, self.procfile_argv)

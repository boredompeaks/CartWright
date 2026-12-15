import json
import os
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
SCRIPT_PATH = BACKEND_DIR / "scripts/gunicorn-web.sh"
SCRIPT_REF = "scripts/gunicorn-web.sh"

# Issue #64: workers/threads are env-tunable (no rebuild/redeploy of code);
# the committed defaults stay 3 workers x 4 threads = 12 slots. Each web
# thread can hold one pooled DB connection (DB_CONN_MAX_AGE=60 default), so
# 3 x 4 = 12 is also the web tier's max DB-connection demand
# against Postgres' default 100 max_connections (97 non-superuser), leaving
# headroom for the Celery worker/beat and one-off admin/migrate sessions.
# Hand-written literals: changing a default here must be a deliberate edit
# of this pin plus the runbook arithmetic, never a silent drift.
# PR285-devin: both entrypoints now delegate to the one shared startup
# script, which refuses zero/non-positive counts before gunicorn binds
# (0 workers would listen without serving; 0 threads fail worker boot).
WORKERS = "${GUNICORN_WORKERS:-3}"
THREADS = "${GUNICORN_THREADS:-4}"
WORKER_CLASS = "gthread"
WORKERS_FRAGMENT = '--workers "$workers"'
THREADS_FRAGMENT = '--threads "$threads"'
DEFAULT_WORKERS = 3
DEFAULT_THREADS = 4
POSTGRES_DEFAULT_MAX_CONNECTIONS = 100


def gunicorn_argv(text):
    joined = text.replace("\\\n", " ")
    line = next(
        ln
        for ln in joined.splitlines()
        if "gunicorn" in ln and not ln.strip().startswith("#")
    )
    tokens = line.split()
    return [t.strip('"') for t in tokens[tokens.index("gunicorn") :]]


class GunicornThreadsContractTests(SimpleTestCase):
    def setUp(self):
        self.dockerfile_text = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
        self.procfile_text = (REPO_ROOT / "Procfile").read_text(encoding="utf-8")

    def entrypoint_commands(self):
        cmd_line = next(
            ln for ln in self.dockerfile_text.splitlines() if ln.startswith("CMD ")
        )
        docker_argv = json.loads(cmd_line[len("CMD ") :].strip())
        web_line = next(
            ln for ln in self.procfile_text.splitlines() if ln.startswith("web:")
        )
        return (
            ("Dockerfile", docker_argv, BACKEND_DIR),
            (
                "Procfile",
                ["sh", "-c", web_line.split(":", 1)[1].strip()],
                REPO_ROOT,
            ),
        )

    def script_text(self):
        self.assertTrue(
            SCRIPT_PATH.is_file(), f"{SCRIPT_REF} must exist as the shared startup"
        )
        return SCRIPT_PATH.read_text(encoding="utf-8")

    def run_entrypoint(self, argv, cwd, overrides):
        with tempfile.TemporaryDirectory() as stub_dir:
            stub = Path(stub_dir) / "gunicorn"
            stub.write_text('#!/bin/sh\necho "GUNICORN-STUB:$*"\n', encoding="utf-8")
            stub.chmod(0o755)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("GUNICORN_WORKERS", "GUNICORN_THREADS")
            }
            env["PATH"] = stub_dir + os.pathsep + env.get("PATH", "")
            env["PORT"] = "18099"
            env.update(overrides)
            return subprocess.run(
                argv,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

    def test_both_entrypoints_use_env_tunable_gthread_with_explicit_threads(self):
        for label, argv, _cwd in self.entrypoint_commands():
            with self.subTest(entrypoint=label):
                command = " ".join(argv)
                self.assertIn(SCRIPT_REF, command)
                # The gunicorn argv lives only in the shared script.
                self.assertNotIn("--workers", command)
                self.assertNotIn("--threads", command)
        script = self.script_text()
        argv = gunicorn_argv(script)
        self.assertEqual(argv[0], "gunicorn")
        self.assertIn("config.wsgi:application", argv)
        self.assertIn("--worker-class", argv)
        self.assertEqual(argv[argv.index("--worker-class") + 1], WORKER_CLASS)
        self.assertIn("--threads", argv)
        self.assertEqual(argv[argv.index("--threads") + 1], "$threads")
        self.assertIn("--workers", argv)
        self.assertEqual(argv[argv.index("--workers") + 1], "$workers")
        # Literal config lines, hand-written (deployment-contract style).
        self.assertIn(f"workers={WORKERS}", script)
        self.assertIn(f"threads={THREADS}", script)
        self.assertIn(WORKERS_FRAGMENT, script)
        self.assertIn(THREADS_FRAGMENT, script)
        self.assertIn("--worker-class gthread", script)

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
        commands = {label: argv for label, argv, _cwd in self.entrypoint_commands()}
        self.assertEqual(commands["Dockerfile"][-1], f"exec sh {SCRIPT_REF}")
        procfile_command = commands["Procfile"][-1]
        self.assertEqual(procfile_command, f"cd backend && exec sh {SCRIPT_REF}")
        self.assertEqual(
            procfile_command.split(" && ", 1)[1], commands["Dockerfile"][-1]
        )

    def test_zero_workers_rejected_by_both_entrypoints(self):
        for label, argv, cwd in self.entrypoint_commands():
            with self.subTest(entrypoint=label):
                result = self.run_entrypoint(argv, cwd, {"GUNICORN_WORKERS": "0"})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("GUNICORN_WORKERS", result.stderr)
                self.assertNotIn("GUNICORN-STUB", result.stdout + result.stderr)

    def test_zero_threads_rejected_by_both_entrypoints(self):
        for label, argv, cwd in self.entrypoint_commands():
            with self.subTest(entrypoint=label):
                result = self.run_entrypoint(argv, cwd, {"GUNICORN_THREADS": "0"})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("GUNICORN_THREADS", result.stderr)
                self.assertNotIn("GUNICORN-STUB", result.stdout + result.stderr)

    def test_non_positive_or_non_integer_counts_rejected_by_name(self):
        cases = (
            ({"GUNICORN_WORKERS": "-1"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_THREADS": "-2"}, "GUNICORN_THREADS"),
            ({"GUNICORN_WORKERS": "abc"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_THREADS": "1.5"}, "GUNICORN_THREADS"),
        )
        for overrides, setting in cases:
            for label, argv, cwd in self.entrypoint_commands():
                with self.subTest(entrypoint=label, overrides=overrides):
                    result = self.run_entrypoint(argv, cwd, overrides)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(setting, result.stderr)
                    self.assertNotIn("GUNICORN-STUB", result.stdout + result.stderr)

    def test_valid_overrides_reach_gunicorn(self):
        overrides = {"GUNICORN_WORKERS": "2", "GUNICORN_THREADS": "5"}
        for label, argv, cwd in self.entrypoint_commands():
            with self.subTest(entrypoint=label):
                result = self.run_entrypoint(argv, cwd, overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("GUNICORN-STUB", result.stdout)
                self.assertIn("--workers 2", result.stdout)
                self.assertIn("--threads 5", result.stdout)
                self.assertIn("--bind 0.0.0.0:18099", result.stdout)

    def test_unset_or_empty_counts_keep_documented_defaults(self):
        cases = (
            ("unset", {}),
            ("empty", {"GUNICORN_WORKERS": "", "GUNICORN_THREADS": ""}),
        )
        for case_label, overrides in cases:
            for label, argv, cwd in self.entrypoint_commands():
                with self.subTest(entrypoint=label, case=case_label):
                    result = self.run_entrypoint(argv, cwd, overrides)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("--workers 3", result.stdout)
                    self.assertIn("--threads 4", result.stdout)

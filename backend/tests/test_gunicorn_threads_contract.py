import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
SCRIPT_PATH = BACKEND_DIR / "scripts/gunicorn-web.sh"
SCRIPT_REF = "scripts/gunicorn-web.sh"

# Issue #64: workers/threads are env-tunable (no rebuild/redeploy of code).
# Unset they come from common/connection_budget.py; with no database to ask it
# is 2 workers x 6 threads = 12 threads: two Python
# processes for a 2-vCPU box (more workers than cores mostly buys context
# switching) with six threads each to hide DB round trips. Each web
# thread can hold one pooled DB connection (DB_CONN_MAX_AGE=60 default), so
# 2 x 6 = 12 is also the web tier's max DB-connection demand
# against Postgres' default 100 max_connections (97 non-superuser), leaving
# headroom for the Celery worker/beat and one-off admin/migrate sessions.
# Hand-written literals: changing a default here must be a deliberate edit
# of this pin plus the runbook arithmetic, never a silent drift.
# PR285-devin: both entrypoints now delegate to the one shared startup
# script, which refuses zero/non-positive counts before gunicorn binds
# (0 workers would listen without serving; 0 threads fail worker boot).
# PR285-devin-delta1: the script parses counts with Python int() semantics
# and normalizes them, so accepted forms (+2, " 2", 1_0) keep working.
WORKERS = "${GUNICORN_WORKERS:-${auto% *}}"
THREADS = "${GUNICORN_THREADS:-${auto#* }}"
FALLBACK = 'auto="2 6"'
WORKER_CLASS = "gthread"
WORKERS_FRAGMENT = '--workers "$workers"'
THREADS_FRAGMENT = '--threads "$threads"'
DEFAULT_WORKERS = 2
DEFAULT_THREADS = 6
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

    def run_entrypoint(self, argv, cwd, overrides, first_on_path=None):
        with tempfile.TemporaryDirectory() as stub_dir:
            stub = Path(stub_dir) / "gunicorn"
            stub.write_text('#!/bin/sh\necho "GUNICORN-STUB:$*"\n', encoding="utf-8")
            stub.chmod(0o755)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("GUNICORN_WORKERS", "GUNICORN_THREADS", "DATABASE_URL")
            }
            env["PATH"] = stub_dir + os.pathsep + env.get("PATH", "")
            if first_on_path:
                env["PATH"] = first_on_path + os.pathsep + env["PATH"]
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
        self.assertIn(FALLBACK, script)
        self.assertIn(WORKERS_FRAGMENT, script)
        self.assertIn(THREADS_FRAGMENT, script)
        self.assertIn("--worker-class gthread", script)
        # PR285-devin-delta1: validation parses with Python int() semantics.
        self.assertIn("python3 -c", script)
        self.assertIn("int(sys.argv[2])", script)

    def test_crash_stop_flags_are_pinned(self):
        # Backpressure slice 1: crash-stop bounds, not a request deadline.
        argv = gunicorn_argv(self.script_text())
        for flag, value in (
            ("--timeout", "30"),
            ("--graceful-timeout", "25"),
            ("--max-requests", "2000"),
            ("--max-requests-jitter", "200"),
        ):
            with self.subTest(flag=flag):
                self.assertIn(flag, argv)
                self.assertEqual(argv[argv.index(flag) + 1], value)

    def test_committed_defaults_fit_the_db_connection_budget(self):
        # Parsed from the pinned literal so a changed fallback cannot pass.
        workers, threads = map(int, FALLBACK.split('"')[1].split())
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
            ({"GUNICORN_WORKERS": "-0"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_WORKERS": "0_0"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_WORKERS": "1__0"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_WORKERS": "_1"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_WORKERS": "1_"}, "GUNICORN_WORKERS"),
            ({"GUNICORN_THREADS": "-0"}, "GUNICORN_THREADS"),
            ({"GUNICORN_THREADS": "1__0"}, "GUNICORN_THREADS"),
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

    def test_python_int_accepted_forms_are_normalized(self):
        # PR285-devin-delta1: forms Python int() (and previously gunicorn)
        # accepted must keep working, normalized to canonical decimal.
        cases = (
            ("GUNICORN_WORKERS", "--workers", "+2", 2),
            ("GUNICORN_WORKERS", "--workers", " 2", 2),
            ("GUNICORN_WORKERS", "--workers", "2 ", 2),
            ("GUNICORN_WORKERS", "--workers", "1_0", 10),
            ("GUNICORN_WORKERS", "--workers", "007", 7),
            ("GUNICORN_THREADS", "--threads", "1_0", 10),
            ("GUNICORN_THREADS", "--threads", " +3 ", 3),
        )
        for setting, flag, raw, expected in cases:
            for label, argv, cwd in self.entrypoint_commands():
                with self.subTest(entrypoint=label, setting=setting, raw=raw):
                    result = self.run_entrypoint(argv, cwd, {setting: raw})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"{flag} {expected}", result.stdout)

    def test_validation_matches_python_int_over_matrix(self):
        # The startup parser must accept exactly what int() parses to > 0
        # (empty is the documented default, handled before validation),
        # so this matrix derives its oracle from int() itself.
        _label, argv, cwd = self.entrypoint_commands()[0]
        inputs = (
            "+2",
            " 2",
            "2 ",
            " +3 ",
            "\t4",
            "1_0",
            "1_000",
            "007",
            "２",
            "9" * 40,
            "",
            "+0",
            "0",
            "-0",
            "-1",
            "  -2  ",
            "0_0",
            "abc",
            "1.5",
            "1__0",
            "_1",
            "1_",
            "1e3",
            "0x10",
            "--2",
            "+-2",
        )
        for raw in inputs:
            with self.subTest(raw=raw):
                result = self.run_entrypoint(argv, cwd, {"GUNICORN_WORKERS": raw})
                if raw == "":
                    expected = DEFAULT_WORKERS
                else:
                    try:
                        expected = int(raw)
                    except ValueError:
                        expected = None
                if expected is not None and expected > 0:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"--workers {expected}", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn("GUNICORN_WORKERS", result.stderr)
                    self.assertNotIn("GUNICORN-STUB", result.stdout + result.stderr)

    def test_unset_counts_start_gunicorn_with_the_computed_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "python3"
            stub.write_text(
                '#!/bin/sh\n[ "$1" = -m ] && { echo "7 3"; exit; }\n'
                f'exec {shutil.which("python3")} "$@"\n'
            )
            stub.chmod(0o755)
            for label, argv, cwd in self.entrypoint_commands():
                with self.subTest(entrypoint=label):
                    result = self.run_entrypoint(argv, cwd, {}, first_on_path=tmp)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("--workers 7 ", result.stdout)
                    self.assertIn("--threads 3 ", result.stdout)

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
                    self.assertIn("--workers 2", result.stdout)
                    self.assertIn("--threads 6", result.stdout)

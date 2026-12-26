import os
import pty
import select
import shutil
import stat
import subprocess
import time
from collections import Counter
from pathlib import Path
from tempfile import mkdtemp

from django.test import SimpleTestCase, tag

REPO_ROOT = Path(__file__).resolve().parents[2]

SECRET_KEYS = ("DJANGO_SECRET_KEY", "POSTGRES_PASSWORD", "TOTP_ENCRYPTION_KEY")
LOCAL_SETTINGS = {
    "DJANGO_ENV": "local",
    "SECURE_SSL_REDIRECT": "false",
    "SECURE_HSTS_SECONDS": "0",
    "NUM_PROXIES": "0",
    "EMAIL_BACKEND": "django.core.mail.backends.console.EmailBackend",
}

DOCKER_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$DOCKER_LOG"
if [ "${1:-}" = "volume" ] && [ "${2:-}" = "ls" ]; then
  if [ -n "${FAKE_VOLUME:-}" ]; then printf '%s\\n' "$FAKE_VOLUME"; fi
  exit "${FAKE_VOLUME_LS_STATUS:-0}"
fi
if [ "${1:-}" = "compose" ] && [ "${2:-}" = "version" ]; then
  exit "${FAKE_COMPOSE_VERSION_STATUS:-0}"
fi
if [ "${FAKE_SEED_FAIL:-0}" = "1" ]; then
  case " $* " in
    *seed_shipping_methods*) exit 1 ;;
  esac
fi
if [ "${FAKE_ADMIN_FAIL:-0}" = "1" ]; then
  case " $* " in
    *" createsuperuser "*|*" enroll_superuser_mfa "*) exit 1 ;;
  esac
fi
if [ "${FAKE_DOCKER_FAIL:-0}" = "1" ]; then
  exit 1
fi
exit 0
"""

CURL_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$CURL_LOG"
exit "${FAKE_CURL_STATUS:-0}"
"""


def active_env(text):
    values = {}
    counts = Counter()
    for line in text.splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        counts[key] += 1
        values[key] = value
    return values, counts


@tag("ops")
class InitScriptExecutionTests(SimpleTestCase):
    SCRIPT = "scripts/init.sh"

    @classmethod
    def bash_executable(cls):
        return shutil.which("bash")

    def setUp(self):
        self.root = Path(mkdtemp(prefix="init-script-test-"))
        self.addCleanup(self._remove_tree, self.root)
        (self.root / "scripts").mkdir()
        (self.root / self.SCRIPT).write_bytes((REPO_ROOT / self.SCRIPT).read_bytes())
        (self.root / "scripts" / "init.sh").chmod(0o755)
        (self.root / "scripts" / "release.sh").write_bytes(
            (REPO_ROOT / "scripts" / "release.sh").read_bytes()
        )
        (self.root / "backend").mkdir()
        (self.root / "backend" / ".env.example").write_bytes(
            (REPO_ROOT / "backend" / ".env.example").read_bytes()
        )
        (self.root / "docker-compose.yml").write_text(
            "name: cartwright-store\nservices: {}\n", encoding="utf-8"
        )
        self.stub_dir = self.root / "stub-bin"
        self.stub_dir.mkdir()
        (self.stub_dir / "docker").write_text(
            DOCKER_STUB, encoding="utf-8", newline="\n"
        )
        (self.stub_dir / "curl").write_text(CURL_STUB, encoding="utf-8", newline="\n")
        os.chmod(self.stub_dir / "docker", 0o755)
        os.chmod(self.stub_dir / "curl", 0o755)
        self.docker_log = self.root / "docker-calls.log"
        self.curl_log = self.root / "curl-calls.log"

    @staticmethod
    def _remove_tree(root):
        for path in sorted(root.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        root.rmdir()

    def base_env(self, extra_env=None):
        environment = {
            **os.environ,
            "PATH": f"{self.stub_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "DOCKER_LOG": str(self.docker_log),
            "CURL_LOG": str(self.curl_log),
        }
        environment.update(extra_env or {})
        return environment

    def docker_calls(self):
        return (
            self.docker_log.read_text(encoding="utf-8").splitlines()
            if self.docker_log.is_file()
            else []
        )

    def run_init(self, *args, extra_env=None):
        bash = self.bash_executable()
        if not bash:
            self.skipTest("no bash on this host, so the script cannot be run")
        completed = subprocess.run(
            [bash, "./" + self.SCRIPT, *args],
            cwd=self.root,
            env=self.base_env(extra_env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return completed, self.docker_calls()

    def run_init_tty(self, *args, extra_env=None, input_bytes=b"\n"):
        bash = self.bash_executable()
        if not bash:
            self.skipTest("no bash on this host, so the script cannot be run")
        master_fd, slave_fd = pty.openpty()
        try:
            process = subprocess.Popen(
                [bash, "./" + self.SCRIPT, *args],
                cwd=self.root,
                env=self.base_env(extra_env),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = None
            chunks = []
            sent = False
            deadline = time.monotonic() + 60
            while True:
                if time.monotonic() >= deadline:
                    process.kill()
                    process.wait(timeout=10)
                    self.fail("init script timed out at the terminal prompt")
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if ready:
                    try:
                        data = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                    if not sent and b"Create an admin now?" in b"".join(chunks):
                        os.write(master_fd, input_bytes)
                        sent = True
                elif process.poll() is not None:
                    break
            returncode = process.wait(timeout=10)
            return (
                returncode,
                b"".join(chunks).decode("utf-8", "replace"),
                self.docker_calls(),
            )
        finally:
            if slave_fd is not None:
                os.close(slave_fd)
            os.close(master_fd)

    def read_env(self):
        return (self.root / ".env").read_text(encoding="utf-8")

    def assert_nothing_started(self, calls):
        for call in calls:
            self.assertNotIn("volume ls", call)
            self.assertNotIn("build", call)
            self.assertNotIn("pull", call)
            self.assertNotIn(" up ", f" {call} ")
            self.assertNotIn("manage.py", call)

    def test_new_env_has_three_distinct_random_secrets_and_mode_600(self):
        completed, calls = self.run_init()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        env_path = self.root / ".env"
        self.assertTrue(env_path.is_file())
        self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
        values, counts = active_env(self.read_env())
        secrets = [values[key] for key in SECRET_KEYS]
        self.assertEqual(len(set(secrets)), 3)
        self.assertRegex(values["DJANGO_SECRET_KEY"], r"^[0-9a-f]{64}$")
        self.assertRegex(values["POSTGRES_PASSWORD"], r"^[0-9a-f]{32}$")
        self.assertRegex(values["TOTP_ENCRYPTION_KEY"], r"^[A-Za-z0-9_-]{43}=$")
        for key in SECRET_KEYS:
            self.assertEqual(counts[key], 1, key)
        for key, expected in LOCAL_SETTINGS.items():
            self.assertEqual(values[key], expected)
        self.assertTrue(any("compose" in call for call in calls))

    def test_no_secret_value_appears_in_output(self):
        completed, _ = self.run_init()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        values, _ = active_env(self.read_env())
        output = completed.stdout + completed.stderr
        for key in SECRET_KEYS:
            self.assertNotIn(values[key], output)

    def test_existing_env_is_byte_for_byte_unchanged_and_is_reused(self):
        original = (
            b"DJANGO_SECRET_KEY=existing-secret\n"
            b"POSTGRES_PASSWORD=existing-password\n"
            b"TOTP_ENCRYPTION_KEY=existing-totp\n"
            b"DJANGO_ENV=local\n"
            b"CUSTOM=keep-me\n"
        )
        (self.root / ".env").write_bytes(original)

        completed, calls = self.run_init()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        output = completed.stdout + completed.stderr
        self.assertIn("Using the existing .env", output)
        self.assertNotIn("existing-secret", output)
        self.assertTrue(any("build" in call for call in calls))
        self.assertFalse(any("volume ls" in call for call in calls))

    def test_second_run_after_failed_start_continues_and_keeps_env(self):
        failed, _ = self.run_init(extra_env={"FAKE_DOCKER_FAIL": "1"})

        self.assertNotEqual(failed.returncode, 0)
        original = (self.root / ".env").read_bytes()
        self.assertTrue(original)
        if self.docker_log.is_file():
            self.docker_log.unlink()

        completed, calls = self.run_init(
            extra_env={"FAKE_VOLUME": "cartwright-store_postgres_data"}
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        output = completed.stdout + completed.stderr
        self.assertIn("Using the existing .env", output)
        self.assertTrue(any("build" in call for call in calls))
        self.assertFalse(any("volume ls" in call for call in calls))
        self.assertTrue(any("seed_shipping_methods" in call for call in calls), calls)

    def test_missing_key_in_existing_env_stops_and_starts_nothing(self):
        original = b"DJANGO_SECRET_KEY=existing-secret\nTOTP_ENCRYPTION_KEY=\n"
        (self.root / ".env").write_bytes(original)

        completed, calls = self.run_init()

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        self.assert_nothing_started(calls)
        output = completed.stdout + completed.stderr
        self.assertIn("POSTGRES_PASSWORD", output)
        self.assertIn("TOTP_ENCRYPTION_KEY", output)
        self.assertNotIn("existing-secret", output)

    def test_existing_production_env_in_local_mode_starts_nothing(self):
        original = (
            b"DJANGO_SECRET_KEY=existing-secret\n"
            b"POSTGRES_PASSWORD=existing-password\n"
            b"TOTP_ENCRYPTION_KEY=existing-totp\n"
            b"DJANGO_ENV=local\n"
            b"DJANGO_ENV=production\n"
        )
        (self.root / ".env").write_bytes(original)

        completed, calls = self.run_init()

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        output = completed.stdout + completed.stderr
        self.assertIn("this .env is not a local trial; use scripts/release.sh", output)
        self.assertNotIn("existing-secret", output)
        self.assert_nothing_started(calls)

    def test_production_writes_no_local_setting_and_never_calls_docker(self):
        completed, calls = self.run_init("--production")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        values, counts = active_env(self.read_env())
        self.assertEqual(values["DJANGO_ENV"], "production")
        for key in (
            "SECURE_SSL_REDIRECT",
            "SECURE_HSTS_SECONDS",
            "NUM_PROXIES",
            "EMAIL_BACKEND",
        ):
            self.assertNotIn(key, values)
        for key in SECRET_KEYS:
            self.assertEqual(counts[key], 1, key)
        self.assertEqual(calls, [])
        output = completed.stdout + completed.stderr
        for name in (
            "SENTRY_DSN",
            "ALERT_RECIPIENTS",
            "RAZORPAY_KEY_ID",
            "RAZORPAY_WEBHOOK_SECRET",
        ):
            self.assertIn(name, output)
        for key in SECRET_KEYS:
            self.assertNotIn(values[key], output)

    def test_production_twice_exits_zero_second_time_without_change(self):
        first, _ = self.run_init("--production")
        self.assertEqual(first.returncode, 0, first.stderr)
        original = (self.root / ".env").read_bytes()

        second, calls = self.run_init("--production")

        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        self.assertEqual(calls, [])
        output = second.stdout + second.stderr
        self.assertIn("kept", output)
        self.assertIn("Nothing was started", output)
        values, _ = active_env(original.decode("utf-8"))
        for key in SECRET_KEYS:
            self.assertNotIn(values[key], output)

    def test_existing_volume_without_env_stops_before_writing_env(self):
        completed, calls = self.run_init(
            extra_env={
                "COMPOSE_PROJECT_NAME": "custom-store",
                "FAKE_VOLUME": "custom-store_postgres_data",
            }
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse((self.root / ".env").exists())
        output = completed.stdout + completed.stderr
        self.assertIn("existing database volume", output)
        self.assertIn("restore the old .env", output)
        self.assertNotIn("volume rm", output)
        self.assertNotIn("Wrote", output)
        self.assertFalse(any("build" in call for call in calls))
        self.assertFalse(any("manage.py" in call for call in calls))

    def test_unreachable_docker_daemon_writes_no_env(self):
        completed, _ = self.run_init(extra_env={"FAKE_VOLUME_LS_STATUS": "1"})

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse((self.root / ".env").exists())

    def test_production_refuses_an_existing_local_env_unchanged(self):
        self.run_init("--env-only")
        before = self.read_env()

        completed, calls = self.run_init("--production")

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(self.read_env(), before)
        self.assertEqual(calls, [])

    def test_docker_missing_leaves_no_env(self):
        restricted_bin = self.root / "no-docker-bin"
        restricted_bin.mkdir()
        dirname = shutil.which("dirname")
        self.assertIsNotNone(dirname)
        os.symlink(dirname, restricted_bin / "dirname")

        completed, calls = self.run_init(extra_env={"PATH": str(restricted_bin)})

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("docker is not available", completed.stderr)
        self.assertFalse((self.root / ".env").exists())
        self.assertEqual(calls, [])

    def test_docker_failure_gives_nonzero_exit_and_names_the_logs_command(self):
        completed, calls = self.run_init(extra_env={"FAKE_DOCKER_FAIL": "1"})

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("docker compose logs", completed.stderr)
        self.assertTrue(any("build" in call for call in calls))

    def test_env_only_writes_local_settings_and_starts_nothing(self):
        completed, calls = self.run_init("--env-only")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        values, _ = active_env(self.read_env())
        for key, expected in LOCAL_SETTINGS.items():
            self.assertEqual(values[key], expected)
        self.assertEqual(calls, [])
        self.assertIn("Nothing was started", completed.stdout)

    def test_env_only_keeps_existing_local_env_and_starts_nothing(self):
        original = (
            b"DJANGO_SECRET_KEY=existing-secret\n"
            b"POSTGRES_PASSWORD=existing-password\n"
            b"TOTP_ENCRYPTION_KEY=existing-totp\n"
            b"DJANGO_ENV=local\n"
        )
        (self.root / ".env").write_bytes(original)

        completed, calls = self.run_init("--env-only")

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        self.assertEqual(calls, [])
        output = completed.stdout + completed.stderr
        self.assertIn("kept", output)
        self.assertIn("Nothing was started", output)
        self.assertNotIn("existing-secret", output)

    def test_shipping_step_is_called_after_health(self):
        completed, calls = self.run_init()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(
            any(
                call.startswith("compose exec -T backend python manage.py shell")
                and "ShippingMethod.objects.exists() or call_command" in call
                for call in calls
            ),
            calls,
        )
        self.assertIn("The store is running.", completed.stdout)

    def test_shipping_failure_warns_and_still_succeeds(self):
        completed, calls = self.run_init(extra_env={"FAKE_SEED_FAIL": "1"})

        self.assertEqual(completed.returncode, 0, completed.stderr)
        output = completed.stdout + completed.stderr
        self.assertIn("warning", output.lower())
        self.assertIn("seed_shipping_methods", " ".join(calls))
        self.assertIn("The store is running.", completed.stdout)

    def test_terminal_prompt_enter_skips_with_exit_zero(self):
        returncode, output, calls = self.run_init_tty(input_bytes=b"\n")

        self.assertEqual(returncode, 0, output)
        self.assertIn(
            "Create an admin now? Type a username, or press Enter to skip: ",
            output,
        )
        self.assertIn("The store is running.", output)
        self.assertIn("Admin: http://localhost:8000/admin/", output)
        self.assertIn("API:   http://localhost:8000/api/v1/", output)
        self.assertIn("createsuperuser", output)
        self.assertIn("enroll_superuser_mfa", output)
        self.assertFalse(any("createsuperuser" in call for call in calls), calls)
        self.assertTrue(
            output.rstrip().splitlines()[-1].startswith("Back up .env:"), output
        )

    def test_terminal_admin_failure_warns_and_still_exits_zero(self):
        returncode, output, calls = self.run_init_tty(
            extra_env={"FAKE_ADMIN_FAIL": "1"}, input_bytes=b"admin\n"
        )

        self.assertEqual(returncode, 0, output)
        self.assertIn("warning", output.lower())
        self.assertIn("createsuperuser", output)
        self.assertIn("enroll_superuser_mfa", output)
        self.assertIn("The store is running.", output)
        self.assertTrue(any("createsuperuser" in call for call in calls), calls)
        self.assertTrue(
            output.rstrip().splitlines()[-1].startswith("Back up .env:"), output
        )

    def test_unknown_argument_is_an_error(self):
        completed, _ = self.run_init("--bogus")

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("unknown argument", completed.stderr)
        self.assertFalse((self.root / ".env").exists())

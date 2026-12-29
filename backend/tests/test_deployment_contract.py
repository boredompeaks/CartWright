import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import yaml
from cryptography.fernet import Fernet
from django.core.checks import ERROR
from django.test import SimpleTestCase, override_settings
from dotenv import dotenv_values

from common import metrics_store
from ops.checks import _transport_settings_check
from tests.test_settings_security import run_settings_import

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
COMPOSE = "docker-compose.yml"
PROCFILE = "Procfile"
RELEASE = "scripts/release.sh"
DEPLOY_WORKFLOW = ".github/workflows/deploy.yml"
FRONTEND_DEPLOY_WORKFLOW = ".github/workflows/frontend-deploy.yml"
BACKEND_TESTS_WORKFLOW = ".github/workflows/backend-tests.yml"
FRONTEND_TESTS_WORKFLOW = ".github/workflows/frontend-tests.yml"
SECRET_SCAN_WORKFLOW = ".github/workflows/secret-scan.yml"
GHCR_PUBLISH_WORKFLOW = ".github/workflows/ghcr-publish.yml"
RELEASE_WORKFLOW = ".github/workflows/release.yml"
RUNBOOK = "backend/docs/deploy-runbook.md"

DEPLOYMENT_FILES = (
    COMPOSE,
    PROCFILE,
    RELEASE,
    DEPLOY_WORKFLOW,
    BACKEND_TESTS_WORKFLOW,
)

# backend-tests.yml is excluded from the credential scan: it carries a
# reviewed dummy RAZORPAY_KEY_SECRET.
AUTHORED_DEPLOYMENT_FILES = (COMPOSE, PROCFILE, RELEASE, DEPLOY_WORKFLOW)

MIGRATE = re.compile(r"\bmanage(\.py)?\s+migrate\b")

SECRET_NAME = re.compile(r"(?i)(secret|password|passwd|token|ssh_key|api_key)")
ASSIGNMENT = re.compile(r"^\s*(?:-?\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*(.*)$")


def read(relative_path):
    path = REPO_ROOT / relative_path
    assert path.is_file(), f"{relative_path} is missing from the repository"
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def code_lines(text):
    return [line for line in text.splitlines() if not line.strip().startswith("#")]


def read_env_templates():
    """Both env templates: essentials in .env.example, the optional knobs in the
    override-only .env.reference. Documenting a key in either satisfies a pin;
    dropping it from both still fails one."""
    return "\n".join(
        read(f"backend/{name}") for name in (".env.example", ".env.reference")
    )


# Every key a DJANGO_DEBUG=false boot must declare before config.settings will
# import (SPEC-22-03 [R-22.3]); without the TOTP key the boot is refused.
NON_DEBUG_REQUIRED_KEYS = (
    "DJANGO_SECRET_KEY",
    "DJANGO_ENV",
    "DATABASE_URL",
    "DJANGO_ALLOWED_HOSTS",
    "CSRF_TRUSTED_ORIGINS",
    "TOTP_ENCRYPTION_KEY",
)

# Generated per run: a literal here would be a published key.
TOTP_ENV = {"TOTP_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii")}

# Inert placeholders for the two alerting channels the production guard
# requires; shared so literals cannot drift, sending no event or mail.
INERT_ALERTING_ENV = {
    "SENTRY_DSN": "https://public@o0.ingest.example.invalid/0",
    "ALERT_RECIPIENTS": "ops@example.test",
}


def production_boot_env(workdir, database_name="runtime.sqlite3", **overrides):
    """Production-shaped boot env shared by the compose and TLS contracts."""
    env = {
        "DJANGO_SECRET_KEY": secrets.token_hex(32),
        "DJANGO_DEBUG": "false",
        "DJANGO_ENV": "production",
        "DJANGO_ALLOWED_HOSTS": "shop.example.test",
        "CSRF_TRUSTED_ORIGINS": "https://shop.example.test",
        "DATABASE_URL": "sqlite:///" + (Path(workdir) / database_name).as_posix(),
        "DJANGO_MEDIA_ROOT": workdir,
        "DJANGO_STATIC_ROOT": workdir,
        **INERT_ALERTING_ENV,
        **TOTP_ENV,
    }
    env.update(overrides)
    return env


# Run inside the container's own interpreter and settings, so this is the
# gunicorn load path (the image CMD hands it exactly this module) followed by
# the probe the compose healthcheck performs against /health/.
RUNTIME_BOOT_SNIPPET = (
    "import config.wsgi as wsgi;"
    "print('WSGI', type(wsgi.application).__name__);"
    "from django.test import Client;"
    "print('HEALTH', Client(headers={'host': 'shop.example.test'})"
    ".get('/health/').status_code)"
)


def dockerfile_collectstatic_layer():
    logical, buffer = [], ""
    for raw in read("backend/Dockerfile").splitlines():
        line = raw.rstrip()
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        logical.append((buffer + line).strip())
        buffer = ""
    layers = [
        line for line in logical if line.startswith("RUN ") and "collectstatic" in line
    ]
    assert len(layers) == 1, f"expected one collectstatic layer, got {layers}"
    return layers[0]


def dockerfile_build_tokens():
    env = {}
    for token in shlex.split(dockerfile_collectstatic_layer())[1:]:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            break
        key, _, value = token.partition("=")
        env[key] = value
    return env


def dockerfile_build_env():
    """Parsed out of the Dockerfile, not restated, so a pin cannot agree with a stale copy of the RUN line."""
    env = dockerfile_build_tokens()
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    for key, value in env.items():
        if value.startswith("$("):
            env[key] = subprocess.run(
                ["sh", "-c", f'printf %s "{value}"'],
                capture_output=True,
                text=True,
                check=True,
                env={"PATH": path},
            ).stdout
    return env


def compose_backend_environment():
    text = read(COMPOSE)
    service = re.search(r"^  backend:\s*$", text, re.M)
    assert service, "docker-compose.yml has no backend service"
    block = text[service.end() :]
    end = re.search(r"^(?:  \S|\S)", block, re.M)
    block = block[: end.start()] if end else block
    environment = re.search(r"^    environment:\s*$", block, re.M)
    assert environment, "the backend service has no environment: block"
    values = block[environment.end() :]
    sibling = re.search(r"^    \S", values, re.M)
    values = values[: sibling.start()] if sibling else values
    return {
        match.group(1): match.group(2)
        for match in re.finditer(
            r"^      ([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$", values, re.M
        )
    }


def run_backend(argv, env):
    scrubbed = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("DJANGO_", "RAZORPAY_", "EMAIL_"))
    }
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        cwd=str(BACKEND_DIR),
        env={**scrubbed, **env},
        timeout=300,
    )


def manage(*argv, env):
    return run_backend([sys.executable, "manage.py", *argv], env)


class DeploymentFilesExistTests(SimpleTestCase):
    def test_every_deployment_file_is_committed(self):
        for relative_path in DEPLOYMENT_FILES:
            with self.subTest(file=relative_path):
                self.assertTrue(
                    (REPO_ROOT / relative_path).is_file(),
                    f"{relative_path} is missing",
                )

    def test_release_script_starts_with_a_usable_shebang(self):
        # A BOM or a leading blank line here breaks `bash scripts/release.sh`
        # with an error that points at the wrong file entirely.
        raw = (REPO_ROOT / RELEASE).read_bytes()
        with self.subTest():
            self.assertTrue(raw.startswith(b"#!/usr/bin/env bash\n"))

    def test_repository_does_not_force_crlf_onto_shell_scripts(self):
        # The deploy host is Linux, where a CRLF script fails its first line; git stores LF, so only an eol=crlf mapping could reintroduce it.
        gitattributes = REPO_ROOT / ".gitattributes"
        rules = (
            code_lines(gitattributes.read_text(encoding="utf-8"))
            if gitattributes.exists()
            else []
        )
        for line in rules:
            with self.subTest(line=line):
                self.assertNotRegex(
                    line,
                    r"\S+\s+eol\s*=\s*crlf",
                    "CRLF shell scripts break the release",
                )


class ComposeOrchestrationTests(SimpleTestCase):
    def setUp(self):
        self.text = read(COMPOSE)
        self.code = "\n".join(code_lines(self.text))

    def test_backend_service_builds_the_committed_image(self):
        self.assertIn("context: ./backend", self.code)
        self.assertEqual(
            self.code.count("image: ${CARTWRIGHT_IMAGE:-cartwright-backend:latest}"), 3
        )

    def test_database_service_is_postgres_with_a_pg_isready_healthcheck(self):
        self.assertIn("image: postgres:17-alpine", self.code)
        self.assertIn("pg_isready", self.code)
        self.assertIn("postgres_data:/var/lib/postgresql/data", self.code)

    def test_backend_waits_for_a_healthy_database(self):
        # `service_started` would race the first migration.
        self.assertIn("condition: service_healthy", self.code)

    def test_database_url_points_at_the_db_service_not_localhost(self):
        match = re.search(r"DATABASE_URL:\s*(.+)", self.code)
        self.assertIsNotNone(match, "compose must pin DATABASE_URL")
        value = match.group(1)
        self.assertIn("@db:5432", value)
        self.assertNotIn("localhost", value)
        self.assertIn("sslmode=disable", value)

    def test_healthcheck_probes_the_real_health_endpoint(self):
        self.assertIn("/health/", self.code)
        self.assertIn("urlopen", self.code)
        self.assertIn("status == 200", self.code)
        self.assertIn("except Exception", self.code)

    def test_healthcheck_port_matches_the_image_default(self):
        dockerfile = read("backend/Dockerfile")
        self.assertIn("ENV PORT=8000", dockerfile)
        self.assertIn("http://127.0.0.1:8000/health/", self.code)

    def test_app_environment_comes_from_the_env_file(self):
        self.assertIn("env_file:", self.code)
        self.assertIn("required: false", self.code)
        self.assertNotIn("DJANGO_SECRET_KEY:", self.code)


class ProcfileTests(SimpleTestCase):
    def setUp(self):
        self.lines = code_lines(read(PROCFILE))

    def test_web_line_runs_gunicorn_against_the_wsgi_app(self):
        web = [ln for ln in self.lines if ln.startswith("web:")]
        self.assertEqual(len(web), 1, "expected exactly one web: line")
        # Both entrypoints delegate to the one shared startup script, which
        # holds the gunicorn argv and binds config.wsgi.
        self.assertIn("scripts/gunicorn-web.sh", web[0])
        self.assertIn("cd backend", web[0])
        self.assertIn(
            "gunicorn config.wsgi:application",
            read("backend/scripts/gunicorn-web.sh"),
        )

    def test_web_line_matches_the_container_command(self):
        dockerfile = code_lines(read("backend/Dockerfile"))
        cmd = next(ln for ln in dockerfile if ln.startswith("CMD "))
        docker_command = json.loads(cmd[len("CMD ") :].strip())[-1]
        web = next(ln for ln in self.lines if ln.startswith("web:"))
        web_command = web.split(":", 1)[1].strip()
        self.assertEqual(docker_command, "exec sh scripts/gunicorn-web.sh")
        self.assertEqual(
            web_command,
            "cd backend && " + docker_command,
            "the Procfile and the image CMD must run the shared startup script",
        )

    def test_no_release_line_so_there_is_no_second_migrate_path(self):
        self.assertNotIn("migrate", "\n".join(self.lines))
        self.assertFalse(
            [ln for ln in self.lines if ln.split(":", 1)[0] in ("release", "worker")],
            "only a web process belongs in this Procfile",
        )


class ReleaseScriptTests(SimpleTestCase):
    def setUp(self):
        self.text = read(RELEASE)
        self.code = "\n".join(code_lines(self.text))

    def test_script_is_fail_closed(self):
        self.assertIn("set -euo pipefail", self.code)
        self.assertIn("[ -f .env ] || fail", self.code)

    def test_sequence_order(self):
        positions = [
            ("compose build", self.code.index("compose build")),
            (
                "compose up db",
                self.code.index(
                    'compose up -d --wait --wait-timeout "$DB_WAIT_SECONDS"'
                ),
            ),
            ("migration check", self.code.index("makemigrations --check --dry-run")),
            ("migrate", self.code.index("manage migrate --noinput")),
            ("collectstatic", self.code.index("manage collectstatic --noinput")),
            ("restart", self.code.rindex("compose up -d --wait")),
        ]
        self.assertEqual(
            [name for name, _ in positions],
            sorted([name for name, _ in positions], key=lambda n: dict(positions)[n]),
            f"release steps out of order: {positions}",
        )

    def test_migration_review_checkpoint_fails_clearly(self):
        self.assertIn("if ! manage makemigrations --check --dry-run; then", self.code)
        self.assertIn("makemigrations", self.code)
        self.assertIn("commit the generated files", self.code)
        self.assertLess(
            self.code.index("makemigrations --check --dry-run"),
            self.code.index("manage migrate --noinput"),
        )

    def test_migrate_step_emits_the_pause_writes_warning(self):
        # The warning must be a log/echo code line, not a comment, before migrate
        # in both release scripts; a comment-only runbook is invisible then.
        warning = "PAUSE catalogue/variant-admin writes NOW"
        self.assertIn(f"log 'WARNING (#121): {warning}", self.code)
        self.assertLess(
            self.code.index(f"log 'WARNING (#121): {warning}"),
            self.code.index("manage migrate --noinput"),
        )
        uat = read("scripts/release-uat.sh")
        self.assertIn(f'echo "WARNING (#121): {warning}', uat)
        self.assertLess(
            uat.index(f'echo "WARNING (#121): {warning}'),
            uat.index("run_manage migrate --noinput"),
        )

    def test_totp_backfill_runs_after_migrate_fail_loud_in_both_release_scripts(self):
        # Backfill legacy plaintext TOTP secrets between migrate and
        # collectstatic in both release scripts; the exact call must fail loudly.
        uat = "\n".join(code_lines(read("scripts/release-uat.sh")))
        self.assertIn("set -euo pipefail", uat)
        for code, backfill, migrate, collectstatic in (
            (
                self.code,
                "manage backfill_totp_encryption",
                "manage migrate --noinput",
                "manage collectstatic --noinput",
            ),
            (
                uat,
                "run_manage backfill_totp_encryption",
                "run_manage migrate --noinput",
                "run_manage collectstatic --noinput",
            ),
        ):
            with self.subTest(backfill=backfill):
                lines = [
                    line.strip()
                    for line in code.splitlines()
                    if line.strip().startswith(backfill)
                ]
                self.assertEqual(lines, [backfill])
                self.assertLess(code.index(migrate), code.index(backfill))
                self.assertLess(code.index(backfill), code.index(collectstatic))

    def test_management_commands_run_on_the_released_image(self):
        self.assertIn(
            'compose run --rm -T -e PGOPTIONS "$SERVICE" python manage.py',
            self.code,
        )

    def test_migrate_lifts_the_session_caps_in_both_release_scripts(self):
        override = (
            "PGOPTIONS='-c statement_timeout=0 -c lock_timeout=0 "
            "-c idle_in_transaction_session_timeout=0'"
        )
        for script, migrate in (
            (self.code, "manage migrate --noinput"),
            (
                "\n".join(code_lines(read("scripts/release-uat.sh"))),
                "run_manage migrate --noinput",
            ),
        ):
            with self.subTest(migrate=migrate):
                self.assertIn(f"export {override}", script)
                self.assertLess(
                    script.index(f"export {override}"), script.index(migrate)
                )
                self.assertLess(script.index(migrate), script.index("unset PGOPTIONS"))

    def test_uat_management_commands_use_the_compose_image_override(self):
        # run_manage must resolve the same image Compose builds: a bare
        # hardcoded tag diverges whenever CARTWRIGHT_IMAGE is pinned in .env.
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is required to probe the UAT image override")
        uat = "\n".join(code_lines(read("scripts/release-uat.sh")))
        match = re.search(r"\$\{CARTWRIGHT_IMAGE:-([^}]*)\}", uat)
        self.assertIsNotNone(
            match, "release-uat.sh must use the CARTWRIGHT_IMAGE override"
        )
        expansion = match.group(0)
        base_env = {k: v for k, v in os.environ.items() if k != "CARTWRIGHT_IMAGE"}
        for env, expected in (
            ({}, "cartwright-backend:latest"),
            ({"CARTWRIGHT_IMAGE": "pinned-backend:v9"}, "pinned-backend:v9"),
        ):
            with self.subTest(env=env):
                result = subprocess.run(
                    [bash, "-c", f'printf %s "{expansion}"'],
                    capture_output=True,
                    text=True,
                    env={**base_env, **env},
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)

    def test_worker_beat_recreated_before_backend_health_wait(self):
        # /health/ reports degraded while the notification outbox is stale, so
        # the drain must be recreated before the backend --wait healthcheck is
        # judged -- otherwise a stale outbox blocks the release that recovers
        # it. Same order in the UAT script, which deploy.yml selects.
        uat = "\n".join(code_lines(read("scripts/release-uat.sh")))
        self.assertLess(
            self.code.index('compose up -d "${ASYNC_SERVICES[@]}"'),
            self.code.index('compose up -d --wait --wait-timeout "$APP_WAIT_SECONDS"'),
        )
        self.assertLess(
            uat.index("$COMPOSE up -d --no-deps worker beat"),
            uat.index("$COMPOSE up -d --no-deps --wait --wait-timeout 180 backend"),
        )

    def test_uses_the_orchestration_from_spec_2_10b(self):
        self.assertIn("COMPOSE_FILE=docker-compose.yml", self.code)
        self.assertIn("SERVICE=backend", self.code)
        self.assertIn("DB_SERVICE=db", self.code)

    def test_script_never_echoes_the_environment(self):
        for forbidden in ("set -x", "cat .env", "printenv", "env |", "echo $"):
            with self.subTest(token=forbidden):
                self.assertNotIn(forbidden, self.code)


class ReleaseFailureMessageTests(SimpleTestCase):
    """release.sh runs against a stub docker that fails one manage.py command."""

    MISSING_MIGRATION = "without committed migrations"

    def release_with_failing(self, command):
        bash = shutil.which("bash")
        if bash is None or os.name == "nt":
            self.skipTest("a POSIX bash is required to stub docker")
        with tempfile.TemporaryDirectory() as workdir:
            root = Path(workdir)
            (root / "scripts").mkdir()
            shutil.copy(REPO_ROOT / RELEASE, root / "scripts/release.sh")
            (root / "docker-compose.yml").touch()
            (root / ".env").touch()
            docker = root / "docker"
            docker.write_bytes(
                b'#!/usr/bin/env bash\n! [[ " $* " =~ " manage.py "($FAILING)" " ]]\n'
            )
            docker.chmod(0o755)
            return subprocess.run(
                [bash, "scripts/release.sh"],
                capture_output=True,
                text=True,
                cwd=workdir,
                env={
                    **os.environ,
                    "PATH": f"{workdir}{os.pathsep}{os.environ['PATH']}",
                    "FAILING": command,
                },
                timeout=30,
            )

    def test_a_failed_system_check_is_not_reported_as_a_missing_migration(self):
        # A settings or check error fails every manage.py command that runs them.
        result = self.release_with_failing("check|makemigrations")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("system checks failed", result.stderr)
        self.assertNotIn(self.MISSING_MIGRATION, result.stderr)
        self.assertNotIn("migrate: apply migrations", result.stdout)

    def test_a_failed_migration_review_still_names_missing_migrations(self):
        result = self.release_with_failing("makemigrations")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(self.MISSING_MIGRATION, result.stderr)
        self.assertNotIn("migrate: apply migrations", result.stdout)


class LocalTrialSettingsTests(SimpleTestCase):
    CONSOLE = "django.core.mail.backends.console.EmailBackend"

    def boot(self, **env):
        with tempfile.TemporaryDirectory() as workdir:
            return run_backend(
                [sys.executable, "-c", "import config.wsgi"],
                production_boot_env(workdir, **env),
            )

    def assert_refused(self, result, setting):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(setting, result.stderr)

    def test_local_is_refused_for_a_host_off_this_machine(self):
        self.assert_refused(self.boot(DJANGO_ENV="local"), "DJANGO_ENV=local")

    def test_local_on_loopback_with_console_mail_is_allowed(self):
        result = self.boot(
            DJANGO_ENV="local",
            DJANGO_ALLOWED_HOSTS="localhost,127.0.0.1",
            EMAIL_BACKEND=self.CONSOLE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_console_mail_is_refused_in_production(self):
        self.assert_refused(self.boot(EMAIL_BACKEND=self.CONSOLE), "EMAIL_BACKEND")


class TransportSettingsWarningTests(SimpleTestCase):
    RELAXED = {
        "SECURE_SSL_REDIRECT": False,
        "SECURE_HSTS_SECONDS": 0,
        "REST_FRAMEWORK": {"NUM_PROXIES": 0},
    }

    def warnings(self, **overrides):
        with override_settings(DEBUG=False, **overrides):
            return _transport_settings_check(None)

    def test_each_relaxed_setting_is_named_in_a_warning(self):
        (warning,) = self.warnings(DJANGO_ENV="production", **self.RELAXED)
        self.assertEqual(warning.id, "ops.W001")
        self.assertLess(warning.level, ERROR)
        for name in ("SECURE_SSL_REDIRECT", "SECURE_HSTS_SECONDS", "NUM_PROXIES=0"):
            self.assertIn(name, warning.msg)

    def test_the_production_values_and_a_local_trial_are_silent(self):
        hardened = {
            "SECURE_SSL_REDIRECT": True,
            "SECURE_HSTS_SECONDS": 31536000,
            "REST_FRAMEWORK": {"NUM_PROXIES": 2},
        }
        self.assertEqual(self.warnings(DJANGO_ENV="production", **hardened), [])
        self.assertEqual(self.warnings(DJANGO_ENV="local", **self.RELAXED), [])

    def test_check_prints_the_warning_and_still_passes(self):
        with tempfile.TemporaryDirectory() as workdir:
            env = production_boot_env(workdir, SECURE_SSL_REDIRECT="false")
            result = manage("check", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ops.W001", result.stderr)


class JobQueueSettingsWarningTests(SimpleTestCase):
    QUEUE_KEYS = ("REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND")

    def check(self, **queue_env):
        with tempfile.TemporaryDirectory() as workdir:
            env = production_boot_env(workdir)
            env.update(dict.fromkeys(self.QUEUE_KEYS, ""))
            env.update(queue_env)
            result = manage("check", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stderr

    def test_a_production_boot_on_the_localhost_default_is_named(self):
        stderr = self.check(CELERY_BROKER_URL="redis://redis:6379/0")
        self.assertIn("ops.W002", stderr)
        self.assertIn("CELERY_RESULT_BACKEND fall back", stderr)

    def test_redis_url_alone_is_silent(self):
        self.assertNotIn("ops.W002", self.check(REDIS_URL="redis://redis:6379/0"))

    def test_compose_gives_web_a_broker_and_a_result_backend(self):
        compose = compose_backend_environment()
        queue_env = {
            key: re.findall(r":-([^$}]+)\}", compose[key])[-1]
            for key in self.QUEUE_KEYS
            if key in compose
        }
        self.assertNotIn("ops.W002", self.check(**queue_env))
        self.assertEqual(
            queue_env,
            {
                "CELERY_BROKER_URL": "redis://redis:6379/0",
                "CELERY_RESULT_BACKEND": "redis://redis:6379/0",
            },
        )


class SingleMigratePathTests(SimpleTestCase):
    def migrate_sites_of(self, text):
        return [line.strip() for line in code_lines(text) if MIGRATE.search(line)]

    def migrate_sites(self):
        sites = []
        for relative_path in DEPLOYMENT_FILES:
            for line in code_lines(read(relative_path)):
                if MIGRATE.search(line):
                    sites.append((relative_path, line.strip()))
        return sites

    def test_release_migrate_exists_and_lives_only_in_the_release_script(self):
        sites = self.migrate_sites()
        self.assertEqual(
            len(sites),
            1,
            f"expected exactly one release-time migrate, found {sites}",
        )
        self.assertEqual(sites[0][0], RELEASE)
        self.assertIn("--noinput", sites[0][1])

    def test_pre_merge_drift_gate_is_still_separate_and_intact(self):
        workflow = "\n".join(code_lines(read(BACKEND_TESTS_WORKFLOW)))
        self.assertIn("makemigrations --check --dry-run", workflow)
        self.assertEqual(self.migrate_sites_of(workflow), [])


class DeployWorkflowTests(SimpleTestCase):
    def setUp(self):
        self.text = read(DEPLOY_WORKFLOW)
        self.code = "\n".join(code_lines(self.text))

    def test_never_targets_master(self):
        for match in re.finditer(r"branches:\s*\[([^\]]*)\]", self.code):
            self.assertNotIn("master", match.group(1))
        default = re.search(r"vars\.DEPLOY_BRANCHES \|\| '([^']*)'", self.code)
        self.assertIsNotNone(default, "the release branch list must be explicit")
        self.assertNotIn("master", default.group(1))
        self.assertTrue(default.group(1).strip())

    def test_release_branch_default_is_the_literal_set_including_main(self):
        # A push to main runs the release gate; the hand-written literal below is
        # the oracle, never derived from the workflow under test.
        default = re.search(r"vars\.DEPLOY_BRANCHES \|\| '([^']*)'", self.code)
        self.assertIsNotNone(default, "the release branch list must be explicit")
        self.assertEqual(default.group(1), "spec-comp,feat/add-frontend,main")
        self.assertEqual(
            {name.strip() for name in default.group(1).split(",") if name.strip()},
            {"spec-comp", "feat/add-frontend", "main"},
        )

    def test_depends_on_the_existing_gates_and_invents_no_new_one(self):
        self.assertIn("workflow_run:", self.code)
        self.assertIn("workflows: [backend-tests]", self.code)
        self.assertIn("secret-scan.yml", self.code)
        for forbidden in ("manage.py test", "coverage run", "pytest", "npm run test"):
            with self.subTest(token=forbidden):
                self.assertNotIn(forbidden, self.code)

    def test_no_literal_credentials(self):
        offenders = []
        for line in code_lines(self.text):
            match = ASSIGNMENT.match(line)
            if not match or not SECRET_NAME.search(match.group(1)):
                continue
            if "${" not in match.group(2):
                offenders.append(line.strip())
        self.assertEqual(
            offenders, [], f"literal credentials in the workflow: {offenders}"
        )

    def test_runs_the_release_script_on_the_deploy_host(self):
        self.assertIn("./scripts/release.sh", self.code)
        self.assertIn("set -euo pipefail", self.code)
        self.assertIn("needs.gate.outputs.sha", self.code)
        self.assertIn("checkout --quiet --detach", self.code)

    def test_workflow_run_gate_keeps_branch_and_conclusion_conditions(self):
        # A red backend-tests run and a non-release branch must both be refused.
        self.assertIn("vars.DEPLOY_BRANCHES", self.code)
        self.assertIn("RUN_EVENT: ${{ github.event.workflow_run.event }}", self.code)
        self.assertIn('"$RUN_EVENT" != "push"', self.code)
        self.assertIn(
            "RUN_BRANCH: ${{ github.event.workflow_run.head_branch }}", self.code
        )
        self.assertIn(
            "RUN_CONCLUSION: ${{ github.event.workflow_run.conclusion }}", self.code
        )
        self.assertIn('"$RUN_CONCLUSION" != "success"', self.code)
        self.assertIn("needs.gate.outputs.allow == 'true'", self.code)


class FrontendDeployWorkflowTests(SimpleTestCase):
    # No push trigger; a prod deploy consumes the exact approved SHA from a
    # protected branch or manual dispatch, and feat/add-frontend appears nowhere.
    PROTECTED_BRANCHES = ("spec-comp", "integration", "main")
    PROTECTED_REFS = (
        "refs/heads/spec-comp",
        "refs/heads/integration",
        "refs/heads/main",
    )

    def setUp(self):
        self.text = read(FRONTEND_DEPLOY_WORKFLOW)
        self.code = "\n".join(code_lines(self.text))

    def test_no_push_trigger_and_feature_branch_absent_everywhere(self):
        self.assertNotRegex(self.code, r"(?m)^\s{2}push:\s*$")
        self.assertNotIn("feat/add-frontend", self.code)

    def test_protected_sets_are_the_literal_dual_names(self):
        # Hand-written literal oracle: the loops below derive expectations from
        # these tuples, so dropping a name from both tuple and workflow fails.
        self.assertEqual(self.PROTECTED_BRANCHES, ("spec-comp", "integration", "main"))
        self.assertEqual(
            self.PROTECTED_REFS,
            (
                "refs/heads/spec-comp",
                "refs/heads/integration",
                "refs/heads/main",
            ),
        )

    def test_workflow_run_gate_on_successful_frontend_tests(self):
        self.assertIn("workflow_run:", self.code)
        self.assertIn("workflows: [frontend-tests]", self.code)
        self.assertIn("types: [completed]", self.code)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", self.code)
        # Same-repo guard: a fork's run can never satisfy this, so fork code
        # can never reach the privileged checkout (CodeQL control check).
        self.assertIn(
            "github.event.workflow_run.head_repository.full_name == github.repository",
            self.code,
        )
        for branch in self.PROTECTED_BRANCHES:
            with self.subTest(branch=branch):
                self.assertIn(
                    f"github.event.workflow_run.head_branch == '{branch}'", self.code
                )

    def test_workflow_run_gate_requires_a_push_event(self):
        # pull_request runs carry head_branch but an unmerged head_sha.
        # Mirrors deploy.yml's RUN_EVENT != "push" refusal.
        self.assertIn("github.event.workflow_run.event == 'push'", self.code)
        job_if = re.search(r"(?ms)^\s+if: >\s*\n(.*?)^\s+runs-on:", self.code)
        self.assertIsNotNone(job_if, "deploy job-if not found")
        self.assertIn("github.event.workflow_run.event == 'push'", job_if.group(1))

    def test_concurrency_serializes_all_deploys_to_the_one_worker(self):
        # Job-level only: workflow-level queues before job-if, so a skipped
        # run evicts a pending deploy (queue:single replaces pending).
        self.assertNotRegex(self.code, r"(?m)^concurrency:")
        self.assertEqual(self.code.count("concurrency:"), 1)
        match = re.search(
            r"(?m)^    concurrency:\s*\n      group:\s*(.+?)\s*$", self.code
        )
        self.assertIsNotNone(match, "job-level concurrency group missing")
        self.assertEqual(match.group(1), "frontend-deploy")
        self.assertNotIn("${{", match.group(1))
        self.assertRegex(self.code, r"(?m)^      cancel-in-progress:\s*false\s*$")

    def test_manual_dispatch_gated_to_protected_refs(self):
        self.assertIn("workflow_dispatch:", self.code)
        for ref in self.PROTECTED_REFS:
            with self.subTest(ref=ref):
                self.assertIn(f"github.ref == '{ref}'", self.code)

    def test_checkout_deploys_the_approved_sha_never_a_branch_tip(self):
        # Manual dispatch must pin the dispatched SHA (github.sha), not
        # re-resolve the branch tip (github.ref) at checkout time.
        self.assertIn(
            "ref: ${{ github.event.workflow_run.head_sha || github.sha }}", self.code
        )
        self.assertNotIn("head_sha || github.ref", self.code)

    def test_deploy_job_targets_the_production_environment(self):
        self.assertRegex(
            self.code,
            r"environment:\s*\n\s+name:\s*production|environment:\s*production",
        )
        self.assertIn("npx wrangler deploy", self.code)

    def test_no_other_workflow_deploys_the_frontend(self):
        workflows = REPO_ROOT / ".github" / "workflows"
        offenders = [
            path.name
            for path in sorted(workflows.glob("*.yml"))
            if path.name != "frontend-deploy.yml"
            and "wrangler deploy" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [], f"unexpected frontend deployers: {offenders}")


class BackendTestsGateTests(SimpleTestCase):
    def test_backend_suite_gates_the_deployment_files_too(self):
        workflow = read(BACKEND_TESTS_WORKFLOW)
        for relative_path in (COMPOSE, PROCFILE, RELEASE, DEPLOY_WORKFLOW):
            with self.subTest(file=relative_path):
                self.assertIn(
                    relative_path,
                    workflow,
                    "backend-tests.yml paths must include the deployment wiring, "
                    "or a commit that only changes it can never be released",
                )

    def test_a_storefront_only_push_cannot_start_the_backend_deploy_chain(self):
        # deploy.yml is a workflow_run on backend-tests, so a storefront lockfile
        # refresh must not start it; comments are stripped first (push explains why).
        workflow = read(BACKEND_TESTS_WORKFLOW)
        push = "\n".join(
            code_lines(workflow.split("  push:", 1)[1].split("  pull_request:", 1)[0])
        )
        self.assertNotIn("frontend/", push)


class RuffLintConfigTests(SimpleTestCase):
    # backend/pyproject.toml is the single source for the ruff gate (no CLI
    # --select); select, ignore and PLC0415 scopes are pinned against drift.
    def test_ruff_select_is_the_widened_pinned_set(self):
        config = tomllib.loads(
            (BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8")
        )
        lint = config["tool"]["ruff"]["lint"]
        self.assertEqual(
            lint["select"],
            ["E", "F", "W", "I", "B", "C4", "DJ", "UP", "SIM", "PLC0415"],
        )
        self.assertEqual(set(lint["ignore"]), {"E501", "DJ001", "DJ012", "SIM117"})

    def test_plc0415_ignores_are_the_irreducible_scope(self):
        config = tomllib.loads(
            (BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8")
        )
        ignores = config["tool"]["ruff"]["lint"]["per-file-ignores"]
        scoped = {pattern for pattern, rules in ignores.items() if "PLC0415" in rules}
        self.assertEqual(
            scoped,
            {
                "**/apps.py",
                "**/migrations/**",
                "**/tests/**",
                "**/tests.py",
                "**/tests_*.py",
                "**/test_*.py",
                "common/sentry.py",
                "ops/management/commands/sentry_send_probe.py",
                "manage.py",
            },
        )


class DualBranchTriggerTests(SimpleTestCase):
    # main and integration sit alongside feat/add-frontend and spec-comp in every
    # trigger; expected sets are hand-written literals, never derived from workflow.
    def _branch_sets(self, relative_path):
        code = "\n".join(code_lines(read(relative_path)))
        return [
            {name.strip() for name in match.group(1).split(",") if name.strip()}
            for match in re.finditer(r"branches:\s*\[([^\]]*)\]", code)
        ]

    def test_master_bearing_triggers_carry_both_name_pairs(self):
        expected = {
            "spec-comp",
            "feat/add-frontend",
            "master",
            "integration",
            "main",
        }
        for relative_path in (
            BACKEND_TESTS_WORKFLOW,
            FRONTEND_TESTS_WORKFLOW,
            SECRET_SCAN_WORKFLOW,
        ):
            with self.subTest(workflow=relative_path):
                branch_sets = self._branch_sets(relative_path)
                self.assertEqual(len(branch_sets), 2)
                for branches in branch_sets:
                    self.assertEqual(branches, expected)

    def test_ghcr_trigger_carries_both_name_pairs_without_master(self):
        expected = {"spec-comp", "feat/add-frontend", "integration", "main"}
        branch_sets = self._branch_sets(GHCR_PUBLISH_WORKFLOW)
        self.assertEqual(len(branch_sets), 2)
        for branches in branch_sets:
            self.assertEqual(branches, expected)

    def test_release_ancestor_gate_accepts_all_four_names(self):
        code = "\n".join(code_lines(read(RELEASE_WORKFLOW)))
        self.assertIn(
            "for branch in origin/spec-comp origin/feat/add-frontend "
            "origin/integration origin/main; do",
            code,
        )
        self.assertIn(
            "is not an ancestor of origin/spec-comp or origin/feat/add-frontend "
            "or origin/integration or origin/main",
            code,
        )


class NoHardcodedSecretsTests(SimpleTestCase):
    def test_secret_shaped_assignments_are_interpolated(self):
        offenders = []
        for relative_path in AUTHORED_DEPLOYMENT_FILES:
            for line in code_lines(read(relative_path)):
                match = ASSIGNMENT.match(line)
                if not match or not SECRET_NAME.search(match.group(1)):
                    continue
                if "${" not in match.group(2):
                    offenders.append(f"{relative_path}: {line.strip()}")
        self.assertEqual(
            offenders,
            [],
            "credentials must come from the environment: " + "; ".join(offenders),
        )


class BuildLayerSatisfiesTheNonDebugGuardsTests(SimpleTestCase):
    def setUp(self):
        self.build_env = dockerfile_build_env()

    def test_build_layer_declares_every_key_a_non_debug_boot_requires(self):
        self.assertEqual(self.build_env.get("DJANGO_DEBUG"), "false")
        for key in NON_DEBUG_REQUIRED_KEYS:
            with self.subTest(key=key):
                self.assertTrue(
                    self.build_env.get(key),
                    f"the collectstatic layer does not declare {key}",
                )

    def test_build_layer_env_names_a_declared_environment(self):
        self.assertIn(
            self.build_env["DJANGO_ENV"],
            ("local", "ci", "staging", "production"),
        )

    def test_build_layer_bakes_no_secret_and_names_no_real_database(self):
        tokens = dockerfile_build_tokens()
        for key in ("DJANGO_SECRET_KEY", "TOTP_ENCRYPTION_KEY"):
            self.assertTrue(tokens[key].startswith("$("), f"{key} is a literal")
        database_url = self.build_env["DATABASE_URL"]
        self.assertTrue(database_url.startswith("sqlite:///"), database_url)
        self.assertNotIn("@", database_url)
        self.assertTrue(
            database_url.removeprefix("sqlite:///").startswith("/tmp/"),
            f"the build-layer database is not a throwaway temp path: {database_url}",
        )

    def test_build_layer_env_passes_djangos_system_checks(self):
        res = manage("check", env=dict(self.build_env))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("no issues", res.stdout)

    def test_collectstatic_succeeds_under_the_build_layer_env(self):
        with tempfile.TemporaryDirectory() as static_root:
            res = manage(
                "collectstatic",
                "--noinput",
                env={**self.build_env, "DJANGO_STATIC_ROOT": static_root},
            )
            gathered = list(Path(static_root).rglob("*.css"))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(gathered, "collectstatic gathered no CSS")

    def test_the_build_layer_env_still_refuses_when_a_guard_key_is_dropped(self):
        for key in NON_DEBUG_REQUIRED_KEYS:
            with self.subTest(key=key):
                res = run_settings_import(
                    {k: v for k, v in self.build_env.items() if k != key}
                )
                self.assertNotEqual(res.returncode, 0, res.stdout)
                self.assertIn(key, res.stderr)


# One parser for pins and hashes shared by real-tree and sabotage cases;
# malformed lines fail loudly and comment lines never contribute hashes.
def _parse_requirement_entries(text):
    pins, hashes, current = {}, {}, None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.split(" #", 1)[0].strip()
        if line.startswith("--hash="):
            if current is None:
                raise AssertionError(
                    f"line {lineno}: --hash without a package: {raw!r}"
                )
            hashes[current].extend(
                value.rstrip("\\") for value in re.findall(r"--hash=(\S+)", line)
            )
            continue
        if raw[:1].isspace() or line.startswith("-"):
            raise AssertionError(f"line {lineno}: unparsable requirement: {raw!r}")
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9_.\-]*)(?:\[[^\]]*\])?\s*(.*)$", line)
        if not match or not match.group(2).strip():
            raise AssertionError(f"line {lineno}: unparsable requirement: {raw!r}")
        name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        if name in pins:
            raise AssertionError(f"line {lineno}: duplicate package {name!r}")
        rest = match.group(2)
        current = name
        pins[name] = (
            re.sub(r"--hash=\S+", "", rest).split(";")[0].strip().rstrip("\\").strip()
        )
        if not pins[name]:
            raise AssertionError(f"line {lineno}: unparsable requirement: {raw!r}")
        hashes[name] = [
            value.rstrip("\\") for value in re.findall(r"--hash=(\S+)", rest)
        ]
    return pins, hashes


def parse_requirement_pins(text):
    return _parse_requirement_entries(text)[0]


def pin_drift(direct, lock):
    missing = {name: spec for name, spec in direct.items() if name not in lock}
    mismatched = {
        name: (spec, lock[name])
        for name, spec in direct.items()
        if name in lock and lock[name] != spec
    }
    return missing, mismatched


def lock_hash_counts(text):
    return {
        name: len(values)
        for name, values in _parse_requirement_entries(text)[1].items()
    }


def lock_hash_sets(text):
    return {
        name: set(values)
        for name, values in _parse_requirement_entries(text)[1].items()
    }


def hash_set_drift(prod_hashes, full_hashes):
    # The invariant is per-package hash-set equality with the full lock.
    return {
        name: (values, full_hashes.get(name, set()))
        for name, values in prod_hashes.items()
        if values != full_hashes.get(name, set())
    }


def dockerfile_bases(text):
    return re.findall(r"^FROM\s+(\S+)", text, re.M)


# A Renovate digest bump is a valid pin update; the invariant is the exact tag
# plus a well-formed lowercase sha256 digest.
BASE_IMAGE = re.compile(
    r"^(?P<name>[a-z0-9][a-z0-9._/-]*):(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"@sha256:(?P<digest>[0-9a-f]{64})$"
)


def parse_base_image(image):
    """(name, tag, digest) of a digest-pinned FROM; a bare or malformed pin asserts."""
    match = BASE_IMAGE.fullmatch(image)
    assert match is not None, f"not a digest-pinned base image: {image!r}"
    return match.group("name"), match.group("tag"), match.group("digest")


def dockerfile_pin_targets(text):
    copied: set[str] = set()
    installed: list[str] = []
    for line in code_lines(text):
        if line.startswith("COPY "):
            copied.update(
                token.rstrip("\\")
                for token in line.split()[1:]
                if not token.startswith("--")
            )
        if "pip install" in line:
            installed.extend(re.findall(r"-r\s+(\S+)", line))
    return copied, installed


def dockerfile_contract_problems(text, expected_bases, expected_installs):
    problems = []
    bases = dockerfile_bases(text)
    if len(bases) != len(expected_bases):
        problems.append(f"base count mismatch: expected={expected_bases} got={bases}")
    for image, expected in zip(bases, expected_bases, strict=False):
        try:
            name, tag, _digest = parse_base_image(image)
        except AssertionError as error:
            problems.append(str(error))
            continue
        if f"{name}:{tag}" != expected:
            problems.append(f"base image mismatch: expected={expected} got={image}")
    copied, installed = dockerfile_pin_targets(text)
    if installed != expected_installs:
        problems.append(
            f"pin source mismatch: expected={expected_installs} got={installed}"
        )
    for expected in expected_installs:
        if expected not in copied:
            problems.append(f"does not copy {expected}: {sorted(copied)}")
    return problems


class ProdLockContractTests(SimpleTestCase):
    # The prod image runs Python 3.15, where mutmut's pony refuses to install;
    # every pinned invariant of the build layer stays untouched.
    DEV_ONLY = (
        "pony",
        "mutmut",
        "mypy",
        "ruff",
        "coverage",
        "pre-commit",
        "pip-tools",
        "hypothesis",
    )

    def test_dockerfile_installs_the_prod_lock_only(self):
        code = "\n".join(code_lines(read("backend/Dockerfile")))
        self.assertIn("COPY requirements-prod.lock ./", code)
        self.assertIn("-r requirements-prod.lock", code)
        self.assertNotIn("requirements.txt", code)
        self.assertNotIn("requirements.lock", code)

    def test_prod_lock_carries_no_dev_only_packages(self):
        lock = "\n".join(code_lines(read("backend/requirements-prod.lock")))
        names = {
            m.group(1).lower()
            for m in re.finditer(r"(?m)^([A-Za-z0-9_.-]+)(?:\[.*\])?==", lock)
        }
        for dev_only in self.DEV_ONLY:
            with self.subTest(package=dev_only):
                self.assertNotIn(dev_only, names)
        self.assertIn("django", names)
        self.assertIn("sentry-sdk", names)

    def test_test_image_stays_on_314_with_the_full_lock(self):
        # The full lock carries pony, which needs <3.15; a digest bump is fine.
        code = "\n".join(code_lines(read("backend/Dockerfile.test")))
        bases = [parse_base_image(image) for image in dockerfile_bases(code)]
        self.assertEqual(
            [f"{name}:{tag}" for name, tag, _ in bases], ["python:3.14-slim"]
        )
        self.assertIn("-r requirements.lock", code)

    # Counts derived by hand from the current tree: 29 in .in, 22 in
    # prod.in, 91 in .lock, 59 in prod.lock, 832 prod.lock --hash= lines.
    # (hypothesis, dev only: +1 in .in, +2 in .lock with sortedcontainers.)
    # (S10: +1 direct pin in each .in -- drf-spectacular[sidecar] -- and its
    # transitive closure, +9 in the full lock / +10 in prod incl. PyYAML;
    # base PR234's packaging direct pin is counted on both sides.)

    def test_prod_in_is_subset_of_runtime_pins_with_matching_versions(self):
        prod_in = parse_requirement_pins(read("backend/requirements-prod.in"))
        runtime = parse_requirement_pins(read("backend/requirements.in"))
        self.assertEqual(len(prod_in), 22)
        self.assertEqual(len(runtime), 29)
        missing, mismatched = pin_drift(prod_in, runtime)
        self.assertEqual(missing, {})
        self.assertEqual(mismatched, {})

    def test_prod_lock_is_subset_of_full_lock_with_matching_versions(self):
        prod_lock_text = read("backend/requirements-prod.lock")
        full_lock_text = read("backend/requirements.lock")
        prod_lock = parse_requirement_pins(prod_lock_text)
        full_lock = parse_requirement_pins(full_lock_text)
        prod_in = parse_requirement_pins(read("backend/requirements-prod.in"))
        self.assertEqual(len(prod_lock), 59)
        self.assertEqual(len(full_lock), 91)
        for direct, lock in ((prod_lock, full_lock), (prod_in, prod_lock)):
            with self.subTest(direct=len(direct)):
                missing, mismatched = pin_drift(direct, lock)
                self.assertEqual(missing, {})
                self.assertEqual(mismatched, {})
        # Same version with a replaced or deleted hash is drift too; every prod
        # package's hash set must equal the full lock's.
        drift = hash_set_drift(
            lock_hash_sets(prod_lock_text), lock_hash_sets(full_lock_text)
        )
        for name, (prod_values, full_values) in drift.items():
            with self.subTest(package=name):
                self.assertEqual(prod_values, full_values)
        self.assertEqual(drift, {})

    def test_prod_lock_entries_are_exact_pinned_with_hashes(self):
        text = read("backend/requirements-prod.lock")
        for name, spec in parse_requirement_pins(text).items():
            with self.subTest(package=name):
                self.assertTrue(spec.startswith("=="), f"{name}: {spec!r}")
        counts = lock_hash_counts(text)
        self.assertEqual(len(counts), 59)
        self.assertEqual(sum(counts.values()), 832)
        self.assertTrue(all(count >= 1 for count in counts.values()), counts)

    def test_both_dockerfiles_match_their_pinned_base_and_pin_source(self):
        self.assertEqual(
            dockerfile_contract_problems(
                read("backend/Dockerfile"),
                ["python:3.15-slim", "python:3.15-slim"],
                ["requirements-prod.lock"],
            ),
            [],
        )
        self.assertEqual(
            dockerfile_contract_problems(
                read("backend/Dockerfile.test"),
                ["python:3.14-slim"],
                ["requirements.lock"],
            ),
            [],
        )

    def test_sabotage_prod_only_package_is_detected(self):
        direct = parse_requirement_pins("Django==6.1.4\nevil-prod==9.9\n")
        lock = parse_requirement_pins("django==6.1.4 \\\n    --hash=sha256:aa\n")
        missing, mismatched = pin_drift(direct, lock)
        self.assertEqual(missing, {"evil-prod": "==9.9"})
        self.assertEqual(mismatched, {})

    def test_sabotage_version_and_range_drift_is_detected(self):
        lock = parse_requirement_pins("django==6.1.4\n")
        for fixture, expected in (
            ("django==6.0.0\n", ("==6.0.0", "==6.1.4")),
            ("django>=6.0\n", (">=6.0", "==6.1.4")),
        ):
            with self.subTest(fixture=fixture.strip()):
                missing, mismatched = pin_drift(parse_requirement_pins(fixture), lock)
                self.assertEqual(missing, {})
                self.assertEqual(mismatched, {"django": expected})

    def test_sabotage_dockerfile_test_divergence_is_detected(self):
        digest = f"sha256:{'a' * 64}"
        divergent_base = (
            f"FROM python:3.15-slim@{digest}\n"
            "COPY requirements.txt requirements.lock ./\n"
            "RUN pip install -r requirements.lock\n"
        )
        problems = dockerfile_contract_problems(
            divergent_base, ["python:3.14-slim"], ["requirements.lock"]
        )
        self.assertTrue(any("base image" in p for p in problems), problems)
        divergent_pin = (
            f"FROM python:3.14-slim@{digest}\n"
            "COPY requirements-prod.lock ./\n"
            "RUN pip install -r requirements-prod.lock\n"
        )
        problems = dockerfile_contract_problems(
            divergent_pin, ["python:3.14-slim"], ["requirements.lock"]
        )
        self.assertTrue(any("pin source" in p for p in problems), problems)

    def test_sabotage_malformed_base_pins_are_detected(self):
        # A bare tag or a bad digest is not a pin, and a tag swap must not pass
        # as the expected base.
        copy = "COPY requirements.lock ./\nRUN pip install -r requirements.lock\n"
        for image in (
            "python:3.14-slim",
            f"python:3.14-slim@sha256:{'A' * 64}",
            "python:3.14-slim@sha256:short",
        ):
            with self.subTest(image=image):
                problems = dockerfile_contract_problems(
                    f"FROM {image}\n" + copy,
                    ["python:3.14-slim"],
                    ["requirements.lock"],
                )
                self.assertTrue(any("digest" in p for p in problems), problems)
        swapped = dockerfile_contract_problems(
            f"FROM python:3.15-slim@sha256:{'a' * 64}\n" + copy,
            ["python:3.14-slim"],
            ["requirements.lock"],
        )
        self.assertTrue(any("base image mismatch" in p for p in swapped), swapped)

    def test_sabotage_hash_drift_is_detected(self):
        # Same count and version, one hash replaced or deleted, must name the package.
        full = "pkg==1.0 \\\n    --hash=sha256:aaa \\\n    --hash=sha256:bbb\n"
        for fixture, label in (
            (
                "pkg==1.0 \\\n    --hash=sha256:"
                + "0" * 64
                + " \\\n    --hash=sha256:bbb\n",
                "replaced",
            ),
            ("pkg==1.0 \\\n    --hash=sha256:aaa\n", "deleted"),
        ):
            with self.subTest(label=label):
                drift = hash_set_drift(lock_hash_sets(fixture), lock_hash_sets(full))
                self.assertEqual(set(drift), {"pkg"})
        self.assertEqual(hash_set_drift(lock_hash_sets(full), lock_hash_sets(full)), {})

    def test_parser_comment_inline_and_continuation_hashes(self):
        # A comment --hash must not inflate counts, an inline --hash belongs to
        # its package, and an extras + marker continuation parses to the bare spec.
        commented = (
            "pkg==1.0 \\\n    --hash=sha256:aaa\n"
            "    # via other --hash=sha256:not-real\n"
        )
        self.assertEqual(parse_requirement_pins(commented), {"pkg": "==1.0"})
        self.assertEqual(lock_hash_counts(commented), {"pkg": 1})
        self.assertEqual(lock_hash_sets(commented), {"pkg": {"sha256:aaa"}})
        inline = "pkg==1.0 --hash=sha256:aaa\n"
        self.assertEqual(parse_requirement_pins(inline), {"pkg": "==1.0"})
        self.assertEqual(lock_hash_counts(inline), {"pkg": 1})
        trailing = "pkg==1.0 --hash=sha256:aaa # --hash=sha256:not-real\n"
        self.assertEqual(parse_requirement_pins(trailing), {"pkg": "==1.0"})
        self.assertEqual(lock_hash_counts(trailing), {"pkg": 1})
        continued = (
            'Django[argon2]==6.1.4 ; sys_platform == "win32" \\\n'
            "    --hash=sha256:ccc\n"
        )
        self.assertEqual(parse_requirement_pins(continued), {"django": "==6.1.4"})
        self.assertEqual(lock_hash_sets(continued), {"django": {"sha256:ccc"}})

    def test_parser_malformed_lines_fail_loudly(self):
        # Silently skipping a line could hide a missing pin; headers/comments
        # stay valid, everything else unparsable raises.
        for fixture in (
            "!!!not-a-requirement\n",
            "    --hash=sha256:orphan\npkg==1.0\n",
            "-r requirements.in\npkg==1.0\n",
            "pkg==1.0\npkg==2.0\n",
            "    stray-continuation\npkg==1.0\n",
        ):
            with self.subTest(fixture=fixture.splitlines()[0].strip()):
                with self.assertRaises(AssertionError):
                    parse_requirement_pins(fixture)


class FrontDoorRunbookTests(SimpleTestCase):
    ROTATED_SECRETS = (
        "DJANGO_SECRET_KEY",
        "RAZORPAY_KEY_SECRET",
        "POSTGRES_PASSWORD",
    )

    CREDENTIAL_SHAPES = (
        re.compile(r"https://[A-Za-z0-9]{16,}@"),
        re.compile(r"(?i)\b(?:api[_-]?key|token|password)\s*[:=]\s*\S{12,}"),
        re.compile(r"\brzp_(?:live|test)_[A-Za-z0-9]{12,}\b"),
    )

    def setUp(self):
        self.text = read(RUNBOOK)

    def section(self, heading):
        match = re.search(rf"^## {re.escape(heading)}$", self.text, re.M)
        assert match, f"the runbook has no '{heading}' section"
        rest = self.text[match.end() :]
        end = re.search(r"^## ", rest, re.M)
        return rest[: end.start()] if end else rest

    def test_the_waf_section_exists_and_does_not_duplicate_the_throttles(self):
        waf = self.section("WAF ruleset for the front door (SPEC-22-06, R-22.16)")
        self.assertIn("ScopedRateThrottle", waf)
        self.assertIn("limit_req_zone", waf)
        self.assertIn("per-IP", waf)
        self.assertIn("THROTTLE_RECOVERY_RATE", waf)
        self.assertIn("authorization", waf.lower())

    def test_the_waf_section_still_serves_media_and_health(self):
        waf = self.section("WAF ruleset for the front door (SPEC-22-06, R-22.16)")
        self.assertIn("/health/", waf)
        self.assertIn("MAX_UPLOAD_MB", waf)

    def test_the_rotation_section_names_every_secret_the_deployment_holds(self):
        rotation = self.section("Secret rotation (SPEC-22-06, R-22.8)")
        for secret in self.ROTATED_SECRETS:
            with self.subTest(secret=secret):
                self.assertIn(secret, rotation)

    def test_the_rotation_procedure_is_verifiable_and_ordered(self):
        rotation = self.section("Secret rotation (SPEC-22-06, R-22.8)")
        self.assertIn("before retiring the old one", rotation)
        self.assertIn("no longer authenticates", rotation)
        self.assertIn("/health/", rotation)

    def test_the_secret_key_caveat_states_the_downtime_cost_honestly(self):
        rotation = self.section("Secret rotation (SPEC-22-06, R-22.8)")
        self.assertIn("mass logout", rotation)
        self.assertIn("SECRET_KEY", rotation)

    def test_a_committed_secret_is_treated_as_compromised(self):
        rotation = self.section("Secret rotation (SPEC-22-06, R-22.8)")
        self.assertIn("rotate it", rotation)
        self.assertIn("commit", rotation.lower())

    def test_neither_section_carries_a_credential_or_a_vendor_token(self):
        for heading in (
            "WAF ruleset for the front door (SPEC-22-06, R-22.16)",
            "Secret rotation (SPEC-22-06, R-22.8)",
        ):
            body = self.section(heading)
            for pattern in self.CREDENTIAL_SHAPES:
                with self.subTest(heading=heading, pattern=pattern.pattern):
                    self.assertIsNone(
                        pattern.search(body),
                        f"a credential-shaped value is documented in {heading}",
                    )


class TlsHardeningDeployContractTests(SimpleTestCase):
    HARDENING_KEYS = (
        "SECURE_SSL_REDIRECT",
        "SECURE_HSTS_SECONDS",
        "SECURE_HSTS_INCLUDE_SUBDOMAINS",
        "SECURE_HSTS_PRELOAD",
        "SECURE_PROXY_SSL_HEADER_NAME",
        "SECURE_PROXY_SSL_HEADER_VALUE",
    )

    def setUp(self):
        self.environment = compose_backend_environment()

    def compose_default(self, key):
        value = self.environment[key].strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        match = re.match(r"^\$\{" + key + r":-([^}]*)\}$", value)
        assert match, f"{key} is not a defaulted pass-through: {value!r}"
        return match.group(1)

    def test_every_hardening_key_is_in_the_deployed_environment(self):
        for key in self.HARDENING_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, self.environment)

    def test_https_redirect_is_on_and_hsts_has_a_real_window(self):
        self.assertEqual(self.compose_default("SECURE_SSL_REDIRECT"), "true")
        hsts = self.compose_default("SECURE_HSTS_SECONDS")
        self.assertTrue(hsts.isdigit() and int(hsts) > 0, hsts)

    def test_the_trusted_proxy_header_is_the_wsgi_environ_name(self):
        # Django reads META[SECURE_PROXY_SSL_HEADER_NAME] and gunicorn maps X-Forwarded-Proto to HTTP_X_FORWARDED_PROTO; a bare header name would never match and every proxied request would redirect forever.
        self.assertEqual(
            self.compose_default("SECURE_PROXY_SSL_HEADER_NAME"),
            "HTTP_X_FORWARDED_PROTO",
        )
        self.assertEqual(self.compose_default("SECURE_PROXY_SSL_HEADER_VALUE"), "https")

    def test_subdomain_and_preload_hsts_are_not_enabled_by_default(self):
        self.assertEqual(
            self.compose_default("SECURE_HSTS_INCLUDE_SUBDOMAINS"), "false"
        )
        self.assertEqual(self.compose_default("SECURE_HSTS_PRELOAD"), "false")

    def test_each_key_is_a_pass_through_so_a_plain_http_run_can_opt_out(self):
        for key in self.HARDENING_KEYS:
            with self.subTest(key=key):
                self.assertIn("${" + key + ":-", self.environment[key])

    def test_the_compose_env_boots_the_app_into_the_hardened_posture(self):
        defaults = {key: self.compose_default(key) for key in self.HARDENING_KEYS}
        snippet = (
            "import config.settings as s;"
            "print('REDIRECT', s.SECURE_SSL_REDIRECT);"
            "print('HSTS', s.SECURE_HSTS_SECONDS);"
            "print('SUBDOMAINS', s.SECURE_HSTS_INCLUDE_SUBDOMAINS);"
            "print('PRELOAD', s.SECURE_HSTS_PRELOAD);"
            "print('PROXY_HEADER', s.SECURE_PROXY_SSL_HEADER)"
        )
        res = run_settings_import(
            {
                "DJANGO_SECRET_KEY": secrets.token_hex(32),
                "DJANGO_ENV": "production",
                "DATABASE_URL": "postgres://u:p@db.example.com:5432/cartwright_store",
                "DJANGO_ALLOWED_HOSTS": "shop.example.test",
                "CSRF_TRUSTED_ORIGINS": "https://shop.example.test",
                **defaults,
                **TOTP_ENV,
            },
            snippet=snippet,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("REDIRECT True", res.stdout)
        self.assertIn(f"HSTS {self.compose_default('SECURE_HSTS_SECONDS')}", res.stdout)
        self.assertIn("SUBDOMAINS False", res.stdout)
        self.assertIn("PRELOAD False", res.stdout)
        self.assertIn("PROXY_HEADER ('HTTP_X_FORWARDED_PROTO', 'https')", res.stdout)

    def test_the_development_path_is_not_hardened(self):
        snippet = (
            "import config.settings as s;"
            "print('DEBUG', s.DEBUG);"
            "print('REDIRECT', s.SECURE_SSL_REDIRECT);"
            "print('HSTS', s.SECURE_HSTS_SECONDS);"
            "print('PROXY_HEADER', s.SECURE_PROXY_SSL_HEADER)"
        )
        res = run_settings_import(
            {"DJANGO_DEBUG": "true", "DJANGO_ENV": "local"}, snippet=snippet
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("DEBUG True", res.stdout)
        self.assertIn("REDIRECT False", res.stdout)
        self.assertIn("HSTS 0", res.stdout)
        self.assertIn("PROXY_HEADER None", res.stdout)

    def test_settings_defaults_are_untouched_by_the_deploy_layer(self):
        res = run_settings_import(
            {"DJANGO_DEBUG": "true", "DJANGO_ENV": "local"},
            snippet=(
                "import config.settings as s;"
                "print('REDIRECT', s.SECURE_SSL_REDIRECT);"
                "print('HSTS', s.SECURE_HSTS_SECONDS);"
                "print('SUBDOMAINS', s.SECURE_HSTS_INCLUDE_SUBDOMAINS);"
                "print('PRELOAD', s.SECURE_HSTS_PRELOAD);"
                "print('PROXY_HEADER', s.SECURE_PROXY_SSL_HEADER)"
            ),
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        for line in ("REDIRECT False", "HSTS 0", "PROXY_HEADER None"):
            with self.subTest(line=line):
                self.assertIn(line, res.stdout)

    def test_the_compose_healthcheck_identifies_itself_as_a_deployment_would(self):
        compose = "\n".join(code_lines(read(COMPOSE)))
        self.assertIn("DJANGO_ALLOWED_HOSTS", compose)
        self.assertIn("X-Forwarded-Proto", compose)

    def test_the_env_example_documents_every_key_the_deploy_layer_sets(self):
        example = read_env_templates()
        for key in self.HARDENING_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, example)

    def test_the_healthcheck_still_passes_under_the_hardening_it_enables(self):
        # A naive loopback probe trips SECURE_SSL_REDIRECT (301 to https) and the host guard (400), so it must present the deployment's host and forwarded scheme.
        with tempfile.TemporaryDirectory() as workdir:
            env = production_boot_env(workdir, "hardened.sqlite3")
            for key in self.HARDENING_KEYS:
                env[key] = self.compose_default(key)
            migrated = manage("migrate", "--noinput", env=env)
            self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
            snippet = (
                "import config.wsgi;"
                "from django.test import Client;"
                "probe = {'host': 'shop.example.test', "
                "'x-forwarded-proto': 'https'};"
                "print('PROBE', Client(headers=probe).get('/health/').status_code);"
                "print('NAIVE', Client(headers={'host': 'shop.example.test'})"
                ".get('/health/').status_code)"
            )
            res = run_backend([sys.executable, "-c", snippet], env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PROBE 200", res.stdout)
        self.assertIn("NAIVE 301", res.stdout)


class ClientIpProxyContractTests(SimpleTestCase):
    """The throttle key is the real client: two hops, nginx resolves them.

    Deployed chain is client -> Cloudflare edge -> nginx -> gunicorn. These
    pins read the committed deploy artifacts, so a change to either half
    (hop count or nginx trust) has to move them together.
    """

    NGINX = "backend/deploy/nginx/perfume-api.conf"

    def setUp(self):
        self.environment = compose_backend_environment()
        self.nginx = read(self.NGINX)
        self.directives = [
            line.strip()
            for line in self.nginx.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

    def compose_default(self, key):
        value = self.environment[key].strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        match = re.match(r"^\$\{" + key + r":-([^}]*)\}$", value)
        assert match, f"{key} is not a defaulted pass-through: {value!r}"
        return match.group(1)

    def test_compose_declares_the_two_hop_chain(self):
        # Cloudflare edge + nginx. DRF keys on the last XFF entry, which nginx
        # would otherwise fill with the rotating edge address.
        self.assertEqual(self.compose_default("NUM_PROXIES"), "2")

    def test_the_env_template_leaves_the_hop_count_to_compose(self):
        # An active value in a copied .env outranks the compose default.
        template = dotenv_values(REPO_ROOT / "backend/.env.example")
        self.assertNotIn("NUM_PROXIES", template)

    def test_the_compose_value_boots_settings_trusting_two_hops(self):
        res = run_settings_import(
            {
                "DJANGO_DEBUG": "true",
                "DJANGO_ENV": "local",
                "NUM_PROXIES": self.compose_default("NUM_PROXIES"),
            },
            snippet=(
                "import config.settings as s; "
                "print('NUMPROXIES', s.REST_FRAMEWORK['NUM_PROXIES'])"
            ),
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("NUMPROXIES 2", res.stdout)

    def test_nginx_resolves_the_client_from_cloudflare_only(self):
        self.assertIn("real_ip_header CF-Connecting-IP;", self.directives)
        trusted = [
            directive.split()[1].rstrip(";")
            for directive in self.directives
            if directive.startswith("set_real_ip_from ")
        ]
        self.assertTrue(trusted, "no set_real_ip_from in the nginx artifact")
        networks = [ipaddress.ip_network(entry) for entry in trusted]
        # Representative ranges from both families, not the whole list: the
        # list is Cloudflare's to change, the trust property is ours.
        for expected in ("104.16.0.0/13", "172.64.0.0/13", "2606:4700::/32"):
            with self.subTest(expected=expected):
                self.assertIn(ipaddress.ip_network(expected), networks)
        self.assertTrue(any(n.version == 4 for n in networks))
        self.assertTrue(any(n.version == 6 for n in networks))

    def test_nginx_overwrites_forwarded_for_with_the_resolved_client(self):
        # Appending ($proxy_add_x_forwarded_for) keeps the caller's entries and
        # adds the edge hop the throttle then keys on.
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", self.directives)
        self.assertIn("proxy_set_header X-Real-IP $remote_addr;", self.directives)
        self.assertEqual(
            [d for d in self.directives if "$proxy_add_x_forwarded_for" in d], []
        )

    def test_the_backend_port_is_published_on_loopback_only(self):
        # Trusting two XFF entries is only safe when nobody can reach gunicorn
        # without passing nginx; nginx runs on this host.
        compose = read(COMPOSE)
        self.assertIn('"127.0.0.1:8000:8000"', compose)
        self.assertNotIn('"8000:8000"', compose)

    def test_the_runbook_proxy_example_never_appends_forwarded_for(self):
        directives = [
            line.strip()
            for line in read(RUNBOOK).splitlines()
            if line.strip().startswith("proxy_set_header X-Forwarded-For")
        ]
        self.assertTrue(directives, "the runbook lost its nginx proxy example")
        self.assertEqual(
            {d for d in directives if "$proxy_add_x_forwarded_for" in d}, set()
        )

    def test_the_runbook_documents_the_chain_and_the_hop_count(self):
        runbook = read(RUNBOOK)
        self.assertIn("Cloudflare edge -> nginx -> gunicorn", runbook)
        self.assertIn(self.NGINX, runbook)
        self.assertIn("NUM_PROXIES=2", runbook)


class DatabaseConnectionContractTests(SimpleTestCase):
    # Connections are bounded and health-checked in every deployed environment;
    # every expected value is a hand-written literal, never derived from settings.
    CONNECTION_KEYS = ("DB_CONN_MAX_AGE", "DB_CONN_HEALTH_CHECKS")

    def setUp(self):
        self.environment = compose_backend_environment()
        self.text = read(COMPOSE)

    def compose_default(self, key):
        value = self.environment[key].strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        match = re.match(r"^\$\{" + key + r"-([^}]*)\}$", value)
        assert match, f"{key} is not a defaulted pass-through: {value!r}"
        return match.group(1)

    def test_every_app_service_pins_connection_age_and_health_checks(self):
        # backend, worker and beat use the colon-less `-` form: it defaults only
        # when UNSET, so a blank .env value still reaches settings.py's reading.
        self.assertEqual(self.text.count('DB_CONN_MAX_AGE: "${DB_CONN_MAX_AGE-60}"'), 3)
        self.assertEqual(
            self.text.count('DB_CONN_HEALTH_CHECKS: "${DB_CONN_HEALTH_CHECKS-true}"'),
            3,
        )
        self.assertNotIn("DB_CONN_HEALTH_CHECKS:-", self.text)
        self.assertEqual(self.compose_default("DB_CONN_MAX_AGE"), "60")
        self.assertEqual(self.compose_default("DB_CONN_HEALTH_CHECKS"), "true")

    def test_compose_connection_defaults_boot_to_the_documented_values(self):
        defaults = {key: self.compose_default(key) for key in self.CONNECTION_KEYS}
        snippet = (
            "import config.settings as s;"
            "from django.conf import settings as ds;"
            "d = s.DATABASES['default'];"
            "print('CONN', repr(d['CONN_MAX_AGE']), repr(d['CONN_HEALTH_CHECKS']));"
            # Unset in config.settings: only the LazySettings global
            # fallback carries these, which is exactly the point.
            "print('SESSION_AGE', ds.SESSION_COOKIE_AGE);"
            "print('CSRF_AGE', ds.CSRF_COOKIE_AGE);"
            "print('EXPIRE_AT_CLOSE', ds.SESSION_EXPIRE_AT_BROWSER_CLOSE)"
        )
        res = run_settings_import(
            {
                "DJANGO_SECRET_KEY": secrets.token_hex(32),
                "DJANGO_ENV": "production",
                "DATABASE_URL": "postgres://u:p@db.example.com:5432/cartwright_store",
                "DJANGO_ALLOWED_HOSTS": "shop.example.test",
                "CSRF_TRUSTED_ORIGINS": "https://shop.example.test",
                **defaults,
                **TOTP_ENV,
            },
            snippet=snippet,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("CONN 60 True", res.stdout)
        # Unset in settings.py: Django's own defaults, probed on the pinned
        # Django (1209600 = 2 weeks; 31449600 = 52 weeks).
        self.assertIn("SESSION_AGE 1209600", res.stdout)
        self.assertIn("CSRF_AGE 31449600", res.stdout)
        self.assertIn("EXPIRE_AT_CLOSE False", res.stdout)

    def test_runbook_documents_the_timeout_values_in_force_per_environment(self):
        runbook = read(RUNBOOK)
        for token in (
            "`CONN_MAX_AGE`: 60",
            "`CONN_HEALTH_CHECKS`: `True`",
            "lock_timeout",
            "statement_timeout",
            "idle_in_transaction_session_timeout",
            "`SESSION_COOKIE_AGE` 1209600",
            "`CSRF_COOKIE_AGE` 31449600",
            "604800",
        ):
            with self.subTest(token=token):
                self.assertIn(token, runbook)

    def test_env_example_documents_the_timeout_values(self):
        example = read_env_templates()
        for token in (
            "DB_CONN_MAX_AGE=60",
            "lock_timeout",
            "statement_timeout",
            "idle_in_transaction_session_timeout",
            "1209600",
            "31449600",
        ):
            with self.subTest(token=token):
                self.assertIn(token, example)


class ComposeRuntimeEnvContractTests(SimpleTestCase):
    def setUp(self):
        self.environment = compose_backend_environment()

    def test_backend_service_declares_the_non_debug_guard_keys(self):
        # DJANGO_SECRET_KEY flows in via env_file; without these keys the boot refuses.
        for key in (
            "DJANGO_ENV",
            "CSRF_TRUSTED_ORIGINS",
            "DATABASE_URL",
            "TOTP_ENCRYPTION_KEY",
        ):
            with self.subTest(key=key):
                self.assertIn(key, self.environment)

    def test_environment_name_and_origins_come_from_the_deployment_env(self):
        for key in ("DJANGO_ENV", "CSRF_TRUSTED_ORIGINS"):
            with self.subTest(key=key):
                self.assertIn("${" + key, self.environment[key])
        self.assertRegex(
            self.environment["DJANGO_ENV"],
            r"\$\{DJANGO_ENV:-(staging|production)\}",
        )
        origins = self.environment["CSRF_TRUSTED_ORIGINS"]
        self.assertIn(":?set CSRF_TRUSTED_ORIGINS", origins)

    def test_the_compose_env_contract_boots_the_app_and_serves_health(self):
        with tempfile.TemporaryDirectory() as workdir:
            env = production_boot_env(workdir)
            migrated = manage("migrate", "--noinput", env=env)
            self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
            res = run_backend([sys.executable, "-c", RUNTIME_BOOT_SNIPPET], env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("WSGI WSGIHandler", res.stdout)
        self.assertIn("HEALTH 200", res.stdout)

    def test_the_compose_env_contract_refuses_a_boot_without_the_alerting_channels(
        self,
    ):
        with tempfile.TemporaryDirectory() as workdir:
            # Empty is "unset" for both the settings read and the recipient
            # parser, and keeps a developer's own SENTRY_DSN out of the boot.
            env = production_boot_env(workdir, SENTRY_DSN="", ALERT_RECIPIENTS="")
            refused = manage("migrate", "--noinput", env=env)
        output = refused.stdout + refused.stderr
        self.assertNotEqual(refused.returncode, 0, output)
        self.assertIn("SystemCheckError", output)
        self.assertIn("ops.E001", output)
        self.assertIn("ops.E002", output)


# Monitoring overlay contract: parsed as YAML/JSON, never by eye; allowlisted
# exceptions are documented here and in docker-compose.monitoring.yml.

MONITORING_COMPOSE = "docker-compose.monitoring.yml"

# cap_add allowlist: netdata needs SYS_PTRACE for host process accounting;
# cadvisor needs SYS_ADMIN to walk host cgroupfs. Nothing else gets caps.
CAP_ALLOWLIST = {
    "netdata": {"SYS_PTRACE"},
    "cadvisor": {"SYS_ADMIN"},
    # Kuma's stock entrypoint chowns /app/data then setpriv-drops: minimum
    # caps for it to start under cap_drop ALL (verified live).
    "uptime-kuma": {"CHOWN", "SETUID", "SETGID"},
}

EXPECTED_ALERTS = {
    "TargetDown",
    "NetdataUnreachable",
    "ProbeFailing",
    "SlowProbe",
    "ScrapeSlow",
    "HostMemoryLow",
    "HostMemoryPressure",
    "HostSwapPressure",
    "HostDiskHigh",
    "HostDiskCritical",
    "HostDiskFillForecast",
    "HostLoadHigh",
    "HostOOMKill",
    "PostgresDown",
    "PostgresConnectionsHigh",
    "PostgresLongTransaction",
    "PostgresDeadlocks",
    "PostgresCacheHitLow",
    "RedisDown",
    "RedisMemoryHigh",
    "RedisEvictions",
    "RedisHitRatioLow",
    "RedisLatencyHigh",
    "ContainerOOM",
    "ContainerMemoryLimitHits",
    "ContainerVanished",
    "MoneyRequestsShed",
    "DbConnectionsNearLimit",
    "MoneyRetryExhausted",
    "BacklogTooOld",
    "BreakerOpen",
    "RequestShedRate",
    "DbTimeoutRate",
    "VariantAggregateDrift",
    "LoadCollectStale",
    "DriftCollectStale",
}

# Alert name -> metric token its expr must use (all verified against the
# pinned exporter images, not copied from a blog post).
ALERT_METRICS = {
    "HostOOMKill": "node_vmstat_oom_kill",
    "ContainerOOM": "container_oom_events_total",
    "ContainerMemoryLimitHits": "container_memory_failcnt",
    "ContainerVanished": "container_last_seen",
    "HostDiskHigh": "node_filesystem_avail_bytes",
    "PostgresDown": "pg_up",
    "PostgresCacheHitLow": "pg_stat_database_blks_hit",
    "PostgresLongTransaction": "pg_stat_activity_max_tx_duration",
    "RedisMemoryHigh": "redis_memory_used_bytes",
    "RedisEvictions": "redis_evicted_keys_total",
    "RedisLatencyHigh": "redis_latency_percentiles_usec",
    "NetdataUnreachable": 'up{job="netdata"}',
    "MoneyRequestsShed": "cartwright_admission_shed_total",
    "DbConnectionsNearLimit": "cartwright_db_connections",
    "MoneyRetryExhausted": "cartwright_deadlock_retry_exhausted_total",
    "BacklogTooOld": "cartwright_backlog_oldest_age_seconds",
}


def monitoring_compose():
    return yaml.safe_load(read(MONITORING_COMPOSE))


def mem_mb(value):
    text = str(value).strip().lower()
    if text.endswith("m"):
        return float(text[:-1])
    if text.endswith("g"):
        return float(text[:-1]) * 1024
    return float(text) / (1024 * 1024)


def monitoring_alerts():
    doc = yaml.safe_load(read("monitoring/prometheus/alerts.yml"))
    rules = {}
    for group in doc["groups"]:
        for rule in group["rules"]:
            if "alert" in rule:
                rules[rule["alert"]] = rule
    return rules


# A tag precedes "@", so rsplit(":") would read the digest hex as the tag.
def parse_monitoring_image(image):
    name_tag, at, digest = image.partition("@")
    digest_value = None
    if at:
        if not digest.startswith("sha256:"):
            return None
        digest_value = digest.removeprefix("sha256:")
        if not re.fullmatch(r"[0-9a-f]{64}", digest_value):
            return None
    colon = name_tag.rfind(":", name_tag.rfind("/") + 1)
    if colon <= 0:
        return None
    name, tag = name_tag[:colon], name_tag[colon + 1 :]
    if not re.fullmatch(r"v?\d+\.\d+\.\d+", tag):
        return None
    return name, tag, digest_value


class MonitoringOverlayContractTests(SimpleTestCase):
    def setUp(self):
        self.doc = monitoring_compose()
        self.services = self.doc["services"]

    def test_every_service_has_memory_cpu_pid_caps_and_no_swap_blowup(self):
        core_mb = 0.0
        total_mb = 0.0
        for name, svc in self.services.items():
            with self.subTest(service=name):
                limits = svc["deploy"]["resources"]["limits"]
                self.assertTrue(limits.get("memory"), f"{name} memory limit")
                self.assertTrue(limits.get("cpus"), f"{name} cpu limit")
                pids = svc.get("pids_limit", limits.get("pids"))
                self.assertTrue(pids, f"{name} pids limit")
                self.assertEqual(
                    str(svc.get("memswap_limit")),
                    str(limits["memory"]),
                    f"{name} swap must be capped at its memory limit",
                )
                nofile = svc.get("ulimits", {}).get("nofile", {})
                self.assertTrue(nofile, f"{name} ulimits.nofile bound")
            total_mb += mem_mb(limits["memory"])
            if "core" in svc.get("profiles", []):
                core_mb += mem_mb(limits["memory"])
        # 4 GB host: the app stack is uncapped upstream, so monitoring is
        # capped at 1536 MB total (448 MB core), leaving >=2560 MB headroom.
        self.assertLessEqual(core_mb, 512)
        self.assertLessEqual(total_mb, 1536)

    def test_every_service_has_rotated_logs_restart_and_healthcheck(self):
        for name, svc in self.services.items():
            with self.subTest(service=name):
                opts = svc["logging"]["options"]
                self.assertEqual(svc["logging"]["driver"], "json-file")
                self.assertIn("max-size", opts)
                self.assertIn("max-file", opts)
                self.assertEqual(svc.get("restart"), "unless-stopped")
                self.assertTrue(
                    svc.get("healthcheck", {}).get("test"),
                    f"{name} needs a healthcheck",
                )

    def test_all_published_ports_are_loopback_only(self):
        for name, svc in self.services.items():
            for port in svc.get("ports", []) or []:
                with self.subTest(service=name, port=port):
                    self.assertTrue(
                        str(port).startswith("127.0.0.1:"),
                        f"{name} publishes {port} beyond loopback",
                    )

    def test_straitjacket_cap_drop_readonly_no_new_privileges(self):
        for name, svc in self.services.items():
            with self.subTest(service=name):
                self.assertIn("ALL", svc.get("cap_drop", []))
                self.assertEqual(
                    set(svc.get("cap_add", []) or []),
                    CAP_ALLOWLIST.get(name, set()),
                )
                self.assertFalse(svc.get("privileged"), f"{name} privileged")
                self.assertTrue(svc.get("read_only"), f"{name} read_only")
                self.assertIn("no-new-privileges:true", svc.get("security_opt", []))

    def test_every_image_is_an_explicit_version_pin_and_netdata_runs_as_itself(self):
        # netdata as root crash-loops on a fresh netdata-owned volume (verified
        # live as 201:201); floating tags must not pass.
        pins = {}
        for name, svc in self.services.items():
            with self.subTest(service=name):
                image = svc.get("image", "")
                pins[name] = parse_monitoring_image(image)
                self.assertIsNotNone(
                    pins[name],
                    f"{name} image {image!r} is not an explicit version pin "
                    "(name:vX.Y.Z[@sha256:<64 lowercase hex>])",
                )
        self.assertEqual(self.services["netdata"].get("user"), "201:201")
        # No docker.sock mount -- 201:201 cannot read the root:docker 0660
        # socket (Permission denied probe); cadvisor covers it.
        netdata_volumes = self.services["netdata"].get("volumes", [])
        self.assertFalse(
            any("docker.sock" in str(v) for v in netdata_volumes),
            "netdata must not mount docker.sock (inert as 201:201)",
        )
        readme = read("monitoring/README.md")
        self.assertNotIn("root-equivalent", readme)
        self.assertIn("Cadvisor covers container metrics", readme)
        self.assertIsNotNone(pins["netdata"])
        self.assertEqual(pins["netdata"][:2], ("netdata/netdata", "v2.13.0"))
        self.assertIsNotNone(pins["uptime-kuma"])
        self.assertEqual(pins["uptime-kuma"][:2], ("louislam/uptime-kuma", "1.23.17"))

    def test_monitoring_image_pin_rejects_tagless_floating_and_bad_digests(self):
        digest = "a" * 64
        for fixture in (
            "netdata/netdata:latest",
            "netdata/netdata:2",
            f"netdata/netdata@sha256:{digest}",
            f"netdata/netdata:v2.13.0@sha256:{'A' * 64}",
            "netdata/netdata:v2.13.0@sha256:short",
        ):
            with self.subTest(image=fixture):
                self.assertIsNone(parse_monitoring_image(fixture), fixture)
        self.assertEqual(
            parse_monitoring_image("netdata/netdata:v2.13.0"),
            ("netdata/netdata", "v2.13.0", None),
        )
        self.assertEqual(
            parse_monitoring_image(f"netdata/netdata:v2.13.0@sha256:{digest}"),
            ("netdata/netdata", "v2.13.0", digest),
        )

    def test_persistence_bounds_and_network_shape(self):
        raw = read(MONITORING_COMPOSE)
        self.assertIn("storage.tsdb.retention.time", raw)
        self.assertIn("storage.tsdb.retention.size", raw)
        conf = read("monitoring/netdata/netdata.conf")
        self.assertIn("memory mode = ram", conf)
        self.assertIn("page cache size", conf)
        self.assertTrue(self.doc["networks"]["monitoring"]["internal"])
        app = self.doc["networks"]["app"]
        self.assertTrue(app["external"])
        # App compose project is cartwright-store (docker-compose.yml name:),
        # so its default network is cartwright-store_default -- override only
        # for the UAT cartwright-net layout.
        self.assertIn("cartwright-store_default", app["name"])
        # Prometheus joins the app segment only to scrape the app's /metrics.
        self.assertEqual(
            self.services["prometheus"].get("networks"), ["monitoring", "app"]
        )
        self.assertFalse(self.services["prometheus"].get("ports"))

    def test_dashboard_port_opens_and_alerts_can_leave(self):
        networks = self.doc["networks"]
        for name, service in self.services.items():
            if service.get("ports"):
                with self.subTest(service=name):
                    self.assertTrue(
                        any(
                            not (networks[net] or {}).get("internal")
                            for net in service["networks"]
                        )
                    )
        members = {
            net: [n for n, s in self.services.items() if net in s["networks"]]
            for net in ("grafana-access", "alert-egress")
        }
        self.assertEqual(
            members,
            {"grafana-access": ["grafana"], "alert-egress": ["alertmanager"]},
        )
        self.assertEqual(
            networks["grafana-access"]["driver_opts"],
            {"com.docker.network.bridge.enable_ip_masquerade": "false"},
        )

    def test_the_metrics_listeners_are_reachable_only_inside_compose(self):
        for compose in ("docker-compose.yml", "compose.uat.yml"):
            services = yaml.safe_load(read(compose))["services"]
            for name in ("backend", "worker"):
                with self.subTest(compose=compose, service=name):
                    published = str(services.get(name, {}).get("ports", []))
                    self.assertNotIn(str(metrics_store.PORT), published)
        self.assertNotIn(
            str(metrics_store.PORT), read("backend/deploy/nginx/perfume-api.conf")
        )
        jobs = {
            job["job_name"]: job
            for job in yaml.safe_load(read("monitoring/prometheus/prometheus.yml"))[
                "scrape_configs"
            ]
        }
        for job, service in (("backend", "backend"), ("worker", "worker")):
            self.assertEqual(
                jobs[job]["static_configs"][0]["targets"],
                [f"{service}:{metrics_store.PORT}"],
            )
        self.assertNotIn(
            "--web.enable-lifecycle", self.services["prometheus"]["command"]
        )

    def test_grafana_datasource_uid_matches_dashboard_refs(self):
        ds = yaml.safe_load(
            read("monitoring/grafana/provisioning/datasources/prometheus.yml")
        )["datasources"][0]
        self.assertEqual(ds["uid"], "prometheus")
        dash = json.loads(
            read("monitoring/grafana/dashboards/cartwright-overview.json")
        )
        exprs = []
        for panel in dash["panels"]:
            self.assertEqual(
                panel["datasource"], {"type": "prometheus", "uid": "prometheus"}
            )
            for target in panel["targets"]:
                self.assertEqual(target["datasource"]["uid"], "prometheus")
                exprs.append(target["expr"])
        joined = "\n".join(exprs)
        for token in (
            "node_memory_numa_MemFree",
            "container_oom_events_total",
            "probe_success",
            "pg_stat_activity_count",
            "redis_memory_used_bytes",
        ):
            with self.subTest(metric=token):
                self.assertIn(token, joined)
        # node-exporter v1.8.2 meminfo_numa emits these names (verified live; no
        # MemAvailable, no _bytes suffix on numa_*); any other token fails here.
        numa_emitted = {
            "node_memory_numa_MemFree",
            "node_memory_numa_MemTotal",
            "node_memory_numa_MemUsed",
            "node_memory_numa_Active",
        }
        for token in re.findall(r"node_memory_numa_[A-Za-z0-9_]+", joined):
            with self.subTest(numa_metric=token):
                self.assertIn(token, numa_emitted)

    def test_alerts_parse_and_use_real_metrics(self):
        rules = monitoring_alerts()
        # Exact set, not subset -- deleting HostMemoryPressure or ScrapeSlow must
        # fail here, not pass silently.
        self.assertEqual(set(rules), EXPECTED_ALERTS)
        for alert, token in ALERT_METRICS.items():
            with self.subTest(alert=alert):
                self.assertIn(token, rules[alert]["expr"])
        # redis_exporter v1.67.0 emits quantile 50/99/99.9 (verified live).
        match = re.search(r'quantile="([^"]+)"', rules["RedisLatencyHigh"]["expr"])
        self.assertIsNotNone(match, "RedisLatencyHigh must pin a quantile label")
        self.assertIn(match.group(1), {"50", "99", "99.9"})
        # Kill alert must stay kill-only: failcnt is charge-hit pressure
        # (cgroup v1) / never-populated (v2), never a kill signal.
        self.assertNotIn("failcnt", rules["ContainerOOM"]["expr"])
        prom = read("monitoring/prometheus/prometheus.yml")
        self.assertIn("job_name: netdata", prom)
        self.assertIn("netdata:19999", prom)
        self.assertIn("format: [prometheus]", prom)
        self.assertIn("job_name: alertmanager", prom)
        # Delivery wiring is separate from the scrape job: without
        # alerting.alertmanagers, firing alerts reach nobody.
        self.assertIn("alertmanagers:", prom)
        self.assertIn('targets: ["alertmanager:9093"]', prom)

    def test_secrets_are_env_only(self):
        raw = read(MONITORING_COMPOSE)
        self.assertIn("GRAFANA_PASSWORD:?", raw)
        self.assertIn("ALERTMANAGER_WEBHOOK_URL", raw)
        example = read("monitoring/.env.example")
        for key in (
            "GRAFANA_PASSWORD=",
            "ALERTMANAGER_WEBHOOK_URL=",
            "POSTGRES_PASSWORD=",
        ):
            with self.subTest(key=key):
                line = next(ln for ln in example.splitlines() if ln.startswith(key))
                self.assertEqual(line, key, f"{key} must ship empty")

    def test_deploy_guard_is_textbook_hardened(self):
        guard = read("scripts/deploy_guard.sh")
        for token in (
            "set -euo pipefail",
            "flock -n",
            "trap ",
            "--dry-run",
            "@sha256:",
            "HEALTH_PROBES_REQUIRED",
            "COMPOSE_FILES",
            "--no-deps",
            "docker-compose.guard.yml",
            # Tag check on the final path component only: a registry port
            # (myreg:5000/app) must not read as an explicit tag.
            "local base=${1##*/}",
            "local tag=${base##*:}",
        ):
            with self.subTest(token=token):
                self.assertIn(token, guard)
        # `flock -n ... || true` would let a second deploy race the first, and a
        # streak that never resets would certify flaky health as sustained.
        self.assertIn("flock -n 200 || fail", guard)
        self.assertNotRegex(guard, r"flock[^\n]*\|\|\s*true")
        self.assertIn("streak=$((streak + 1))", guard)
        self.assertIn("streak=0", guard)
        override = read("docker-compose.guard.yml")
        self.assertEqual(
            override.count("${CARTWRIGHT_IMAGE:-cartwright-backend:latest}"), 3
        )

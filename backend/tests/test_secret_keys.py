"""Outside tests and local debugging the app starts only with a unique key."""

import base64
import os
import secrets
import subprocess
import sys
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from dotenv import dotenv_values

import config.settings as config_settings
from accounts.models import TOTPDevice

BACKEND_DIR = Path(__file__).resolve().parent.parent

# Every value this repository or its history has carried for the key.
PUBLISHED_KEYS = (
    "unsafe-development-key-change-me",
    "change-me-to-a-long-random-string",
    "collectstatic-build-only-not-a-real-secret",
    "label-transition-test-secret-key",
    "uat-fake-adapter-test-secret",
    "test-only-dummy-key",
    "dummy",
    "x" * 50,
)


def production_env(**overrides):
    return {
        "DJANGO_SECRET_KEY": secrets.token_hex(32),
        "DJANGO_ENV": "production",
        "DJANGO_DEBUG": "false",
        "DATABASE_URL": "sqlite:////tmp/never-created.sqlite3",
        "DJANGO_ALLOWED_HOSTS": "shop.example.test",
        "CSRF_TRUSTED_ORIGINS": "https://shop.example.test",
        "TOTP_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "CELERY_BROKER_URL": "memory://",
        **overrides,
    }


def debug_env(**overrides):
    return {"DJANGO_DEBUG": "true", "DJANGO_ENV": "local", **overrides}


def run(argv, env):
    inherited = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "SYSTEMROOT")
        if name in os.environ
    }
    # A neutral cwd, so no developer .env is discovered.
    return subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        cwd=tempfile.gettempdir(),
        env={**inherited, "PYTHONPATH": str(BACKEND_DIR), **env},
        timeout=45,
    )


def boot(env):
    return run(["-c", "import config.settings; print('BOOTED')"], env)


class SecretKeyBootTests(SimpleTestCase):
    def assert_refused(self, result, key, setting="DJANGO_SECRET_KEY"):
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn(setting, output)
        self.assertIn("openssl rand", output)
        if key.strip():
            self.assertNotIn(key, output)

    def test_published_values_are_refused(self):
        for key in PUBLISHED_KEYS:
            with self.subTest(key=key):
                self.assert_refused(boot(production_env(DJANGO_SECRET_KEY=key)), key)

    def test_missing_short_and_patterned_values_are_refused(self):
        short = secrets.token_hex(16)[:31]
        cases = {
            "blank": "",
            "spaces": " " * 40,
            "31 characters": short,
            "four distinct characters": "abcd" * 16,
            "startproject": "django-insecure-" + secrets.token_hex(32),
        }
        for name, key in cases.items():
            with self.subTest(name):
                self.assert_refused(boot(production_env(DJANGO_SECRET_KEY=key)), key)
        unset = production_env()
        del unset["DJANGO_SECRET_KEY"]
        self.assert_refused(boot(unset), "")

    def test_surrounding_space_does_not_count_toward_the_length(self):
        key = secrets.token_hex(16)[:31]
        self.assert_refused(boot(production_env(DJANGO_SECRET_KEY=f"  {key}  ")), key)

    def test_a_quoted_or_extended_placeholder_is_refused(self):
        placeholder = "change-me-to-a-long-random-string"
        for key in (f'"{placeholder}"', f"{placeholder}-2026"):
            with self.subTest(key=key):
                self.assert_refused(boot(production_env(DJANGO_SECRET_KEY=key)), key)

    def test_published_integration_secrets_are_refused(self):
        published = {
            "RAZORPAY_KEY_ID": "rzp_test_CI_DUMMY",
            "RAZORPAY_KEY_SECRET": "TESTINGONLYSECRET-DO-NOT-USE",
            "RAZORPAY_WEBHOOK_SECRET": "'TESTINGONLY-WEBHOOK-SECRET-DO-NOT-USE'",
            "SHIPROCKET_WEBHOOK_TOKEN": "whsec",
            "DELHIVERY_WEBHOOK_TOKEN": "whsec-dlh",
            "ACCOUNT_CHALLENGE_SECRET": "canary-secret-2",
        }
        for name, value in published.items():
            with self.subTest(name):
                result = boot(production_env(**{name: value}))
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn(f"{name} is an example", output)
                self.assertNotIn(value, output)

    def test_genuine_and_blank_integration_secrets_boot(self):
        for env in (
            {
                "RAZORPAY_KEY_ID": "rzp_test_Xk3mP9qLr2TvB7",
                "RAZORPAY_KEY_SECRET": secrets.token_hex(12),
                "RAZORPAY_WEBHOOK_SECRET": "whsec_" + secrets.token_hex(16),
                "SHIPROCKET_WEBHOOK_TOKEN": secrets.token_hex(16),
            },
            dict.fromkeys(
                (
                    "RAZORPAY_KEY_ID",
                    "RAZORPAY_KEY_SECRET",
                    "RAZORPAY_WEBHOOK_SECRET",
                    "SHIPROCKET_WEBHOOK_TOKEN",
                    "DELHIVERY_WEBHOOK_TOKEN",
                    "ACCOUNT_CHALLENGE_SECRET",
                ),
                "",
            ),
        ):
            with self.subTest(env=sorted(env)):
                result = boot(production_env(**env))
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_debug_in_production_is_refused_even_with_a_unique_key(self):
        result = boot(production_env(DJANGO_DEBUG="true"))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("DJANGO_DEBUG=true", result.stderr)

    def test_field_keys_need_five_distinct_bytes(self):
        def key(pattern):
            return base64.urlsafe_b64encode((pattern * 32)[:32]).decode("ascii")

        four = key(bytes([1, 2, 3, 4]))
        self.assert_refused(
            boot(production_env(TOTP_ENCRYPTION_KEY=four)),
            four,
            setting="TOTP_ENCRYPTION_KEY",
        )
        result = boot(production_env(TOTP_ENCRYPTION_KEY=key(bytes([1, 2, 3, 4, 5]))))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_unique_key_of_32_characters_boots(self):
        result = boot(production_env(DJANGO_SECRET_KEY=secrets.token_hex(16)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("BOOTED", result.stdout)

    def test_every_process_type_refuses_to_start(self):
        key = "change-me-to-a-long-random-string"
        processes = {
            "web": ["-m", "gunicorn", "config.wsgi:application", "-b", "127.0.0.1:0"],
            "worker": ["-m", "celery", "-A", "config", "worker", "--pool=solo"],
            "beat": ["-m", "celery", "-A", "config", "beat", "-s", os.devnull],
            "check": [str(BACKEND_DIR / "manage.py"), "check"],
            "migrate": [str(BACKEND_DIR / "manage.py"), "migrate", "--plan"],
            "collectstatic": [str(BACKEND_DIR / "manage.py"), "collectstatic"],
        }
        for name, argv in processes.items():
            with self.subTest(name):
                result = run(argv, production_env(DJANGO_SECRET_KEY=key))
                self.assert_refused(result, key)

    def test_only_a_declared_local_debug_boot_or_a_test_run_is_exempt(self):
        for env in ("local", "ci"):
            with self.subTest(env=env):
                result = boot(debug_env(DJANGO_ENV=env))
                self.assertEqual(result.returncode, 0, result.stderr)
        refused = {
            "environment unset": {"DJANGO_DEBUG": "true"},
            "debug unset": {"DJANGO_ENV": "local"},
            "production debug": debug_env(DJANGO_ENV="production"),
            "staging debug": debug_env(DJANGO_ENV="staging"),
            "public host": debug_env(DJANGO_ALLOWED_HOSTS="shop.example.test"),
            "wildcard host": debug_env(DJANGO_ALLOWED_HOSTS="localhost,*"),
        }
        for name, env in refused.items():
            with self.subTest(name):
                self.assert_refused(boot(env), "")
        test_run = run(
            [
                "-c",
                "import sys; sys.argv = ['manage.py', 'test']; import config.settings",
            ],
            production_env(DJANGO_SECRET_KEY=""),
        )
        self.assertEqual(test_run.returncode, 0, test_run.stderr)

    def test_a_later_argument_named_test_is_not_a_test_run(self):
        key = "change-me-to-a-long-random-string"
        result = run(
            [str(BACKEND_DIR / "manage.py"), "check", "--tag", "test"],
            production_env(DJANGO_SECRET_KEY=key),
        )
        self.assert_refused(result, key)

    def test_a_patterned_field_encryption_key_is_refused(self):
        for byte in (b"A", b"B", b"\0"):
            key = base64.urlsafe_b64encode(byte * 32).decode("ascii")
            with self.subTest(byte=byte):
                self.assert_refused(
                    boot(production_env(TOTP_ENCRYPTION_KEY=key)),
                    key,
                    setting="TOTP_ENCRYPTION_KEY",
                )

    def test_the_env_template_ships_the_key_blank(self):
        template = dotenv_values(BACKEND_DIR / ".env.example")
        self.assertEqual(template["DJANGO_SECRET_KEY"], "")


class UpgradeFromADerivedFieldKeyTests(TestCase):
    """An install that left TOTP_ENCRYPTION_KEY unset derived it from the key it
    now has to replace; rotating the rows first keeps staff signed up."""

    def test_rows_survive_a_new_secret_key_after_rotation(self):
        old_key = config_settings._derive_development_totp_key(
            "change-me-to-a-long-random-string"
        )
        new_key = Fernet.generate_key().decode("ascii")
        with override_settings(TOTP_ENCRYPTION_KEY=old_key):
            user = User.objects.create_user("staffer")
            TOTPDevice.objects.create(user=user, secret="JBSWY3DPEHPK3PXP")
        keys = {"TOTP_ROTATION_OLD_KEY": old_key, "TOTP_ROTATION_NEW_KEY": new_key}
        with (
            override_settings(
                SECRET_KEY=secrets.token_hex(32), TOTP_ENCRYPTION_KEY=new_key
            ),
            mock.patch.dict(os.environ, keys),
        ):
            call_command("rotate_totp_encryption_key", "--apply", stdout=StringIO())
            self.assertEqual(
                TOTPDevice.objects.get(user=user).secret, "JBSWY3DPEHPK3PXP"
            )

"""Which .env file a boot reads: config/.env, else backend/.env."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROBE = "import config.settings as s; print(s.LOW_STOCK_THRESHOLD)\n"


class DotenvLookupTests(SimpleTestCase):
    def boot(self, files):
        # A copy of the tree, so the test never writes a .env into the checkout.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backend"
            for package in ("config", "common"):
                shutil.copytree(
                    BACKEND_DIR / package,
                    root / package,
                    ignore=shutil.ignore_patterns("__pycache__", ".env"),
                )
            (Path(tmp) / "VERSION").write_text("0.0.0\n")
            for path, value in files.items():
                (root / path).write_text(f"LOW_STOCK_THRESHOLD={value}\n")
            # A script file: `python -c` would make dotenv search the cwd.
            (root / "probe.py").write_text(PROBE)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in {"LOW_STOCK_THRESHOLD", "PYTHON_DOTENV_DISABLED"}
            }
            env.update(DJANGO_DEBUG="true", DJANGO_ENV="local")
            result = subprocess.run(
                [sys.executable, str(root / "probe.py")],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_a_file_inside_the_settings_package_is_not_read(self):
        files = {".env": 11, "config/settings/.env": 77}
        self.assertEqual(self.boot(files), "11")

    def test_config_env_wins_over_backend_env(self):
        files = {".env": 11, "config/.env": 22}
        self.assertEqual(self.boot(files), "22")

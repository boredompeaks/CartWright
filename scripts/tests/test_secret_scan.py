"""The secret-scanning policy detects what this project handles.

Every value is built at run time so no scanner fires on this file. The tests
that run gitleaks need GITLEAKS_BIN; the required ``gitleaks`` job sets it.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import string
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import secret_scan_policy as policy

GITLEAKS = os.environ.get("GITLEAKS_BIN")
CONFIG = (ROOT / ".gitleaks.toml").read_text("utf-8")
ALNUM = string.ascii_letters + string.digits
DJANGO = string.ascii_lowercase + string.digits + "!@#$%^&*(-_=+)"
_random = random.Random(20261230)


def value(length: int, alphabet: str = ALNUM) -> str:
    return "".join(_random.choice(alphabet) for _ in range(length))


def project_samples() -> dict[str, str]:
    """One realistic line per kind of secret this project handles."""
    lines = {
        f"api key {marker}": f"Authorization: Bearer {marker}{value(43)}"
        for marker in ("cwk_", "cw_live_", "cw_test_")
    }
    for mode in ("live", "test"):
        lines[f"razorpay {mode} key id"] = f'key_id: "rzp_{mode}_{value(14)}"'
    for name, length in {
        "RAZORPAY_KEY_SECRET": 24,
        "RAZORPAY_WEBHOOK_SECRET": 32,
        "EMAIL_HOST_PASSWORD": 16,
        "POSTGRES_PASSWORD": 24,
        "SHIPROCKET_PASSWORD": 14,
        "SHIPROCKET_WEBHOOK_TOKEN": 32,
        "DELHIVERY_TOKEN": 40,
        "DELHIVERY_WEBHOOK_TOKEN": 32,
        "ACCOUNT_CHALLENGE_SECRET": 48,
        "TOTP_ENCRYPTION_KEY": 43,
        "AWS_SECRET_ACCESS_KEY": 40,
    }.items():
        lines[name] = f"{name}={value(length)}"
    lines["django key in .env"] = f"DJANGO_SECRET_KEY={value(50, DJANGO)}"
    lines["django key in code"] = f"SECRET_KEY = 'django-insecure-{value(50, DJANGO)}'"
    lines["smtp password, punctuation"] = (
        f"EMAIL_HOST_PASSWORD='{value(6)}!{value(5)}#{value(5)}'"
    )
    for scheme, port in (("postgres", 5432), ("postgresql", 5432), ("redis", 6379)):
        lines[f"{scheme} url"] = f"{scheme}://shop:{value(20)}@db.internal:{port}/store"
    lines["resend key"] = f"send it with re_{value(8)}_{value(24)} today"
    lines["aws access key id"] = f"AWS_ACCESS_KEY_ID=AKIA{value(16, 'ABCDEFGH234567')}"
    return lines


def scan_lines(lines: list[str], suffix: str = ".txt") -> set[int]:
    """Indexes of the lines gitleaks reports under the repository policy."""
    with tempfile.TemporaryDirectory() as tmp:
        for index, line in enumerate(lines):
            Path(tmp, f"{index}{suffix}").write_text(line + "\n", "utf-8")
        report = Path(tmp, "report.json")
        subprocess.run(
            [GITLEAKS, "dir", tmp, "-c", str(ROOT / ".gitleaks.toml")]
            + ["-i", os.devnull, "--report-path", str(report), "--exit-code=0"],
            check=True,
            capture_output=True,
        )
        return {int(Path(f["File"]).stem) for f in json.loads(report.read_text())}


def run_block(step: str) -> str:
    """The shell of one step in secret-scan.yml."""
    flow = (ROOT / ".github/workflows/secret-scan.yml").read_text("utf-8")
    body = flow.split(f"- name: {step}\n", 1)[1].split("run: |\n", 1)[1]
    return textwrap.dedent(body.split("\n      - ", 1)[0])


def executable(path: Path, script: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{script}\n", "utf-8")
    path.chmod(0o755)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_step(self, step: str, **env: str) -> subprocess.CompletedProcess[str]:
        env = os.environ | {"PATH": f"{self.tmp}/bin:{os.environ['PATH']}"} | env
        return subprocess.run(
            ["bash", "-c", run_block(step)],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_a_download_that_fails_its_checksum_is_not_installed(self):
        executable(self.tmp / "gitleaks", "exit 0")
        with tarfile.open(self.tmp / "release.tar.gz", "w:gz") as archive:
            archive.add(self.tmp / "gitleaks", "gitleaks")
        executable(
            self.tmp / "bin/curl",
            f'while [ "$1" != -o ]; do shift; done; cp {self.tmp}/release.tar.gz "$2"',
        )
        digest = hashlib.sha256((self.tmp / "release.tar.gz").read_bytes())
        for expected, ok in ((digest.hexdigest(), True), ("0" * 64, False)):
            with self.subTest(ok=ok):
                exported = self.tmp / f"env-{ok}"
                result = self.run_step(
                    "Install gitleaks (checksum verified)",
                    GITLEAKS_VERSION="0",
                    GITLEAKS_SHA256=expected,
                    RUNNER_TEMP=str(self.tmp),
                    GITHUB_ENV=str(exported),
                )
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                self.assertEqual(exported.exists(), ok)

    def test_pushes_and_pull_requests_scan_their_range(self):
        executable(self.tmp / "scripts/secret-scan.sh", "")
        (self.tmp / "scripts/secret-scan.sh").write_text('echo "$@"\n', "utf-8")
        for event, expected in (
            ("push", "range b h"),
            ("pull_request", "range b h"),
            ("schedule", "all"),
            ("workflow_dispatch", "all"),
        ):
            with self.subTest(event):
                result = self.run_step(
                    "gitleaks", GITHUB_EVENT_NAME=event, BASE_SHA="b", HEAD_SHA="h"
                )
                self.assertEqual(result.stdout.strip(), expected, result.stderr)
        flow = (ROOT / ".github/workflows/secret-scan.yml").read_text("utf-8")
        self.assertIn("github.event.pull_request.base.sha || github.event.before", flow)
        self.assertIn("github.event.pull_request.head.sha || github.sha", flow)


class PolicyFileTests(unittest.TestCase):
    def test_gitguardian_mirrors_the_gitleaks_allowlist(self):
        self.assertEqual(
            (ROOT / ".gitguardian.yaml").read_text("utf-8"),
            policy.render(CONFIG),
            "run: python scripts/secret_scan_policy.py",
        )
        # ggshield reads .gitguardian.yml first and would ignore the mirror.
        self.assertFalse((ROOT / ".gitguardian.yml").exists())

    def test_a_loose_allowlist_entry_is_refused(self):
        for entry in ("abc", "^abc", r"\babc\b", "^ab.c$", "^(a|b)$", r"^ab\d$"):
            with self.subTest(entry), self.assertRaises(ValueError):
                policy.literal(entry)
        self.assertEqual(policy.literal(r"^a\$b\.c$"), "a$b.c")
        with self.assertRaises(ValueError):
            policy.dummies(
                '[[allowlists]]\ndescription = "d"\nregexes = []\npaths = ["x"]'
            )

    def test_a_scoped_dummy_is_bound_to_exact_values_and_files(self):
        for rule in tomllib.loads(CONFIG)["rules"]:
            for allowlist in rule.get("allowlists", []):
                if "paths" not in allowlist:
                    continue
                if allowlist["description"] == "Code expressions, not literal values":
                    self.assertEqual(
                        allowlist["paths"], [r"\.(?:py|pyi|js|jsx|ts|tsx|md)$"]
                    )
                    continue
                with self.subTest(allowlist["regexes"]):
                    self.assertEqual(allowlist["condition"], "AND")
                    for entry in allowlist["paths"] + allowlist["regexes"]:
                        policy.literal(entry)

    def test_pre_commit_and_ci_run_the_same_gitleaks(self):
        hook = (ROOT / ".pre-commit-config.yaml").read_text("utf-8")
        flow = (ROOT / ".github/workflows/secret-scan.yml").read_text("utf-8")
        (local,) = re.findall(
            r"gitleaks/gitleaks\n\s+rev: [0-9a-f]{40} # v(\S+)", hook
        )
        (ci,) = re.findall(r'GITLEAKS_VERSION: "(\S+)"', flow)
        self.assertEqual(local, ci)
        (args,) = re.findall(r"- id: gitleaks\n\s+args: \[(.*)\]", hook)
        self.assertIn("--ignore-gitleaks-allow", args)

    def test_the_secret_name_rules_cover_the_same_names(self):
        names = [
            re.findall(r"\(\?:DJANGO_SECRET_KEY\|[A-Z_|]+\)", rule["regex"])
            for rule in tomllib.loads(CONFIG)["rules"]
            if rule["id"].startswith("cartwright-") and "DJANGO" in rule["regex"]
        ]
        self.assertEqual(len(names), 3)
        self.assertEqual(names, [names[0]] * 3)


@unittest.skipUnless(GITLEAKS, "GITLEAKS_BIN is not set")
class DetectionTests(unittest.TestCase):
    def assert_all_reported(self, cases: dict[str, str]) -> None:
        found = scan_lines(list(cases.values()))
        missed = [name for i, name in enumerate(cases) if i not in found]
        self.assertEqual(missed, [])

    def test_every_kind_of_project_credential_is_reported(self):
        self.assert_all_reported(project_samples())

    def test_documented_dummies_are_not_reported(self):
        lines = [
            line
            for _, dummy in policy.dummies(CONFIG)
            for line in (f'api_key = "{dummy}"', f'DJANGO_SECRET_KEY="{dummy}"')
        ]
        self.assertEqual([lines[i] for i in scan_lines(lines)], [])

    def test_a_secret_that_only_contains_a_dummy_is_reported(self):
        self.assert_all_reported(
            {
                dummy: f"RAZORPAY_KEY_SECRET={dummy}-{value(20)}"
                for dummy in ("ci-dummy-secret", "Ev1l-Passphrase-9", "gate0-second-2")
            }
        )

    def test_a_literal_default_is_reported(self):
        pw, key = value(20), value(50)
        # Names are variables so these lines are not findings themselves.
        pg, django = "POSTGRES_PASSWORD", "DJANGO_SECRET_KEY"
        self.assert_all_reported(
            {
                "compose default": f"{pg}: ${{{pg}:-{pw}}}",
                "shell default": f'export {django}="${{{django}:-{key}}}"',
                "unset-only default": f"{pg}: ${{{pg}-{pw}}}",
                "assigning default": f': "${{{django}:={key}}}"',
                "nested default": f"{pg}=${{A:-${{B:-{pw}}}}}",
                "text after a reference": f"{pg}=${{A}}{pw}",
                "url default": "postgres://shop:" + f"${{PW:-{pw}}}@db/x",
                "url, default user": f"postgres://${{U:-shop}}:{pw}@db/x",
            }
        )
        for suffix in (".yml", ".env"):
            flow = f"environment: {{POSTGRES_PASSWORD: {pw}}}"
            self.assertEqual(scan_lines([flow], suffix), {0}, suffix)

    def test_django_and_container_formats_are_reported(self):
        cases = {
            "environ item": f'os.environ["DJANGO_SECRET_KEY"] = "{value(50)}"',
            "environ default": f'os.environ.get("DJANGO_SECRET_KEY", "{value(50)}")',
            "getenv default": f"os.getenv('POSTGRES_PASSWORD', '{value(20)}')",
            "setdefault": f'os.environ.setdefault("SECRET_KEY", "{value(50)}")',
            "keyword default": f'env("EMAIL_HOST_PASSWORD", default="{value(16)}")',
            "annotated": f'SECRET_KEY: str = "{value(50)}"',
            "Dockerfile ENV": f"ENV DJANGO_SECRET_KEY {value(50)}",
        }
        for scheme in ("postgresql+psycopg", "smtp+tls"):
            cases[scheme] = f"{scheme}://shop:{value(20)}@db.internal/x"
        self.assert_all_reported(cases)

    def test_references_without_a_literal_are_not_reported(self):
        # Built from variables: written out, another scanner reads them as passwords.
        pg, other = "POSTGRES_PASSWORD", "PGPASSWORD"
        refs = [
            f"${pg}",
            f"${{{pg}}}",
            f"${{{pg}:?set it in .env}}",
            f"${{{pg}?required}}",
            f"${{{pg}:?required}}",
            f"${{{pg}:-}}",
            f"${{{pg}:-${{{other}}}}}",
            f"${{{pg}:-${{{other}:?set {other}}}}}",
            f"${{{{ secrets.{pg} }}}}",
        ]
        lines = [
            line
            for ref in refs
            for line in (
                f"POSTGRES_PASSWORD: {ref}",
                f'export POSTGRES_PASSWORD="{ref}"',
                f"DATABASE_URL=postgres://shop:{ref}@db:5432/store",
                f"ENV POSTGRES_PASSWORD {ref}" if " " not in ref else "",
            )
        ]
        self.assertEqual([lines[i] for i in scan_lines(lines, ".yml")], [])

    def test_placeholders_are_not_reported(self):
        lines = [
            "DJANGO_SECRET_KEY=",
            "DJANGO_SECRET_KEY=$(openssl rand -hex 32)",
            "DJANGO_SECRET_KEY=\"$(python -c 'print(token_hex(32))')\"",
            "DATABASE_URL=postgres://user:password@localhost:5432/store",
            "CACHE=redis://:secret@cache:6379/0",
            "DATABASE_URL=postgres://user:pass@db/x",
            "DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST/x",
            "BROKER=amqp://guest:guest@mq:5672//",
            'url = f"smtp+tls://{user}:{quote(pw)}@mail"',
            'SECRET_KEY = "required in production"',
            "RAZORPAY_KEY_ID: rzp_test_CI_DUMMY",
        ]
        self.assertEqual([lines[i] for i in scan_lines(lines)], [])

    def test_code_references_in_source_files_are_not_reported(self):
        lines = [
            'SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")',
            'SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")',
            "EMAIL_HOST_PASSWORD=self.password,",
            "url = f'redis://:{password}@cache:6379/0'",
            'line = f"EMAIL_HOST_PASSWORD={value(16)}"',
            """line = f'env("SECRET_KEY", "{value(50)}")'""",
            'extra = {"SECRET_KEY": secret_key}',
        ]
        self.assertEqual([lines[i] for i in scan_lines(lines, ".py")], [])


@unittest.skipUnless(GITLEAKS, "GITLEAKS_BIN is not set")
class HistoryScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith("GIT_")
        } | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.invalid")
        self.base = self.commit(".gitleaks.toml", CONFIG)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text, "utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def plant(self, name: str = "app.env", suffix: str = "") -> str:
        planted = value(24)
        self.commit(name, f"RAZORPAY_KEY_SECRET={planted}{suffix}\n")
        return planted

    def scan(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "scripts/secret-scan.sh"), *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_leak(self, result, planted: str) -> None:
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn(planted, result.stdout + result.stderr)

    def test_a_secret_removed_by_a_later_commit_is_still_reported(self):
        planted = self.plant()
        head = self.commit("app.env", "RAZORPAY_KEY_SECRET=\n")
        result = self.scan("range", self.base, head)
        self.assert_leak(result, planted)
        self.assertIn(":app.env:cartwright-env-secret:1", result.stdout)
        self.assertEqual(self.scan("range", head, head).returncode, 0)

    def test_a_secret_on_a_merged_side_branch_is_reported(self):
        self.git("switch", "-qc", "side")
        planted = self.plant()
        self.git("switch", "-q", "main")
        self.commit("other", "x\n")
        self.git("merge", "-q", "--no-ff", "--no-edit", "side")
        self.assert_leak(self.scan("range", self.base, "HEAD"), planted)

    def test_a_secret_added_while_resolving_a_merge_is_reported(self):
        self.git("switch", "-qc", "side")
        self.commit("app.env", "side\n")
        self.git("switch", "-q", "main")
        before = self.commit("app.env", "main\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "side")
        planted = self.plant()
        self.assert_leak(self.scan("range", before, "HEAD"), planted)

    def test_attributes_and_inline_comments_cannot_hide_a_secret(self):
        self.commit(".gitattributes", "*.env binary\n")
        planted = self.plant(suffix="  # gitleaks:allow")
        self.assert_leak(self.scan("range", self.base, "HEAD"), planted)

    def test_an_unknown_base_scans_the_whole_history(self):
        planted = self.plant()
        self.commit("later", "x\n")
        for base in ("0" * 40, "f" * 40):
            with self.subTest(base[0]):
                self.assert_leak(self.scan("range", base, "HEAD"), planted)

    def test_a_common_word_is_allowed_only_where_a_test_uses_it(self):
        word = "hunter" + "2"
        line = f"redis://:{word}@cache:6379/0\n"
        (self.repo / "backend/tests").mkdir(parents=True)
        self.commit("backend/tests/test_celery_scheduling.py", line)
        self.assertEqual(self.scan("all").returncode, 0)
        self.commit("settings.env", line)
        result = self.scan("all")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn(":settings.env:credential-in-url:1", result.stdout)

    def test_the_full_scan_covers_other_branches(self):
        self.git("switch", "-qc", "side")
        planted = self.plant()
        self.git("switch", "-q", "main")
        self.assert_leak(self.scan("all"), planted)

    def test_git_dying_without_a_message_fails(self):
        real = subprocess.check_output(["sh", "-c", "command -v git"], text=True)
        for death in ("kill -9 $$", "exit 1"):
            with self.subTest(death):
                executable(
                    self.repo / "fake/git",
                    f'case " $* " in *" log "*) {death} ;; esac\n'
                    f'exec {real.strip()} "$@"',
                )
                path = self.env["PATH"]
                self.env["PATH"] = f"{self.repo}/fake:{path}"
                result = self.scan("range", self.base, "HEAD")
                self.env["PATH"] = path
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_a_range_with_nothing_to_scan_passes(self):
        self.commit("app.env", "x\n")
        self.git("rm", "-q", "app.env")
        self.git("commit", "-q", "-m", "delete")
        self.assertEqual(self.scan("range", "HEAD~1", "HEAD").returncode, 0)

    def test_a_scanner_error_fails(self):
        self.assertEqual(self.scan("range", self.base, "nope").returncode, 1)
        # A broken ref: git errors inside gitleaks, which itself exits 0.
        (self.repo / ".git/refs/heads/broken").write_text("1" * 40 + "\n")
        self.assertEqual(self.scan("all").returncode, 1)


if __name__ == "__main__":
    unittest.main()

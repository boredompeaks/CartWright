"""Unit tests for scripts/pr_release_level.py (RV2).

Hand-literal cases: each body, path list and label set is written out in
full, so a change to the checker's own tables cannot make a test agree with
the change it is supposed to catch. The pure core is imported directly; the
CLI is exercised through a throwaway git repository, because the changed
paths it reads are a git fact, not a function argument.

Run from the repo root with
``python -m unittest discover -s scripts -p "test_*.py"``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pr_release_level import (  # noqa: E402
    MAJOR_LABEL,
    evaluate,
    parse_level,
    path_floor,
    required_floor,
)

SCRIPT = Path(__file__).resolve().parent.parent / "pr_release_level.py"


class ParseLevelTests(unittest.TestCase):
    def test_each_level_is_read(self):
        for level in ("none", "patch", "minor", "major"):
            with self.subTest(level=level):
                got, error = parse_level(f"Summary\n\nRelease-Level: {level}\n")
                self.assertEqual((got, error), (level, None))

    def test_missing_line(self):
        got, error = parse_level("Summary only, no footer.\n")
        self.assertIsNone(got)
        self.assertIn("missing `Release-Level:`", error)

    def test_empty_line(self):
        got, error = parse_level("Release-Level:\n")
        self.assertIsNone(got)
        self.assertIn("empty `Release-Level:`", error)

    def test_invalid_value(self):
        got, error = parse_level("Release-Level: huge\n")
        self.assertIsNone(got)
        self.assertIn("invalid `Release-Level: huge`", error)

    def test_value_with_prose_is_invalid(self):
        got, error = parse_level("Release-Level: patch because tests\n")
        self.assertIsNone(got)
        self.assertIn("invalid", error)

    def test_conflicting_lines(self):
        got, error = parse_level("Release-Level: patch\n\nRelease-Level: major\n")
        self.assertIsNone(got)
        self.assertIn("conflicting", error)
        self.assertIn("major", error)
        self.assertIn("patch", error)

    def test_repeated_same_value_is_accepted(self):
        got, error = parse_level("Release-Level: minor\nRelease-Level: minor\n")
        self.assertEqual((got, error), ("minor", None))

    def test_case_insensitive_key_and_value(self):
        got, error = parse_level("release-level: PATCH\n")
        self.assertEqual((got, error), ("patch", None))

    def test_crlf_body_is_accepted(self):
        # A PR body authored on Windows ends every line with CRLF. Without
        # normalization the value parses as "patch\r" and is rejected.
        for body, expected in (
            ("Summary\r\n\r\nRelease-Level: patch\r\n", "patch"),
            ("Release-Level: minor\r", "minor"),
        ):
            with self.subTest(body=body):
                got, error = parse_level(body)
                self.assertEqual((got, error), (expected, None))

    def test_crlf_commented_example_is_ignored(self):
        body = "<!--\r\nRelease-Level: major\r\n-->\r\nRelease-Level: none\r\n"
        got, error = parse_level(body)
        self.assertEqual((got, error), ("none", None))

    def test_commented_template_example_is_ignored(self):
        body = "<!-- Release-Level: major -->\nRelease-Level: none\n"
        got, error = parse_level(body)
        self.assertEqual((got, error), ("none", None))

    def test_multiline_commented_example_is_ignored(self):
        body = "<!--\nRelease-Level: patch\n-->\nRelease-Level: none\n"
        got, error = parse_level(body)
        self.assertEqual((got, error), ("none", None))

    def test_trailing_comment_after_value_is_ignored(self):
        got, error = parse_level("Release-Level: minor <!-- chosen by author -->\n")
        self.assertEqual((got, error), ("minor", None))

    def test_only_a_commented_example_is_missing(self):
        got, error = parse_level("<!-- Release-Level: patch -->\n")
        self.assertIsNone(got)
        self.assertIn("missing", error)


class PathFloorTests(unittest.TestCase):
    def test_literal_paths(self):
        cases = {
            # backend code ships behavior
            "backend/orders/views/checkout.py": "patch",
            "backend/config/settings.py": "patch",
            # backend tests and docs do not
            "backend/tests/test_version_sync.py": "none",
            "backend/tests_payment_verify_trust.py": "none",
            "backend/orders/tests.py": "none",
            "backend/orders/test.py": "none",
            "backend/orders/tests_shiprocket.py": "none",
            "backend/docs/changes.md": "none",
            "backend/docs/openapi.yaml": "none",
            "backend/orders/README.md": "none",
            # cli ships
            "cli/pyproject.toml": "patch",
            "cli/cartwright/__init__.py": "patch",
            # only frontend sources ship; manifests are tooling
            "frontend/src/app/page.tsx": "patch",
            "frontend/package.json": "none",
            "frontend/package-lock.json": "none",
            # release pipeline scripts ship release behavior; other scripts do not
            "scripts/release.sh": "patch",
            "scripts/release_notes.py": "patch",
            "scripts/pr_release_level.py": "none",
            "scripts/tests/test_pr_release_level.py": "none",
            # docs, CI, templates
            "RELEASING.md": "none",
            "CONTRIBUTING.md": "none",
            "README.md": "none",
            ".github/workflows/release-level.yml": "none",
            ".github/PULL_REQUEST_TEMPLATE.md": "none",
            ".github/workflows/release.yml": "none",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(path_floor(path), expected)

    def test_required_floor_is_the_maximum(self):
        self.assertEqual(required_floor([]), "none")
        self.assertEqual(
            required_floor(["RELEASING.md", "backend/tests/test_x.py"]), "none"
        )
        self.assertEqual(
            required_floor(["RELEASING.md", "backend/orders/views.py"]), "patch"
        )


class EvaluateTests(unittest.TestCase):
    def test_docs_test_ci_only_may_be_none(self):
        paths = [
            "RELEASING.md",
            "backend/tests/test_x.py",
            ".github/workflows/backend-tests.yml",
        ]
        self.assertEqual(evaluate("Release-Level: none", paths), [])

    def test_backend_code_may_not_be_none(self):
        errors = evaluate("Release-Level: none", ["backend/orders/views.py"])
        self.assertEqual(len(errors), 1)
        self.assertIn("below the path floor `patch`", errors[0])
        self.assertIn("backend/orders/views.py", errors[0])

    def test_backend_code_passes_at_the_floor(self):
        self.assertEqual(
            evaluate("Release-Level: patch", ["backend/orders/views.py"]), []
        )

    def test_cli_may_not_be_none(self):
        errors = evaluate("Release-Level: none", ["cli/cartwright/cli.py"])
        self.assertEqual(len(errors), 1)
        self.assertIn("below the path floor `patch`", errors[0])

    def test_frontend_src_may_not_be_none(self):
        errors = evaluate("Release-Level: none", ["frontend/src/app/page.tsx"])
        self.assertEqual(len(errors), 1)
        self.assertIn("below the path floor `patch`", errors[0])

    def test_release_script_may_not_be_none(self):
        errors = evaluate("Release-Level: none", ["scripts/release.sh"])
        self.assertEqual(len(errors), 1)
        self.assertIn("below the path floor `patch`", errors[0])

    def test_level_above_the_floor_is_allowed(self):
        self.assertEqual(
            evaluate("Release-Level: minor", ["backend/orders/views.py"]), []
        )

    def test_major_without_label_fails(self):
        errors = evaluate("Release-Level: major", ["backend/orders/views.py"])
        self.assertEqual(len(errors), 1)
        self.assertIn(MAJOR_LABEL, errors[0])

    def test_major_with_label_passes(self):
        labels = ["bug", MAJOR_LABEL]
        self.assertEqual(
            evaluate("Release-Level: major", ["backend/orders/views.py"], labels), []
        )

    def test_major_label_needed_even_for_docs_only(self):
        errors = evaluate("Release-Level: major", ["RELEASING.md"])
        self.assertEqual(len(errors), 1)
        self.assertIn(MAJOR_LABEL, errors[0])

    def test_missing_level_is_the_only_error_reported(self):
        errors = evaluate("no footer", ["backend/orders/views.py"])
        self.assertEqual(len(errors), 1)
        self.assertIn("missing `Release-Level:`", errors[0])

    def test_floor_and_label_errors_are_both_reported(self):
        errors = evaluate("Release-Level: major", ["backend/orders/views.py"])
        self.assertEqual(len(errors), 1)  # floor is patch; major clears it
        errors = evaluate("Release-Level: none", ["backend/orders/views.py"], [])
        self.assertEqual(len(errors), 1)


RENOVATE_CONFIG = Path(__file__).resolve().parents[2] / "renovate.json"


class RenovateFooterTests(unittest.TestCase):
    def load_config(self):
        return json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8"))

    def test_default_footer_satisfies_backend_frontend_and_compose_paths(self):
        footer = self.load_config()["prFooter"]
        for path in (
            "backend/requirements.lock",
            "frontend/package-lock.json",
            "backend/Dockerfile.test",
            "docker-compose.yml",
        ):
            with self.subTest(path=path):
                self.assertEqual(evaluate(footer, [path]), [])

    def test_github_actions_footer_satisfies_workflow_path(self):
        rules = self.load_config()["packageRules"]
        rule = next(r for r in rules if "github-actions" in r.get("matchManagers", []))
        self.assertEqual(
            evaluate(rule["prFooter"], [".github/workflows/backend-tests.yml"]), []
        )

    def test_major_rule_is_last_and_its_footer_has_no_release_level(self):
        rules = self.load_config()["packageRules"]
        major_rule = rules[-1]
        self.assertEqual(major_rule.get("matchUpdateTypes"), ["major"])
        errors = evaluate(major_rule["prFooter"], ["backend/orders/views.py"])
        self.assertEqual(len(errors), 1)
        self.assertIn("missing `Release-Level:`", errors[0])

    def test_every_other_pr_footer_parses_to_one_valid_level(self):
        def collect_footers(value):
            if isinstance(value, dict):
                footers = [value["prFooter"]] if "prFooter" in value else []
                for child in value.values():
                    footers.extend(collect_footers(child))
                return footers
            if isinstance(value, list):
                footers = []
                for child in value:
                    footers.extend(collect_footers(child))
                return footers
            return []

        config = self.load_config()
        major_footer = config["packageRules"][-1]["prFooter"]
        footers = [
            footer
            for footer in collect_footers(config)
            if footer != major_footer
        ]
        self.assertGreaterEqual(len(footers), 2)
        for footer in footers:
            with self.subTest(footer=footer):
                level, error = parse_level(footer)
                self.assertIsNone(error)
                self.assertIn(level, ("none", "patch", "minor", "major"))


class CommandTests(unittest.TestCase):
    """The CLI against a real two-commit repository."""

    def setUp(self):
        registry = tempfile.TemporaryDirectory()
        self.addCleanup(registry.cleanup)
        self.repo = Path(registry.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        # Pin the quoting default: a machine with core.quotePath=false would
        # otherwise hide the C-quoting the -z regression test exists to catch.
        self.git("config", "core.quotePath", "true")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, text=True, capture_output=True, check=True
        ).stdout

    def commit(self, relative: str) -> None:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
        self.git("add", relative)
        self.git("commit", "-qm", f"add {relative}")

    def run_check(self, body: str | None = None, labels: str = "", base: str = ""):
        command = [
            sys.executable,
            str(SCRIPT),
            "check",
            "--base",
            base or self.base,
        ]
        if body is not None:
            command += ["--body", body]
        if labels:
            command += ["--labels", labels]
        return subprocess.run(
            command, cwd=self.repo, check=False, text=True, capture_output=True
        )

    def test_docs_only_none_passes(self):
        self.commit("notes.md")
        result = self.run_check("Release-Level: none")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("release-level: OK: none", result.stdout)

    def test_backend_code_none_fails_then_patch_passes(self):
        self.commit("backend/orders/views.py")
        failed = self.run_check("Release-Level: none")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("below the path floor `patch`", failed.stderr)
        passed = self.run_check("Release-Level: patch")
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_missing_level_fails(self):
        self.commit("backend/orders/views.py")
        result = self.run_check("no footer at all")
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing `Release-Level:`", result.stderr)

    def test_major_without_label_fails_then_label_passes(self):
        self.commit("backend/orders/views.py")
        failed = self.run_check("Release-Level: major")
        self.assertEqual(failed.returncode, 1)
        self.assertIn(MAJOR_LABEL, failed.stderr)
        passed = self.run_check("Release-Level: major", labels=f"bug,{MAJOR_LABEL}")
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_base_side_commits_do_not_set_the_floor(self):
        # main advanced after the PR branched: a two-dot diff would count the
        # base-side backend commit (as a deletion) and reject `none` for a
        # docs-only PR. The PR's own diff is the three-dot one.
        self.commit("backend/orders/views.py")
        advanced_base = self.git("rev-parse", "HEAD").strip()
        self.git("checkout", "-q", "-b", "pr", self.base)
        self.commit("notes.md")
        result = self.run_check("Release-Level: none", base=advanced_base)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_deleted_backend_path_still_counts(self):
        self.commit("backend/orders/views.py")
        added = self.git("rev-parse", "HEAD").strip()
        self.git("rm", "-q", "backend/orders/views.py")
        self.git("commit", "-qm", "delete backend file")
        result = self.run_check("Release-Level: none", base=added)
        self.assertEqual(result.returncode, 1)
        self.assertIn("backend/orders/views.py", result.stderr)

    def test_rename_out_of_backend_counts_both_sides(self):
        self.commit("backend/orders/views.py")
        added = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "backend/orders/views.py", "docs-views.md")
        self.git("commit", "-qm", "move to docs")
        result = self.run_check("Release-Level: none", base=added)
        self.assertEqual(result.returncode, 1)
        self.assertIn("backend/orders/views.py", result.stderr)

    def test_non_ascii_path_under_shipped_prefix_still_counts(self):
        # Without `-z`, git C-quotes this path and the leading quote hides
        # `frontend/src/` from the floor.
        self.commit("frontend/src/app/caf\u00e9/page.tsx")
        result = self.run_check("Release-Level: none")
        self.assertEqual(result.returncode, 1)
        self.assertIn("below the path floor `patch`", result.stderr)
        self.assertIn("caf\u00e9", result.stderr)

    def test_body_file_is_read(self):
        self.commit("backend/orders/views.py")
        body_file = self.repo / "pr-body.md"
        body_file.write_text("Summary\n\nRelease-Level: patch\n", encoding="utf-8")
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "check",
                "--base",
                self.base,
                "--body-file",
                str(body_file),
            ],
            cwd=self.repo,
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unreadable_body_file_is_environment_failure(self):
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "check",
                "--base",
                self.base,
                "--body-file",
                str(self.repo / "absent.md"),
            ],
            cwd=self.repo,
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot read body file", result.stderr)

    def test_unknown_base_is_environment_failure(self):
        result = self.run_check("Release-Level: none", base="does-not-exist")
        self.assertEqual(result.returncode, 2)
        self.assertIn("release-level:", result.stderr)


if __name__ == "__main__":
    unittest.main()

"""RV1: every declared version copy must equal the root ``VERSION``.

Deployment-contract style: the copy list and the parsers below are written
out by hand here, never derived from ``scripts/bump_version.py``, so a bug
or a dropped entry in the script cannot make this guard agree with itself.
``tomllib``/``json``/``yaml`` parse the real formats independently of the
script's text rewrites. The sabotage cases mutate one copy at a time in a
dict fed through the same drift comparison the real tree uses, which is
what makes the guard structural rather than a coincidence of today's
all-``0.1.0`` tree.
"""

import importlib.util
import json
import re
import tomllib
from pathlib import Path

import yaml
from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]

# Hand-written literal oracle: every copy the script must sync or regenerate.
EXPECTED_COPIES = (
    "backend/VERSION",
    "backend/pyproject.toml",
    "cli/pyproject.toml",
    "cli/cartwright/__init__.py",
    "frontend/package.json",
    "frontend/package-lock.json",
    "backend/docs/openapi.yaml",
)
EXPECTED_SYNC_COPIES = (
    "backend/VERSION",
    "backend/pyproject.toml",
    "cli/pyproject.toml",
    "cli/cartwright/__init__.py",
    "frontend/package.json",
    "frontend/package-lock.json",
)
EXPECTED_GENERATED_COPIES = ("backend/docs/openapi.yaml",)

# PR284-delta1: hand-written SemVer shape; numeric prerelease ids reject leading zeroes.
_PRE_ID = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
VERSION_SHAPE = re.compile(
    rf"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-{_PRE_ID}(?:\.{_PRE_ID})*)?$"
)
CLI_VERSION_LINE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)


def drifted_copies(expected, actual):
    """Declared copies (in EXPECTED_COPIES order) not equal to `expected`."""
    return [path for path in EXPECTED_COPIES if actual.get(path) != expected]


def read_repo_text(relative_path):
    path = REPO_ROOT / relative_path
    assert path.is_file(), f"{relative_path} is missing from the repository"
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def plain_version(text, relative_path):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, f"{relative_path}: expected one line, got {lines}"
    return lines[0]


def pyproject_version(text, relative_path):
    try:
        document = tomllib.loads(text)
        version = document["project"]["version"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as error:
        raise AssertionError(
            f"{relative_path}: no [project].version ({error})"
        ) from error
    assert isinstance(version, str), f"{relative_path}: version is not a string"
    return version


def cli_init_version(text, relative_path):
    found = CLI_VERSION_LINE.findall(text)
    assert len(found) == 1, f"{relative_path}: expected one __version__, got {found}"
    return found[0]


def package_json_version(text, relative_path):
    try:
        version = json.loads(text)["version"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise AssertionError(
            f"{relative_path}: no top-level version ({error})"
        ) from error
    assert isinstance(version, str), f"{relative_path}: version is not a string"
    return version


def package_lock_version(text, relative_path):
    # PR284-delta1: both lockfile root fields must agree with each other.
    try:
        document = json.loads(text)
        version = document["version"]
        root_version = document["packages"][""]["version"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise AssertionError(f"{relative_path}: no root versions ({error})") from error
    assert isinstance(version, str), f"{relative_path}: version is not a string"
    assert version == root_version, (
        f"{relative_path}: lockfile root versions differ ({version} != {root_version})"
    )
    return version


def openapi_version(text, relative_path):
    try:
        version = yaml.safe_load(text)["info"]["version"]
    except (yaml.YAMLError, KeyError, TypeError) as error:
        raise AssertionError(f"{relative_path}: no info.version ({error})") from error
    return str(version)


PARSERS = {
    "backend/VERSION": plain_version,
    "backend/pyproject.toml": pyproject_version,
    "cli/pyproject.toml": pyproject_version,
    "cli/cartwright/__init__.py": cli_init_version,
    "frontend/package.json": package_json_version,
    "frontend/package-lock.json": package_lock_version,
    "backend/docs/openapi.yaml": openapi_version,
}


def load_bump_version_module():
    path = REPO_ROOT / "scripts" / "bump_version.py"
    assert path.is_file(), "scripts/bump_version.py is missing from the repository"
    spec = importlib.util.spec_from_file_location("bump_version_rv1_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VersionCopyListTests(SimpleTestCase):
    def test_copy_list_is_the_hand_written_literal(self):
        # Written out twice on purpose (house pin pattern): editing the
        # tuple above requires editing this assert in the same diff.
        self.assertEqual(
            EXPECTED_COPIES,
            (
                "backend/VERSION",
                "backend/pyproject.toml",
                "cli/pyproject.toml",
                "cli/cartwright/__init__.py",
                "frontend/package.json",
                "frontend/package-lock.json",
                "backend/docs/openapi.yaml",
            ),
        )
        self.assertEqual(
            EXPECTED_SYNC_COPIES,
            (
                "backend/VERSION",
                "backend/pyproject.toml",
                "cli/pyproject.toml",
                "cli/cartwright/__init__.py",
                "frontend/package.json",
                "frontend/package-lock.json",
            ),
        )
        self.assertEqual(EXPECTED_GENERATED_COPIES, ("backend/docs/openapi.yaml",))
        self.assertEqual(
            EXPECTED_SYNC_COPIES + EXPECTED_GENERATED_COPIES, EXPECTED_COPIES
        )
        # Every declared copy has exactly one independent parser above.
        self.assertEqual(set(PARSERS), set(EXPECTED_COPIES))

    def test_script_declares_the_same_copies(self):
        module = load_bump_version_module()
        self.assertEqual(
            tuple(path for path, _kind in module.SYNC_MIRRORS),
            EXPECTED_SYNC_COPIES,
        )
        self.assertEqual(
            tuple(path for path, _kind in module.GENERATED_MIRRORS),
            EXPECTED_GENERATED_COPIES,
        )
        self.assertEqual(
            tuple(path for path, _kind in module.DECLARED_COPIES),
            EXPECTED_COPIES,
        )


class VersionSyncRealTreeTests(SimpleTestCase):
    def test_every_declared_copy_matches_the_root_version(self):
        expected = plain_version(read_repo_text("VERSION"), "VERSION")
        self.assertRegex(expected, VERSION_SHAPE)
        actual = {}
        for relative_path in EXPECTED_COPIES:
            with self.subTest(copy=relative_path):
                actual[relative_path] = PARSERS[relative_path](
                    read_repo_text(relative_path), relative_path
                )
                self.assertEqual(actual[relative_path], expected)
        self.assertEqual(drifted_copies(expected, actual), [])

    def test_releasing_documents_the_script_and_every_copy(self):
        releasing = read_repo_text("RELEASING.md")
        self.assertIn("scripts/bump_version.py check", releasing)
        self.assertIn("scripts/bump_version.py apply", releasing)
        self.assertIn("`VERSION` (repo root)", releasing)
        for relative_path in EXPECTED_COPIES:
            with self.subTest(copy=relative_path):
                self.assertIn(relative_path, releasing)


class VersionSyncSabotageTests(SimpleTestCase):
    def test_a_clean_dict_has_no_drift(self):
        actual = dict.fromkeys(EXPECTED_COPIES, "9.9.9")
        self.assertEqual(drifted_copies("9.9.9", actual), [])

    def test_drifting_any_one_copy_is_detected_and_named(self):
        for path in EXPECTED_COPIES:
            with self.subTest(copy=path):
                actual = dict.fromkeys(EXPECTED_COPIES, "9.9.9")
                actual[path] = "0.0.0-drift"
                self.assertEqual(drifted_copies("9.9.9", actual), [path])

    def test_a_missing_copy_is_detected_and_named(self):
        for path in EXPECTED_COPIES:
            with self.subTest(copy=path):
                actual = dict.fromkeys(EXPECTED_COPIES, "9.9.9")
                del actual[path]
                self.assertEqual(drifted_copies("9.9.9", actual), [path])

    def test_drifting_two_copies_names_both_in_declared_order(self):
        actual = dict.fromkeys(EXPECTED_COPIES, "9.9.9")
        actual["frontend/package.json"] = "0.0.0-drift"
        actual["backend/VERSION"] = "0.0.0-drift"
        self.assertEqual(
            drifted_copies("9.9.9", actual),
            ["backend/VERSION", "frontend/package.json"],
        )


class VersionSyncGateWiringTests(SimpleTestCase):
    """A drift-only PR must run the real suite, not the sentinel.

    ``VERSION``, ``cli/*``, ``frontend/package.json`` and its lockfile carry
    version copies this guard reads; without them in backend-tests.yml's change
    detection, a PR touching only those paths reports green without the
    guard ever running.
    """

    DETECTION = (
        "backend/*|docker-compose.yml|Procfile|scripts/*|VERSION|"
        "cli/*|frontend/package.json|frontend/package-lock.json|"
        ".github/workflows/backend-tests.yml|.github/workflows/deploy.yml)"
    )

    def test_both_jobs_detect_version_bearing_paths_as_real(self):
        workflow = read_repo_text(".github/workflows/backend-tests.yml")
        # Identical verdict logic in the postgres and lint jobs: exactly two.
        self.assertEqual(workflow.count(self.DETECTION), 2)
        self.assertEqual(workflow.count("Detect backend-relevant changes"), 2)

    def test_push_paths_keep_the_version_files_but_not_the_storefront_copies(self):
        # VERSION and cli/** can change alone in a push, so the backend suite
        # (and the deploy it gates) must still run. The frontend copies are
        # PR-detected only: deploy.yml releases on a backend-tests push
        # completion, so triggering there on a lockfile refresh deployed the
        # backend for a storefront change (PR #284 finding). The detection
        # above still treats a frontend-only PR as real-gate.
        workflow = read_repo_text(".github/workflows/backend-tests.yml")
        push, pull_request = workflow.split("  push:", 1)[1].split("  pull_request:", 1)
        for trigger in ("VERSION", "cli/**"):
            with self.subTest(path=trigger):
                self.assertEqual(push.count(f'"{trigger}"'), 1)
                self.assertEqual(pull_request.count(f'"{trigger}"'), 1)
        for trigger in ("frontend/package.json", "frontend/package-lock.json"):
            with self.subTest(path=trigger):
                self.assertNotIn(f'"{trigger}"', push)
                self.assertEqual(pull_request.count(f'"{trigger}"'), 1)

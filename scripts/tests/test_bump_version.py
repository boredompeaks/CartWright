"""Hermetic tests for ``scripts/bump_version.py`` (RV1).

Every case builds its own miniature tree -- root VERSION, both pyprojects,
the CLI ``__init__``, ``frontend/package.json`` and a stand-in
``docs/openapi.yaml`` -- in a temporary directory, so drift can be simulated
per copy without touching the real tree. The OpenAPI regeneration is faked
with a runner that edits the stand-in the way ``spectacular`` would (its
version comes from the root stamp), which also pins the ordering: the root
must be written before the regen is invoked.
"""

import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from packaging.version import Version

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bump_version

OLD = "0.1.0"
NEW = "1.2.3"
DRIFT = "0.2.0"

# The hand-written copy list, never derived from the script under test.
SYNC_PATHS = [
    "backend/VERSION",
    "backend/pyproject.toml",
    "cli/pyproject.toml",
    "cli/cartwright/__init__.py",
    "frontend/package.json",
    "frontend/package-lock.json",
]
OPENAPI_PATH = "backend/docs/openapi.yaml"


def build_tree(root, version=OLD):
    (root / "backend" / "docs").mkdir(parents=True)
    (root / "cli" / "cartwright").mkdir(parents=True)
    (root / "frontend").mkdir(parents=True)
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "backend" / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "backend" / "manage.py").write_text("# stand-in\n", encoding="utf-8")
    # A decoy version in a later section: only [project] may be read/written.
    (root / "backend" / "pyproject.toml").write_text(
        "[project]\n"
        'name = "cartwright-backend"\n'
        f'version = "{version}"\n'
        "\n"
        "[tool.decoy]\n"
        'version = "9.9.9"\n',
        encoding="utf-8",
    )
    (root / "cli" / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        "\n"
        "[project]\n"
        'name = "cartwright-cli"\n'
        f'version = "{version}"  # keep in sync with VERSION\n',
        encoding="utf-8",
    )
    (root / "cli" / "cartwright" / "__init__.py").write_text(
        f'"""Cartwright CLI package."""\n\n__version__ = "{version}"\n',
        encoding="utf-8",
    )
    (root / "frontend" / "package.json").write_text(
        json.dumps(
            {"name": "cartwright-storefront", "version": version, "private": True},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    # PR284-delta1: lockfile root copies, plus a dependency decoy version.
    (root / "frontend" / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "cartwright-storefront",
                "version": version,
                "lockfileVersion": 3,
                "packages": {
                    "": {
                        "name": "cartwright-storefront",
                        "version": version,
                    },
                    "node_modules/foo": {"version": "9.9.9"},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / OPENAPI_PATH).write_text(
        "openapi: 3.0.3\n"
        "info:\n"
        "  title: Cartwright API\n"
        f"  version: {version}\n"
        "paths: {}\n",
        encoding="utf-8",
    )
    return root


def fake_spectacular(root, calls):
    """Record the call, then rewrite info.version from the root stamp."""

    def runner(argv, cwd, env):
        calls.append((argv, cwd, env))
        version = (root / "VERSION").read_text(encoding="utf-8").strip()
        target = root / OPENAPI_PATH
        text = target.read_text(encoding="utf-8")
        target.write_text(
            re.sub(
                r"^  version: .*$", f"  version: {version}", text, flags=re.MULTILINE
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return runner


class BumpVersionTests(unittest.TestCase):
    def setUp(self):
        self._registry = tempfile.TemporaryDirectory()
        self.addCleanup(self._registry.cleanup)
        self.tmp = Path(self._registry.name)
        self.root = build_tree(self.tmp / "repo")

    def fresh_tree(self, label):
        return build_tree(self.tmp / label)

    def drift(self, root, relative):
        path = root / relative
        text = path.read_text(encoding="utf-8")
        self.assertIn(OLD, text, f"fixture {relative} does not carry {OLD}")
        path.write_text(text.replace(OLD, DRIFT, 1), encoding="utf-8")

    def test_clean_tree_has_no_problems(self):
        self.assertEqual(bump_version.find_problems(self.root), [])

    def test_check_detects_drift_in_each_copy(self):
        for relative in SYNC_PATHS + [OPENAPI_PATH]:
            with self.subTest(copy=relative):
                root = self.fresh_tree("drift-" + relative.replace("/", "_"))
                self.drift(root, relative)
                problems = bump_version.find_problems(root)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(relative, problems[0])
                self.assertIn(DRIFT, problems[0])

    def test_check_reports_a_missing_copy_by_name(self):
        (self.root / "cli" / "pyproject.toml").unlink()
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("cli/pyproject.toml", problems[0])
        self.assertIn("missing", problems[0])

    def test_check_reports_an_unparsable_copy_by_name(self):
        target = self.root / "cli" / "pyproject.toml"
        text = target.read_text(encoding="utf-8")
        target.write_text(
            text.replace(f'version = "{OLD}"  # keep in sync with VERSION\n', ""),
            encoding="utf-8",
        )
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("cli/pyproject.toml", problems[0])

    def test_project_version_reads_only_the_project_section(self):
        version = bump_version.read_copy_version(
            self.root, "backend/pyproject.toml", "pyproject"
        )
        self.assertEqual(version, OLD)
        target = self.root / "backend" / "pyproject.toml"
        text = target.read_text(encoding="utf-8")
        target.write_text(text.replace(f'version = "{OLD}"\n', ""), encoding="utf-8")
        with self.assertRaises(bump_version.BumpError):
            bump_version.read_copy_version(
                self.root, "backend/pyproject.toml", "pyproject"
            )

    def test_ambiguous_python_version_is_rejected(self):
        target = self.root / "cli" / "cartwright" / "__init__.py"
        target.write_text(
            target.read_text(encoding="utf-8") + f'__version__ = "{DRIFT}"\n',
            encoding="utf-8",
        )
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("cli/cartwright/__init__.py", problems[0])

    def test_nested_package_json_version_is_never_read_or_rewritten(self):
        target = self.root / "frontend" / "package.json"
        document = json.loads(target.read_text(encoding="utf-8"))
        document["overrides"] = {"nested": {"version": "3.3.3"}}
        target.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(bump_version.find_problems(self.root), [])
        bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        rewritten = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(rewritten["version"], NEW)
        self.assertEqual(rewritten["overrides"]["nested"]["version"], "3.3.3")

    def test_apply_syncs_every_mirror_to_the_root(self):
        (self.root / "VERSION").write_text(f"{NEW}\n", encoding="utf-8")
        changed = bump_version.apply_version(self.root, skip_openapi=True)
        self.assertEqual(changed, SYNC_PATHS)
        # The generated copy still drifts, and check is what says so.
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(OPENAPI_PATH, problems[0])

    def test_apply_with_version_bumps_root_mirrors_and_regens_openapi(self):
        calls = []
        changed = bump_version.apply_version(
            self.root, version=NEW, runner=fake_spectacular(self.root, calls)
        )
        self.assertEqual(changed, ["VERSION"] + SYNC_PATHS + [OPENAPI_PATH])
        self.assertEqual(bump_version.find_problems(self.root), [])
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{NEW}\n"
        )
        argv, cwd, env = calls[0]
        self.assertEqual(
            argv,
            [
                sys.executable,
                "manage.py",
                "spectacular",
                "--color",
                "--validate",
                "--file",
                "docs/openapi.yaml",
            ],
        )
        self.assertEqual(cwd, self.root / "backend")
        self.assertEqual(env["PYTHONHASHSEED"], "0")
        self.assertEqual(len(calls), 1)

    def test_apply_is_idempotent(self):
        calls = []
        runner = fake_spectacular(self.root, calls)
        bump_version.apply_version(self.root, version=NEW, runner=runner)
        changed = bump_version.apply_version(self.root, version=NEW, runner=runner)
        self.assertEqual(changed, [])
        self.assertEqual(bump_version.find_problems(self.root), [])

    def test_apply_preserves_unrelated_content(self):
        bump_version.apply_version(
            self.root,
            version=NEW,
            runner=fake_spectacular(self.root, []),
        )
        backend_toml = (self.root / "backend" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
        self.assertIn('name = "cartwright-backend"', backend_toml)
        self.assertIn('[tool.decoy]\nversion = "9.9.9"', backend_toml)
        cli_toml = (self.root / "cli" / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("# keep in sync with VERSION", cli_toml)
        init = (self.root / "cli" / "cartwright" / "__init__.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"""Cartwright CLI package."""', init)
        package = json.loads(
            (self.root / "frontend" / "package.json").read_text(encoding="utf-8")
        )
        self.assertEqual(package["name"], "cartwright-storefront")
        self.assertEqual(package["version"], NEW)
        # PR284-delta1: dependency entries keep their own versions.
        lock = json.loads(
            (self.root / "frontend" / "package-lock.json").read_text(encoding="utf-8")
        )
        self.assertEqual(lock["version"], NEW)
        self.assertEqual(lock["packages"][""]["version"], NEW)
        self.assertEqual(lock["packages"]["node_modules/foo"]["version"], "9.9.9")

    def test_lockfile_root_package_drift_is_detected_and_named(self):
        # PR284-delta1: drift in packages[""] alone must not pass check.
        target = self.root / "frontend" / "package-lock.json"
        document = json.loads(target.read_text(encoding="utf-8"))
        document["packages"][""]["version"] = DRIFT
        target.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("frontend/package-lock.json", problems[0])

    def test_malformed_package_json_aborts_before_any_write(self):
        # PR284-delta1: a missing closing quote must not corrupt the manifest.
        target = self.root / "frontend" / "package.json"
        broken = target.read_text(encoding="utf-8").replace(
            f'"version": "{OLD}",', f'"version": "{OLD},', 1
        )
        target.write_text(broken, encoding="utf-8")
        before = {
            relative: (self.root / relative).read_text(encoding="utf-8")
            for relative in SYNC_PATHS
        }
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        for relative, text in before.items():
            self.assertEqual(
                (self.root / relative).read_text(encoding="utf-8"), text, relative
            )
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{OLD}\n"
        )

    def test_missing_or_malformed_openapi_is_regenerated(self):
        # PR284-delta1: regen creates/repairs the schema instead of blocking.
        def recreating_runner(argv, cwd, env):
            root = Path(cwd).parent
            version = (root / "VERSION").read_text(encoding="utf-8").strip()
            (root / OPENAPI_PATH).write_text(
                "openapi: 3.0.3\ninfo:\n  title: t\n"
                f"  version: {version}\npaths: {{}}\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        for label, setup in (
            ("missing", lambda path: path.unlink()),
            ("malformed", lambda path: path.write_text("garbage\n", encoding="utf-8")),
        ):
            with self.subTest(case=label):
                root = self.fresh_tree(f"openapi-{label}")
                setup(root / OPENAPI_PATH)
                changed = bump_version.apply_version(
                    root, version=NEW, runner=recreating_runner
                )
                self.assertIn(OPENAPI_PATH, changed)
                self.assertEqual(bump_version.find_problems(root), [])

    def test_apply_writes_nothing_when_a_mirror_is_unparsable(self):
        target = self.root / "cli" / "pyproject.toml"
        broken = target.read_text(encoding="utf-8").replace(
            f'version = "{OLD}"  # keep in sync with VERSION\n', ""
        )
        target.write_text(broken, encoding="utf-8")
        before = (self.root / "VERSION").read_text(encoding="utf-8")
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertEqual((self.root / "VERSION").read_text(encoding="utf-8"), before)
        self.assertEqual(
            (self.root / "backend" / "VERSION").read_text(encoding="utf-8"),
            f"{OLD}\n",
        )

    def test_regen_failure_is_loud_and_leaves_drift_visible(self):
        def failing_runner(argv, cwd, env):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="spectacular exploded"
            )

        with self.assertRaises(bump_version.BumpError) as caught:
            bump_version.apply_version(self.root, version=NEW, runner=failing_runner)
        self.assertIn("spectacular exploded", str(caught.exception))
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(OPENAPI_PATH, problems[0])

    def test_regen_without_manage_py_fails_loudly(self):
        (self.root / "backend" / "manage.py").unlink()
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW)

    def test_invalid_versions_are_rejected(self):
        # PR284-delta1: rc.01-style numeric ids are invalid SemVer.
        # PR284-delta4: and a version packaging rejects or reinterprets is not
        # a release version either (Devin: 1.2.3-0a, 1.2.3-1).
        for bad in (
            "",
            "1.2",
            "1.2.3.4",
            "v1.2.3",
            "1.2.x",
            "../1.2.3",
            "1.2.3+build",
            "1.2.3-rc.01",
            "1.2.3-01",
            "01.2.3",
            "1.2.3-0a",
            "1.2.3-1",
            "1.2.3-0",
        ):
            with self.subTest(version=bad), self.assertRaises(bump_version.BumpError):
                bump_version.validate_version(bad)
        for good in (
            "0.1.0",
            "1.2.3",
            "10.20.30",
            "1.2.3-rc.1",
            "1.2.3-beta.2",
            "1.2.3-rc.0",
        ):
            with self.subTest(version=good):
                self.assertEqual(bump_version.validate_version(good), good)

    def test_versions_with_surrounding_whitespace_are_rejected(self):
        # PR284-delta4: `$` matches before a trailing newline and packaging
        # strips surrounding whitespace, so "1.2.3\n" passed here and then
        # aborted at the pyproject reparse; whitespace is not part of a version.
        for bad in (
            "1.2.3\n",
            "1.2.3\r\n",
            "\n1.2.3",
            " 1.2.3",
            "1.2.3 ",
            "1.2.3\t",
        ):
            with self.subTest(version=bad), self.assertRaises(bump_version.BumpError):
                bump_version.validate_version(bad)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                bump_version.main(
                    ["--root", str(self.root), "apply", "--version", "1.2.3\n"]
                ),
                2,
            )
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{OLD}\n"
        )

    def test_every_accepted_version_is_a_prerelease_to_packaging(self):
        # PR284-delta4: accepted means packaging parses it to the same release
        # as a prerelease/final, never a post/dev/local reinterpretation.
        for candidate in (
            "0.1.0",
            "1.2.3",
            "1.2.3-rc.1",
            "1.2.3-beta.2",
            "1.2.3-rc.0",
            "1.2.3-0a",
            "1.2.3-1",
        ):
            with self.subTest(version=candidate):
                try:
                    accepted = bump_version.validate_version(candidate)
                except bump_version.BumpError:
                    continue
                parsed = Version(accepted)
                self.assertEqual(
                    parsed.release,
                    tuple(int(part) for part in accepted.split("-")[0].split(".")),
                )
                self.assertIsNone(parsed.post)
                self.assertIsNone(parsed.dev)
                self.assertIsNone(parsed.local)

    def test_apply_with_leading_zero_prerelease_writes_nothing(self):
        # PR284-delta1: rc.01 is rejected before any file is touched.
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(
                self.root, version="1.2.3-rc.01", skip_openapi=True
            )
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{OLD}\n"
        )
        self.assertEqual(bump_version.find_problems(self.root), [])

    def test_missing_or_multiline_root_version_cannot_be_judged(self):
        (self.root / "VERSION").unlink()
        with self.assertRaises(bump_version.BumpError):
            bump_version.read_root_version(self.root)
        (self.root / "VERSION").write_text("1.2.3\n4.5.6\n", encoding="utf-8")
        with self.assertRaises(bump_version.BumpError):
            bump_version.read_root_version(self.root)

    def test_padded_root_version_is_rejected_not_silently_stripped(self):
        # PR284-delta4: Devin #2 - "0.1.0   \n" passed check and no-oped apply
        # while `git tag "v$(cat VERSION)"` failed.
        (self.root / "VERSION").write_text(f"{OLD}   \n", encoding="utf-8")
        with self.assertRaises(bump_version.BumpError):
            bump_version.read_root_version(self.root)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertNotEqual(
                bump_version.main(["--root", str(self.root), "check"]), 0
            )
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, skip_openapi=True)

    def test_apply_with_version_normalizes_a_padded_root(self):
        # PR284-delta4: apply used to no-op when the stripped root equaled the
        # target, leaving padding behind; after apply the tag name is valid.
        (self.root / "VERSION").write_text(f"{OLD}   \n", encoding="utf-8")
        bump_version.apply_version(self.root, version=OLD, skip_openapi=True)
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{OLD}\n"
        )

    def test_crlf_root_version_fails_check_and_apply_loudly(self):
        # PR284-delta4: Path.read_text's universal newlines hid a CRLF
        # checkout (no .gitattributes), so check exited 0 and apply no-oped
        # while `git tag "v$(cat VERSION)"` exited 128.
        (self.root / "VERSION").write_bytes(f"{OLD}\r\n".encode())
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(bump_version.main(["--root", str(self.root), "check"]), 2)
        self.assertIn("VERSION", stderr.getvalue())
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, skip_openapi=True)
        self.assertEqual((self.root / "VERSION").read_bytes(), f"{OLD}\r\n".encode())

    def test_noncanonical_root_version_bytes_are_rejected(self):
        # PR284-delta4: the whole whitespace class, not just the reported
        # "0.1.0   \n": CRLF (Windows checkout), a lone CR, tab, trailing
        # space, a missing terminator and a doubled one are all named errors.
        for label, content in (
            ("crlf", f"{OLD}\r\n".encode()),
            ("cr", f"{OLD}\r".encode()),
            ("tab", f"{OLD}\t\n".encode()),
            ("trailing-space", f"{OLD} \n".encode()),
            ("missing-newline", OLD.encode()),
            ("double-newline", f"{OLD}\n\n".encode()),
        ):
            with self.subTest(case=label):
                root = self.fresh_tree(f"root-bytes-{label}")
                (root / "VERSION").write_bytes(content)
                with self.assertRaises(bump_version.BumpError):
                    bump_version.read_root_version(root)

    def test_crlf_mirror_is_named_and_apply_fails_before_writing(self):
        # PR284-delta4: the mirror path reads through the same no-translation
        # helper; a CRLF backend/VERSION is a named problem, never a no-op.
        target = self.root / "backend" / "VERSION"
        target.write_bytes(f"{OLD}\r\n".encode())
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("backend/VERSION", problems[0])
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertEqual(target.read_bytes(), f"{OLD}\r\n".encode())
        self.assertEqual((self.root / "VERSION").read_bytes(), f"{OLD}\n".encode())

    def test_atomic_writes_are_lf_only_under_windows_newline_translation(self):
        # PR284-delta6: text-mode writes with newline=None translate "\n" to
        # os.linesep on Windows, so the writer produced CRLF stamps the strict
        # readers reject. Simulate that translation and require the applied
        # tree to stay byte-canonical and re-readable.
        real_named_temporary_file = tempfile.NamedTemporaryFile
        opened_newlines = []

        def windows_like_named_temporary_file(*args, **kwargs):
            opened_newlines.append(kwargs.get("newline"))
            if kwargs.get("newline") is None:
                # what Windows text mode does to "\n" when newline is None
                kwargs["newline"] = "\r\n"
            return real_named_temporary_file(*args, **kwargs)

        with mock.patch.object(
            tempfile, "NamedTemporaryFile", windows_like_named_temporary_file
        ):
            bump_version.apply_version(
                self.root, version=NEW, runner=fake_spectacular(self.root, [])
            )

        self.assertTrue(opened_newlines)
        self.assertEqual(set(opened_newlines), {"\n"}, opened_newlines)
        for relative in ["VERSION", "backend/VERSION"]:
            self.assertEqual(
                (self.root / relative).read_bytes(), f"{NEW}\n".encode(), relative
            )
        self.assertEqual(bump_version.read_root_version(self.root), NEW)
        self.assertEqual(bump_version.find_problems(self.root), [])

    def test_padded_mirror_version_is_named_by_check(self):
        # PR284-delta4: the same padding in a mirror is a named problem.
        target = self.root / "backend" / "VERSION"
        target.write_text(f"{OLD}  \n", encoding="utf-8")
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("backend/VERSION", problems[0])
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertEqual(target.read_text(encoding="utf-8"), f"{OLD}  \n")

    def test_invalid_utf8_in_a_structured_mirror_is_a_named_problem(self):
        # PR284-delta6: find_problems only catches BumpError/OSError, so a
        # raw UnicodeDecodeError from a structured mirror crashed check
        # instead of naming the file.
        target = self.root / "frontend" / "package.json"
        target.write_bytes(b'{"name": "x", "version": "0.1.0"}\xff\n')
        try:
            problems = bump_version.find_problems(self.root)
        except UnicodeDecodeError as error:
            self.fail(f"find_problems leaked a raw UnicodeDecodeError: {error}")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("frontend/package.json", problems[0])
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertEqual(
            target.read_bytes(), b'{"name": "x", "version": "0.1.0"}\xff\n'
        )

    def test_nul_byte_in_the_python_mirror_is_rejected(self):
        # PR284-delta6: a NUL after __version__ kept check green although
        # Python refuses to import the file.
        target = self.root / "cli" / "cartwright" / "__init__.py"
        original = f'__version__ = "{OLD}"\x00\n'.encode()
        target.write_bytes(original)
        problems = bump_version.find_problems(self.root)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("cli/cartwright/__init__.py", problems[0])
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertEqual(target.read_bytes(), original)

    def test_triple_quoted_pyproject_version_is_rewritten_cleanly(self):
        # PR284-delta4: Devin #3 - apply wrote version = "1.2.3""0.1.0"""
        # and exited 0, leaving unparsable TOML.
        target = self.root / "cli" / "pyproject.toml"
        text = target.read_text(encoding="utf-8")
        target.write_text(
            text.replace(f'version = "{OLD}"', f'version = """{OLD}"""'),
            encoding="utf-8",
        )
        self.assertEqual(
            bump_version.read_copy_version(
                self.root, "cli/pyproject.toml", "pyproject"
            ),
            OLD,
        )
        bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        rewritten = target.read_text(encoding="utf-8")
        self.assertEqual(tomllib.loads(rewritten)["project"]["version"], NEW)
        self.assertIn("# keep in sync with VERSION", rewritten)

    def test_multiline_pyproject_version_aborts_before_write(self):
        # PR284-delta4: a token the line rewriter cannot locate is refused,
        # never half-rewritten.
        target = self.root / "cli" / "pyproject.toml"
        text = target.read_text(encoding="utf-8")
        target.write_text(
            text.replace(f'version = "{OLD}"', f'version = """{OLD}\n"""'),
            encoding="utf-8",
        )
        original = target.read_text(encoding="utf-8")
        with self.assertRaises(bump_version.BumpError):
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_pyproject_reparse_guard_rejects_a_rewrite_of_the_wrong_version(self):
        # PR284-delta4: the line rewriter trusts textual section headers, so a
        # `[project]` line inside a multiline string redirects it to an
        # unrelated `version =` line while [project].version stays stale. The
        # post-rewrite reparse is the only thing that catches that.
        target = self.root / "cli" / "pyproject.toml"
        target.write_text(
            'project.version = "0.1.0"\n'
            "[tool.x]\n"
            'description = """\n'
            "[project]\n"
            '"""\n'
            'version = "9.9.9"\n',
            encoding="utf-8",
        )
        original = target.read_text(encoding="utf-8")
        with self.assertRaises(bump_version.BumpError) as caught:
            bump_version.apply_version(self.root, version=NEW, skip_openapi=True)
        self.assertIn("rewrite did not set the target version", str(caught.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_apply_rejects_a_packaging_invalid_version(self):
        # PR284-delta4: nothing is written for a version pip would reject.
        for bad in ("1.2.3-0a", "1.2.3-1"):
            with self.subTest(version=bad), self.assertRaises(bump_version.BumpError):
                bump_version.apply_version(self.root, version=bad, skip_openapi=True)
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{OLD}\n"
        )

    def test_main_check_exit_codes(self):
        # --root is a top-level option: it precedes the subcommand.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bump_version.main(["--root", str(self.root), "check"]), 0)
        self.drift(self.root, "cli/pyproject.toml")
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(bump_version.main(["--root", str(self.root), "check"]), 1)
        self.assertIn("cli/pyproject.toml", stderr.getvalue())
        (self.root / "VERSION").unlink()
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(bump_version.main(["--root", str(self.root), "check"]), 2)

    def test_main_apply_rejects_an_invalid_version(self):
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                bump_version.main(
                    ["--root", str(self.root), "apply", "--version", "1.2"]
                ),
                2,
            )
        self.assertEqual(
            (self.root / "VERSION").read_text(encoding="utf-8"), f"{OLD}\n"
        )


if __name__ == "__main__":
    unittest.main()

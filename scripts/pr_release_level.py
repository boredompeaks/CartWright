#!/usr/bin/env python3
"""Enforce the per-PR ``Release-Level:`` classification contract (RV2).

Every pull request states exactly one level in its body::

    Release-Level: none | patch | minor | major

This checker enforces PRESENCE and CONSISTENCY only - it never guesses a
level:

- the line must exist, carry one of the four values, and not disagree with a
  second ``Release-Level:`` line. HTML comments are ignored first, so the
  template's example inside ``<!-- ... -->`` is not a declaration;
- the level must be at or above the PATH FLOOR. A changed path under
  ``backend/`` (excluding tests and docs), ``cli/``, ``frontend/src/`` or
  ``scripts/release*`` may not be ``none``; docs-, test- and CI-only paths
  have a floor of ``none``. A level ABOVE the floor is allowed - the floor is
  a minimum, not a ceiling;
- ``major`` additionally requires the owner-applied
  ``semver:major-approved`` label.

Changed paths are read from ``git diff --no-renames --name-only <base>
HEAD``; a rename therefore counts both its old and its new path, and a
deletion counts its deleted path. This script never reads or writes
``VERSION``: the bump and the tag are other slices.

Exit codes: 0 contract satisfied, 1 violation, 2 usage or environment
failure (bad arguments, unreadable body file, git error).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

# Ordered low to high; the rank is the only ordering the contract needs.
LEVELS = ("none", "patch", "minor", "major")
LEVEL_RANK = {level: rank for rank, level in enumerate(LEVELS)}

# `major` is the one level automation cannot ratify by itself: the owner
# applies this label, which is the ratification record under the solo /
# zero-approval rulesets.
MAJOR_LABEL = "semver:major-approved"

RELEASE_LEVEL_RE = re.compile(
    r"^[ \t]*release-level[ \t]*:[ \t]*(?P<value>.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# DOTALL: a commented example can span lines; stripping it must not leave a
# half-line that parses as a value.
RE_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

# Paths whose change ships behavior: never `none`. The plan's floor.
SUBSTANTIVE_PREFIXES = (
    "backend/",
    "cli/",
    "frontend/src/",
    "scripts/release",
)
DOCS_PREFIX = "backend/docs/"


def parse_level(body: str) -> tuple[str | None, str | None]:
    """Read the single declared level out of a PR body.

    Returns ``(level, None)`` on success or ``(None, error)``. Comments are
    removed before scanning, so the template's placeholder does not count.
    A CRLF body is normalized first: ``$`` sits after the ``\\r``, so without
    it a valid ``Release-Level: patch`` line parses as ``patch\\r`` and is
    rejected as invalid.
    """
    normalized = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    text = RE_HTML_COMMENT.sub("", normalized)
    values = [match.group("value").lower() for match in RELEASE_LEVEL_RE.finditer(text)]
    expected = ", ".join(LEVELS)
    if not values:
        return (
            None,
            f"missing `Release-Level:` line in the PR body (one of: {expected})",
        )
    if any(not value for value in values):
        return None, f"empty `Release-Level:` line - state one of: {expected}"
    unknown = [value for value in values if value not in LEVEL_RANK]
    if unknown:
        return (
            None,
            f"invalid `Release-Level: {unknown[0]}` - expected one of: {expected}",
        )
    distinct = set(values)
    if len(distinct) > 1:
        return None, "conflicting `Release-Level:` lines: " + ", ".join(
            sorted(distinct)
        )
    return values[0], None


def _is_test_path(path: str) -> bool:
    """A backend test path: a tests directory, or a test-shaped filename.

    Covers ``backend/tests/...``, ``app/tests/...``, the in-app
    ``tests_*.py`` convention this repository actually uses, and Django's
    plain ``test.py``/``tests.py`` modules.
    """
    parts = path.split("/")
    if any(part in {"test", "tests"} for part in parts[:-1]):
        return True
    name = parts[-1]
    return (
        name in {"test.py", "tests.py"}
        or name.startswith(("test_", "tests_"))
        or name.endswith("_test.py")
    )


def _is_docs_path(path: str) -> bool:
    return path.startswith(DOCS_PREFIX) or path.endswith(".md")


def path_floor(path: str) -> str:
    """The minimum level one changed path requires."""
    if path.startswith("frontend/"):
        return "patch" if path.startswith("frontend/src/") else "none"
    if path.startswith("backend/"):
        return "none" if _is_docs_path(path) or _is_test_path(path) else "patch"
    if path.startswith("cli/"):
        return "patch"
    if path.startswith("scripts/release"):
        return "patch"
    return "none"


def required_floor(paths: Iterable[str]) -> str:
    """The highest floor over all changed paths (``none`` for an empty set)."""
    floor = "none"
    for path in paths:
        candidate = path_floor(path)
        if LEVEL_RANK[candidate] > LEVEL_RANK[floor]:
            floor = candidate
    return floor


def _floor_witnesses(paths: Iterable[str], floor: str) -> list[str]:
    """The paths that justify a floor, so the failure names them."""
    return sorted({path for path in paths if path_floor(path) == floor})


def evaluate(body: str, paths: Iterable[str], labels: Iterable[str] = ()) -> list[str]:
    """Every contract violation for one PR; an empty list means satisfied."""
    paths = list(paths)
    label_names = {label.strip() for label in labels if label.strip()}
    level, error = parse_level(body)
    if error:
        return [error]
    errors: list[str] = []
    floor = required_floor(paths)
    if LEVEL_RANK[level] < LEVEL_RANK[floor]:
        errors.append(
            f"`Release-Level: {level}` is below the path floor `{floor}`: "
            + ", ".join(_floor_witnesses(paths, floor))
        )
    if level == "major" and MAJOR_LABEL not in label_names:
        errors.append(
            f"`Release-Level: major` requires the owner label `{MAJOR_LABEL}`"
        )
    return errors


def changed_paths(base: str, repo_root: Path | None = None) -> list[str]:
    """Paths changed on the PR side of ``base``, renames split into both sides.

    Three dots, not two: the diff is taken from ``merge-base(base, HEAD)``, so
    commits that landed on the base branch after the PR branched are not
    counted (a two-dot diff shows them reversed -- a base-side backend commit
    would read as a deletion in a docs-only PR and reject ``none``).

    ``repo_root`` defaults to the current directory, matching git's own
    repository discovery; the CLI is run from the checkout root.

    ``-z`` is not cosmetic: without it git C-quotes a path containing
    non-ASCII or control characters, and the opening quote hides the
    ``backend/``/``frontend/src/`` prefix from the floor. NUL-separated output
    is never quoted; ``os.fsdecode`` keeps a non-UTF-8 name usable.
    """
    result = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", "-z", f"{base}...HEAD"],
        cwd=repo_root or Path.cwd(),
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(stderr or f"git diff against {base!r} failed")
    return [os.fsdecode(raw) for raw in result.stdout.split(b"\0") if raw]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a PR's Release-Level against its changed paths."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser(
        "check", help="verify one PR body against the paths it changes"
    )
    check.add_argument(
        "--base", required=True, help="git revision to diff against (PR base SHA)"
    )
    body_group = check.add_mutually_exclusive_group(required=True)
    body_group.add_argument("--body", help="PR body text")
    body_group.add_argument(
        "--body-file", help="file holding the PR body (for multiline bodies)"
    )
    check.add_argument("--labels", default="", help="comma-separated PR label names")
    args = parser.parse_args(argv)

    if args.body_file:
        try:
            body = Path(args.body_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"release-level: cannot read body file: {exc}", file=sys.stderr)
            return 2
    else:
        body = args.body

    try:
        paths = changed_paths(args.base)
    except RuntimeError as exc:
        print(f"release-level: {exc}", file=sys.stderr)
        return 2

    errors = evaluate(body, paths, args.labels.split(","))
    if errors:
        for error in errors:
            print(f"release-level: FAIL: {error}", file=sys.stderr)
        return 1
    level, _ = parse_level(body)
    print(
        f"release-level: OK: {level} "
        f"({len(paths)} changed path(s), floor {required_floor(paths)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

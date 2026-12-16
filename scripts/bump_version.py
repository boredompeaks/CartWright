#!/usr/bin/env python3
"""Sync every declared version copy from the root ``VERSION`` file (RV1).

The root ``VERSION`` is the single source of truth. Every other copy is a
mirror of it, rewritten here rather than by hand:

- ``backend/VERSION`` (the Docker-context stamp),
- ``backend/pyproject.toml`` and ``cli/pyproject.toml`` (``[project].version``),
- ``cli/cartwright/__init__.py`` (``__version__``),
- ``frontend/package.json`` (top-level ``version``; the storefront carries the
  unified version even though it deploys separately), and the same two
  root-package fields in ``frontend/package-lock.json``.

``backend/docs/openapi.yaml`` ``info.version`` is generated, not hand-set:
``apply`` regenerates it with ``manage.py spectacular`` (which reads the root
``VERSION`` via settings), and ``check`` holds it to the same value, mirroring
the CI OpenAPI drift gate.

``check`` (the default) exits 1 naming each drifted, missing or unparsable
copy. ``apply`` rewrites the mirrors in memory first and only then touches
disk, so an unparsable mirror aborts before anything is half-synced; it
regenerates the OpenAPI document last, once the root stamp it reads is in
place. ``apply --version X.Y.Z`` also moves the root stamp (validated as
SemVer, prerelease suffix allowed). ``--skip-openapi`` exists for trees with
no Django environment to regenerate in; the OpenAPI copy then still drifts
until a regeneration, and ``check`` says so.

Exit codes: 0 = in sync (check) or synced (apply), 1 = drift found or a
mirror could not be read/written/regenerated, 2 = the root version itself
could not be read or the requested version is invalid (nothing to judge
against).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from packaging.version import InvalidVersion, Version

REPO_ROOT = Path(__file__).resolve().parent.parent

# Hand-written, in this order: the backend guard
# (backend/tests/test_version_sync.py) pins the same literal independently,
# so dropping a copy here fails there instead of passing silently.
SYNC_MIRRORS = (
    ("backend/VERSION", "plain"),
    ("backend/pyproject.toml", "pyproject"),
    ("cli/pyproject.toml", "pyproject"),
    ("cli/cartwright/__init__.py", "python"),
    ("frontend/package.json", "json"),
    # PR284-delta1: lockfile root fields are version copies too.
    ("frontend/package-lock.json", "json-lock"),
)
GENERATED_MIRRORS = (("backend/docs/openapi.yaml", "openapi"),)
DECLARED_COPIES = SYNC_MIRRORS + GENERATED_MIRRORS

ROOT_RELATIVE = "VERSION"
OPENAPI_RELATIVE = GENERATED_MIRRORS[0][0]

# PR284-delta1: numeric prerelease identifiers reject leading zeroes (SemVer).
_PRE_ID = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    rf"(?:-{_PRE_ID}(?:\.{_PRE_ID})*)?$"
)
SECTION_RE = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")
# PR284-delta4: anchored to the end of the line, and the token alternatives
# are ordered longest-first: on `version = """0.1.0"""` the old regex matched
# the empty basic string `""` and the rewrite corrupted the manifest.
PYPROJECT_VERSION_RE = re.compile(
    r"^(\s*version\s*=\s*)"
    r"(\"\"\"[^\n]*?\"\"\"|'''[^\n]*?'''|\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*')"
    r"(\s*(?:#.*)?)$"
)
PYTHON_VERSION_RE = re.compile(
    r"^(__version__\s*=\s*)(\"[^\n\"]*\"|'[^\n']*')", re.MULTILINE
)
# PR284-delta1: [^"\n] keeps a missing closing quote from swallowing the next key.
# Anchored to the two-space indent of the committed top-level key, so a
# nested "version" (e.g. under overrides) is never read or rewritten.
JSON_VERSION_RE = re.compile(r'^(  "version"[ \t]*:[ \t]*)("[^"\n]*")', re.MULTILINE)
LOCK_ROOT_OPEN_RE = re.compile(r'^    "":\s*\{$')
LOCK_ROOT_VERSION_RE = re.compile(r'^(      "version"[ \t]*:[ \t]*)("[^"\n]*")')
LOCK_NEXT_PACKAGE_RE = re.compile(r'^    "[^"]*":')
OPENAPI_INFO_RE = re.compile(r"^info:\s*$")
OPENAPI_VERSION_RE = re.compile(r"^  version:\s*(\S+)\s*$")


class BumpError(ValueError):
    """A mirror is missing, unparsable or ambiguous, or regen failed."""


def validate_version(version):
    # PR284-delta4: the regex alone accepted 1.2.3-0a (packaging rejects it)
    # and 1.2.3-1 (packaging reads it as 1.2.3.post1); validation must agree
    # with the parser pip/setuptools use downstream.
    # `$` also matches before a trailing newline, and packaging strips
    # surrounding whitespace, so "1.2.3\n" used to pass here and then abort at
    # the pyproject reparse; whitespace is never part of a version.
    if not isinstance(version, str) or version != version.strip():
        raise BumpError(
            f"invalid version {version!r}: leading/trailing whitespace is "
            "not part of a version"
        )
    if not VERSION_RE.match(version):
        raise BumpError(
            f"invalid version {version!r}: expected MAJOR.MINOR.PATCH with an "
            "optional -prerelease suffix"
        )
    try:
        parsed = Version(version)
    except InvalidVersion:
        raise BumpError(f"invalid version {version!r}: not a PEP 440 version") from None
    if parsed.post is not None or parsed.dev is not None or parsed.local is not None:
        raise BumpError(
            f"invalid version {version!r}: packaging reads it as {parsed}, "
            "not a prerelease or final release"
        )
    return version


def read_root_version(root):
    """The canonical version; BumpError when it cannot be judged at all."""
    path = Path(root) / ROOT_RELATIVE
    if not path.is_file():
        raise BumpError(f"{ROOT_RELATIVE} is missing under {root}")
    return validate_version(_read_plain(_read_exact(path, ROOT_RELATIVE)))


def _read_exact(path, relative):
    """Read text without universal-newline translation.

    PR284-delta4: Path.read_text turns a CRLF checkout into "0.1.0\\n", so
    _read_plain saw canonical text, check passed and apply no-oped while
    `git tag "v$(cat VERSION)"` failed. Decoding the bytes ourselves keeps a
    stray CR visible to the validator.
    """
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise BumpError(f"{relative}: not UTF-8 text ({error})") from error


def _read_mirror_source(path, kind, relative):
    # PR284-delta4: plain VERSION files are judged byte-canonical; structured
    # mirrors keep universal newlines (their parsers already accept CRLF).
    if kind == "plain":
        return _read_exact(path, relative)
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        # PR284-delta6: find_problems catches only BumpError/OSError, so a raw
        # UnicodeDecodeError crashed check instead of naming the mirror.
        raise BumpError(f"{relative}: not UTF-8 text ({error})") from error
    if kind == "python" and "\x00" in text:
        # PR284-delta6: a NUL after __version__ kept check green although
        # Python refuses to import the file.
        raise BumpError(f"{relative}: NUL byte in source, Python cannot import it")
    return text


# PR284-delta4: the only characters a version line may carry. Anything else
# (CR, tab, space, NUL, non-ASCII) is non-canonical, not merely "padded".
_VERSION_LINE_RE = re.compile(r"[0-9A-Za-z.+-]+")


def _read_plain(text, relative=ROOT_RELATIVE):
    # PR284-delta4: exactly one bare version line, terminated by one LF.
    # Stripping hid padding that passed check and no-oped apply while
    # `git tag "v$(cat VERSION)"` failed; a CRLF checkout must fail here too.
    if not text.endswith("\n") or text.count("\n") != 1:
        raise BumpError(
            f"{relative}: expected exactly one version line ending in a "
            f"single LF, got {text!r}"
        )
    body = text[:-1]
    if not _VERSION_LINE_RE.fullmatch(body):
        raise BumpError(
            f"{relative}: non-canonical version line (whitespace or control "
            f"characters), got {text!r}"
        )
    return body


def _project_version_lines(text):
    """(index, match) pairs for `version =` lines inside `[project]` only."""
    found = []
    section = None
    for index, line in enumerate(text.splitlines()):
        if line.lstrip().startswith("[["):
            section = None
            continue
        header = SECTION_RE.match(line)
        if header:
            section = header.group(1)
            continue
        if section == "project":
            match = PYPROJECT_VERSION_RE.match(line)
            if match:
                found.append((index, match))
    return found


def _unquote(token):
    return token[1:-1]


# PR284-delta1: both lockfile root fields must be present strings.
def _lock_versions(document, relative):
    packages = document.get("packages") if isinstance(document, dict) else None
    root_pkg = packages.get("") if isinstance(packages, dict) else None
    versions = []
    for holder in (document, root_pkg):
        value = holder.get("version") if isinstance(holder, dict) else None
        if not isinstance(value, str) or not value:
            raise BumpError(f"{relative}: no root-package string version")
        versions.append(value)
    return tuple(versions)


def _parse_json(text, relative):
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise BumpError(f"{relative}: invalid JSON ({error})") from error


def _toml_project_version(text, relative):
    # PR284-delta4: the real TOML parser, not a quote-slicing regex, so a
    # triple-quoted value reads as its value.
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise BumpError(f"{relative}: invalid TOML ({error})") from error
    project = document.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version:
        raise BumpError(f"{relative}: no [project] string version")
    return version


def read_mirror_text(text, kind, relative):
    if kind == "plain":
        return _read_plain(text, relative)
    if kind == "pyproject":
        return _toml_project_version(text, relative)
    if kind == "python":
        found = list(PYTHON_VERSION_RE.finditer(text))
        if len(found) != 1:
            raise BumpError(
                f"{relative}: expected exactly one __version__, found {len(found)}"
            )
        return _unquote(found[0].group(2))
    if kind == "json":
        document = _parse_json(text, relative)
        version = document.get("version") if isinstance(document, dict) else None
        if not isinstance(version, str) or not version:
            raise BumpError(f"{relative}: no top-level string version")
        found = list(JSON_VERSION_RE.finditer(text))
        if len(found) != 1:
            raise BumpError(
                f"{relative}: expected exactly one top-level version key, "
                f"found {len(found)}"
            )
        return version
    if kind == "json-lock":
        top, root_pkg = _lock_versions(_parse_json(text, relative), relative)
        if top != root_pkg:
            raise BumpError(f"{relative}: root versions differ ({top} != {root_pkg})")
        return top
    if kind == "openapi":
        return _read_openapi_version(text, relative)
    raise BumpError(f"{relative}: unknown mirror kind {kind!r}")


def _read_openapi_version(text, relative):
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not OPENAPI_INFO_RE.match(line):
            continue
        found = []
        for following in lines[index + 1 :]:
            if following.strip() and not following[:1].isspace():
                break
            match = OPENAPI_VERSION_RE.match(following)
            if match:
                found.append(match.group(1).strip("\"'"))
        if len(found) != 1:
            raise BumpError(
                f"{relative}: expected exactly one info.version, found {len(found)}"
            )
        return found[0]
    raise BumpError(f"{relative}: no top-level info: block")


def read_copy_version(root, relative, kind):
    path = Path(root) / relative
    if not path.is_file():
        raise BumpError(f"{relative}: missing file")
    return read_mirror_text(_read_mirror_source(path, kind, relative), kind, relative)


def find_problems(root, expected=None):
    """One problem line per drifted/missing/unparsable copy; [] when in sync."""
    root = Path(root)
    if expected is None:
        expected = read_root_version(root)
    problems = []
    for relative, kind in DECLARED_COPIES:
        try:
            actual = read_copy_version(root, relative, kind)
        except (BumpError, OSError) as error:
            problems.append(str(error))
            continue
        if actual != expected:
            problems.append(f"{relative}: expected {expected}, got {actual}")
    return problems


def _rewritten_text(text, kind, relative, version):
    if kind == "plain":
        _read_plain(text, relative)
        return f"{version}\n"
    if kind == "pyproject":
        _toml_project_version(text, relative)
        found = _project_version_lines(text)
        if len(found) != 1:
            raise BumpError(
                f"{relative}: expected exactly one [project] version, "
                f"found {len(found)}"
            )
        lines = text.splitlines()
        index, match = found[0]
        lines[index] = (
            lines[index][: match.start(2)]
            + f'"{version}"'
            + lines[index][match.end(2) :]
        )
        rewritten = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        # PR284-delta4: unlike the JSON paths this had no post-rewrite reparse,
        # so a half-rewritten value was written and apply still exited 0.
        if _toml_project_version(rewritten, relative) != version:
            raise BumpError(f"{relative}: rewrite did not set the target version")
        return rewritten
    if kind == "python":
        found = list(PYTHON_VERSION_RE.finditer(text))
        if len(found) != 1:
            raise BumpError(
                f"{relative}: expected exactly one __version__, found {len(found)}"
            )
        match = found[0]
        return text[: match.start(2)] + f'"{version}"' + text[match.end(2) :]
    if kind == "json":
        # PR284-delta1: parse before and after, so malformed JSON aborts pre-write.
        read_mirror_text(text, kind, relative)
        found = list(JSON_VERSION_RE.finditer(text))
        if len(found) != 1:
            raise BumpError(
                f"{relative}: expected exactly one version key, found {len(found)}"
            )
        match = found[0]
        rewritten = text[: match.start(2)] + f'"{version}"' + text[match.end(2) :]
        if read_mirror_text(rewritten, kind, relative) != version:
            raise BumpError(f"{relative}: rewrite did not set the target version")
        return rewritten
    if kind == "json-lock":
        # PR284-delta1: rewrite only the two root fields, never dependency entries.
        _lock_versions(_parse_json(text, relative), relative)
        lines = text.splitlines()
        top = [i for i, line in enumerate(lines) if JSON_VERSION_RE.match(line)]
        opens = [i for i, line in enumerate(lines) if LOCK_ROOT_OPEN_RE.match(line)]
        if len(top) != 1 or len(opens) != 1:
            raise BumpError(f"{relative}: expected one top-level and root version")
        root_indexes = []
        for index in range(opens[0] + 1, len(lines)):
            if LOCK_NEXT_PACKAGE_RE.match(lines[index]):
                break
            if LOCK_ROOT_VERSION_RE.match(lines[index]):
                root_indexes.append(index)
        if len(root_indexes) != 1:
            raise BumpError(f"{relative}: expected exactly one root-package version")
        for index in (top[0], root_indexes[0]):
            regex = JSON_VERSION_RE if index == top[0] else LOCK_ROOT_VERSION_RE
            match = regex.match(lines[index])
            lines[index] = (
                lines[index][: match.start(2)]
                + f'"{version}"'
                + lines[index][match.end(2) :]
            )
        rewritten = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        if read_mirror_text(rewritten, kind, relative) != version:
            raise BumpError(f"{relative}: rewrite did not set the target version")
        return rewritten
    raise BumpError(f"{relative}: {kind} copies are generated, never hand-written")


def _default_runner(argv, cwd, env):
    return subprocess.run(
        argv, cwd=cwd, env=env, capture_output=True, text=True, check=False
    )


def regen_openapi(root, runner=None):
    """Regenerate the committed schema; its info.version follows the root."""
    root = Path(root)
    backend = root / "backend"
    if not (backend / "manage.py").is_file():
        raise BumpError(f"{OPENAPI_RELATIVE}: no backend/manage.py to regenerate with")
    argv = [
        sys.executable,
        "manage.py",
        "spectacular",
        "--color",
        "--validate",
        "--file",
        "docs/openapi.yaml",
    ]
    env = {**os.environ, "PYTHONHASHSEED": "0"}
    result = (runner or _default_runner)(argv, cwd=backend, env=env)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-2000:]
        raise BumpError(f"{OPENAPI_RELATIVE}: spectacular regen failed: {detail}")


def _write_atomic(path, text):
    # PR284-delta4: write-then-replace, so a crash never leaves a truncated
    # manifest behind where the old one parsed.
    # PR284-delta6: newline="\n" is explicit - with the default (None) Windows
    # text mode turns every "\n" into CRLF, which _read_plain then rejects.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        if path.exists():
            os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


def apply_version(root, version=None, skip_openapi=False, runner=None):
    """Sync every copy to `version` (default: the root stamp). Returns changed.

    All mirror rewrites are computed before any file is touched, and the
    OpenAPI regen runs last (its settings read the root stamp just written),
    so a failure cannot leave a silently half-synced tree unreported:
    whatever was not regenerated still shows up in `find_problems`.
    """
    root = Path(root)
    current = None
    try:
        current = read_root_version(root)
    except BumpError:
        if version is None:
            raise
    target = validate_version(version) if version is not None else current

    rewritten = {}
    for relative, kind in SYNC_MIRRORS:
        path = root / relative
        if not path.is_file():
            raise BumpError(f"{relative}: missing file")
        original = _read_mirror_source(path, kind, relative)
        rewritten[relative] = _rewritten_text(original, kind, relative, target)
        if rewritten[relative] == original:
            del rewritten[relative]

    # PR284-delta1: snapshot the old schema optionally, before any write.
    before = None
    if not skip_openapi:
        try:
            before = read_copy_version(root, OPENAPI_RELATIVE, "openapi")
        except (BumpError, OSError):
            before = None

    changed = []
    if current != target:
        _write_atomic(root / ROOT_RELATIVE, f"{target}\n")
        changed.append(ROOT_RELATIVE)
    for relative, text in rewritten.items():
        _write_atomic(root / relative, text)
        changed.append(relative)

    if not skip_openapi:
        regen_openapi(root, runner=runner)
        after = read_copy_version(root, OPENAPI_RELATIVE, "openapi")
        if after != target:
            raise BumpError(
                f"{OPENAPI_RELATIVE}: regenerated version {after}, expected {target}"
            )
        if before != after:
            changed.append(OPENAPI_RELATIVE)
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check or sync every version copy from the root VERSION."
    )
    parser.add_argument(
        "--root",
        default=str(REPO_ROOT),
        help="repository root holding VERSION (default: this script's repo)",
    )
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("check", help="fail when any copy drifts from VERSION")
    apply_parser = subparsers.add_parser(
        "apply", help="rewrite every copy (and the OpenAPI doc) to the version"
    )
    apply_parser.add_argument(
        "--version",
        help="MAJOR.MINOR.PATCH[-prerelease] to set in VERSION and every copy "
        "(default: sync copies to the existing VERSION)",
    )
    apply_parser.add_argument(
        "--skip-openapi",
        action="store_true",
        help="do not regenerate docs/openapi.yaml (check will report its drift)",
    )
    args = parser.parse_args(argv)
    root = Path(args.root)
    command = args.command or "check"

    if command == "check":
        try:
            expected = read_root_version(root)
        except BumpError as error:
            print(f"bump_version: {error}", file=sys.stderr)
            return 2
        problems = find_problems(root, expected)
        for problem in problems:
            print(f"bump_version: drift: {problem}", file=sys.stderr)
        if problems:
            return 1
        print(
            f"bump_version: all {len(DECLARED_COPIES)} copies match VERSION ({expected})"
        )
        return 0

    if args.version is not None:
        try:
            validate_version(args.version)
        except BumpError as error:
            print(f"bump_version: {error}", file=sys.stderr)
            return 2
    try:
        changed = apply_version(
            root, version=args.version, skip_openapi=args.skip_openapi
        )
    except BumpError as error:
        print(f"bump_version: {error}", file=sys.stderr)
        return 1
    if changed:
        for relative in changed:
            print(f"bump_version: synced {relative}")
    else:
        print("bump_version: already in sync")
    return 0


if __name__ == "__main__":
    sys.exit(main())

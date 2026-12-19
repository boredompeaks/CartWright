"""#74 ratchet: no new string-path patches in backend tests.

String-path ``patch("…")`` couples a test to a module layout: renaming the
module breaks the patch line even when the behaviour is unchanged.
``patch.object`` on the exact object the SUT resolves through is the
replacement (see ``docs/conventions.md``). This contract is AST-based, so
patch text inside docstrings or subprocess child-code strings is not a
patch site, and neither are ``patch.object``/``patch.dict`` nor DRF test
client ``.patch(`` HTTP calls.

The baselines below enumerate every remaining string-patch site as
``"<test file>::<target>": count``. They are
closed in both directions: a new site, or a silently removed baseline site,
fails here. Each slice of #74 converted sites and shrank its baseline; the
orders slice (slice 6, the final one) removed the last entries, so both
allowlists are now empty and the ratchet asserts zero string patches.
Internal roots are the backend apps; the
``COMMAND`` f-string targets are resolved through the module-level string
constant that defines them, exactly as at runtime.
"""

import ast
from collections import Counter
from pathlib import Path

from django.test import SimpleTestCase

BACKEND_ROOT = Path(__file__).resolve().parents[1]

_INTERNAL_ROOTS = frozenset(
    {
        "accounts",
        "cart",
        "common",
        "config",
        "ops",
        "orders",
        "products",
        "shipping",
    }
)

EXPECTED_INTERNAL_TOTAL = 0
EXPECTED_EXTERNAL_TOTAL = 0

INTERNAL_BASELINE = {}
EXTERNAL_BASELINE = {}


def _call_parts(func):
    parts = []
    node = func
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return list(reversed(parts))


def _module_string_constants(tree):
    constants = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    return constants


def _target_string(arg, constants):
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.JoinedStr):
        parts = []
        for value in arg.values:
            if isinstance(value, ast.Constant):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue) and isinstance(
                value.value, ast.Name
            ):
                parts.append(constants.get(value.value.id, "{" + value.value.id + "}"))
            else:
                parts.append("{?}")
        return "".join(parts)
    return None


def _string_patch_targets(source):
    """Targets of string-path patch calls in ``source``, in walk order."""
    tree = ast.parse(source)
    constants = _module_string_constants(tree)
    targets = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        parts = _call_parts(node.func)
        if parts == ["patch"] or parts[-2:] == ["mock", "patch"]:
            target = _target_string(node.args[0], constants)
            if target is not None:
                targets.append(target)
    return targets


def _discover_test_files():
    files = []
    for path in sorted(BACKEND_ROOT.rglob("*.py")):
        relative = path.relative_to(BACKEND_ROOT)
        if relative.as_posix() == "common/testing.py":
            continue
        if path.name.startswith("tests") or path.name.startswith("test_"):
            files.append(path)
    return files


def _scan_tree():
    internal = Counter()
    external = Counter()
    files = _discover_test_files()
    for path in files:
        relative = path.relative_to(BACKEND_ROOT).as_posix()
        for target in _string_patch_targets(path.read_text(encoding="utf-8")):
            key = relative + "::" + target
            if target.split(".")[0] in _INTERNAL_ROOTS:
                internal[key] += 1
            else:
                external[key] += 1
    return files, internal, external


def _diff_message(label, actual, expected):
    added = {
        key: actual[key]
        for key in sorted(actual)
        if actual[key] != expected.get(key, 0)
    }
    removed = {
        key: expected[key]
        for key in sorted(expected)
        if expected[key] != actual.get(key, 0)
    }
    return (
        label + " string-patch baseline mismatch (ratchet: convert sites to "
        "patch.object and shrink the baseline, never grow it). "
        f"new/changed: {added!r}; missing/changed: {removed!r}"
    )


class ScannerControlTests(SimpleTestCase):
    """The instrument itself, measured against synthetic sources."""

    def test_detects_internal_string_and_fstring_patches(self):
        source = (
            "import mock\n"
            "COMMAND = 'orders.management.commands.reconcile_refund_attempts'\n"
            "mock.patch('orders.services.get_health')\n"
            "patch(f'{COMMAND}.get_provider_adapter')\n"
        )
        self.assertEqual(
            _string_patch_targets(source),
            [
                "orders.services.get_health",
                "orders.management.commands.reconcile_refund_attempts"
                ".get_provider_adapter",
            ],
        )

    def test_patch_object_and_http_patch_are_not_string_patches(self):
        source = (
            "from unittest.mock import patch\n"
            "patch.object(thing, 'attr')\n"
            "patch.dict(settings, {'X': 1})\n"
            "self.client.patch('/api/v1/store/orders/')\n"
            "client.patch('/api/v1/store/cart/')\n"
        )
        self.assertEqual(_string_patch_targets(source), [])

    def test_patch_text_in_docstring_or_child_code_string_is_not_a_site(self):
        source = (
            '"""Example only: patch("orders.services.get_health")"""\n'
            "child = 'patch(\"ops.services._shipping_configured\")'\n"
        )
        self.assertEqual(_string_patch_targets(source), [])


class RatchetTests(SimpleTestCase):
    def test_baseline_literals_match_the_enumerated_allowlists(self):
        self.assertEqual(sum(INTERNAL_BASELINE.values()), EXPECTED_INTERNAL_TOTAL)
        self.assertEqual(sum(EXTERNAL_BASELINE.values()), EXPECTED_EXTERNAL_TOTAL)

    def test_scan_reaches_the_whole_test_tree(self):
        files, internal, external = _scan_tree()
        self.assertGreaterEqual(len(files), 141)
        self.assertEqual(sum(internal.values()), 0)
        self.assertEqual(sum(external.values()), 0)

    def test_no_new_internal_string_patches_beyond_the_baseline(self):
        _files, internal, _external = _scan_tree()
        self.assertEqual(sum(internal.values()), 0)
        self.assertEqual(
            dict(internal),
            dict(INTERNAL_BASELINE),
            _diff_message("internal", internal, INTERNAL_BASELINE),
        )

    def test_no_new_external_string_patches_beyond_the_baseline(self):
        _files, _internal, external = _scan_tree()
        self.assertEqual(sum(external.values()), 0)
        self.assertEqual(
            dict(external),
            dict(EXTERNAL_BASELINE),
            _diff_message("external", external, EXTERNAL_BASELINE),
        )

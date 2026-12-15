"""#74 ratchet: no new string-path patches in backend tests.

String-path ``patch("…")`` couples a test to a module layout: renaming the
module breaks the patch line even when the behaviour is unchanged.
``patch.object`` on the exact object the SUT resolves through is the
replacement (see ``docs/conventions.md``). This contract is AST-based, so
patch text inside docstrings or subprocess child-code strings is not a
patch site, and neither are ``patch.object``/``patch.dict`` nor DRF test
client ``.patch(`` HTTP calls.

The baselines below enumerate every remaining string-patch site as
``"<test file>::<target>": count`` at slice 1 (ops pilot) of #74. They are
closed in both directions: a new site, or a silently removed baseline site,
fails here. Each follow-up slice converts sites and shrinks its baseline;
the final slice deletes both. Internal roots are the backend apps; the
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

EXPECTED_INTERNAL_TOTAL = 127
EXPECTED_EXTERNAL_TOTAL = 29

INTERNAL_BASELINE = {
    "accounts/tests.py::accounts.views.Address.objects.select_for_update": 1,
    "accounts/tests.py::accounts.views.OutstandingToken.objects.select_for_update": 2,
    "accounts/tests.py::accounts.views._send_verification_email": 3,
    "accounts/tests.py::common.notifications.send_email": 2,
    "accounts/tests_totp_code.py::common.totp.now": 2,
    "accounts/tests_totp_encryption.py::common.totp.now": 1,
    "orders/tests.py::orders.events.notifications.enqueue": 8,
    "orders/tests.py::orders.views.payment.commit_order_sale": 1,
    "orders/tests_cod_states.py::orders.views.payment.get_provider_adapter": 2,
    "orders/tests_cod_states.py::shipping.lifecycle.cancel_shipment_booking": 1,
    "orders/tests_gate0_refund_race.py::orders.refunds.refund_payment": 2,
    "orders/tests_guest_claim.py::orders.views.guest_claim.notifications.enqueue_durable": 1,
    "orders/tests_guest_complete.py::common.notifications.send_email": 1,
    "orders/tests_held_capture.py::orders.inventory.timezone.now": 1,
    "orders/tests_held_capture.py::orders.views.payment.commit_order_sale": 1,
    "orders/tests_provider_verify.py::orders.views.payment.commit_order_sale": 2,
    "orders/tests_refund_fsm.py::orders.refunds.get_provider_adapter": 12,
    "orders/tests_refund_fsm.py::orders.refunds.refund_payment": 1,
    "orders/tests_refund_reconcile.py::orders.management.commands.reconcile_refund_attempts.get_provider_adapter": 3,
    "orders/tests_refund_reconcile.py::orders.management.commands.reconcile_refund_attempts.timezone.now": 1,
    "orders/tests_refund_reconcile.py::orders.refunds._execute_reservation": 1,
    "orders/tests_refund_reconcile.py::orders.refunds.get_provider_adapter": 3,
    "orders/tests_refund_reconcile.py::orders.refunds.refund_payment": 6,
    "orders/tests_refund_requests.py::orders.refunds.refund_payment": 1,
    "orders/tests_refunds.py::orders.refunds.get_provider_adapter": 2,
    "orders/tests_refunds.py::orders.refunds.log_api_action": 3,
    "orders/tests_refunds.py::orders.refunds.refund_payment": 2,
    "orders/tests_returns.py::orders.admin.ensure_refund_capability": 1,
    "orders/tests_returns.py::orders.returns.hooks_for": 3,
    "orders/tests_variant_authority.py::orders.inventory.Cart": 1,
    "orders/tests_webhooks.py::orders.views.payment._reconcile_recorded_refunds": 1,
    "orders/tests_webhooks.py::orders.webhooks.notifications.enqueue": 1,
    "products/test_restock.py::common.notifications._dedup_key": 2,
    "products/test_restock.py::common.notifications.enqueue": 1,
    "products/test_restock.py::common.notifications.send_email": 7,
    "shipping/tests_delhivery.py::shipping.delhivery.requests.request": 4,
    "shipping/tests_delhivery.py::shipping.delhivery.timezone.now": 2,
    "shipping/tests_delhivery.py::shipping.views.get_adapter_for_code": 1,
    "shipping/tests_shiprocket.py::shipping.lifecycle.cancel_shipment_booking": 1,
    "shipping/tests_shiprocket.py::shipping.shiprocket.requests.request": 3,
    "shipping/tests_shiprocket.py::shipping.views.get_adapter_for_code": 1,
    "shipping/tests_tracking.py::shipping.admin.sync_order_status": 1,
    "tests/test_alerts.py::common.models.AuditEvent.objects.filter": 2,
    "tests/test_alerts.py::common.notifications.send_email": 3,
    "tests/test_alerts.py::ops.views.get_health": 1,
    "tests/test_audit_log.py::common.models.current_request_id": 1,
    "tests/test_email_send_probe.py::common.notifications.send_email": 1,
    "tests/test_error_envelope.py::common.errors.settings": 2,
    "tests/test_error_envelope.py::ops.views.get_health": 2,
    "tests/test_mfa.py::common.permissions.CAPABILITY_ROLES": 1,
    "tests/test_mfa.py::common.permissions.MFA_REQUIRED_CAPABILITIES": 2,
    "tests/test_notification_outbox.py::common.notifications.NotificationOutbox.objects.create": 1,
    "tests/test_notification_outbox.py::orders.events.notifications.enqueue": 1,
    "tests/test_notification_refund_return_durable.py::ops.alerts.notify_background_job_failure": 6,
    "tests/test_notification_refund_return_durable.py::orders.models.Order.objects.filter": 1,
    "tests/test_notifications.py::common.notifications.send_email": 2,
    "tests/test_sentry_send_probe.py::common.sentry.init_sentry": 5,
}

EXTERNAL_BASELINE = {
    "accounts/tests.py::django.core.signing.time.time": 1,
    "accounts/tests.py::time.time": 1,
    "orders/tests.py::razorpay.Client": 2,
    "orders/tests_mint_sentinel.py::razorpay.Client": 1,
    "orders/tests_provider_adapter.py::razorpay.Client": 1,
    "orders/tests_provider_adapter.py::razorpay.client.requests.Session": 1,
    "orders/tests_refunds.py::razorpay.Client": 1,
    "orders/tests_refunds.py::razorpay.client.requests.Session": 1,
    "orders/tests_variant_authority.py::razorpay.Client": 1,
    "orders/tests_webhooks.py::celery.beat.Scheduler.tick": 1,
    "products/test_variant.py::django.db.models.Model.save": 2,
    "products/tests.py::django.db.models.Model.save": 1,
    "shipping/tests_tracking.py::urllib.request.urlopen": 1,
    "tests/test_alerts.py::django.db.models.fields.timezone.now": 1,
    "tests/test_audit_log.py::django.utils.timezone.now": 1,
    "tests/test_backup_db.py::django.db.connections": 1,
    "tests/test_backup_db.py::django.db.transaction.atomic": 1,
    "tests/test_celery_scheduling.py::sys.stdout": 1,
    "tests/test_e2e_concurrency.py::razorpay.Client": 3,
    "tests/test_email_send_probe.py::smtplib.SMTP": 2,
    "tests/test_error_tracking.py::urllib.request.urlopen": 1,
    "tests/test_mfa.py::django.core.signing.time.time": 2,
    "tests/test_settings_security.py::smtplib.SMTP": 1,
}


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
            "self.client.patch('/api/orders/')\n"
            "client.patch('/api/cart/')\n"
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
        self.assertGreater(sum(internal.values()), 0)
        self.assertGreater(sum(external.values()), 0)

    def test_no_new_internal_string_patches_beyond_the_baseline(self):
        _files, internal, _external = _scan_tree()
        self.assertEqual(sum(internal.values()), 127)
        self.assertEqual(
            dict(internal),
            dict(INTERNAL_BASELINE),
            _diff_message("internal", internal, INTERNAL_BASELINE),
        )

    def test_no_new_external_string_patches_beyond_the_baseline(self):
        _files, _internal, external = _scan_tree()
        self.assertEqual(sum(external.values()), 29)
        self.assertEqual(
            dict(external),
            dict(EXTERNAL_BASELINE),
            _diff_message("external", external, EXTERNAL_BASELINE),
        )

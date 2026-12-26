"""Deployment checks: alerting channels (AUD-006) and local-only settings.

Registered from ``ops.apps.OpsConfig.ready``. A production-shaped boot with
neither an error-tracking DSN nor an alert recipient currently looks healthy;
these Error-level checks make ``manage.py check``, ``makemigrations`` and
``migrate`` exit non-zero instead. Commands that filter checks by tag, notably
``collectstatic`` (which runs only ``Tags.staticfiles``), do not evaluate these
untagged checks and therefore do not abort. Messages name the key and the
runbook section only - never a DSN, a DSN fragment or a recipient address. A
host may deliberately bypass them with ``SILENCED_SYSTEM_CHECKS`` or
``--skip-checks``; docs/deploy-runbook.md documents that decision.
"""

from django.conf import settings
from django.core.checks import Error, register

from common import notifications

from .alerts import (
    _recipients,
    check_backup_age,
    check_notification_backlog,
    dead_letter_alert,
)
from .services import check_integration_health
from .tasks import queue_notification_persist_failure_alert

# The dead-letter alert lives in ops (ops -> common is the layer direction);
# common.notifications dispatches through this slot. Registered on import, the
# same boot seam as the checks below.
notifications.register_dead_letter_hook(dead_letter_alert)
# Intent-write failures have no row to replay and must not send SMTP on the
# request path, so the request only queues the worker task.
notifications.register_persist_failure_hook(queue_notification_persist_failure_alert)
# Post-drain alert surface: the drain command calls these after every
# non-status pass, so beat and a cron deployment share one tick and /health/
# stays side-effect-free. Registration lives here, not in common.
notifications.register_post_drain_hook(check_notification_backlog)
notifications.register_post_drain_hook(check_integration_health)
notifications.register_post_drain_hook(check_backup_age)

# The app's two non-deployed environment names (the same allowlist seed_demo
# refuses outside of). Kept local: importing a management command from an app
# config would drag its model imports into every boot, and common/ is outside
# this task's scope.
_NON_PRODUCTION_ENVIRONMENTS = frozenset({"local", "ci"})
# "testserver" is what the test runner appends to ALLOWED_HOSTS.
_THIS_MACHINE_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]", "testserver"})
_CONSOLE_EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"


def _production_shaped() -> bool:
    """A real deployment is a non-debug boot that names an environment outside
    the local/ci allowlist; both signals are the app's existing boot guards."""
    return (
        not settings.DEBUG and settings.DJANGO_ENV not in _NON_PRODUCTION_ENVIRONMENTS
    )


@register()
def _alerting_configuration_check(app_configs, **kwargs):
    """One Error per silent channel when the boot is production-shaped."""
    if not _production_shaped():
        return []

    errors = []
    if not settings.SENTRY_DSN.strip():
        errors.append(
            Error(
                "SENTRY_DSN is unset in a production-shaped deployment, so "
                "error events never leave this process. Set SENTRY_DSN to the "
                "project's ingest DSN (docs/deploy-runbook.md, 'Error tracking "
                "and uptime').",
                hint=(
                    "Then run 'python manage.py sentry_send_probe --send' and "
                    "confirm the probe event in the Sentry project."
                ),
                id="ops.E001",
            )
        )
    if not _recipients():
        errors.append(
            Error(
                "ALERT_RECIPIENTS resolves to no addresses in a "
                "production-shaped deployment, so every admin alert is "
                "silently disabled. Set ALERT_RECIPIENTS to your staff "
                "mailboxes (docs/deploy-runbook.md, 'Email delivery "
                "verification').",
                hint=(
                    "Then run 'python manage.py email_send_probe --send' and "
                    "confirm the mail arrives."
                ),
                id="ops.E002",
            )
        )
    return errors


@register()
def _local_trial_settings_check(app_configs, **kwargs):
    """Stop a local-trial .env from being released as a real deployment."""
    if settings.DEBUG:
        return []

    errors = []
    if settings.DJANGO_ENV == "local" and (
        set(settings.ALLOWED_HOSTS) - _THIS_MACHINE_HOSTS
    ):
        errors.append(
            Error(
                "DJANGO_ENV=local is only for a store reached on this machine, "
                "but DJANGO_ALLOWED_HOSTS names other hosts.",
                hint=(
                    "For a real deployment set DJANGO_ENV=production and remove "
                    "the local trial lines from .env (see README.md)."
                ),
                id="ops.E003",
            )
        )
    if (
        settings.DJANGO_ENV == "production"
        and settings.EMAIL_BACKEND == _CONSOLE_EMAIL_BACKEND
    ):
        errors.append(
            Error(
                "EMAIL_BACKEND is the console backend in production: no mail is "
                "sent and reset links are written to the logs.",
                hint="Remove EMAIL_BACKEND from .env and set the EMAIL_* SMTP keys.",
                id="ops.E004",
            )
        )
    return errors

"""Deployment checks: alerting channels (AUD-006) and transport settings.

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

import os

from django.conf import settings
from django.core.checks import Error, Warning, register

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
def _transport_settings_check(app_configs, **kwargs):
    """Warn, never refuse: a proxy in front may own TLS and the redirect."""
    if not _production_shaped():
        return []

    relaxed = [
        name
        for name, off in (
            ("SECURE_SSL_REDIRECT=false", not settings.SECURE_SSL_REDIRECT),
            ("SECURE_HSTS_SECONDS=0", not settings.SECURE_HSTS_SECONDS),
            ("NUM_PROXIES=0", not settings.REST_FRAMEWORK["NUM_PROXIES"]),
        )
        if off
    ]
    if not relaxed:
        return []
    return [
        Warning(
            f"Local-trial transport settings in a deployment: {', '.join(relaxed)}.",
            hint=(
                "Remove them from .env unless your proxy redirects to HTTPS and "
                "sends HSTS. Behind a proxy NUM_PROXIES=0 puts every customer "
                "in one rate limit."
            ),
            id="ops.W001",
        )
    ]


@register()
def _job_queue_settings_check(app_configs, **kwargs):
    """Warn, never refuse: a Redis on localhost is valid on a single host."""
    if not _production_shaped() or settings.CELERY_TASK_ALWAYS_EAGER:
        return []

    defaulted = [
        name
        for name in ("CELERY_BROKER_URL", "CELERY_RESULT_BACKEND")
        if not (os.getenv(name) or os.getenv("REDIS_URL") or "").strip()
    ]
    if not defaulted:
        return []
    return [
        Warning(
            f"{', '.join(defaulted)} fall back to redis://localhost:6379/0.",
            hint=(
                "Set REDIS_URL unless Redis runs on this host; in a container "
                "localhost is the container itself and queued jobs fail."
            ),
            id="ops.W002",
        )
    ]

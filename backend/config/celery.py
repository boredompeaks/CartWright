"""The Celery app for the scheduled sweeps and outbox drain.

Configuration stays env-driven and is resolved lazily, so importing this module opens
no broker connection.
"""

import os

from celery import Celery
from celery.signals import beat_init

# setdefault, not assignment, so an explicit DJANGO_SETTINGS_MODULE override survives.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# The app name makes `celery -A config` resolve through `config/__init__.py`'s re-export.
app = Celery("config")

# Passing the settings module keeps configuration lazy (no broker at import), and the
# namespace maps CELERY_* keys to celery's own names.
app.config_from_object("django.conf:settings", namespace="CELERY")


def install_money_path_beat_schedule(sender, **kwargs):
    """Install the money-path entries when the beat process starts.

    ``beat_init`` fires before the scheduler reads ``app.conf.beat_schedule``,
    so the recorded-capture drain is a first-class periodic entry in
    production while the base sweep set stays declarative in settings.
    task: T-20261206-005
    """
    from django.conf import settings

    sender.app.conf.beat_schedule.update(settings.CELERY_BEAT_EXTRA_SCHEDULE)


beat_init.connect(install_money_path_beat_schedule)

# Autodiscovery is lazy: task modules import at worker boot, not on every management
# command, and an import error surfaces there rather than mid-migration.
app.autodiscover_tasks()

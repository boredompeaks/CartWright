"""The Celery app for the scheduled sweeps and outbox drain.

Configuration stays env-driven and is resolved lazily, so importing this module opens
no broker connection.
"""

import os

from celery import Celery
from celery.signals import beat_init, celeryd_init
from django.conf import settings

from common.connection_budget import APP_NAME, current_budget

# setdefault, not assignment, so an explicit DJANGO_SETTINGS_MODULE override survives.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
# Names our PostgreSQL sessions, so the connection budget can tell them apart.
os.environ.setdefault("PGAPPNAME", APP_NAME)

# The app name makes `celery -A config` resolve through `config/__init__.py`'s re-export.
app = Celery("config")

# Passing the settings module keeps configuration lazy (no broker at import), and the
# namespace maps CELERY_* keys to celery's own names.
app.config_from_object("django.conf:settings", namespace="CELERY")


def install_money_path_beat_schedule(sender, **kwargs):
    """Install the money-path entries into the live beat scheduler.

    Celery constructs the scheduler and merges ``app.conf.beat_schedule``
    before it emits ``beat_init``, so updating the app config here is too late:
    the tick loop reads ``sender.scheduler.schedule``. ``update_from_dict``
    adds the money-path entries to that already-constructed scheduler.
    task: T-20261206-005
    """
    sender.scheduler.update_from_dict(settings.CELERY_BEAT_EXTRA_SCHEDULE)


beat_init.connect(install_money_path_beat_schedule)


def size_worker_pool(conf, **kwargs):
    """Cap the pool by the connection budget, not the host's CPU count."""
    conf.worker_concurrency = current_budget().celery_concurrency


celeryd_init.connect(size_worker_pool)

# Autodiscovery is lazy: task modules import at worker boot, not on every management
# command, and an import error surfaces there rather than mid-migration.
app.autodiscover_tasks()

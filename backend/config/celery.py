"""The Celery app for the scheduled sweeps and outbox drain.

Configuration stays env-driven and is resolved lazily, so importing this module opens
no broker connection.
"""

import os

from celery import Celery
from celery.signals import beat_init, worker_process_shutdown, worker_ready
from django.conf import settings

# setdefault, not assignment, so an explicit DJANGO_SETTINGS_MODULE override survives.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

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


def start_metrics_exporter(**kwargs):
    # Imported at signal time: this module loads before Django is set up.
    from common.metrics_server import start_worker_exporter

    start_worker_exporter()


def drop_child_gauges(pid=None, **kwargs):
    from common.metrics_server import mark_child_dead

    mark_child_dead(pid)


worker_ready.connect(start_metrics_exporter)
worker_process_shutdown.connect(drop_child_gauges)

# Autodiscovery is lazy: task modules import at worker boot, not on every management
# command, and an import error surfaces there rather than mid-migration.
app.autodiscover_tasks()

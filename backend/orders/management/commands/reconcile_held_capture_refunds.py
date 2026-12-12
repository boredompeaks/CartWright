"""``manage.py reconcile_held_capture_refunds``.

Re-enqueues held-capture auto-refund intents that never reached a worker
(crash after the reserved PENDING row committed but before its Celery
task was published, or a lost task). The scheduled
``orders.tasks.reconcile_held_capture_refunds`` beat tick and an
operator's manual run are this one implementation.
"""

from django.core.management.base import BaseCommand

from orders.held_auto_refund import reconcile_held_capture_refunds


class Command(BaseCommand):
    help = "Re-enqueue unsettled held-capture auto-refund intents."

    def handle(self, *args, **options):
        enqueued = reconcile_held_capture_refunds()
        self.stdout.write(f"reconciled {enqueued} held-capture auto-refund intent(s)")

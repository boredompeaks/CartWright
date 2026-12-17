"""``manage.py heal_stranded_captures``.

One healer pass over pending-payment orders that carry captured gateway
money (defect D2, parent #86). The scheduled ``orders.tasks.heal_stranded_captures``
beat tick and an operator's manual run are this one implementation; the
counts are the pass's metrics.
"""

from django.core.management.base import BaseCommand

from orders.strand_healer import heal_stranded_captures


class Command(BaseCommand):
    help = (
        "Resolve stranded captures: complete the sale through the shared "
        "capture path, or bind the capture held for refund."
    )

    def handle(self, *args, **options):
        summary = heal_stranded_captures()
        self.stdout.write(
            "heal_stranded_captures "
            + " ".join(f"{key}={value}" for key, value in summary.as_dict().items())
        )

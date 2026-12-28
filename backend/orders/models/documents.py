from django.db import models

from .order import Order


class NumberedDocument(models.Model):
    """A consecutively numbered GST document with its content frozen."""

    financial_year = models.CharField(max_length=5)
    sequence = models.PositiveIntegerField()
    number = models.CharField(max_length=16, unique=True)
    issued_on = models.DateField()
    data = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(
                fields=("financial_year", "sequence"),
                name="%(class)s_year_sequence",
            )
        ]

    def __str__(self):
        return self.number


class Invoice(NumberedDocument):
    order = models.OneToOneField(
        Order, on_delete=models.PROTECT, related_name="invoice"
    )


class CreditNote(NumberedDocument):
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name="credit_notes"
    )
    # The event credited: "refund:<provider id>", "return:<pk>" or "closed:<pk>".
    # Not a key to Refund: recovery deletes and replaces refund rows, and the
    # provider's id is what stays with the money.
    source_key = models.CharField(max_length=120, unique=True)

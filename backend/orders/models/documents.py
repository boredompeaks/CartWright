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


class DocumentRefusal(models.Model):
    """Why the sweep could not yet issue a GST document for an order."""

    class Kind(models.TextChoices):
        INVOICE = "invoice", "Invoice"
        CREDIT_NOTE = "credit_note", "Credit note"

    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="document_refusals"
    )
    kind = models.CharField(max_length=12, choices=Kind.choices)
    reason = models.CharField(max_length=200)
    attempted_at = models.DateTimeField()

    class Meta:
        verbose_name = "GST document problem"
        constraints = [
            models.UniqueConstraint(
                fields=("order", "kind"), name="documentrefusal_order_kind"
            )
        ]

    def __str__(self):
        return f"{self.get_kind_display()} for order {self.order_id}"

"""GST credit notes for processed refunds of invoiced orders.

The amount and tax of each note are the refund's stored figures; they are only
split across the invoice's lines, never recomputed.
"""

from decimal import ROUND_FLOOR, Decimal

from .invoices import InvoiceUnavailable, create_numbered, issue_invoice
from .models import (
    CreditNote,
    Invoice,
    Refund,
    RefundRequest,
    RefundRequestStatus,
    ReturnRequestLine,
)
from .tax import REQUEST_KEY_PREFIX, RETURN_KEY_PREFIX

_PAISA = Decimal("0.01")


def issue_credit_notes(order):
    """Every credit note of ``order``, numbering any refund that lacks one."""
    refunds = list(order.refunds.filter(status=Refund.Status.PROCESSED).order_by("pk"))
    if not refunds:
        raise InvoiceUnavailable("no refund has been processed for this order")
    invoice = Invoice.objects.filter(order=order).first() or issue_invoice(order)
    for refund in refunds:
        _issue(order, invoice, refund)
    return list(invoice.credit_notes.order_by("financial_year", "sequence"))


def _issue(order, invoice, refund):
    key = refund.gateway_refund_id
    if not key:
        raise InvoiceUnavailable("a refund has no payment provider reference yet")
    if CreditNote.objects.filter(gateway_refund_id=key).exists():
        return
    earlier = [note.data for note in invoice.credit_notes.all()]
    for field, value in (("total", refund.amount), ("tax_total", refund.tax_amount)):
        credited = value + sum(Decimal(data[field]) for data in earlier)
        if credited > Decimal(invoice.data[field]):
            raise InvoiceUnavailable("the refunds add up to more than the invoice")
    create_numbered(
        CreditNote,
        "CN",
        {"gateway_refund_id": key},
        invoice=invoice,
        data=_snapshot(order, invoice, refund),
    )


def _snapshot(order, invoice, refund):
    original = invoice.data
    lines = original["lines"]
    named = _named_lines(order, refund.idempotency_key or "")
    shares = named or {index: (Decimal(1), "") for index in range(len(lines))}
    picked = [(lines[index], *share) for index, share in sorted(shares.items())]

    amounts = _allocate(
        refund.amount, [Decimal(line["amount"]) * part for line, part, _ in picked]
    )
    taxes = iter(
        _allocate(
            refund.tax_amount,
            [
                Decimal(tax["amount"]) * part
                for line, part, _ in picked
                for tax in line["taxes"]
            ],
        )
    )
    credited = []
    for (line, _, quantity), amount in zip(picked, amounts, strict=True):
        split = [{**tax, "amount": str(next(taxes))} for tax in line["taxes"]]
        taxable = amount - sum(Decimal(tax["amount"]) for tax in split)
        if taxable < 0:
            raise InvoiceUnavailable("this refund cannot be split across the invoice")
        if amount:
            credited.append(
                {
                    **line,
                    "quantity": quantity,
                    "taxable": str(taxable),
                    "amount": str(amount),
                    "taxes": split,
                }
            )
    return {
        **original,
        "title": "Credit Note",
        "number_label": "Credit note",
        "against": f"{invoice.number} dated {invoice.issued_on:%d-%m-%Y}",
        "lines": credited,
        "discount": "0.00",
        "rounding": "0.00",
        "tax_total": str(refund.tax_amount),
        "total": str(refund.amount),
    }


def _named_lines(order, key):
    """``{invoice line: (share of it, quantity)}`` for the items a refund names.

    Empty when the refund names none, so it spreads over the whole invoice.
    """
    items = list(order.items.order_by("pk"))
    index = {item.pk: position for position, item in enumerate(items)}
    pk = key.removeprefix(RETURN_KEY_PREFIX)
    if pk != key and pk.isdecimal():
        returned = ReturnRequestLine.objects.filter(
            return_request_id=pk, return_request__order=order
        ).select_related("order_item")
        return {
            index[row.order_item_id]: (
                Decimal(row.quantity_returned) / row.order_item.quantity,
                str(row.quantity_returned),
            )
            for row in returned
        }
    pk = key.removeprefix(REQUEST_KEY_PREFIX)
    if pk != key and pk.isdecimal():
        requests = RefundRequest.objects.filter(order=order)
        request = requests.filter(pk=pk).first()
        if request is None:
            return {}
        named = set(request.items or ())
        for earlier in requests.filter(
            status=RefundRequestStatus.APPROVED, pk__lt=request.pk
        ):
            named -= set(earlier.items or ())
        return {
            index[item.pk]: (Decimal(1), str(item.quantity))
            for item in items
            if item.pk in named
        }
    return {}


def _allocate(total, weights):
    """``total`` split by ``weights`` into paise that add back to it exactly."""
    whole = sum(weights)
    if not whole:
        return [
            total if not position else Decimal("0.00")
            for position in range(len(weights))
        ]
    exact = [total * weight / whole for weight in weights]
    shares = [value.quantize(_PAISA, rounding=ROUND_FLOOR) for value in exact]
    spare = int((total - sum(shares)) / _PAISA)
    by_remainder = sorted(
        range(len(weights)), key=lambda position: shares[position] - exact[position]
    )
    for position in by_remainder[:spare]:
        shares[position] += _PAISA
    return shares

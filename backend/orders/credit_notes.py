"""GST credit notes for processed refunds of invoiced orders.

The amount and tax of each note are the refund's stored figures; they are only
split across the invoice's lines, never recomputed.
"""

from decimal import ROUND_FLOOR, Decimal

from .invoices import InvoiceUnavailable, create_numbered, issue_invoice
from .models import (
    CreditNote,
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
    # A sale refunded before anyone downloaded its invoice still needs one on record.
    invoice = issue_invoice(order, for_credit_note=True)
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
    left, left_tax = _uncredited(invoice)
    named = _named_lines(order, refund.idempotency_key or "")
    amounts = _spread(refund.amount, lines, left, named)
    weights = _tax_weights(amounts, left, left_tax)
    if refund.tax_amount and named and not any(weights):
        # The named items carry no tax, so the tax cannot belong to them alone.
        named = {}
        amounts = _spread(refund.amount, lines, left, named)
        weights = _tax_weights(amounts, left, left_tax)
    if refund.tax_amount and not any(weights):
        raise InvoiceUnavailable("this refund cannot be split across the invoice")
    taxes = iter(_allocate(refund.tax_amount, weights))
    credited = []
    for index, (line, amount) in enumerate(zip(lines, amounts, strict=True)):
        split = [{**tax, "amount": str(next(taxes))} for tax in line["taxes"]]
        taxable = amount - sum(Decimal(tax["amount"]) for tax in split)
        if taxable < 0:
            raise InvoiceUnavailable("this refund cannot be split across the invoice")
        if amount:
            credited.append(
                {
                    **line,
                    "line": index,
                    "quantity": named.get(index, (None, ""))[1],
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


def _uncredited(invoice):
    """What each invoice line, and each of its taxes, has not yet been credited."""
    lines = invoice.data["lines"]
    left = [Decimal(line["amount"]) for line in lines]
    left_tax = [[Decimal(tax["amount"]) for tax in line["taxes"]] for line in lines]
    for note in invoice.credit_notes.all():
        for line in note.data["lines"]:
            left[line["line"]] -= Decimal(line["amount"])
            for position, tax in enumerate(line["taxes"]):
                left_tax[line["line"]][position] -= Decimal(tax["amount"])
    none = Decimal("0.00")
    return (
        [max(value, none) for value in left],
        [[max(value, none) for value in taxes] for taxes in left_tax],
    )


def _spread(total, lines, left, named):
    """``total`` over the lines: the named items first, then whatever is left.

    A return that completes an order also refunds shipping, which is a line of
    its own, so money beyond the named items moves on to the other lines.
    """
    none = Decimal("0.00")
    if named:
        first = [
            min(
                room,
                (Decimal(line["amount"]) * named[index][0]).quantize(_PAISA),
            )
            if index in named
            else none
            for index, (line, room) in enumerate(zip(lines, left, strict=True))
        ]
        others = [none if index in named else room for index, room in enumerate(left)]
        spare = [
            room - first[index] if index in named else none
            for index, room in enumerate(left)
        ]
        # A few paise over the named items is rounding, not shipping.
        tiers = [first, others, spare]
        if 0 < total - sum(first) <= _PAISA * len(lines):
            tiers = [first]
    else:
        tiers = [left]
    amounts = [none] * len(lines)
    rest = total
    for tier in tiers:
        take = min(rest, sum(tier))
        if take:
            amounts = [
                a + b for a, b in zip(amounts, _allocate(take, tier), strict=True)
            ]
            rest -= take
    if rest:
        # The invoice's own rounding line: paise that belong to no line.
        base = tiers[0] if any(tiers[0]) else [Decimal(x["amount"]) for x in lines]
        amounts = [a + b for a, b in zip(amounts, _allocate(rest, base), strict=True)]
    return amounts


def _tax_weights(amounts, left, left_tax):
    """Each tax's part of what is being credited on its line, flattened."""
    return [
        tax * amount / room if room else Decimal(0)
        for amount, room, taxes in zip(amounts, left, left_tax, strict=True)
        for tax in taxes
    ]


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
        # The requests already approved when this refund's tax was computed.
        approved = requests.filter(status=RefundRequestStatus.APPROVED)
        if request.decided_at:
            approved = approved.filter(decided_at__lt=request.decided_at)
        for earlier in approved.exclude(pk=request.pk):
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
        return [Decimal("0.00")] * len(weights)
    exact = [total * weight / whole for weight in weights]
    shares = [value.quantize(_PAISA, rounding=ROUND_FLOOR) for value in exact]
    spare = int((total - sum(shares)) / _PAISA)
    by_remainder = sorted(
        range(len(weights)), key=lambda position: shares[position] - exact[position]
    )
    for position in by_remainder[:spare]:
        shares[position] += _PAISA
    return shares

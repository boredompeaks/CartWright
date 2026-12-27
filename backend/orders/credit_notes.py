"""GST credit notes: one for each event that reverses an invoiced sale.

Online payments are reversed by a processed refund, whose stored amount and tax
are only split across the invoice lines. Cash on delivery has no refund record,
so a refused, cancelled or returned parcel is valued from the invoice itself.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal

from .invoices import InvoiceUnavailable, create_numbered, issue_invoice, local_day
from .models import (
    CreditNote,
    Invoice,
    Refund,
    RefundRequest,
    RefundRequestStatus,
    ReturnRequest,
    ReturnRequestLine,
)
from .state import PAYMENT_METHOD_COD
from .tax import REQUEST_KEY_PREFIX, RETURN_KEY_PREFIX

_PAISA = Decimal("0.01")


@dataclass(frozen=True)
class _Reversal:
    """``amount`` and ``tax`` are None when no refund recorded them."""

    key: str
    when: datetime
    named: dict
    amount: Decimal | None = None
    tax: Decimal | None = None
    everything: bool = False


def issue_credit_notes(order):
    """Every credit note of ``order``, creating any that are due."""
    reversals = _reversals(order)
    if reversals:
        invoice = Invoice.objects.filter(order=order).first()
        if invoice is None and not (order.shipped_at or order.delivered_at):
            raise InvoiceUnavailable("nothing was invoiced, so nothing to credit")
        invoice = invoice or issue_invoice(order)
        for reversal in reversals:
            _issue(invoice, reversal)
    notes = list(
        CreditNote.objects.filter(invoice__order=order).order_by(
            "financial_year", "sequence"
        )
    )
    if not notes:
        raise InvoiceUnavailable("nothing on this order has been credited")
    return notes


def _reversals(order):
    found = []
    for refund in order.refunds.filter(status=Refund.Status.PROCESSED):
        if not refund.gateway_refund_id:
            raise InvoiceUnavailable("a refund has no payment provider reference yet")
        found.append(
            _Reversal(
                f"refund:{refund.gateway_refund_id}",
                refund.updated_at,
                _named_lines(order, refund.idempotency_key or ""),
                amount=refund.amount,
                tax=refund.tax_amount,
            )
        )
    if order.payment_method == PAYMENT_METHOD_COD:
        found += _cash_reversals(order)
    return sorted(found, key=lambda reversal: (reversal.when, reversal.key))


def _cash_reversals(order):
    ordered = sum(item.quantity for item in order.items.all())
    returned = 0
    found = []
    received = ReturnRequest.objects.filter(order=order, received_at__isnull=False)
    for request in received.order_by("received_at", "pk"):
        returned += sum(line.quantity_returned for line in request.lines.all())
        found.append(
            _Reversal(
                f"return:{request.pk}",
                request.received_at,
                _named_lines(order, f"{RETURN_KEY_PREFIX}{request.pk}"),
                # The return that completes the order takes shipping with it.
                everything=returned >= ordered,
            )
        )
    if order.payment_status == "cod_refused" or order.status == "cancelled":
        found.append(
            _Reversal(
                f"closed:{order.pk}",
                order.cancelled_at or order.updated_at,
                {},
                everything=True,
            )
        )
    return found


def _issue(invoice, reversal):
    if CreditNote.objects.filter(source_key=reversal.key).exists():
        return
    credited = [note.data for note in invoice.credit_notes.all()]
    remaining, remaining_tax = (
        Decimal(invoice.data[field]) - sum(Decimal(data[field]) for data in credited)
        for field in ("total", "tax_total")
    )
    amount, tax = reversal.amount, reversal.tax
    if amount is None:
        amount, tax = _value(invoice, reversal, remaining, remaining_tax)
        if amount <= 0:
            return
    elif amount > remaining or tax > remaining_tax:
        raise InvoiceUnavailable("the refunds add up to more than the invoice")
    create_numbered(
        CreditNote,
        "CN",
        {"source_key": reversal.key},
        max(local_day(reversal.when), invoice.issued_on),
        invoice=invoice,
        data=_snapshot(invoice, reversal.named, amount, tax),
    )


def _value(invoice, reversal, remaining, remaining_tax):
    """What a reversal with no refund record takes back."""
    if reversal.everything:
        return remaining, remaining_tax
    lines = invoice.data["lines"]
    left, left_tax = _uncredited(invoice)
    amount = sum(
        (
            min(left[index], (Decimal(lines[index]["amount"]) * share).quantize(_PAISA))
            for index, (share, _) in reversal.named.items()
        ),
        Decimal("0.00"),
    )
    amounts = _spread(amount, lines, left, reversal.named)
    tax = sum(_tax_weights(amounts, left, left_tax), Decimal(0)).quantize(_PAISA)
    return amount, min(tax, remaining_tax)


def _snapshot(invoice, named, refunded, refunded_tax):
    original = invoice.data
    lines = original["lines"]
    left, left_tax = _uncredited(invoice)
    amounts = _spread(refunded, lines, left, named)
    weights = _tax_weights(amounts, left, left_tax)
    if refunded_tax and named and not any(weights):
        # The named items carry no tax, so the tax cannot belong to them alone.
        named = {}
        amounts = _spread(refunded, lines, left, named)
        weights = _tax_weights(amounts, left, left_tax)
    if refunded_tax and not any(weights):
        raise InvoiceUnavailable("this refund cannot be split across the invoice")
    taxes = iter(_allocate(refunded_tax, weights))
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
        "tax_total": str(refunded_tax),
        "total": str(refunded),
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

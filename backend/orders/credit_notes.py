"""GST credit notes: one for each event that reverses an invoiced sale.

Online payments are reversed by a processed refund, whose stored amount and tax
are only split across the invoice lines. Cash on delivery has no refund record,
so a refused, cancelled or returned parcel is valued from the invoice itself.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal

from django.db import transaction

from .invoices import InvoiceUnavailable, create_numbered, issue_invoice, local_day
from .models import (
    CreditNote,
    DocumentRefusal,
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
    return issued_credit_notes(order)


def issued_credit_notes(order):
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
    noted = CreditNote.objects.filter(source_key=reversal.key)
    if noted.exists():
        return
    with transaction.atomic():
        # What is left to credit holds only until another note is written.
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if noted.exists():
            return
        remaining, remaining_tax = (
            Decimal(invoice.data[field])
            - sum(Decimal(note.data[field]) for note in invoice.credit_notes.all())
            for field in ("total", "tax_total")
        )
        amount, tax = reversal.amount, reversal.tax
        if amount is None:
            if reversal.everything:
                amount, tax = remaining, remaining_tax
            else:
                amount = _value(invoice, reversal)
            if amount <= 0:
                return
        elif amount > remaining:
            raise InvoiceUnavailable("the refunds add up to more than the invoice")
        create_numbered(
            CreditNote,
            "CN",
            {"source_key": reversal.key},
            max(local_day(reversal.when), invoice.issued_on),
            invoice=invoice,
            data=_snapshot(invoice, reversal.named, amount, tax, amount == remaining),
        )
        DocumentRefusal.objects.filter(
            order=invoice.order_id, kind=DocumentRefusal.Kind.CREDIT_NOTE
        ).delete()


def _value(invoice, reversal):
    """What returned items with no refund record are worth."""
    lines = invoice.data["lines"]
    left, _ = _uncredited(invoice)
    return sum(
        (
            min(left[index], (Decimal(lines[index]["amount"]) * share).quantize(_PAISA))
            for index, (share, _) in reversal.named.items()
        ),
        Decimal("0.00"),
    )


def _snapshot(invoice, named, refunded, refunded_tax, closing):
    """The note for ``refunded``, each line taxed at its invoiced rate.

    ``refunded_tax`` is the figure the lines aim for and, within rounding, print.
    The ``closing`` note instead takes all that is left, so the notes add back.
    """
    original = invoice.data
    lines = original["lines"]
    left, left_tax = _uncredited(invoice)
    if closing:
        amounts, taxes = left, left_tax
    else:
        amounts = _spread(refunded, lines, left, named, refunded_tax)
        taxes = _line_taxes(lines, amounts, left, left_tax, refunded_tax)
    credited = []
    for index, (line, amount, split) in enumerate(
        zip(lines, amounts, taxes, strict=True)
    ):
        if amount:
            credited.append(
                {
                    **line,
                    "line": index,
                    "quantity": named.get(index, (None, ""))[1],
                    "taxable": str(amount - sum(split)),
                    "amount": str(amount),
                    "taxes": [
                        {**tax, "amount": str(value)}
                        for tax, value in zip(line["taxes"], split, strict=True)
                    ],
                }
            )
    return {
        **original,
        "title": "Credit Note",
        "number_label": "Credit note",
        "against": f"{invoice.number} dated {invoice.issued_on:%d-%m-%Y}",
        "lines": credited,
        "discount": "0.00",
        # Paise the invoice itself held outside its lines.
        "rounding": str(refunded - sum(amounts)),
        "tax_total": str(sum(map(sum, taxes), Decimal("0.00"))),
        "total": str(refunded),
    }


def _line_taxes(lines, amounts, left, left_tax, wanted):
    """Each line's taxes on the amount credited, never above what is left of them.

    A line credited in full gives up all its tax. On the others each tax is its
    invoiced share of everything credited so far, less what earlier notes took,
    so rounding does not build up.
    """
    none = Decimal("0.00")
    fixed, weights, caps = none, [], []
    for line, amount, room, remaining in zip(
        lines, amounts, left, left_tax, strict=True
    ):
        whole = Decimal(line["amount"])
        for tax, unused in zip(line["taxes"], remaining, strict=True):
            share = none
            if amount and amount == room:
                fixed += unused
            elif amount:
                invoiced = Decimal(tax["amount"])
                due = invoiced * (whole - room + amount) / whole
                share = max(min(due - (invoiced - unused), unused), none)
            weights.append(share)
            caps.append(unused if amount else none)
    total = fixed + sum(weights)
    slack = _PAISA * sum(1 for weight in weights if weight)
    if wanted is not None and abs(wanted - total) <= slack:
        total = wanted
    partial = max(total.quantize(_PAISA) - fixed, none)
    shares = iter(_allocate(partial, weights, caps))
    result = []
    for amount, room, remaining in zip(amounts, left, left_tax, strict=True):
        split = [next(shares) for _ in remaining]
        result.append(list(remaining) if amount and amount == room else split)
    return result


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


def _spread(total, lines, left, named, wanted_tax):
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
    rates = [
        sum(Decimal(tax["amount"]) for tax in line["taxes"]) / Decimal(line["amount"])
        if Decimal(line["amount"])
        else Decimal(0)
        for line in lines
    ]
    amounts = [none] * len(lines)
    rest = total
    for tier in tiers:
        take = min(rest, sum(tier))
        if take:
            aim = None if wanted_tax is None else wanted_tax - _tax_on(amounts, rates)
            part = _fill(take, tier, rates, aim)
            amounts = [a + b for a, b in zip(amounts, part, strict=True)]
            rest -= take
    return amounts


def _tax_on(amounts, rates):
    return sum(a * r for a, r in zip(amounts, rates, strict=True))


def _fill(take, room, rates, wanted_tax):
    """``take`` over ``room`` pro rata, leaning towards the higher or lower rated
    lines as far as needed for their tax to come to ``wanted_tax``."""
    even = [take * value / sum(room) for value in room]
    have = _tax_on(even, rates)
    if wanted_tax is None or abs(wanted_tax - have) <= _PAISA * len(room):
        return _allocate(take, room)
    extreme = [Decimal(0)] * len(room)
    rest = take
    for index in sorted(
        range(len(room)), key=rates.__getitem__, reverse=wanted_tax > have
    ):
        extreme[index] = min(rest, room[index])
        rest -= extreme[index]
    reach = _tax_on(extreme, rates)
    if reach == have:
        return _allocate(take, room)
    lean = max(min((wanted_tax - have) / (reach - have), Decimal(1)), Decimal(0))
    return _allocate(
        take, [a + lean * (b - a) for a, b in zip(even, extreme, strict=True)]
    )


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


def _allocate(total, weights, caps=None):
    """``total`` split by ``weights`` into paise that add back to it exactly,
    or to as much of it as ``caps`` allow."""
    whole = sum(weights)
    if not whole:
        return [Decimal("0.00")] * len(weights)
    exact = [total * weight / whole for weight in weights]
    shares = [value.quantize(_PAISA, rounding=ROUND_FLOOR) for value in exact]
    if caps:
        shares = [min(share, cap) for share, cap in zip(shares, caps, strict=True)]
    spare = int((total - sum(shares)) / _PAISA)
    by_remainder = sorted(
        (position for position, weight in enumerate(weights) if weight),
        key=lambda position: shares[position] - exact[position],
    )
    while spare > 0:
        open_ = [p for p in by_remainder if not caps or shares[p] < caps[p]]
        if not open_:
            break
        for position in open_[:spare]:
            shares[position] += _PAISA
        spare -= len(open_[:spare])
    return shares

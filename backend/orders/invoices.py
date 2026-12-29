"""GST tax invoices: a numbered, frozen copy of what checkout already stored.

Every amount comes from the order, its items and its ``OrderTaxLine`` rows;
nothing is re-quoted and no order row is written.
"""

from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from ops.models import InvoiceSettings
from tax.policy import TaxNotReconciled
from tax.regimes import state_name

from .invoice_pdf import printable
from .models import DocumentRefusal, Invoice
from .state import CAPTURED_MONEY_PAYMENT_STATUSES
from .tax import assert_order_tax_reconciles

# India's financial year and invoice dates are IST, whatever TIME_ZONE says.
INVOICE_TIME_ZONE = ZoneInfo("Asia/Kolkata")
GST_KINDS = frozenset({"cgst", "sgst", "utgst", "igst", "cess"})
# Paid, or cash still expected: what staff may invoice ahead of dispatch.
INVOICEABLE_PAYMENTS = CAPTURED_MONEY_PAYMENT_STATUSES | {
    "cod_pending",
    "cod_collected",
}
_PAISA = Decimal("0.01")
_NUMBER_ATTEMPTS = 25
_LAST_SEQUENCE = 999_999


class InvoiceUnavailable(Exception):
    """No document can be issued. ``message`` is for staff, ``public_message``
    for the customer."""

    def __init__(self, message, public_message=None):
        super().__init__(message)
        self.message = message
        self.public_message = public_message or message


def issue_invoice(order, *, early=False):
    """The order's invoice, numbered and frozen the first time it is asked for.

    Due once the goods leave (CGST s.31) and dated that day, however late it is
    created. ``early`` lets staff print it for the parcel before marking the
    order shipped.
    """
    existing = Invoice.objects.filter(order=order).first()
    if existing is not None:
        return existing
    dispatched = order.shipped_at or order.delivered_at
    if dispatched is None and not (early and _ready_to_pack(order)):
        raise InvoiceUnavailable("the invoice is issued when the order ships")
    day = local_day(dispatched)
    starts = InvoiceSettings.load().issue_from
    if starts and day < starts:
        raise InvoiceUnavailable("this order shipped before invoicing started")
    data = _snapshot(order)
    _check_printable(data)
    invoice = create_numbered(Invoice, "INV", {"order": order}, day, data=data)
    order.document_refusals.filter(kind=DocumentRefusal.Kind.INVOICE).delete()
    return invoice


def issued_invoice(order):
    invoice = Invoice.objects.filter(order=order).first()
    if invoice is None:
        raise InvoiceUnavailable("no invoice has been issued yet")
    return invoice


def _ready_to_pack(order):
    return (
        order.status == "confirmed"
        and order.held_for_refund_at is None
        and order.payment_status in INVOICEABLE_PAYMENTS
    )


def local_day(moment):
    """The Indian calendar date of ``moment``, today when there is none."""
    return timezone.localdate(moment, timezone=INVOICE_TIME_ZONE)


def create_numbered(model, prefix, unique, issued_on, **fields):
    """A new row with the next number in ``issued_on``'s financial year.

    ``unique`` identifies what is being numbered; if another request numbers
    it first, that row is returned.
    """
    start = issued_on.year - (issued_on.month < 4)
    year = f"{start % 100:02d}-{(start + 1) % 100:02d}"
    for _ in range(_NUMBER_ATTEMPTS):
        series = model.objects.filter(financial_year=year)
        sequence = (series.aggregate(last=Max("sequence"))["last"] or 0) + 1
        if sequence > _LAST_SEQUENCE:
            raise InvoiceUnavailable(f"this year's {prefix} series is full")
        try:
            with transaction.atomic():
                return model.objects.create(
                    financial_year=year,
                    sequence=sequence,
                    # 16 characters at most, the CGST ceiling.
                    number=f"{prefix}/{year}/{sequence:06d}",
                    issued_on=issued_on,
                    **unique,
                    **fields,
                )
        except IntegrityError:
            existing = model.objects.filter(**unique).first()
            if existing is not None:
                return existing
    raise InvoiceUnavailable(f"{prefix} numbering is busy, try again")


def _check_printable(value):
    """Refuse text the bundled fonts would print as blanks."""
    if isinstance(value, str):
        if not printable(value):
            raise InvoiceUnavailable(
                "the invoice fonts cannot print some of this order's text"
            )
        return
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            _check_printable(item)


def _seller():
    seller = InvoiceSettings.load().seller()
    if not (seller["name"] and seller["address"] and seller["gstin"]):
        raise InvoiceUnavailable(
            "set the seller name, address and GSTIN in Invoice settings",
            "invoices are not available yet",
        )
    return seller


def _snapshot(order):
    """Everything the invoice prints, as strings."""
    rows = list(order.tax_lines.all())
    if order.currency != "INR" or not rows:
        raise InvoiceUnavailable("this order has no GST record")
    if any(row.tax_kind not in GST_KINDS for row in rows):
        raise InvoiceUnavailable("this order was not taxed under GST")
    try:
        assert_order_tax_reconciles(order)
    except TaxNotReconciled:
        raise InvoiceUnavailable("the stored tax record does not reconcile") from None

    lines = [
        _line(
            f"{item.product_name} ({item.sku})" if item.sku else item.product_name,
            str(item.quantity),
            [row for row in rows if row.order_item_id == item.pk],
        )
        for item in order.items.order_by("pk")
    ]
    shipping = [row for row in rows if row.order_item_id is None]
    if shipping or order.shipping_amount:
        lines.append(_line("Shipping", "", shipping, untaxed=order.shipping_amount))

    # Per-line rounding can leave paise between the columns and the amount paid.
    rounding = order.total_amount - sum(Decimal(line["amount"]) for line in lines)
    if abs(rounding) > _PAISA * len(lines):
        raise InvoiceUnavailable("the stored tax record does not add up to the total")

    place = rows[0].place_of_supply
    charges_tax = any(row.rate and not _exempt(row) for row in rows)
    return {
        "title": "Tax Invoice" if charges_tax else "Bill of Supply",
        "seller": _seller(),
        "order_number": order.order_number or str(order.pk),
        "recipient": {
            "name": order.full_name,
            "phone": order.phone,
            "address": order.address,
            "city": order.city,
            "state": order.state,
            "pincode": order.pincode,
            "gstin": rows[0].customer_tax_id,
        },
        "place_of_supply": state_name(place.removeprefix("IN-")) or place,
        "reverse_charge": any(row.reverse_charge for row in rows),
        "lines": lines,
        "discount": str(order.discount_amount),
        "rounding": str(rounding),
        "tax_total": str(order.tax_amount),
        "total": str(order.total_amount),
    }


def _exempt(row):
    """Nothing charged although the rate would have charged something."""
    due = row.taxable_base * row.rate / 100
    return not row.tax_amount and not row.reverse_charge and due >= _PAISA


def _line(description, quantity, rows, *, untaxed=Decimal("0.00")):
    # Components of one line share a taxable value; an exempt one may not.
    charged = [row for row in rows if row.tax_amount] or rows
    taxable = charged[0].taxable_base if charged else untaxed
    return {
        "description": description,
        "hsn": rows[0].hsn_code if rows else "",
        "quantity": quantity,
        "taxable": str(taxable),
        "amount": str(taxable + sum(row.tax_amount for row in rows)),
        "taxes": [
            {
                "kind": row.tax_kind.upper(),
                "rate": "exempt" if _exempt(row) else f"{row.rate.normalize():f}%",
                "amount": str(row.tax_amount),
            }
            for row in rows
        ],
    }

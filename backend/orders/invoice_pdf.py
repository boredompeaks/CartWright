"""Render a frozen :class:`~orders.models.Invoice` as an A4 PDF."""

from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

_STYLES = getSampleStyleSheet()
_COLUMNS = ("Description", "HSN/SAC", "Qty", "Taxable value", "Tax", "Amount")
_WIDTHS = [w * mm for w in (58, 20, 12, 28, 36, 26)]
_GRID = TableStyle(
    [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
)


def _text(*parts, style="BodyText"):
    # Escaped: customer text must never be read as reportlab markup.
    body = "<br/>".join(escape(str(part)).replace("\n", "<br/>") for part in parts)
    return Paragraph(body, _STYLES[style])


def render_invoice(invoice):
    """The PDF bytes for ``invoice``."""
    data = invoice.data
    seller, to = data["seller"], data["recipient"]
    rows = [[_text(title) for title in _COLUMNS]]
    for line in data["lines"]:
        taxes = [
            f"{tax['kind']} {tax['rate']}: {tax['amount']}" for tax in line["taxes"]
        ]
        rows.append(
            [
                _text(line["description"]),
                _text(line["hsn"]),
                _text(line["quantity"]),
                _text(line["taxable"]),
                _text(*(taxes or ["-"])),
                _text(line["amount"]),
            ]
        )
    totals = [("Total tax", data["tax_total"])]
    if Decimal(data["discount"]):
        totals.insert(0, ("Discount (already deducted)", data["discount"]))
    if Decimal(data["rounding"]):
        totals.append(("Rounding", data["rounding"]))
    totals.append(("Invoice total (INR)", data["total"]))

    story = [
        _text(data["title"], style="Title"),
        _text(seller["name"], seller["address"], f"GSTIN: {seller['gstin']}"),
        Spacer(1, 4 * mm),
        _text(
            f"Invoice no: {invoice.number}",
            f"Invoice date: {invoice.issued_on:%d-%m-%Y}",
            f"Order: {data['order_number']}",
        ),
        Spacer(1, 4 * mm),
        _text(
            "Bill to / Ship to:",
            to["name"],
            to["address"],
            f"{to['city']}, {to['state']} {to['pincode']}",
            f"Phone: {to['phone']}",
            *([f"GSTIN: {to['gstin']}"] if to["gstin"] else []),
        ),
        _text(
            f"Place of supply: {data['place_of_supply']}",
            f"Tax payable on reverse charge: {'Yes' if data['reverse_charge'] else 'No'}",
        ),
        Spacer(1, 4 * mm),
        Table(rows, colWidths=_WIDTHS, repeatRows=1, style=_GRID),
        Spacer(1, 4 * mm),
        Table(
            [[_text(label), _text(value)] for label, value in totals],
            colWidths=[60 * mm, 30 * mm],
            hAlign="RIGHT",
            style=_GRID,
        ),
        Spacer(1, 16 * mm),
        _text(f"For {seller['name']}", "", "", "Authorised signatory"),
    ]
    buffer = BytesIO()
    SimpleDocTemplate(
        buffer,
        pagesize=A4,
        title=f"{data['title']} {invoice.number}",
        leftMargin=15 * mm,
        rightMargin=15 * mm,
    ).build(story)
    return buffer.getvalue()

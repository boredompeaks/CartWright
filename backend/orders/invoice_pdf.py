"""Render a frozen :class:`~orders.models.Invoice` as an A4 PDF."""

from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.http import HttpResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .models import Invoice

# One font for Latin and the Indian scripts: reportlab garbles punctuation when
# shaped text changes font inside a word.
_FONT = TTFont(
    "CartwrightInvoice",
    Path(__file__).parent / "fonts" / "CartwrightInvoice.ttf",
    shapable=True,
)
pdfmetrics.registerFont(_FONT)

_STYLES = getSampleStyleSheet()
for _name in ("Title", "BodyText"):
    _STYLES[_name].fontName = _FONT.fontName
    _STYLES[_name].shaping = 1
_JOINERS = ("\u200c", "\u200d")
# Layout cost grows with the square of a paragraph's lines, so both are bounded.
_MAX_LINES = 12
_MAX_CHARS = 1000
_COLUMNS = ("Description", "HSN/SAC", "Qty", "Taxable value", "Tax", "Amount")
_WIDTHS = [w * mm for w in (54, 24, 12, 28, 36, 26)]
_GRID = TableStyle(
    [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
)


def printable(text):
    """Whether the bundled font has a glyph for every character."""
    return all(
        char.isspace() or char in _JOINERS or ord(char) in _FONT.face.charToGlyph
        for char in text
    )


def _text(*parts, style="BodyText"):
    # Escaped: customer text must never be read as reportlab markup.
    body = "<br/>".join(
        "<br/>".join(escape(line) for line in _lines(str(part))) for part in parts
    )
    return Paragraph(body, _STYLES[style])


def _lines(text):
    if len(text) > _MAX_CHARS:
        text = f"{text[:_MAX_CHARS]} [...]"
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) > _MAX_LINES:
        lines[_MAX_LINES - 1 :] = [" ".join(lines[_MAX_LINES - 1 :])]
    return lines


def _story(document):
    data = document.data
    label = data.get("number_label", "Invoice")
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
    totals.append((f"{label} total (INR)", data["total"]))

    return [
        _text(data["title"], style="Title"),
        _text(
            seller["name"],
            seller["address"],
            f"GSTIN: {seller['gstin']}",
            *(value for value in (seller["phone"], seller["email"]) if value),
        ),
        Spacer(1, 4 * mm),
        _text(
            f"{label} no: {document.number}",
            f"{label} date: {document.issued_on:%d-%m-%Y}",
            *([f"Against invoice: {data['against']}"] if "against" in data else []),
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
        *([Spacer(1, 4 * mm), _text(seller["footer"])] if seller["footer"] else []),
        Spacer(1, 16 * mm),
        _text(f"For {seller['name']}", "", "", "Authorised signatory"),
    ]


def render_documents(documents):
    """One PDF holding ``documents``, each starting on its own page."""
    story: list = []
    for document in documents:
        story += [PageBreak()] * bool(story) + _story(document)
    buffer = BytesIO()
    first = documents[0]
    SimpleDocTemplate(
        buffer,
        pagesize=A4,
        title=f"{first.data['title']} {first.number}",
        leftMargin=15 * mm,
        rightMargin=15 * mm,
    ).build(story)
    return buffer.getvalue()


def invoice_response(*documents, stem="invoice"):
    response = HttpResponse(render_documents(documents), content_type="application/pdf")
    filename = f"{stem}-{documents[0].number.replace('/', '-')}.pdf"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def example_invoice(seller):
    """An unsaved sample with made-up buyer and amounts, clearly marked."""
    taxes = [
        {"kind": kind, "rate": "9%", "amount": "76.27"} for kind in ("CGST", "SGST")
    ]
    return Invoice(
        number="EXAMPLE",
        issued_on=date.today(),
        data={
            "title": "Example only - not an invoice",
            "seller": {
                **seller,
                "name": seller["name"] or "Your store name",
                "address": seller["address"] or "Your address",
                "gstin": seller["gstin"] or "Your GSTIN",
            },
            "order_number": "EXAMPLE",
            "recipient": {
                "name": "Sample Customer",
                "phone": "9000000000",
                "address": "12 Example Lane",
                "city": "Bengaluru",
                "state": "Karnataka",
                "pincode": "560001",
                "gstin": "",
            },
            "place_of_supply": "Karnataka",
            "reverse_charge": False,
            "lines": [
                {
                    "description": "Sample product",
                    "hsn": "33049910",
                    "quantity": "2",
                    "taxable": "847.46",
                    "amount": "1000.00",
                    "taxes": taxes,
                }
            ],
            "discount": "0.00",
            "rounding": "0.00",
            "tax_total": "152.54",
            "total": "1000.00",
        },
    )

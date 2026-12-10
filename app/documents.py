"""Receipt and statement rendering.

Pure functions: no database and no web framework. They take plain dicts
(the same shape the transactions API returns) and produce bytes.
"""

import csv
import io
import re
from datetime import date, datetime, timezone
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.money import kobo_to_naira_str

LAGOS = ZoneInfo("Africa/Lagos")

TYPE_LABELS = {
    "salary_received": "Salary received",
    "wallet_allocation": "Wallet allocation",
    "beneficiary_transfer": "Beneficiary transfer",
    "wallet_to_salary": "Moved to salary account",
}

CSV_COLUMNS = [
    "date_utc",
    "reference",
    "type",
    "description",
    "source",
    "destination",
    "amount_naira",
    "status",
    "provider_reference",
]

BRAND = colors.HexColor("#0F4C81")
LIGHT = colors.HexColor("#EEF3F8")
GRID = colors.HexColor("#C9D3DE")


# ---------- small helpers ----------

def format_naira(kobo: int) -> str:
    sign = "-" if kobo < 0 else ""
    whole, frac = divmod(abs(int(kobo)), 100)
    return f"{sign}NGN {whole:,}.{frac:02d}"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def lagos_text(value: datetime) -> str:
    return _as_utc(value).astimezone(LAGOS).strftime("%d %b %Y, %H:%M")


def csv_safe(value) -> str:
    """Neutralise spreadsheet formulas (CSV injection) in user-controlled text."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._") or "document"


def type_label(tx_type: str) -> str:
    return TYPE_LABELS.get(tx_type, tx_type.replace("_", " ").title())


def summarize(items: list[dict]) -> dict:
    """Totals for a statement. Only completed (success) money is counted;
    pending and failed items are listed but never added to the totals."""
    total = {
        "salary_received_kobo": 0,
        "allocated_to_wallets_kobo": 0,
        "moved_back_to_salary_kobo": 0,
        "transferred_to_beneficiaries_kobo": 0,
        "pending_transfers_kobo": 0,
        "failed_transactions": 0,
        "transaction_count": len(items),
    }
    for item in items:
        amount = int(item["amount_kobo"])
        status = item["status"]
        kind = item["type"]
        if status == "success":
            if kind == "salary_received":
                total["salary_received_kobo"] += amount
            elif kind == "wallet_allocation":
                total["allocated_to_wallets_kobo"] += amount
            elif kind == "wallet_to_salary":
                total["moved_back_to_salary_kobo"] += amount
            elif kind == "beneficiary_transfer":
                total["transferred_to_beneficiaries_kobo"] += amount
        elif status in ("pending", "retrying") and kind == "beneficiary_transfer":
            total["pending_transfers_kobo"] += amount
        elif status == "failed":
            total["failed_transactions"] += 1
    return total


# ---------- CSV ----------

def statement_csv(items: list[dict]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for item in items:
        writer.writerow([
            _as_utc(item["created_at"]).strftime("%Y-%m-%dT%H:%M:%SZ"),
            csv_safe(item["reference"]),
            item["type"],
            csv_safe(item["description"]),
            csv_safe(item["source"]),
            csv_safe(item["destination"]),
            kobo_to_naira_str(int(item["amount_kobo"])),
            item["status"],
            csv_safe(item.get("provider_reference")),
        ])
    # UTF-8 with BOM so Excel shows non-ASCII names correctly.
    return buffer.getvalue().encode("utf-8-sig")


# ---------- PDF shared pieces ----------

def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("t", parent=base["Title"], textColor=BRAND, fontSize=20, alignment=0, spaceAfter=2),
        "sub": ParagraphStyle("s", parent=base["Normal"], textColor=colors.HexColor("#555555"), fontSize=9),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], textColor=BRAND, fontSize=12, spaceBefore=10, spaceAfter=4),
        "cell": ParagraphStyle("c", parent=base["Normal"], fontSize=8, leading=10),
        "cellb": ParagraphStyle("cb", parent=base["Normal"], fontSize=8, leading=10, fontName="Helvetica-Bold"),
        "note": ParagraphStyle("n", parent=base["Normal"], fontSize=8, textColor=colors.HexColor("#555555"), leading=10),
        "label": ParagraphStyle("l", parent=base["Normal"], fontSize=9, textColor=colors.HexColor("#555555")),
        "value": ParagraphStyle("v", parent=base["Normal"], fontSize=10, leading=13),
        "amount": ParagraphStyle("a", parent=base["Normal"], fontSize=22, leading=26, textColor=BRAND, fontName="Helvetica-Bold"),
    }


def _p(text, style) -> Paragraph:
    return Paragraph(escape("" if text is None else str(text)), style)


def _footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#777777"))
    width, _ = doc.pagesize
    canvas.drawString(15 * mm, 10 * mm, "PaySplit - sandbox/test environment, no real money moves.")
    canvas.drawRightString(width - 15 * mm, 10 * mm, f"Page {doc.page}")
    canvas.restoreState()


# ---------- statement PDF ----------

def statement_pdf(
    *,
    holder: str,
    period_from: date,
    period_to: date,
    summary: dict,
    items: list[dict],
    generated_at: datetime,
) -> bytes:
    s = _styles()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=18 * mm,
        title="PaySplit account statement",
        author="PaySplit",
    )
    story = [
        Paragraph("PaySplit account statement", s["title"]),
        _p(f"Account holder: {holder}", s["sub"]),
        _p(
            f"Period: {period_from.strftime('%d %b %Y')} to {period_to.strftime('%d %b %Y')} "
            "(Africa/Lagos)",
            s["sub"],
        ),
        _p(f"Generated: {lagos_text(generated_at)} WAT", s["sub"]),
        Paragraph("Summary", s["h2"]),
    ]

    rows = [
        ["Salary received", format_naira(summary["salary_received_kobo"])],
        ["Allocated to wallets", format_naira(summary["allocated_to_wallets_kobo"])],
        ["Moved back to salary account", format_naira(summary["moved_back_to_salary_kobo"])],
        ["Transferred to beneficiaries", format_naira(summary["transferred_to_beneficiaries_kobo"])],
        ["Pending transfers (not yet settled)", format_naira(summary["pending_transfers_kobo"])],
        ["Failed transactions", str(summary["failed_transactions"])],
        ["Transactions listed", str(summary["transaction_count"])],
    ]
    summary_table = Table(
        [[_p(a, s["cell"]), _p(b, s["cellb"])] for a, b in rows],
        colWidths=[75 * mm, 50 * mm],
        hAlign="LEFT",
    )
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), LIGHT),
        ("GRID", (0, 0), (-1, -1), 0.25, GRID),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story += [
        summary_table,
        Spacer(1, 3 * mm),
        _p(
            "Totals count completed transactions only. Pending and failed items are "
            "listed below but are not added to the totals.",
            s["note"],
        ),
        Paragraph("Transactions", s["h2"]),
    ]

    header = ["Date (WAT)", "Reference", "Type", "Description", "Amount", "Status"]
    data = [[_p(h, s["cellb"]) for h in header]]
    for item in items:
        data.append([
            _p(lagos_text(item["created_at"]), s["cell"]),
            _p(item["reference"], s["cell"]),
            _p(type_label(item["type"]), s["cell"]),
            _p(item["description"], s["cell"]),
            _p(format_naira(int(item["amount_kobo"])), s["cell"]),
            _p(item["status"].title(), s["cell"]),
        ])
    if not items:
        data.append([_p("No transactions in this period.", s["cell"])] + [""] * 5)

    table = Table(
        data,
        colWidths=[33 * mm, 62 * mm, 38 * mm, 70 * mm, 32 * mm, 22 * mm],
        repeatRows=1,
    )
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), LIGHT),
        ("GRID", (0, 0), (-1, -1), 0.25, GRID),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
    ]))
    story.append(table)

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()


# ---------- receipt PDF ----------

def receipt_pdf(*, holder: str, item: dict, generated_at: datetime) -> bytes:
    s = _styles()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=18 * mm,
        title="PaySplit transaction receipt",
        author="PaySplit",
    )

    fee = int(item.get("fee_kobo") or 0)
    details = [
        ("Reference", item["reference"]),
        ("Type", type_label(item["type"])),
        ("Status", item["status"].title()),
        ("Date", f"{lagos_text(item['created_at'])} WAT"),
        ("From", item["source"]),
        ("To", item["destination"]),
        ("Description", item["description"]),
        ("Fee", format_naira(fee)),
    ]
    if item.get("provider_reference"):
        details.append(("Provider reference", item["provider_reference"]))
    if item.get("execution_id"):
        details.append(("Split execution", item["execution_id"]))

    table = Table(
        [[_p(k, s["label"]), _p(v, s["value"])] for k, v in details],
        colWidths=[40 * mm, 120 * mm],
    )
    table.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, GRID),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))

    story = [
        Paragraph("PaySplit receipt", s["title"]),
        _p(f"Account holder: {holder}", s["sub"]),
        Spacer(1, 8 * mm),
        _p(format_naira(int(item["amount_kobo"])), s["amount"]),
        Spacer(1, 6 * mm),
        table,
        Spacer(1, 10 * mm),
        _p(
            f"Generated {lagos_text(generated_at)} WAT. This receipt reflects the "
            "authoritative PaySplit transaction record.",
            s["note"],
        ),
    ]
    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()
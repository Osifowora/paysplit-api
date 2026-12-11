"""PDF statements and receipts (fpdf2: pure Python, no system libraries, so it runs on Vercel)."""
from datetime import datetime

from fpdf import FPDF

from app.config import LAGOS_TZ


def _ngn(kobo: int) -> str:
    sign = "-" if kobo < 0 else ""
    return f"{sign}NGN {abs(kobo) / 100:,.2f}"


def _when(dt: datetime) -> str:
    return dt.astimezone(LAGOS_TZ).strftime("%d %b %Y %H:%M")


def _safe(text: str) -> str:
    return (text or "").encode("latin-1", "replace").decode("latin-1")  # core fonts are Latin-1


def _doc(title: str) -> FPDF:
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, margin=15)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "PaySplit", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 12)
    pdf.cell(0, 8, _safe(title), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    return pdf


def _pair(pdf: FPDF, label: str, value: str) -> None:
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(55, 7, _safe(label))
    pdf.set_font("Helvetica", "", 10)
    pdf.multi_cell(0, 7, _safe(value), new_x="LMARGIN", new_y="NEXT")


def statement_pdf(st, holder: str) -> bytes:
    pdf = _doc(f"Account statement: {st.name}")
    _pair(pdf, "Account holder", holder)
    _pair(pdf, "Period (Lagos)", f"{_when(st.from_date)} to {_when(st.to_date)}")
    _pair(pdf, "Opening balance", _ngn(st.opening_balance_kobo))
    _pair(pdf, "Money in", _ngn(st.total_in_kobo))
    _pair(pdf, "Money out", _ngn(st.total_out_kobo))
    _pair(pdf, "Closing balance", _ngn(st.closing_balance_kobo))
    pdf.ln(3)
    widths = (32, 82, 36, 40)
    pdf.set_font("Helvetica", "B", 9)
    for w, h in zip(widths, ("Date", "Description", "Amount", "Balance")):
        pdf.cell(w, 7, h, border="B")
    pdf.ln()
    pdf.set_font("Helvetica", "", 8)
    for line in st.lines:
        pdf.cell(widths[0], 6, _when(line.date))
        pdf.cell(widths[1], 6, _safe(line.description[:55]))
        pdf.cell(widths[2], 6, _ngn(line.amount_kobo), align="R")
        pdf.cell(widths[3], 6, _ngn(line.balance_after_kobo), align="R", new_x="LMARGIN", new_y="NEXT")
    if not st.lines:
        pdf.cell(0, 6, "No transactions in this period.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    pdf.set_font("Helvetica", "I", 8)
    pdf.multi_cell(0, 5, "Closing balance = opening balance + money in - money out. Generated from the PaySplit "
                         "double-entry ledger.")
    return bytes(pdf.output())


def receipt_pdf(r, holder: str) -> bytes:
    pdf = _doc(f"Receipt {r.receipt_number}")
    dest = r.destination or {}
    to = (f"{dest.get('account_name')}, {dest.get('bank_name') or dest.get('bank_code')}, "
          f"******{str(dest.get('account_number'))[-4:]}" if dest.get("account_number")
          else f"Wallet: {dest.get('wallet_name', '')}")
    for label, value in (("Status", r.status), ("Amount", _ngn(r.amount_kobo)), ("Fee", _ngn(r.fee_kobo)),
                         ("From", f"{holder} (PaySplit salary account)"), ("To", to), ("Rule", r.rule_name),
                         ("Reference", r.provider_reference), ("Created", _when(r.created_at)),
                         ("Completed", _when(r.completed_at) if r.completed_at else "-")):
        _pair(pdf, label, value)
    if r.failure_reason:
        _pair(pdf, "Note", r.failure_reason)
    return bytes(pdf.output())

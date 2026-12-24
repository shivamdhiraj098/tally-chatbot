"""Executive Multi-Page PDF Report Generator for Multi-Company Tally Accounting Data.

Produces crisp, print-ready A4 PDF documents using `fpdf2` and matplotlib's bundled
DejaVu Sans TrueType fonts (guaranteeing full Indian Rupee `₹` Unicode glyph support
on both Windows and Render Linux Docker with zero external system packages).

Used in two situations:
1. Explicit PDF request (e.g., "all debtors pdf", "Das tractor ledger in pdf", "/pdf pnl").
2. Auto-overflow when a query asks for full/complete data that exceeds Telegram's
   single-message limit (e.g., "list of all 86 debtors", full ledger statements,
   full stock lists, or long AI analytical reports).
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from functools import lru_cache
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

from fpdf import FPDF
from fpdf.fonts import FontFace
from matplotlib import font_manager as mpl_fm

from backend.accounting.engine import TallyAccountingEngine
from shared.formatting import format_inr, format_inr_short

logger = logging.getLogger(__name__)

# Color palette matching backend/visuals/charts.py (Executive Navy / Slate / Emerald / Red)
NAVY = (15, 23, 42)        # #0F172A
SLATE_HDR = (30, 41, 59)   # #1E293B
TEXT_DARK = (15, 23, 42)   # #0F172A
TEXT_MUTED = (100, 116, 139)  # #64748B
BORDER_LIGHT = (226, 232, 240)  # #E2E8F0
ROW_ZEBRA = (248, 250, 252)     # #F8FAFC
TOTAL_BG = (226, 232, 240)      # #E2E8F0
WHITE = (255, 255, 255)
BLUE = (37, 99, 235)       # #2563EB
GREEN = (5, 150, 105)      # #059669
AMBER = (217, 119, 6)      # #D97706
RED = (220, 38, 38)        # #DC2626

PDF_MAX_ROWS = 10000


@lru_cache(maxsize=1)
def _resolve_dejavu_fonts() -> tuple[str, str]:
    """Locate matplotlib's bundled DejaVuSans Regular & Bold TTFs (full ₹ Unicode support)."""
    regular = mpl_fm.findfont("DejaVu Sans")
    bold = mpl_fm.findfont("DejaVu Sans:weight=bold")
    return regular, bold


def _safe_text(value: Any, max_len: int = 0, empty: str = "—") -> str:
    """Sanitize text for DejaVuSans PDF rendering (keeps ₹, punctuation, Devanagari-safe ASCII)."""
    if value is None:
        return empty
    s = str(value)
    if s == "":
        return empty
    # Replace common emoji indicators with clean ASCII/Unicode equivalents supported by DejaVuSans
    replacements = {
        "✅": "[OK]",
        "✓": "[OK]",
        "⚠️": "[!]",
        "⚠": "[!]",
        "❌": "[X]",
        "📊": "",
        "📄": "",
        "💰": "",
        "📈": "",
        "📉": "",
        "🏢": "",
        "\r\n": "\n",
        "\r": "\n",
        "\t": " ",
    }
    for old, new in replacements.items():
        if old in s:
            s = s.replace(old, new)
    # Strip astral-plane characters (emojis > U+FFFF) and control chars other than newline
    cleaned_chars = []
    for ch in s:
        cp = ord(ch)
        if cp == 10 or (32 <= cp <= 0xFFFF):
            cleaned_chars.append(ch)
    s = "".join(cleaned_chars).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s if s else empty


def _clean_slug(text: str, max_len: int = 28) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip()).strip("_")
    return slug[:max_len].strip("_") or "Report"


def make_pdf_filename(
    company_name: Optional[str], report_slug: str, extra: Optional[str] = None
) -> str:
    """Build a clean, Telegram-friendly PDF filename like 'Kushal_Agro_Debtors_2026-12-03.pdf'."""
    parts = []
    if company_name:
        parts.append(_clean_slug(company_name, 26))
    parts.append(_clean_slug(report_slug, 20))
    if extra:
        parts.append(_clean_slug(extra, 22))
    parts.append(datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat())
    return "_".join(p for p in parts if p) + ".pdf"


class TallyPDF(FPDF):
    """Branded A4 Portrait PDF document with automatic repeating headers, page numbers & ₹ font."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        sync_ts: str = "",
        orientation: str = "P",
    ) -> None:
        super().__init__(orientation=orientation, unit="mm", format="A4")
        self.report_title = _safe_text(title, 90)
        self.report_subtitle = _safe_text(subtitle, 120)
        self.sync_ts = _safe_text(sync_ts or "N/A", 60)
        self.generated_on = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d-%b-%Y %H:%M IST")

        reg_path, bold_path = _resolve_dejavu_fonts()
        self.add_font("DejaVu", "", reg_path)
        self.add_font("DejaVu", "B", bold_path)
        self.alias_nb_pages()
        self.set_margins(12, 12, 12)
        self.set_auto_page_break(auto=True, margin=15)

    def header(self) -> None:
        page_w = self.w
        if self.page_no() == 1:
            # Full dark-navy executive banner on Page 1
            self.set_fill_color(*NAVY)
            self.rect(0, 0, page_w, 25, style="F")

            self.set_xy(12, 5.2)
            t_len = len(self.report_title)
            title_pt = 13.0 if t_len <= 44 else (11.2 if t_len <= 58 else 9.6)
            self.set_font("DejaVu", "B", title_pt)
            self.set_text_color(*WHITE)
            self.cell(page_w - 64, 7, self.report_title, align="L")

            self.set_xy(page_w - 52, 5.5)
            self.set_font("DejaVu", "", 7.5)
            self.set_text_color(203, 213, 225)
            self.cell(40, 5.5, f"Generated: {self.generated_on}", align="R")

            if self.report_subtitle:
                self.set_xy(12, 13.5)
                self.set_font("DejaVu", "", 8.5)
                self.set_text_color(203, 213, 225)
                self.cell(page_w - 24, 6, self.report_subtitle, align="L")

            self.set_y(29)
        else:
            # Compact continuation banner on Page 2+
            self.set_fill_color(*NAVY)
            self.rect(0, 0, page_w, 11, style="F")
            self.set_xy(12, 2.6)
            self.set_font("DejaVu", "B", 8.5)
            self.set_text_color(*WHITE)
            header_line = (
                f"{self.report_title}  |  {self.report_subtitle}"
                if self.report_subtitle
                else self.report_title
            )
            self.cell(page_w - 24, 5.8, _safe_text(header_line, 115), align="L")
            self.set_y(14.5)

        self.set_fill_color(*WHITE)
        self.set_text_color(*TEXT_DARK)

    def footer(self) -> None:
        self.set_y(-11.5)
        self.set_draw_color(*BORDER_LIGHT)
        self.set_line_width(0.25)
        self.line(12, self.get_y(), self.w - 12, self.get_y())
        self.set_y(-10)
        self.set_font("DejaVu", "", 7.2)
        self.set_text_color(*TEXT_MUTED)
        self.cell(
            (self.w - 24) * 0.72,
            5,
            f"Tally AI Assistant (Read-Only)  |  Data as of: {self.sync_ts}",
            align="L",
        )
        self.cell(
            (self.w - 24) * 0.28,
            5,
            f"Page {self.page_no()} of {{nb}}",
            align="R",
        )

    def add_kpi_cards(
        self, cards: Sequence[tuple[str, str, str, tuple[int, int, int]]]
    ) -> None:
        """Render a horizontal strip of 2-4 crisp KPI cards."""
        if not cards:
            return
        usable_w = self.w - 24
        gap = 3.0
        n = len(cards)
        card_w = (usable_w - gap * (n - 1)) / n
        card_h = 19.5
        y0 = self.get_y()

        for idx, (label, val, sub, accent) in enumerate(cards):
            x = 12 + idx * (card_w + gap)
            # Card box
            self.set_fill_color(*ROW_ZEBRA)
            self.set_draw_color(*BORDER_LIGHT)
            self.set_line_width(0.3)
            self.rect(x, y0, card_w, card_h, style="DF")
            # Left accent bar
            self.set_fill_color(*accent)
            self.rect(x, y0, 1.4, card_h, style="F")

            # Label
            self.set_xy(x + 3.2, y0 + 2.0)
            self.set_font("DejaVu", "B", 6.8)
            self.set_text_color(*TEXT_MUTED)
            self.cell(card_w - 4.5, 4.0, _safe_text(label.upper(), 30), align="L")

            # Primary value
            self.set_xy(x + 3.2, y0 + 6.8)
            val_str = _safe_text(val, 26)
            val_font = 10.5 if len(val_str) <= 15 else (9.0 if len(val_str) <= 20 else 7.8)
            self.set_font("DejaVu", "B", val_font)
            self.set_text_color(*accent)
            self.cell(card_w - 4.5, 6.0, val_str, align="L")

            # Subtitle
            if sub:
                self.set_xy(x + 3.2, y0 + 13.6)
                self.set_font("DejaVu", "", 6.8)
                self.set_text_color(*TEXT_MUTED)
                self.cell(card_w - 4.5, 4.0, _safe_text(sub, 34), align="L")

        self.set_fill_color(*WHITE)
        self.set_text_color(*TEXT_DARK)
        self.set_y(y0 + card_h + 4.5)

    def add_section_heading(self, title: str, right_note: str = "") -> None:
        if self.get_y() > self.h - 32:
            self.add_page()
        y = self.get_y()
        usable_w = self.w - 24
        self.set_font("DejaVu", "B", 9.8)
        self.set_text_color(*NAVY)
        if right_note:
            self.cell(usable_w * 0.65, 6.2, _safe_text(title, 70), align="L")
            self.set_font("DejaVu", "", 7.8)
            self.set_text_color(*TEXT_MUTED)
            self.cell(usable_w * 0.35, 6.2, _safe_text(right_note, 45), align="R", new_x="LMARGIN", new_y="NEXT")
        else:
            self.cell(usable_w, 6.2, _safe_text(title, 95), align="L", new_x="LMARGIN", new_y="NEXT")
        # Underline accent
        self.set_draw_color(*BLUE)
        self.set_line_width(0.45)
        self.line(12, self.get_y(), 42, self.get_y())
        self.set_draw_color(*BORDER_LIGHT)
        self.set_line_width(0.2)
        self.line(42, self.get_y(), self.w - 12, self.get_y())
        self.ln(2.2)
        self.set_text_color(*TEXT_DARK)

    def add_styled_table(
        self,
        headers: Sequence[str],
        rows: Sequence[Sequence[str]],
        col_widths: Sequence[float],
        alignments: Sequence[str],
        total_row: Optional[Sequence[str]] = None,
        font_size: float = 8.0,
        padding: tuple[float, float, float, float] = (1.7, 1.5, 1.7, 1.5),
    ) -> None:
        """Render a paginated table with repeating headers, zebra striping, and optional totals row."""
        # CRITICAL: Always reset active fill/text color before entering fpdf2.table(),
        # because fpdf2 uses the active fill_color as the base fill for unshaded rows!
        self.set_fill_color(*WHITE)
        self.set_text_color(*TEXT_DARK)
        self.set_font("DejaVu", "", font_size)
        self.set_draw_color(*BORDER_LIGHT)
        self.set_line_width(0.2)

        headings_style = FontFace(
            emphasis="BOLD",
            color=WHITE,
            fill_color=SLATE_HDR,
            size_pt=max(font_size, 7.5),
        )
        total_style = FontFace(
            emphasis="BOLD",
            color=NAVY,
            fill_color=TOTAL_BG,
            size_pt=font_size,
        )

        with self.table(
            col_widths=tuple(col_widths),
            text_align=tuple(alignments),
            borders_layout="HORIZONTAL_LINES",
            cell_fill_color=ROW_ZEBRA,
            cell_fill_mode="ROWS",
            headings_style=headings_style,
            first_row_as_headings=True,
            repeat_headings=1,
            padding=padding,
            line_height=font_size * 0.52,
        ) as tbl:
            hdr = tbl.row()
            for h in headers:
                hdr.cell(_safe_text(h, empty=""))

            for r in rows:
                tr = tbl.row()
                for val in r:
                    tr.cell(_safe_text(val, empty="—"))

            if total_row:
                tr_tot = tbl.row(style=total_style)
                for val in total_row:
                    tr_tot.cell(_safe_text(val, empty=""))

        self.set_fill_color(*WHITE)
        self.set_text_color(*TEXT_DARK)
        self.ln(4.0)

    def to_bytes(self) -> bytes:
        return bytes(self.output())


# ======================================================================
# 1. Receivables / Payables Complete PDF (ALL Parties + Ageing + Bills)
# ======================================================================
def render_outstanding_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    report_type: str = "receivables",
    min_overdue_days: int = 0,
    as_of_date: Optional[date] = None,
    party_query: Optional[str] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    is_rec = report_type.lower().startswith("rec") or "debt" in report_type.lower()
    norm_type = "receivables" if is_rec else "payables"
    res = engine.get_outstanding_bills(
        company_query=company_query,
        report_type=norm_type,
        as_of_date=as_of_date,
        min_overdue_days=min_overdue_days,
        party_query=party_query,
        limit=PDF_MAX_ROWS,
    )
    if "error" in res:
        return None, "", res["error"], res

    comp = res["company_name"]
    label_plural = "Debtors (Receivables)" if is_rec else "Creditors (Payables)"
    slug = "Debtors" if is_rec else "Creditors"
    parties = res.get("top_parties", [])
    bills = res.get("top_overdue_bills", [])
    party_count = int(res.get("party_count", len(parties)))
    total_fmt = res.get("total_outstanding_formatted", "₹0.00")
    total_short = res.get("total_outstanding_short", total_fmt)
    age = res.get("billwise_ageing", {})
    sync_ts = res.get("last_sync_at") or "N/A"

    over_90 = age.get("over_90_days", {}).get("amount", 0.0)
    billwise_total = sum(v.get("amount", 0.0) for v in age.values())
    subtitle = f"{comp}  |  As of {res['as_of_date']}"
    if min_overdue_days > 0:
        subtitle += f"  |  Overdue >= {min_overdue_days} Days"

    pdf = TallyPDF(
        title=f"Complete {label_plural} Report",
        subtitle=subtitle,
        sync_ts=sync_ts,
    )
    pdf.add_page()

    accent_main = BLUE if is_rec else AMBER
    pdf.add_kpi_cards(
        [
            (
                f"Total {'Receivables' if is_rec else 'Payables'}",
                total_short,
                total_fmt,
                accent_main,
            ),
            (
                f"Active {'Debtors' if is_rec else 'Creditors'}",
                str(party_count),
                "All parties included below",
                NAVY,
            ),
            (
                "Bill-wise Tracked",
                format_inr_short(billwise_total),
                format_inr(billwise_total),
                GREEN,
            ),
            (
                "Overdue > 90 Days",
                format_inr_short(over_90),
                format_inr(over_90),
                RED if over_90 > 0 else GREEN,
            ),
        ]
    )

    # Bill-wise Ageing Summary strip table (when billwise data exists)
    if billwise_total > 0:
        pdf.add_section_heading("Bill-wise Overdue Ageing Summary")
        age_headers = ["Not Due", "0-30 Days", "31-60 Days", "61-90 Days", "90+ Days", "Total Bill-wise"]
        age_vals = [
            age.get("not_due", {}).get("formatted", "₹0.00"),
            age.get("0_30_days", {}).get("formatted", "₹0.00"),
            age.get("31_60_days", {}).get("formatted", "₹0.00"),
            age.get("61_90_days", {}).get("formatted", "₹0.00"),
            age.get("over_90_days", {}).get("formatted", "₹0.00"),
            format_inr(billwise_total),
        ]
        pdf.add_styled_table(
            headers=age_headers,
            rows=[age_vals],
            col_widths=[31, 31, 31, 31, 31, 31],
            alignments=["RIGHT"] * 6,
            font_size=7.8,
        )

    # Complete Party List Table (ALL parties, zero truncation!)
    pdf.add_section_heading(
        f"All {'Sundry Debtors' if is_rec else 'Sundry Creditors'} ({party_count} Parties)",
        right_note="Sorted highest to lowest balance",
    )
    if parties:
        rows = []
        for idx, p in enumerate(parties, start=1):
            contact = p.get("phone") or p.get("gstin") or "—"
            cr_days = f"{p['credit_period_days']}d" if p.get("credit_period_days") else "—"
            bw = p.get("billwise_tracked", 0.0)
            bw_str = format_inr(bw) if bw > 0 else "—"
            rows.append(
                [
                    str(idx),
                    p["party_name"],
                    contact,
                    cr_days,
                    bw_str,
                    p["formatted"],
                ]
            )
        pdf.add_styled_table(
            headers=["#", "Party Name", "Phone / GSTIN", "Cr Days", "Bill-wise", "Outstanding (₹)"],
            rows=rows,
            col_widths=[10, 62, 32, 14, 33, 35],
            alignments=["CENTER", "LEFT", "LEFT", "CENTER", "RIGHT", "RIGHT"],
            total_row=["", f"TOTAL ({party_count} Parties)", "", "", format_inr(billwise_total) if billwise_total > 0 else "—", total_fmt],
            font_size=7.6,
        )
    else:
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(0, 8, "No outstanding parties found for the selected criteria.", new_x="LMARGIN", new_y="NEXT")

    # Overdue Bills Section (up to 400 bills so huge DBs stay snappy and lightweight)
    if bills:
        shown_bills = bills[:400]
        note = (
            f"Showing top {len(shown_bills)} of {len(bills)} bills"
            if len(bills) > len(shown_bills)
            else f"{len(bills)} open bills"
        )
        pdf.add_section_heading("Pending / Overdue Bills Breakdown", right_note=note)
        bill_rows = [
            [
                str(idx),
                b["party_name"],
                b.get("bill_name") or "—",
                b.get("bill_date") or "—",
                b.get("due_date") or "—",
                f"{b.get('overdue_days', 0)}d",
                b["formatted"],
            ]
            for idx, b in enumerate(shown_bills, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", "Party Name", "Bill Ref", "Bill Date", "Due Date", "Overdue", "Pending (₹)"],
            rows=bill_rows,
            col_widths=[9, 53, 29, 20, 20, 19, 36],
            alignments=["CENTER", "LEFT", "LEFT", "CENTER", "CENTER", "RIGHT", "RIGHT"],
            font_size=7.4,
        )

    filename = make_pdf_filename(comp, slug)
    top_preview = "\n".join(
        f"{i}. {p['party_name']}: **{format_inr_short(p['outstanding'])}**"
        for i, p in enumerate(parties[:5], start=1)
    )
    cap_lines = [
        f"**{comp}** — Complete {label_plural} PDF ({party_count} Parties)",
        f"• **Total Outstanding:** **{total_short}** ({total_fmt})",
    ]
    if over_90 > 0:
        cap_lines.append(f"• **Overdue >90 Days:** {format_inr_short(over_90)}")
    if top_preview:
        cap_lines.append(f"\n**Top 5 Preview** _(all {party_count} parties inside PDF)_:\n{top_preview}")
    cap_lines.append(f"\n_Data as of: {sync_ts}_")

    return (
        pdf.to_bytes(),
        filename,
        "\n".join(cap_lines),
        {
            "company_name": comp,
            "report_type": label_plural,
            "party_count": party_count,
            "total_outstanding": res.get("total_outstanding", 0.0),
            "total_outstanding_formatted": total_fmt,
        },
    )


# ======================================================================
# 2. Complete Party / Ledger Statement PDF (ALL Chronological Entries)
# ======================================================================
def render_ledger_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    ledger_query: str,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    stmt = engine.get_ledger_statement(
        company_query=company_query,
        ledger_query=ledger_query,
        from_date=from_date,
        to_date=to_date,
        limit=PDF_MAX_ROWS,
    )
    if "error" in stmt:
        return None, "", stmt["error"], stmt

    comp = stmt["company_name"]
    ldg_name = stmt["ledger_name"]
    sync_ts = stmt.get("last_sync_at") or "N/A"
    txns = stmt.get("transactions", [])
    total_txns = int(stmt.get("total_transactions", len(txns)))

    pdf = TallyPDF(
        title=f"Ledger Statement — {ldg_name}",
        subtitle=f"{comp}  |  Period: {stmt['period']}",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    # Party metadata ribbon
    meta_parts = [f"Group: {stmt.get('group') or '—'}"]
    if stmt.get("phone"):
        meta_parts.append(f"Phone: {stmt['phone']}")
    if stmt.get("gstin"):
        meta_parts.append(f"GSTIN: {stmt['gstin']}")
    if stmt.get("credit_period_days"):
        meta_parts.append(f"Credit Period: {stmt['credit_period_days']} days")
    pdf.set_x(12)
    pdf.set_font("DejaVu", "", 7.8)
    pdf.set_text_color(*TEXT_MUTED)
    pdf.multi_cell(pdf.epw, 4.5, _safe_text("  |  ".join(meta_parts)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1.5)

    closing_signed = float(stmt.get("closing_balance_signed", 0.0))
    closing_accent = BLUE if closing_signed < 0 else (AMBER if closing_signed > 0 else GREEN)

    pdf.add_kpi_cards(
        [
            ("Opening Balance", stmt["opening_balance"], "Brought forward", NAVY),
            ("Total Debit (Dr)", stmt["period_debit_formatted"], f"{total_txns} total entries", BLUE),
            ("Total Credit (Cr)", stmt["period_credit_formatted"], stmt["period"], GREEN),
            ("Closing Balance", stmt["closing_balance"], "Current net balance", closing_accent),
        ]
    )

    pdf.add_section_heading(
        f"Chronological Transactions ({total_txns} Entries)",
        right_note=f"Period: {stmt['period']}",
    )
    if txns:
        rows = []
        for t in txns:
            dr_s = format_inr(t["debit"]) if t["debit"] else "—"
            cr_s = format_inr(t["credit"]) if t["credit"] else "—"
            particulars = t.get("narration") or t.get("party_or_ref") or "—"
            rows.append(
                [
                    t["date"],
                    t.get("voucher_type") or "—",
                    t.get("voucher_number") or "—",
                    _safe_text(particulars, 70),
                    dr_s,
                    cr_s,
                    t["running_balance"],
                ]
            )
        pdf.add_styled_table(
            headers=["Date", "Type", "Vch No", "Particulars / Narration", "Debit (₹)", "Credit (₹)", "Balance"],
            rows=rows,
            col_widths=[18.5, 16.5, 22, 41, 28.5, 28.5, 31],
            alignments=["CENTER", "LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "RIGHT"],
            total_row=[
                "",
                "TOTAL",
                f"{total_txns} entries",
                f"Opening: {stmt['opening_balance']}",
                stmt["period_debit_formatted"],
                stmt["period_credit_formatted"],
                stmt["closing_balance"],
            ],
            font_size=7.0,
            padding=(1.6, 1.2, 1.6, 1.2),
        )
    else:
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(0, 8, "No transactions recorded in this period.", new_x="LMARGIN", new_y="NEXT")

    filename = make_pdf_filename(comp, "Ledger", extra=ldg_name)
    caption = "\n".join(
        [
            f"**{ldg_name}** ({comp}) — Full Ledger PDF",
            f"• **Opening:** {stmt['opening_balance']} | **Closing:** **{stmt['closing_balance']}**",
            f"• **Total Dr:** {stmt['period_debit_formatted']} | **Total Cr:** {stmt['period_credit_formatted']}",
            f"• **Entries included in PDF:** {total_txns} ({stmt['period']})",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return (
        pdf.to_bytes(),
        filename,
        caption,
        {
            "company_name": comp,
            "ledger_name": ldg_name,
            "closing_balance": stmt["closing_balance"],
            "total_transactions": total_txns,
        },
    )


# ======================================================================
# 3. Profit & Loss PDF
# ======================================================================
def render_pnl_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    pnl = engine.get_profit_and_loss(company_query, from_date=from_date, to_date=to_date)
    if "error" in pnl:
        return None, "", pnl["error"], pnl

    comp = pnl["company_name"]
    tr = pnl["trading_account"]
    pl = pnl["profit_and_loss"]
    sync_ts = pnl.get("last_sync_at") or "N/A"
    net_positive = pl["net_profit"] >= 0

    pdf = TallyPDF(
        title="Profit & Loss Statement",
        subtitle=f"{comp}  |  {pnl['financial_year']} ({pnl['period']})",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Total Sales", format_inr_short(tr["sales"]), tr["sales_formatted"], BLUE),
            ("Total Purchases", format_inr_short(tr["purchases"]), tr["purchases_formatted"], AMBER),
            ("Gross Profit", format_inr_short(tr["gross_profit"]), f"Margin: {tr['gross_margin_pct']}%", GREEN if tr["gross_profit"] >= 0 else RED),
            (pl["status"], pl["net_profit_short"], f"Margin: {pl['net_margin_pct']}%", GREEN if net_positive else RED),
        ]
    )

    pdf.add_section_heading("Trading & Profit & Loss Account Summary")
    summary_rows = [
        ["Sales Accounts", "Trading Credit", tr["sales_formatted"]],
        ["Direct Incomes", "Trading Credit", tr["direct_incomes_formatted"]],
        ["Closing Stock", "Trading Credit", tr["closing_stock_formatted"]],
        ["Opening Stock", "Trading Debit", tr["opening_stock_formatted"]],
        ["Purchase Accounts", "Trading Debit", tr["purchases_formatted"]],
        ["Direct Expenses", "Trading Debit", tr["direct_expenses_formatted"]],
        ["GROSS PROFIT / (LOSS)", f"Margin {tr['gross_margin_pct']}%", tr["gross_profit_formatted"]],
        ["Add: Indirect Incomes", "P&L Credit", pl["indirect_incomes_formatted"]],
        ["Less: Indirect Expenses", "P&L Debit", pl["indirect_expenses_formatted"]],
    ]
    pdf.add_styled_table(
        headers=["Particulars", "Section", "Amount (₹)"],
        rows=summary_rows,
        col_widths=[96, 44, 46],
        alignments=["LEFT", "LEFT", "RIGHT"],
        total_row=[pl["status"].upper(), f"Net Margin {pl['net_margin_pct']}%", pl["net_profit_formatted"]],
        font_size=8.2,
    )

    if pnl.get("note"):
        pdf.set_x(12)
        pdf.set_font("DejaVu", "", 7.5)
        pdf.set_text_color(*TEXT_MUTED)
        pdf.multi_cell(pdf.epw, 4.2, f"Note: {_safe_text(pnl['note'])}", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2.5)
        pdf.set_text_color(*TEXT_DARK)

    # Ledger-wise breakdown sections
    bd = pnl.get("breakdown", {})
    sections = [
        ("Sales Ledgers Breakdown", bd.get("sales_ledgers", [])),
        ("Purchase Ledgers Breakdown", bd.get("purchase_ledgers", [])),
        ("Direct Expenses Breakdown", bd.get("direct_expense_ledgers", [])),
        ("Indirect Expenses Breakdown", bd.get("indirect_expense_ledgers", [])),
        ("Indirect Incomes Breakdown", bd.get("indirect_income_ledgers", [])),
    ]
    for sec_title, items in sections:
        if not items:
            continue
        pdf.add_section_heading(sec_title, right_note=f"{len(items)} ledgers")
        sec_total = sum(x["amount"] for x in items)
        rows = [
            [str(i), x["ledger"], x.get("group") or "—", x["formatted"]]
            for i, x in enumerate(items, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", "Ledger Name", "Account Group", "Amount (₹)"],
            rows=rows,
            col_widths=[12, 86, 50, 38],
            alignments=["CENTER", "LEFT", "LEFT", "RIGHT"],
            total_row=["", "Section Subtotal", "", format_inr(sec_total)],
            font_size=7.8,
        )

    filename = make_pdf_filename(comp, "Profit_and_Loss")
    caption = "\n".join(
        [
            f"**{comp}** — Profit & Loss PDF ({pnl['financial_year']})",
            f"• **Sales:** {tr['sales_formatted']} | **Purchases:** {tr['purchases_formatted']}",
            f"• **Gross Profit:** {tr['gross_profit_formatted']} ({tr['gross_margin_pct']}%)",
            f"• **{pl['status']}:** **{pl['net_profit_formatted']}** ({pl['net_margin_pct']}%)",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return (
        pdf.to_bytes(),
        filename,
        caption,
        {"company_name": comp, "net_profit": pl["net_profit"], "sales": tr["sales"]},
    )


# ======================================================================
# 4. Balance Sheet PDF
# ======================================================================
def render_balance_sheet_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    bs = engine.get_balance_sheet(company_query, as_of_date=as_of_date)
    if "error" in bs:
        return None, "", bs["error"], bs

    comp = bs["company_name"]
    sync_ts = bs.get("last_sync_at") or "N/A"
    bc = bs["balance_check"]
    tallied_str = "Tallied (₹0.00 diff)" if bc["is_tallied"] else f"Diff: {format_inr(bc['difference'])}"

    pdf = TallyPDF(
        title="Balance Sheet",
        subtitle=f"{comp}  |  As of {bs['as_of_date']} ({bs['financial_year']})",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Total Assets", bs["assets"]["total_short"], bs["assets"]["total_formatted"], BLUE),
            ("Liabilities & Equity", bs["liabilities_and_equity"]["total_short"], bs["liabilities_and_equity"]["total_formatted"], NAVY),
            ("Double-Entry Check", "TALLIED" if bc["is_tallied"] else "DIFF", tallied_str, GREEN if bc["is_tallied"] else RED),
        ]
    )

    for side_title, side_data in [
        ("Liabilities & Equity", bs["liabilities_and_equity"]),
        ("Assets", bs["assets"]),
    ]:
        pdf.add_section_heading(side_title, right_note=f"Total: {side_data['total_formatted']}")
        rows = []
        for sec in side_data.get("sections", []):
            rows.append([sec["head"].upper(), "Primary Head", sec["formatted"]])
            for sub in sec.get("subgroups", []):
                if sub["group"] != sec["head"]:
                    rows.append([f"    • {sub['group']}", "Subgroup", sub["formatted"]])
        pdf.add_styled_table(
            headers=["Account Head / Subgroup", "Level", "Amount (₹)"],
            rows=rows or [["No balances", "—", "₹0.00"]],
            col_widths=[108, 34, 44],
            alignments=["LEFT", "LEFT", "RIGHT"],
            total_row=[f"TOTAL {side_title.upper()}", "", side_data["total_formatted"]],
            font_size=8.0,
        )

    filename = make_pdf_filename(comp, "Balance_Sheet")
    caption = "\n".join(
        [
            f"**{comp}** — Balance Sheet PDF (as of {bs['as_of_date']})",
            f"• **Total Assets:** **{bs['assets']['total_formatted']}** ({bs['assets']['total_short']})",
            f"• **Liabilities & Equity:** **{bs['liabilities_and_equity']['total_formatted']}**",
            f"• **Check:** {tallied_str}",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return (
        pdf.to_bytes(),
        filename,
        caption,
        {"company_name": comp, "total_assets": bs["assets"]["total"], "is_tallied": bc["is_tallied"]},
    )


# ======================================================================
# 5. Trial Balance PDF
# ======================================================================
def render_trial_balance_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    tb = engine.get_trial_balance(company_query, from_date=from_date, to_date=to_date)
    if "error" in tb:
        return None, "", tb["error"], tb

    comp = tb["company_name"]
    sync_ts = tb.get("last_sync_at") or "N/A"
    bal_label = "Balanced" if tb["is_balanced"] else f"Diff: {format_inr(tb['difference'])}"

    pdf = TallyPDF(
        title="Trial Balance (Group-wise)",
        subtitle=f"{comp}  |  Period: {tb['period']}",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Total Debit (Dr)", format_inr_short(tb["total_debit"]), tb["total_debit_formatted"], BLUE),
            ("Total Credit (Cr)", format_inr_short(tb["total_credit"]), tb["total_credit_formatted"], GREEN),
            ("Status", "BALANCED" if tb["is_balanced"] else "CHECK", bal_label, GREEN if tb["is_balanced"] else RED),
        ]
    )

    pdf.add_section_heading("Account Groups Closing Balances", right_note=f"{len(tb['groups'])} groups")
    rows = [
        [str(i), g["group"], g["debit_formatted"] if g["debit"] else "—", g["credit_formatted"] if g["credit"] else "—"]
        for i, g in enumerate(tb["groups"], start=1)
    ]
    pdf.add_styled_table(
        headers=["#", "Account Group", "Closing Debit (₹)", "Closing Credit (₹)"],
        rows=rows or [["", "No balances", "—", "—"]],
        col_widths=[12, 94, 40, 40],
        alignments=["CENTER", "LEFT", "RIGHT", "RIGHT"],
        total_row=["", "GRAND TOTAL", tb["total_debit_formatted"], tb["total_credit_formatted"]],
        font_size=8.0,
    )

    filename = make_pdf_filename(comp, "Trial_Balance")
    caption = "\n".join(
        [
            f"**{comp}** — Trial Balance PDF ({tb['period']})",
            f"• **Total Debit:** {tb['total_debit_formatted']}",
            f"• **Total Credit:** {tb['total_credit_formatted']}",
            f"• **Status:** {bal_label}",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return pdf.to_bytes(), filename, caption, {"company_name": comp, "is_balanced": tb["is_balanced"]}


# ======================================================================
# 6. Cash & Bank Position PDF
# ======================================================================
def render_cash_bank_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    cb = engine.get_cash_and_bank_balances(company_query=company_query, as_of_date=as_of_date)
    if "error" in cb:
        return None, "", cb["error"], cb

    cons = cb["consolidated"]
    sync_ts = max((c.get("last_sync_at") or "" for c in cb["companies"]), default="N/A")
    comp_label = (
        cb["companies"][0]["company_name"]
        if len(cb["companies"]) == 1
        else f"All {len(cb['companies'])} Companies Consolidated"
    )

    pdf = TallyPDF(
        title="Cash & Bank Position Report",
        subtitle=f"{comp_label}  |  As of {cb['as_of_date']}",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Cash-in-Hand", format_inr_short(cons["total_cash"]), cons["total_cash_formatted"], GREEN),
            ("Bank Accounts", format_inr_short(cons["total_bank"]), cons["total_bank_formatted"], BLUE),
            ("Bank OD / OCC", format_inr_short(cons["total_od_net"]), cons["total_od_formatted"], AMBER),
            ("Net Liquid Funds", cons["net_liquid_short"], cons["net_liquid_formatted"], NAVY),
        ]
    )

    for comp_block in cb["companies"]:
        pdf.add_section_heading(
            comp_block["company_name"],
            right_note=f"Net Liquid: {comp_block['net_liquid_formatted']}",
        )
        rows = []
        for cat, accts in [
            ("Cash-in-Hand", comp_block.get("cash_accounts", [])),
            ("Bank Account", comp_block.get("bank_accounts", [])),
            ("Bank OD / OCC", comp_block.get("od_accounts", [])),
        ]:
            for a in accts:
                rows.append([a["ledger_name"], cat, a["dr_cr"], a["formatted"]])
        pdf.add_styled_table(
            headers=["Account / Ledger Name", "Category", "Tally Balance", "Available (₹)"],
            rows=rows or [["No Cash/Bank ledgers found", "—", "—", "₹0.00"]],
            col_widths=[78, 34, 38, 36],
            alignments=["LEFT", "LEFT", "RIGHT", "RIGHT"],
            total_row=["NET LIQUID FUNDS", "", "", comp_block["net_liquid_formatted"]],
            font_size=8.0,
        )

    filename = make_pdf_filename(
        cb["companies"][0]["company_name"] if len(cb["companies"]) == 1 else "Consolidated",
        "Cash_and_Bank",
    )
    caption = "\n".join(
        [
            f"**Cash & Bank PDF** — {comp_label} (as of {cb['as_of_date']})",
            f"• **Cash-in-Hand:** {cons['total_cash_formatted']}",
            f"• **Bank Accounts:** {cons['total_bank_formatted']}",
            f"• **Bank OD/OCC:** {cons['total_od_formatted']}",
            f"• **Net Liquid Funds:** **{cons['net_liquid_formatted']}** ({cons['net_liquid_short']})",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return pdf.to_bytes(), filename, caption, {"net_liquid_funds": cons["net_liquid_funds"]}


# ======================================================================
# 7. Sales / Purchase Complete Register Summary PDF
# ======================================================================
def render_sales_purchase_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    mode: str = "sales",
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    is_sales = mode.lower().startswith("sal")
    norm_mode = "sales" if is_sales else "purchase"

    by_month = engine.get_sales_purchase_summary(
        company_query, mode=norm_mode, from_date=from_date, to_date=to_date, group_by="month", limit=PDF_MAX_ROWS
    )
    if "error" in by_month:
        return None, "", by_month["error"], by_month

    comp = by_month["company_name"]
    by_party = engine.get_sales_purchase_summary(
        comp, mode=norm_mode, from_date=from_date, to_date=to_date, group_by="party", limit=PDF_MAX_ROWS
    )
    by_item = engine.get_sales_purchase_summary(
        comp, mode=norm_mode, from_date=from_date, to_date=to_date, group_by="item", limit=500
    )

    sync_ts = by_month.get("last_sync_at") or "N/A"
    label = "Sales" if is_sales else "Purchase"
    party_label = "Customers" if is_sales else "Suppliers"
    party_rows_raw = by_party.get("breakdown", [])
    month_rows_raw = by_month.get("breakdown", [])
    item_rows_raw = by_item.get("breakdown", [])

    pdf = TallyPDF(
        title=f"Complete {label} Summary Report",
        subtitle=f"{comp}  |  Period: {by_month['period']}",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            (f"Total {label}", by_month["total_short"], by_month["total_formatted"], BLUE if is_sales else AMBER),
            ("Total Vouchers", str(by_month["voucher_count"]), "Bills / Invoices", NAVY),
            (f"Active {party_label}", str(len(party_rows_raw)), "All parties listed", GREEN),
            ("Active Months", str(len(month_rows_raw)), by_month["period"], NAVY),
        ]
    )

    # Monthly Breakdown
    if month_rows_raw:
        pdf.add_section_heading(f"Month-wise {label} Breakdown")
        m_rows = [
            [r["key"], str(r["voucher_count"]), r["formatted"]]
            for r in month_rows_raw
        ]
        pdf.add_styled_table(
            headers=["Month", "Vouchers", f"{label} Amount (₹)"],
            rows=m_rows,
            col_widths=[74, 42, 70],
            alignments=["LEFT", "RIGHT", "RIGHT"],
            total_row=["TOTAL", str(by_month["voucher_count"]), by_month["total_formatted"]],
            font_size=8.0,
        )

    # All Customers / Suppliers Breakdown
    if party_rows_raw:
        pdf.add_section_heading(
            f"Party-wise {label} ({len(party_rows_raw)} {party_label})",
            right_note="Sorted highest to lowest",
        )
        p_rows = [
            [str(i), r["key"], str(r["voucher_count"]), r["formatted"]]
            for i, r in enumerate(party_rows_raw, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", f"{party_label[:-1]} Name", "Bills", f"{label} Amount (₹)"],
            rows=p_rows,
            col_widths=[12, 110, 22, 42],
            alignments=["CENTER", "LEFT", "RIGHT", "RIGHT"],
            total_row=["", f"TOTAL ({len(party_rows_raw)} Parties)", str(by_month["voucher_count"]), by_month["total_formatted"]],
            font_size=7.6,
        )

    # Item-wise Breakdown (if inventory tracked)
    if item_rows_raw:
        pdf.add_section_heading(f"Item-wise {label} ({len(item_rows_raw)} Items)")
        i_rows = [
            [
                str(i),
                r["item_name"],
                f"{r['quantity']:g} {r.get('unit') or ''}".strip(),
                str(r["voucher_count"]),
                r["formatted"],
            ]
            for i, r in enumerate(item_rows_raw, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", "Stock Item", "Quantity", "Bills", "Value (₹)"],
            rows=i_rows,
            col_widths=[12, 86, 30, 18, 40],
            alignments=["CENTER", "LEFT", "RIGHT", "RIGHT", "RIGHT"],
            font_size=7.6,
        )

    filename = make_pdf_filename(comp, f"{label}_Report")
    caption = "\n".join(
        [
            f"**{comp}** — Complete {label} PDF ({by_month['period']})",
            f"• **Total {label}:** **{by_month['total_short']}** ({by_month['total_formatted']})",
            f"• **Vouchers:** {by_month['voucher_count']} | **{party_label}:** {len(party_rows_raw)}",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return (
        pdf.to_bytes(),
        filename,
        caption,
        {"company_name": comp, "total_value": by_month["total_value"], "party_count": len(party_rows_raw)},
    )


# ======================================================================
# 8. Complete Daybook PDF (with Accounts & Balance Sheet / P&L Format)
# ======================================================================
def render_daybook_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    voucher_type: Optional[str] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    db = engine.get_daybook(
        company_query,
        from_date=from_date,
        to_date=to_date,
        voucher_type=voucher_type,
        limit=PDF_MAX_ROWS,
    )
    if "error" in db:
        return None, "", db["error"], db

    comp = db["company_name"]
    sync_ts = db.get("last_sync_at") or "N/A"
    vouchers = db.get("vouchers", [])
    total_v = int(db.get("total_vouchers", len(vouchers)))
    total_val = sum(v["amount"] for v in vouchers)
    stmt_sum = db.get("summary_by_statement") or {}

    sub = f"{comp}  |  Date: {db['period']}"
    if voucher_type:
        sub += f"  |  Filter: {voucher_type}"

    pdf = TallyPDF(title="Daybook & Entries-by-Account Report", subtitle=sub, sync_ts=sync_ts)
    pdf.add_page()

    stmt_labels = ", ".join(stmt_sum.keys()) if stmt_sum else "—"
    pdf.add_kpi_cards(
        [
            ("Total Entries", str(total_v), db["period"], NAVY),
            ("Total Value", format_inr_short(total_val), format_inr(total_val), BLUE),
            ("Voucher Types", str(len(db.get("summary_by_type", {}))), voucher_type or "All types", GREEN),
            ("Statements Hit", str(len(stmt_sum)), _safe_text(stmt_labels, 30), AMBER),
        ]
    )

    if db.get("summary_by_type"):
        pdf.add_section_heading("Summary by Voucher Type")
        s_rows = [
            [vt, str(info["count"]), info["total"]]
            for vt, info in db["summary_by_type"].items()
        ]
        pdf.add_styled_table(
            headers=["Voucher Type", "Count", "Total Amount (₹)"],
            rows=s_rows,
            col_widths=[96, 36, 54],
            alignments=["LEFT", "RIGHT", "RIGHT"],
            total_row=["TOTAL", str(total_v), format_inr(total_val)],
            font_size=8.0,
        )

    if stmt_sum:
        pdf.add_section_heading("Financial Statement & Account Group Impact")
        st_rows = [
            [st_name, str(info["voucher_count"]), ", ".join(info["groups"])]
            for st_name, info in stmt_sum.items()
        ]
        pdf.add_styled_table(
            headers=["Statement Format", "Entries", "Account Groups Affected"],
            rows=st_rows,
            col_widths=[42, 22, 122],
            alignments=["LEFT", "CENTER", "LEFT"],
            font_size=7.8,
        )

    pdf.add_section_heading(f"All Entries with Affected Accounts ({total_v} Vouchers)")
    if vouchers:
        v_rows = []
        for i, v in enumerate(vouchers, start=1):
            accts = v.get("accounts") or []
            if accts:
                acct_lines = []
                for a in accts[:5]:
                    st_short = "P&L" if a["statement"] == "Profit & Loss" else "B/S"
                    acct_lines.append(f"{a['side']} {a['ledger_name']} ({st_short}: {a['group']})")
                if len(accts) > 5:
                    acct_lines.append(f"+{len(accts) - 5} more ledgers")
                acct_str = "; ".join(acct_lines)
            else:
                acct_str = _safe_text(v.get("party") or v.get("narration") or "—", 70)
            v_rows.append(
                [
                    str(i),
                    v["date"],
                    v["voucher_type"],
                    v.get("voucher_number") or "—",
                    _safe_text(acct_str, 160),
                    v["formatted"],
                ]
            )
        pdf.add_styled_table(
            headers=["#", "Date", "Type", "Vch No", "Affected Accounts & Format (B/S / P&L)", "Amount (₹)"],
            rows=v_rows,
            col_widths=[9, 19, 19, 21, 84, 34],
            alignments=["CENTER", "CENTER", "LEFT", "LEFT", "LEFT", "RIGHT"],
            total_row=["", "", "TOTAL", f"{total_v} entries", "", format_inr(total_val)],
            font_size=7.0,
            padding=(1.6, 1.3, 1.6, 1.3),
        )
    else:
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(0, 8, f"No vouchers recorded for {db['period']}.", new_x="LMARGIN", new_y="NEXT")

    by_type = ", ".join(f"{k}: {v['count']}" for k, v in db.get("summary_by_type", {}).items())
    stmt_parts = [
        f"**{st_name}** ({', '.join(info['groups'][:3])})"
        for st_name, info in stmt_sum.items()
    ]
    preview_lines = []
    for v in vouchers[:4]:
        vno = f" #{v['voucher_number']}" if v.get("voucher_number") else ""
        accts = v.get("accounts") or []
        if accts:
            tags = ", ".join(
                f"{a['side']} {a['ledger_name']} [{'P&L' if a['statement'] == 'Profit & Loss' else 'B/S'}]"
                for a in accts[:2]
            )
            preview_lines.append(f"• **{v['voucher_type']}{vno}** ({format_inr_short(v['amount'])}): {tags}")
        else:
            preview_lines.append(f"• **{v['voucher_type']}{vno}** | {v.get('party') or '—'}: **{format_inr_short(v['amount'])}**")

    cap_lines = [
        f"**{comp}** — Daybook & Entries ({db['period']})",
        f"• **Total Entries:** **{total_v}** ({by_type or 'None'}) | **Value:** **{format_inr_short(total_val)}**",
    ]
    if stmt_parts:
        cap_lines.append("• **Format:** " + " + ".join(stmt_parts))
    if preview_lines:
        cap_lines.append("\n" + "\n".join(preview_lines))
    if total_v > 4:
        cap_lines.append(f"_Complete list of all {total_v} entries & accounts attached in PDF above._")
    cap_lines.append(f"\n_Data as of: {sync_ts}_")

    filename = make_pdf_filename(comp, "Daybook_Entries", extra=db["period"] if " " not in db["period"] else None)
    return (
        pdf.to_bytes(),
        filename,
        "\n".join(cap_lines),
        {
            "company_name": comp,
            "period": db["period"],
            "total_vouchers": total_v,
            "total_value": total_val,
        },
    )


# ======================================================================
# 8b. Daily Billing PDF (Sales Bills + Product Summary & Products per Bill)
# ======================================================================
def render_daily_billing_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    bill = engine.get_daily_billing(
        company_query,
        from_date=from_date,
        to_date=to_date,
        limit=PDF_MAX_ROWS,
    )
    if "error" in bill:
        return None, "", bill["error"], bill

    comp = bill["company_name"]
    sync_ts = bill.get("last_sync_at") or "N/A"
    bills = bill.get("bills", [])
    prod_sum = bill.get("product_summary", [])
    bill_count = int(bill["bill_count"])
    unique_prods = int(bill["unique_product_count"])
    total_qty = bill["total_product_qty"]

    pdf = TallyPDF(
        title="Daily Billing & Product Register",
        subtitle=f"{comp}  |  Date: {bill['period']}",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Total Bills", str(bill_count), bill["period"], NAVY),
            ("Total Billing Value", bill["total_billing_short"], bill["total_billing_formatted"], BLUE),
            ("Products Billed", f"{total_qty:g} units" if unique_prods > 0 else "0 items", f"{bill['total_product_lines']} product line(s)", GREEN),
            ("Unique Products", str(unique_prods), "Item-wise breakdown below" if unique_prods > 0 else "Accounting-only bills", AMBER),
        ]
    )

    if prod_sum:
        pdf.add_section_heading("Product-wise Billing Summary", right_note=f"{unique_prods} product(s)")
        p_rows = [
            [
                str(i),
                p["item_name"],
                str(p["bill_count"]),
                f"{p['total_qty']:g} {p.get('unit') or ''}".strip(),
                p["formatted"],
            ]
            for i, p in enumerate(prod_sum, start=1)
        ]
        prod_total = sum(p["amount"] for p in prod_sum)
        pdf.add_styled_table(
            headers=["#", "Product / Stock Item", "Bills", "Total Qty", "Taxable Value (₹)"],
            rows=p_rows,
            col_widths=[10, 86, 18, 34, 38],
            alignments=["CENTER", "LEFT", "RIGHT", "RIGHT", "RIGHT"],
            total_row=["", f"TOTAL ({unique_prods} Products)", str(bill_count), f"{total_qty:g}", format_inr(prod_total)],
            font_size=7.6,
        )

    pdf.add_section_heading(f"Bill-by-Bill Register ({bill_count} Bills)")
    if bills:
        b_rows = []
        for i, b in enumerate(bills, start=1):
            if b["products"]:
                p_str = "; ".join(
                    f"{p['item_name']} ({p['quantity']:g}{(' ' + p['unit']) if p.get('unit') else ''})"
                    for p in b["products"]
                )
            else:
                p_str = "Accounting-only invoice"
            b_rows.append(
                [
                    str(i),
                    b.get("voucher_number") or "—",
                    b["party"],
                    _safe_text(p_str, 150),
                    b["formatted"],
                ]
            )
        pdf.add_styled_table(
            headers=["#", "Bill No", "Party / Customer", "Products Billed", "Bill Amount (₹)"],
            rows=b_rows,
            col_widths=[10, 26, 52, 62, 36],
            alignments=["CENTER", "LEFT", "LEFT", "LEFT", "RIGHT"],
            total_row=["", "TOTAL", f"{bill_count} sales bills", f"{total_qty:g} units" if unique_prods > 0 else "", bill["total_billing_formatted"]],
            font_size=7.2,
            padding=(1.6, 1.3, 1.6, 1.3),
        )
    else:
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(0, 8, f"No sales bills recorded for {bill['period']}.", new_x="LMARGIN", new_y="NEXT")

    prod_line = (
        f"• **Products Billed:** {total_qty:g} units across {unique_prods} product(s)"
        if unique_prods > 0
        else "• **Products Billed:** Accounting-only invoices (no stock item lines)"
    )
    b_preview = []
    for idx_b, b in enumerate(bills[:5], start=1):
        vno = f" ({b['voucher_number']})" if b.get("voucher_number") else ""
        if b["products"]:
            p_str = ", ".join(
                f"{p['item_name']} ({p['quantity']:g}{(' ' + p['unit']) if p.get('unit') else ''})"
                for p in b["products"][:2]
            )
            if len(b["products"]) > 2:
                p_str += f" +{len(b['products']) - 2} more"
            b_preview.append(f"{idx_b}. {b['party']}{vno}: **{b['short']}** — {p_str}")
        else:
            b_preview.append(f"{idx_b}. {b['party']}{vno}: **{b['short']}**")

    cap_lines = [
        f"**{comp}** — Today's Billing ({bill['period']})",
        f"• **Total Bills:** **{bill_count}** | **Total Value:** **{bill['total_billing_short']}** ({bill['total_billing_formatted']})",
        prod_line,
    ]
    if b_preview:
        cap_lines.append("\n" + "\n".join(b_preview))
    if bill_count > 5:
        cap_lines.append(f"_All {bill_count} bills & product breakdown attached in PDF above._")
    cap_lines.append(f"\n_Data as of: {sync_ts}_")

    filename = make_pdf_filename(comp, "Daily_Billing", extra=bill["period"] if " " not in bill["period"] else None)
    return (
        pdf.to_bytes(),
        filename,
        "\n".join(cap_lines),
        {
            "company_name": comp,
            "period": bill["period"],
            "bill_count": bill_count,
            "total_billing_value": bill["total_billing_value"],
            "unique_product_count": unique_prods,
        },
    )


# ======================================================================
# 9. Complete Stock / Inventory PDF
# ======================================================================
def render_stock_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    item_query: Optional[str] = None,
    group_query: Optional[str] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    st = engine.get_stock_summary(
        company_query, item_query=item_query, group_query=group_query, limit=PDF_MAX_ROWS
    )
    if "error" in st:
        return None, "", st["error"], st

    comp = st["company_name"]
    sync_ts = st.get("last_sync_at") or "N/A"
    items = st.get("items", [])
    groups = st.get("by_group", [])

    pdf = TallyPDF(
        title="Complete Stock & Inventory Report",
        subtitle=f"{comp}  |  {st['item_count']} Stock Items",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Total Stock Value", st["total_stock_short"], st["total_stock_formatted"], BLUE),
            ("Total Stock Items", str(st["item_count"]), "All items listed below", NAVY),
            ("Stock Groups", str(len(groups)), group_query or "All groups", GREEN),
        ]
    )

    if groups:
        pdf.add_section_heading("Valuation by Stock Group")
        g_rows = [[str(i), g["group"], g["formatted"]] for i, g in enumerate(groups, start=1)]
        pdf.add_styled_table(
            headers=["#", "Stock Group", "Closing Value (₹)"],
            rows=g_rows,
            col_widths=[14, 122, 50],
            alignments=["CENTER", "LEFT", "RIGHT"],
            total_row=["", "TOTAL STOCK VALUE", st["total_stock_formatted"]],
            font_size=8.0,
        )

    pdf.add_section_heading(f"All Stock Items ({st['item_count']} Items)")
    if items:
        i_rows = [
            [
                str(idx),
                it["name"],
                it.get("group") or "—",
                f"{it['closing_qty']:g} {it.get('unit') or ''}".strip(),
                format_inr(it["closing_rate"]),
                it.get("hsn_code") or "—",
                it["formatted_value"],
            ]
            for idx, it in enumerate(items, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", "Item Name", "Group", "Closing Qty", "Rate (₹)", "HSN", "Value (₹)"],
            rows=i_rows,
            col_widths=[9, 54, 27, 23, 25, 16, 32],
            alignments=["CENTER", "LEFT", "LEFT", "RIGHT", "RIGHT", "CENTER", "RIGHT"],
            total_row=["", f"TOTAL ({st['item_count']} Items)", "", "", "", "", st["total_stock_formatted"]],
            font_size=7.3,
        )
    else:
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(0, 8, "No stock items found.", new_x="LMARGIN", new_y="NEXT")

    filename = make_pdf_filename(comp, "Stock_Summary")
    caption = "\n".join(
        [
            f"**{comp}** — Complete Stock PDF ({st['item_count']} Items)",
            f"• **Total Stock Value:** **{st['total_stock_short']}** ({st['total_stock_formatted']})",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return pdf.to_bytes(), filename, caption, {"company_name": comp, "item_count": st["item_count"]}


# ======================================================================
# 10. GST Summary PDF
# ======================================================================
def render_gst_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    gst = engine.get_gst_summary(company_query, from_date=from_date, to_date=to_date)
    if "error" in gst:
        return None, "", gst["error"], gst

    comp = gst["company_name"]
    sync_ts = gst.get("last_sync_at") or "N/A"
    ledgers = gst.get("ledgers", [])

    pdf = TallyPDF(
        title="GST Summary Report",
        subtitle=f"{comp}  |  Period: {gst['period']}",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("Output GST", format_inr_short(gst["output_gst"]), gst["output_gst_formatted"], AMBER),
            ("Input Tax Credit (ITC)", format_inr_short(gst["input_gst_credit"]), gst["input_gst_formatted"], GREEN),
            (gst["status"], format_inr_short(gst["net_gst_payable"]), gst["net_gst_formatted"], RED if gst["net_gst_payable"] > 0 else GREEN),
        ]
    )

    pdf.add_section_heading("GST Ledger-wise Breakdown", right_note=f"{len(ledgers)} tax ledgers")
    if ledgers:
        rows = [
            [
                str(i),
                l["ledger"],
                format_inr(l["debit_input"]),
                format_inr(l["credit_output"]),
                l["formatted"],
            ]
            for i, l in enumerate(ledgers, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", "GST Ledger", "Debit / Input (₹)", "Credit / Output (₹)", "Net Payable (₹)"],
            rows=rows,
            col_widths=[12, 74, 33, 33, 34],
            alignments=["CENTER", "LEFT", "RIGHT", "RIGHT", "RIGHT"],
            total_row=[
                "",
                gst["status"].upper(),
                gst["input_gst_formatted"],
                gst["output_gst_formatted"],
                gst["net_gst_formatted"],
            ],
            font_size=7.8,
        )
    else:
        pdf.set_font("DejaVu", "", 9)
        pdf.cell(0, 8, "No GST ledger movements found in this period.", new_x="LMARGIN", new_y="NEXT")

    filename = make_pdf_filename(comp, "GST_Summary")
    caption = "\n".join(
        [
            f"**{comp}** — GST Summary PDF ({gst['period']})",
            f"• **Output GST:** {gst['output_gst_formatted']}",
            f"• **Input ITC:** {gst['input_gst_formatted']}",
            f"• **{gst['status']}:** **{gst['net_gst_formatted']}**",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return pdf.to_bytes(), filename, caption, {"company_name": comp, "net_gst_payable": gst["net_gst_payable"]}


# ======================================================================
# 11. Executive Overview / Multi-Company Summary PDF
# ======================================================================
def render_overview_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    ov = engine.get_multi_company_overview(as_of_date=as_of_date)
    if "error" in ov:
        return None, "", ov["error"], ov

    companies = ov.get("companies", [])
    totals = ov.get("consolidated_totals", {})
    sync_ts = max((c.get("last_sync_at") or "" for c in companies), default="N/A")

    pdf = TallyPDF(
        title="Executive Financial Overview",
        subtitle=f"{ov['financial_year']}  |  As of {ov['as_of_date']}  |  {len(companies)} Company(s)",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    pdf.add_kpi_cards(
        [
            ("FY Sales", totals.get("total_fy_sales", "₹0"), ov["financial_year"], BLUE),
            ("FY Net Profit", totals.get("total_fy_net_profit", "₹0"), "Consolidated", GREEN),
            ("Cash & Bank", totals.get("total_cash_and_bank", "₹0"), "Net Liquid Funds", NAVY),
            ("Receivables", totals.get("total_receivables", "₹0"), f"Payables: {totals.get('total_payables', '₹0')}", AMBER),
        ]
    )

    pdf.add_section_heading("Company-wise Financial Snapshot")
    rows = [
        [
            c["company_name"],
            c["fy_sales"],
            c["fy_net_profit"],
            c["cash_and_bank"],
            c["receivables"],
            c["payables"],
        ]
        for c in companies
    ]
    pdf.add_styled_table(
        headers=["Company Name", "FY Sales", "Net Profit", "Cash & Bank", "Receivables", "Payables"],
        rows=rows,
        col_widths=[56, 26, 26, 26, 26, 26],
        alignments=["LEFT", "RIGHT", "RIGHT", "RIGHT", "RIGHT", "RIGHT"],
        total_row=[
            "CONSOLIDATED TOTAL",
            totals.get("total_fy_sales", "—"),
            totals.get("total_fy_net_profit", "—"),
            totals.get("total_cash_and_bank", "—"),
            totals.get("total_receivables", "—"),
            totals.get("total_payables", "—"),
        ],
        font_size=7.6,
    )

    # For single-company or targeted company, enrich overview with Top 15 Debtors!
    target_comp = company_query or (companies[0]["company_name"] if len(companies) == 1 else None)
    if target_comp:
        rec = engine.get_outstanding_bills(target_comp, "receivables", as_of_date=as_of_date, limit=15)
        if "error" not in rec and rec.get("top_parties"):
            pdf.add_section_heading(
                f"Top Receivables — {rec['company_name']}",
                right_note=f"Total: {rec['total_outstanding_short']} ({rec['party_count']} debtors)",
            )
            d_rows = [
                [str(i), p["party_name"], p.get("phone") or p.get("gstin") or "—", p["formatted"]]
                for i, p in enumerate(rec["top_parties"], start=1)
            ]
            pdf.add_styled_table(
                headers=["#", "Debtor Party Name", "Phone / GSTIN", "Outstanding (₹)"],
                rows=d_rows,
                col_widths=[12, 92, 44, 38],
                alignments=["CENTER", "LEFT", "LEFT", "RIGHT"],
                font_size=7.8,
            )

    filename = make_pdf_filename(target_comp or "All_Companies", "Executive_Overview")
    caption = "\n".join(
        [
            f"**Executive Overview PDF** ({ov['financial_year']} — as of {ov['as_of_date']})",
            f"• **FY Sales:** {totals.get('total_fy_sales', '₹0')} | **Net Profit:** {totals.get('total_fy_net_profit', '₹0')}",
            f"• **Cash & Bank:** {totals.get('total_cash_and_bank', '₹0')} | **Receivables:** {totals.get('total_receivables', '₹0')}",
            f"\n_Data as of: {sync_ts}_",
        ]
    )
    return pdf.to_bytes(), filename, caption, {"company_count": len(companies)}


# ======================================================================
# 12. Dynamic Tabular PDF (for Custom SQL Results) & Long-Text Fallback PDF
# ======================================================================
def render_table_pdf(
    title: str,
    columns: Sequence[str],
    rows: Sequence[dict[str, Any]],
    subtitle: str = "",
    summary_lines: Optional[Sequence[str]] = None,
    sync_ts: str = "",
) -> bytes:
    """Render arbitrary SQL/structured rows into a clean paginated landscape/portrait PDF."""
    cols = list(columns)
    orient = "L" if len(cols) >= 6 else "P"
    pdf = TallyPDF(title=title, subtitle=subtitle, sync_ts=sync_ts, orientation=orient)
    pdf.add_page()

    if summary_lines:
        pdf.set_font("DejaVu", "", 8.5)
        pdf.set_text_color(*TEXT_DARK)
        for line in summary_lines[:6]:
            pdf.set_x(12)
            pdf.multi_cell(pdf.epw, 4.8, _safe_text(line), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(3.0)

    usable_w = pdf.w - 24
    # Include row index column
    display_headers = ["#"] + [c.replace("_", " ").title() for c in cols]
    idx_w = 11.0
    per_col_w = (usable_w - idx_w) / max(len(cols), 1)
    col_widths = [idx_w] + [per_col_w] * len(cols)

    # Detect numeric columns for right alignment & formatting
    num_flags = []
    for c in cols:
        sample_vals = [r.get(c) for r in rows[:20] if r.get(c) is not None]
        is_num = bool(sample_vals) and all(isinstance(v, (int, float)) for v in sample_vals)
        num_flags.append(is_num)

    alignments = ["CENTER"] + ["RIGHT" if nf else "LEFT" for nf in num_flags]
    formatted_rows = []
    for i, r in enumerate(rows, start=1):
        row_cells = [str(i)]
        for c, nf in zip(cols, num_flags):
            val = r.get(c)
            if val is None:
                row_cells.append("—")
            elif nf and any(k in c.lower() for k in ("amount", "total", "balance", "value", "sales", "purchase", "debit", "credit", "profit", "outstanding", "pending", "rate")):
                row_cells.append(format_inr(val))
            elif isinstance(val, float):
                row_cells.append(f"{val:,.2f}")
            else:
                row_cells.append(_safe_text(val, 80))
        formatted_rows.append(row_cells)

    pdf.add_section_heading(f"Report Data ({len(rows)} Rows)")
    pdf.add_styled_table(
        headers=display_headers,
        rows=formatted_rows or [["", "No rows returned"] + [""] * max(len(cols) - 1, 0)],
        col_widths=col_widths,
        alignments=alignments,
        font_size=7.4 if len(cols) >= 6 else 7.8,
    )
    return pdf.to_bytes()


def render_generic_text_pdf(
    title: str,
    body_text: str,
    subtitle: str = "",
    sync_ts: str = "",
) -> bytes:
    """Cleanly format any long AI analytical text / Markdown answer into a multi-page PDF."""
    pdf = TallyPDF(title=title, subtitle=subtitle, sync_ts=sync_ts)
    pdf.add_page()

    for raw_line in (body_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            pdf.ln(2.5)
            continue

        # Strip common Markdown formatting markers neatly
        is_heading = line.startswith("#") or (
            line.startswith("**") and line.endswith("**") and len(line) < 90
        )
        clean = re.sub(r"^#{1,4}\s*", "", line)
        clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean)
        clean = re.sub(r"__([^_]+)__", r"\1", clean)
        clean = re.sub(r"`([^`]+)`", r"\1", clean)
        clean = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", clean)
        clean = _safe_text(clean)

        if is_heading:
            pdf.ln(1.5)
            pdf.set_x(12)
            pdf.set_font("DejaVu", "B", 10.0)
            pdf.set_text_color(*NAVY)
            pdf.multi_cell(pdf.epw, 5.5, clean, new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(*TEXT_DARK)
            pdf.ln(0.8)
        elif clean.startswith(("•", "-", "*")):
            pdf.set_font("DejaVu", "", 8.8)
            bullet_text = "• " + clean.lstrip("•-* ").strip()
            pdf.set_x(16)
            pdf.multi_cell(pdf.w - 28, 5.0, bullet_text, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.set_x(12)
            pdf.set_font("DejaVu", "", 9.0)
            pdf.multi_cell(pdf.epw, 5.2, clean, new_x="LMARGIN", new_y="NEXT")

    return pdf.to_bytes()


# ======================================================================
# Unified PDF Dispatcher
# ======================================================================
# ======================================================================
# 2b. All Debtors / Creditors Dedicated Party Statements PDF (1+ Page per Party)
# ======================================================================
def render_all_party_statements_pdf(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    party_group: str = "debtors",
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    """Build ONE multi-page PDF with a Master Index followed by dedicated page(s) for EVERY party."""
    data = engine.get_all_party_statements(
        company_query,
        party_group=party_group,
        from_date=from_date,
        to_date=to_date,
    )
    if "error" in data:
        return None, "", data["error"], data

    comp = data["company_name"]
    is_debtors = party_group.strip().lower().startswith("deb")
    group_label = "Sundry Debtors" if is_debtors else "Sundry Creditors"
    short_lbl = "Debtors" if is_debtors else "Creditors"
    sync_ts = data.get("last_sync_at") or "N/A"
    parties = data.get("parties", [])

    pdf = TallyPDF(
        title=f"All {short_lbl} — Dedicated Party Ledger Statements",
        subtitle=f"{comp}  |  Period: {data['period']}  |  {len(parties)} Parties",
        sync_ts=sync_ts,
    )
    pdf.add_page()

    # Master Index / Summary KPI Cards
    pdf.add_kpi_cards(
        [
            (f"Total {short_lbl}", str(len(parties)), "Dedicated pages below", NAVY),
            (
                "Total Receivables" if is_debtors else "Total Payables",
                data["total_outstanding_short"],
                data["total_outstanding_formatted"],
                BLUE if is_debtors else AMBER,
            ),
            ("Total Entries", f"{data['total_transactions']:,}", data["period"], GREEN),
        ]
    )

    # Master Index Table
    if parties:
        pdf.add_section_heading(
            f"Master Index — All {len(parties)} {group_label}",
            right_note="Sorted highest outstanding first • Each party starts on a new page below",
        )
        idx_rows = [
            [
                str(i),
                p["ledger_name"],
                p["opening_balance"],
                p["period_debit_formatted"],
                p["period_credit_formatted"],
                p["closing_balance"],
            ]
            for i, p in enumerate(parties, start=1)
        ]
        pdf.add_styled_table(
            headers=["#", "Party Name", "Opening Bal", "Total Dr", "Total Cr", "Closing Balance"],
            rows=idx_rows,
            col_widths=[10, 62, 28, 28, 28, 30],
            alignments=["CENTER", "LEFT", "RIGHT", "RIGHT", "RIGHT", "RIGHT"],
            font_size=7.0,
        )
    else:
        pdf.set_font("DejaVu", "", 9.5)
        pdf.cell(0, 8, f"No active {group_label} found for {data['period']}.", new_x="LMARGIN", new_y="NEXT")

    # Dedicated Page(s) for EVERY Party (fresh page break before every party!)
    for idx_p, p in enumerate(parties, start=1):
        pdf.add_page()

        # Party Title Banner
        meta_parts = [f"Period: {data['period']}"]
        if p.get("gstin"):
            meta_parts.append(f"GSTIN: {p['gstin']}")
        if p.get("phone"):
            meta_parts.append(f"Phone: {p['phone']}")
        pdf.add_section_heading(
            f"{idx_p}. {p['ledger_name']}",
            right_note="  |  ".join(meta_parts[:2]),
        )

        # 4 Party KPI Cards
        pdf.add_kpi_cards(
            [
                ("Opening Balance", p["opening_balance"], "As of period start", NAVY),
                ("Total Debit (Dr)", p["period_debit_formatted"], f"{p['total_transactions']} entries", BLUE),
                ("Total Credit (Cr)", p["period_credit_formatted"], "Payments / Credits", GREEN),
                (
                    "Closing Balance",
                    p["closing_balance"],
                    "Net Receivable" if is_debtors else "Net Payable",
                    RED if p["net_due"] > 0 else GREEN,
                ),
            ]
        )

        txns = p.get("transactions", [])
        if txns:
            t_rows = []
            for t in txns:
                desc = t.get("narration") or t.get("party_or_ref") or "—"
                dr_s = format_inr(t["debit"]) if t["debit"] > 0 else ""
                cr_s = format_inr(t["credit"]) if t["credit"] > 0 else ""
                t_rows.append(
                    [
                        t["date"],
                        t["voucher_type"],
                        t.get("voucher_number") or "—",
                        _safe_text(desc, 70),
                        dr_s,
                        cr_s,
                        t["running_balance"],
                    ]
                )
            pdf.add_styled_table(
                headers=["Date", "Type", "Vch No", "Particulars / Narration", "Debit (₹)", "Credit (₹)", "Balance"],
                rows=t_rows,
                col_widths=[20, 20, 18, 52, 24, 24, 28],
                alignments=["LEFT", "LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "RIGHT"],
                total_row=[
                    "",
                    "TOTAL",
                    f"{len(txns)} vch",
                    f"Closing: {p['closing_balance']}",
                    p["period_debit_formatted"],
                    p["period_credit_formatted"],
                    p["closing_balance"],
                ],
                font_size=7.0,
            )
        else:
            pdf.set_font("DejaVu", "", 9.0)
            pdf.set_text_color(*TEXT_MUTED)
            pdf.cell(
                0,
                8,
                f"No transactions in {data['period']} (Opening / Closing Balance carried forward: {p['closing_balance']}).",
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.set_text_color(*TEXT_DARK)

    top_preview = [
        f"{i}. {p['ledger_name']}: **{p['closing_balance']}** ({p['total_transactions']} entries)"
        for i, p in enumerate(parties[:5], start=1)
    ]
    cap_lines = [
        f"**{comp}** — All {short_lbl} Dedicated Statements PDF",
        f"• **Parties Included:** **{len(parties)} {group_label}** _(dedicated page(s) per party)_",
        f"• **Total {'Receivables' if is_debtors else 'Payables'}:** **{data['total_outstanding_short']}** ({data['total_outstanding_formatted']})",
        f"• **Period:** {data['period']} ({data['total_transactions']:,} total entries)",
    ]
    if top_preview:
        cap_lines.append("\n**Top 5 Parties** _(all dedicated statements inside PDF)_:\n" + "\n".join(top_preview))
    cap_lines.append(f"\n_Data as of: {sync_ts}_")

    filename = make_pdf_filename(comp, f"{short_lbl}_Statements")
    return (
        pdf.to_bytes(),
        filename,
        "\n".join(cap_lines),
        {
            "company_name": comp,
            "party_group": group_label,
            "party_count": len(parties),
            "total_outstanding": data["total_outstanding"],
            "total_transactions": data["total_transactions"],
        },
    )


def generate_pdf_by_type(
    engine: TallyAccountingEngine,
    report_type: str,
    company_query: Optional[str] = None,
    ledger_query: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    as_of_date: Optional[date] = None,
    voucher_type: Optional[str] = None,
    min_overdue_days: int = 0,
    party_query: Optional[str] = None,
) -> tuple[Optional[bytes], str, str, dict[str, Any]]:
    """Unified PDF generator returning (pdf_bytes, filename, caption, summary_dict)."""
    rt = (report_type or "").strip().lower().replace("-", "_").replace(" ", "_")

    if rt in ("debtors_statements", "debtor_statements", "all_debtors_statements", "all_debtor_statements", "debtors_statement"):
        return render_all_party_statements_pdf(
            engine,
            company_query=company_query,
            party_group="debtors",
            from_date=from_date,
            to_date=to_date,
        )
    if rt in ("creditors_statements", "creditor_statements", "all_creditors_statements", "creditors_statement"):
        return render_all_party_statements_pdf(
            engine,
            company_query=company_query,
            party_group="creditors",
            from_date=from_date,
            to_date=to_date,
        )
    if rt in ("receivables", "debtors", "debtor", "receivable", "receivables_ageing", "ageing", "aging", "overdue"):
        return render_outstanding_pdf(
            engine,
            company_query=company_query,
            report_type="receivables",
            min_overdue_days=min_overdue_days,
            as_of_date=as_of_date,
            party_query=party_query,
        )
    if rt in ("payables", "creditors", "creditor", "payable", "payables_ageing"):
        return render_outstanding_pdf(
            engine,
            company_query=company_query,
            report_type="payables",
            min_overdue_days=min_overdue_days,
            as_of_date=as_of_date,
            party_query=party_query,
        )
    if rt in ("ledger", "ledger_statement", "statement", "khata", "party"):
        if not ledger_query:
            return None, "", "Please specify a party/ledger name for the Ledger PDF (e.g., `/pdf ledger Das Tractors`).", {"error": "Missing ledger_query"}
        return render_ledger_pdf(
            engine,
            company_query=company_query,
            ledger_query=ledger_query,
            from_date=from_date,
            to_date=to_date,
        )
    if rt in ("pnl", "p&l", "profit_and_loss", "profit_loss", "profit", "pnl_expenses", "expenses"):
        return render_pnl_pdf(engine, company_query=company_query, from_date=from_date, to_date=to_date)
    if rt in ("balance_sheet", "bs", "balancesheet"):
        return render_balance_sheet_pdf(engine, company_query=company_query, as_of_date=as_of_date)
    if rt in ("trial_balance", "tb", "trialbalance"):
        return render_trial_balance_pdf(engine, company_query=company_query, from_date=from_date, to_date=to_date)
    if rt in ("cash_bank", "cash", "bank", "cash_and_bank", "liquid"):
        return render_cash_bank_pdf(engine, company_query=company_query, as_of_date=as_of_date)
    if rt in ("sales", "sale", "sales_trend", "revenue", "sales_register"):
        return render_sales_purchase_pdf(engine, company_query=company_query, mode="sales", from_date=from_date, to_date=to_date)
    if rt in ("purchase", "purchases", "purchase_register"):
        return render_sales_purchase_pdf(engine, company_query=company_query, mode="purchase", from_date=from_date, to_date=to_date)
    if rt in ("billing", "daily_billing", "todays_billing", "bills"):
        return render_daily_billing_pdf(
            engine, company_query=company_query, from_date=from_date, to_date=to_date
        )
    if rt in ("daybook", "day_book", "entries", "vouchers"):
        return render_daybook_pdf(
            engine, company_query=company_query, from_date=from_date, to_date=to_date, voucher_type=voucher_type
        )
    if rt in ("stock", "inventory", "stock_summary", "items"):
        return render_stock_pdf(engine, company_query=company_query, item_query=party_query)
    if rt in ("gst", "gst_summary", "tax"):
        return render_gst_pdf(engine, company_query=company_query, from_date=from_date, to_date=to_date)
    if rt in ("overview", "executive_dashboard", "dashboard", "summary", "multi_company"):
        return render_overview_pdf(engine, company_query=company_query, as_of_date=as_of_date)

    return (
        None,
        "",
        f"Unsupported PDF report type '{report_type}'. Try: debtors, creditors, ledger, pnl, bs, tb, cash, sales, purchase, daybook, stock, gst, or overview.",
        {"error": f"Unknown report_type '{report_type}'"},
    )

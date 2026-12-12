"""High-resolution, mobile-friendly PNG Executive Dashboards & Charts for Telegram.

Uses matplotlib's headless Agg backend with explicit figure cleanup (low RAM for Render Free).
Handles Indian ₹ numbering (Lakhs/Crores), long party names, Bank OD negative bars, and
companies with or without bill-by-bill ageing cleanly.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from typing import Any, Optional

import matplotlib

matplotlib.use("Agg")  # Must be set before importing pyplot

import matplotlib.font_manager as fm
import matplotlib.ft2font as ft
import matplotlib.patches as patches
import matplotlib.pyplot as plt
import numpy as np

from backend.accounting.engine import TallyAccountingEngine
from shared.formatting import format_inr, format_inr_short

# ----------------------------------------------------------------------
# Executive Design Palette (Clean Light Theme — crisp in Dark/Light Telegram & WhatsApp)
# ----------------------------------------------------------------------
BG_CANVAS = "#F8FAFC"
BG_CARD = "#FFFFFF"
BG_HEADER = "#0F172A"
BORDER_COLOR = "#E2E8F0"
TEXT_PRIMARY = "#0F172A"
TEXT_SECONDARY = "#475569"
TEXT_MUTED = "#94A3B8"
GRID_COLOR = "#E2E8F0"

C_BLUE = "#2563EB"
C_INDIGO = "#6366F1"
C_GREEN = "#059669"
C_RED = "#DC2626"
C_TEAL = "#0D9488"
C_AMBER = "#D97706"
C_VIOLET = "#7C3AED"
C_SLATE = "#64748B"

AGEING_COLORS = ["#10B981", "#3B82F6", "#F59E0B", "#F97316", "#DC2626"]


def _detect_currency_symbol() -> str:
    """Use '₹' when DejaVu Sans supports U+20B9; safely fall back to 'Rs.' otherwise."""
    try:
        path = fm.findfont("DejaVu Sans")
        font = ft.FT2Font(path)
        if ord("\u20b9") in font.get_charmap():
            return "₹"
    except Exception:
        pass
    return "Rs."


SYM = _detect_currency_symbol()

plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "axes.edgecolor": BORDER_COLOR,
        "axes.linewidth": 0.8,
        "figure.facecolor": BG_CANVAS,
        "axes.facecolor": BG_CARD,
    }
)


def _short_inr(val: float | Decimal | int, sym: str = SYM) -> str:
    """Compact Indian format for chart axes & bar annotations."""
    v = float(val or 0)
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1e7:
        return f"{sign}{sym}{av / 1e7:.2f} Cr"
    if av >= 1e5:
        return f"{sign}{sym}{av / 1e5:.2f} L"
    if av >= 1e3:
        return f"{sign}{sym}{av / 1e3:.1f} K"
    return f"{sign}{sym}{av:,.0f}"


def _trunc(text: str, max_len: int = 26) -> str:
    s = (text or "").strip()
    return s if len(s) <= max_len else s[: max_len - 1].rstrip() + "…"


def _month_label(ym: str) -> str:
    """Convert '2026-04' -> 'Apr 26'."""
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    try:
        y, m = ym.split("-")
        return f"{months[int(m) - 1]} {y[2:]}"
    except Exception:
        return ym


def _fig_to_png(fig: plt.Figure, dpi: int = 160) -> bytes:
    buf = io.BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=dpi, facecolor=fig.get_facecolor())
        return buf.getvalue()
    finally:
        plt.close(fig)


def _draw_header(fig: plt.Figure, title: str, subtitle: str, right_badge: str = "") -> None:
    """Draw a sleek dark-navy executive banner across the top of the figure."""
    header_ax = fig.add_axes([0.0, 0.905, 1.0, 0.095])
    header_ax.set_facecolor(BG_HEADER)
    header_ax.set_xticks([])
    header_ax.set_yticks([])
    for sp in header_ax.spines.values():
        sp.set_visible(False)

    header_ax.text(
        0.03,
        0.63,
        title,
        color="#FFFFFF",
        fontsize=15.5,
        fontweight="bold",
        va="center",
        ha="left",
        transform=header_ax.transAxes,
    )
    header_ax.text(
        0.03,
        0.24,
        subtitle,
        color="#CBD5E1",
        fontsize=9.5,
        va="center",
        ha="left",
        transform=header_ax.transAxes,
    )
    if right_badge:
        header_ax.text(
            0.97,
            0.50,
            right_badge,
            color="#93C5FD",
            fontsize=9.5,
            fontweight="bold",
            va="center",
            ha="right",
            transform=header_ax.transAxes,
            bbox=dict(boxstyle="round,pad=0.45", facecolor="#1E293B", edgecolor="#334155", lw=1),
        )


def _draw_footer(fig: plt.Figure, sync_text: str) -> None:
    fig.text(
        0.03,
        0.012,
        sync_text,
        color=TEXT_MUTED,
        fontsize=8.5,
        ha="left",
        va="bottom",
    )
    fig.text(
        0.97,
        0.012,
        "Read-Only Tally AI Dashboard",
        color=TEXT_MUTED,
        fontsize=8.5,
        ha="right",
        va="bottom",
    )


def _draw_kpi_cards(
    fig: plt.Figure,
    cards: list[tuple[str, str, str, str]],
    y_bottom: float = 0.745,
    height: float = 0.135,
) -> None:
    """Draw evenly spaced executive KPI cards: [(label, value, subtext, accent_hex), ...]."""
    n = len(cards)
    margin_x = 0.03
    gap = 0.014
    card_w = (1.0 - 2 * margin_x - gap * (n - 1)) / n

    for idx, (label, value, subtext, accent) in enumerate(cards):
        left = margin_x + idx * (card_w + gap)
        ax = fig.add_axes([left, y_bottom, card_w, height])
        ax.set_facecolor(BG_CANVAS)
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.axis("off")

        # Rounded card body
        rect = patches.FancyBboxPatch(
            (0.01, 0.04),
            0.98,
            0.92,
            boxstyle="round,pad=0.02,rounding_size=0.08",
            facecolor=BG_CARD,
            edgecolor=BORDER_COLOR,
            linewidth=1.1,
        )
        ax.add_patch(rect)

        # Colored top accent strip
        accent_bar = patches.FancyBboxPatch(
            (0.02, 0.90),
            0.96,
            0.07,
            boxstyle="round,pad=0.0,rounding_size=0.04",
            facecolor=accent,
            edgecolor="none",
        )
        ax.add_patch(accent_bar)

        ax.text(0.08, 0.74, label, color=TEXT_SECONDARY, fontsize=9, fontweight="bold", va="center")
        ax.text(0.08, 0.44, value, color=TEXT_PRIMARY, fontsize=14.5 if n >= 5 else 16, fontweight="bold", va="center")
        if subtext:
            ax.text(0.08, 0.17, subtext, color=accent, fontsize=8.5, fontweight="bold", va="center")


def _style_chart_ax(ax: plt.Axes, title: str, subtitle: str = "") -> None:
    ax.set_facecolor(BG_CARD)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(BORDER_COLOR)
    ax.spines["bottom"].set_color(BORDER_COLOR)
    ax.tick_params(colors=TEXT_SECONDARY, labelsize=9)
    ax.grid(axis="y", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
    ax.set_axisbelow(True)
    ax.set_title(title, loc="left", fontsize=11.5, fontweight="bold", color=TEXT_PRIMARY, pad=18 if subtitle else 10)
    if subtitle:
        ax.text(0.0, 1.02, subtitle, transform=ax.transAxes, fontsize=8.5, color=TEXT_MUTED, va="bottom")


def _empty_panel(ax: plt.Axes, title: str, message: str) -> None:
    _style_chart_ax(ax, title)
    ax.set_xticks([])
    ax.set_yticks([])
    ax.grid(False)
    ax.text(
        0.5,
        0.5,
        message,
        ha="center",
        va="center",
        fontsize=10,
        color=TEXT_MUTED,
        transform=ax.transAxes,
    )


def _resolve_target_company(
    engine: TallyAccountingEngine, company_query: Optional[str]
) -> tuple[Optional[str], int, Optional[str]]:
    """Return (resolved_company_name_or_None, total_company_count, error_msg)."""
    info = engine.list_companies()
    count = info.get("company_count", 0)
    if count == 0:
        return None, 0, "No Tally companies synced yet."
    if company_query and company_query.strip().lower() not in ("", "all", "consolidated"):
        comp, err = engine.resolve_company(company_query)
        if err or comp is None:
            return None, count, err
        return comp.name, count, None
    if count == 1:
        return info["companies"][0]["name"], 1, None
    return None, count, None


# ----------------------------------------------------------------------
# 1. Executive CEO Dashboard (Single Company or Consolidated Multi-Company)
# ----------------------------------------------------------------------
def render_executive_dashboard(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    comp_name, total_comps, err = _resolve_target_company(engine, company_query)
    if err:
        return None, err, {"error": err}

    as_of = as_of_date or date.today()

    # Multi-company consolidated view
    if comp_name is None and total_comps > 1:
        return _render_consolidated_dashboard(engine, as_of)

    assert comp_name is not None
    pnl = engine.get_profit_and_loss(comp_name, to_date=as_of)
    cb = engine.get_cash_and_bank_balances(comp_name, as_of_date=as_of)
    rec = engine.get_outstanding_bills(comp_name, "receivables", as_of_date=as_of, limit=8)
    pay = engine.get_outstanding_bills(comp_name, "payables", as_of_date=as_of, limit=8)
    sales_m = engine.get_sales_purchase_summary(comp_name, "sales", to_date=as_of, group_by="month")
    purch_m = engine.get_sales_purchase_summary(comp_name, "purchase", to_date=as_of, group_by="month")

    tr = pnl.get("trading_account", {})
    pl = pnl.get("profit_and_loss", {})
    sales_val = float(tr.get("sales", 0))
    net_profit = float(pl.get("net_profit", 0))
    net_margin = float(pl.get("net_margin_pct", 0))
    cash_net = float(cb.get("consolidated", {}).get("net_liquid_funds", 0))
    rec_val = float(rec.get("total_outstanding", 0))
    pay_val = float(pay.get("total_outstanding", 0))
    sync_ts = pnl.get("last_sync_at") or "N/A"
    fy = pnl.get("financial_year", "")

    fig = plt.figure(figsize=(12.5, 8.2), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        _trunc(comp_name, 52),
        f"Executive Financial Dashboard  •  {fy} (as of {as_of.isoformat()})",
        right_badge=fy,
    )

    profit_color = C_GREEN if net_profit >= 0 else C_RED
    profit_label = "NET PROFIT" if net_profit >= 0 else "NET LOSS"
    _draw_kpi_cards(
        fig,
        [
            ("FY SALES", _short_inr(sales_val), f"Gross Margin {tr.get('gross_margin_pct', 0):.1f}%", C_BLUE),
            (profit_label, _short_inr(net_profit), f"Margin {net_margin:.1f}%", profit_color),
            ("CASH & BANK", _short_inr(cash_net), "Net Liquid Funds", C_TEAL if cash_net >= 0 else C_RED),
            ("RECEIVABLES", _short_inr(rec_val), f"{rec.get('party_count', 0)} Debtors", C_AMBER),
            ("PAYABLES", _short_inr(pay_val), f"{pay.get('party_count', 0)} Creditors", C_VIOLET),
        ],
    )

    # Bottom-Left: Monthly Sales vs Purchases
    ax1 = fig.add_axes([0.065, 0.11, 0.405, 0.54])
    s_map = {r["key"]: float(r["amount"]) for r in sales_m.get("breakdown", [])}
    p_map = {r["key"]: float(r["amount"]) for r in purch_m.get("breakdown", [])}
    months = sorted(set(s_map.keys()) | set(p_map.keys()))[-8:]  # Last 8 active months for clean mobile view

    if months:
        _style_chart_ax(ax1, "Monthly Sales vs Purchases", "Gross invoice value by month")
        x = np.arange(len(months))
        w = 0.37
        s_vals = [s_map.get(m, 0.0) for m in months]
        p_vals = [p_map.get(m, 0.0) for m in months]
        b1 = ax1.bar(x - w / 2, s_vals, width=w, color=C_BLUE, label="Sales", zorder=3)
        b2 = ax1.bar(x + w / 2, p_vals, width=w, color=C_INDIGO, alpha=0.75, label="Purchases", zorder=3)
        ax1.set_xticks(x)
        ax1.set_xticklabels([_month_label(m) for m in months], fontsize=8.5)
        ax1.yaxis.set_major_formatter(lambda v, _: _short_inr(v))
        ax1.legend(frameon=False, fontsize=8.5, loc="upper left")
        max_y = max(s_vals + p_vals + [1.0])
        ax1.set_ylim(0, max_y * 1.22)
        for bar in b1:
            h = bar.get_height()
            if h > 0:
                ax1.text(
                    bar.get_x() + bar.get_width() / 2,
                    h + max_y * 0.02,
                    _short_inr(h),
                    ha="center",
                    va="bottom",
                    fontsize=7.2,
                    fontweight="bold",
                    color=C_BLUE,
                    rotation=0 if len(months) <= 6 else 25,
                )
    else:
        _empty_panel(ax1, "Monthly Sales vs Purchases", "No sales/purchase vouchers in period")

    # Bottom-Right: Top Expenses (or Top Debtors if expenses empty)
    ax2 = fig.add_axes([0.645, 0.11, 0.325, 0.54])
    exp_list = (
        pnl.get("breakdown", {}).get("indirect_expense_ledgers", [])
        + pnl.get("breakdown", {}).get("direct_expense_ledgers", [])
    )
    exp_list = [e for e in exp_list if e["amount"] > 0]
    exp_list.sort(key=lambda e: e["amount"], reverse=True)
    top_exp = exp_list[:7]

    if top_exp:
        _style_chart_ax(ax2, "Top Operating Expenses", "Direct + Indirect expense heads")
        ax2.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax2.grid(axis="y", visible=False)
        labels = [_trunc(e["ledger"], 21) for e in reversed(top_exp)]
        vals = [float(e["amount"]) for e in reversed(top_exp)]
        bars = ax2.barh(labels, vals, color=C_AMBER, height=0.58, zorder=3)
        max_v = max(vals) if vals else 1.0
        ax2.set_xlim(0, max_v * 1.32)
        ax2.xaxis.set_major_locator(plt.MaxNLocator(4))
        ax2.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, vals):
            ax2.text(
                v + max_v * 0.025,
                bar.get_y() + bar.get_height() / 2,
                _short_inr(v),
                va="center",
                ha="left",
                fontsize=8.5,
                fontweight="bold",
                color=TEXT_PRIMARY,
            )
    else:
        top_debtors = rec.get("top_parties", [])[:7]
        if top_debtors:
            _style_chart_ax(ax2, "Top Sundry Debtors", "Largest outstanding balances")
            ax2.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
            ax2.grid(axis="y", visible=False)
            labels = [_trunc(p["party_name"], 21) for p in reversed(top_debtors)]
            vals = [float(p["outstanding"]) for p in reversed(top_debtors)]
            bars = ax2.barh(labels, vals, color=C_AMBER, height=0.58, zorder=3)
            max_v = max(vals) if vals else 1.0
            ax2.set_xlim(0, max_v * 1.32)
            ax2.xaxis.set_major_locator(plt.MaxNLocator(4))
            ax2.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
            for bar, v in zip(bars, vals):
                ax2.text(
                    v + max_v * 0.025,
                    bar.get_y() + bar.get_height() / 2,
                    _short_inr(v),
                    va="center",
                    ha="left",
                    fontsize=8.5,
                    fontweight="bold",
                    color=TEXT_PRIMARY,
                )
        else:
            _empty_panel(ax2, "Top Expenses / Debtors", "No expense or debtor data yet")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)

    caption = (
        f"{comp_name} — {fy} Dashboard\n"
        f"Sales: {format_inr_short(sales_val)} | {pl.get('status', 'Net Profit')}: {format_inr_short(net_profit)}\n"
        f"Cash & Bank: {format_inr_short(cash_net)} | Recv: {format_inr_short(rec_val)} | Pay: {format_inr_short(pay_val)}\n"
        f"Data as of: {sync_ts}"
    )
    return png, caption, {
        "chart": "executive_dashboard",
        "company_name": comp_name,
        "fy_sales": format_inr_short(sales_val),
        "net_profit": format_inr_short(net_profit),
        "cash_and_bank": format_inr_short(cash_net),
        "receivables": format_inr_short(rec_val),
        "payables": format_inr_short(pay_val),
        "last_sync_at": sync_ts,
    }


def _render_consolidated_dashboard(
    engine: TallyAccountingEngine, as_of: date
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    ov = engine.get_multi_company_overview(as_of_date=as_of)
    if "error" in ov:
        return None, ov["error"], ov

    info = engine.list_companies()
    comp_names = [c["name"] for c in info["companies"]]
    fy = ov.get("financial_year", "")
    tot = ov["consolidated_totals"]

    sales_by_c, profit_by_c, cash_by_c, rec_by_c = [], [], [], []
    latest_sync = ""
    for cname in comp_names:
        pnl = engine.get_profit_and_loss(cname, to_date=as_of)
        cb = engine.get_cash_and_bank_balances(cname, as_of_date=as_of)
        rec = engine.get_outstanding_bills(cname, "receivables", as_of_date=as_of)
        sales_by_c.append(float(pnl.get("trading_account", {}).get("sales", 0)))
        profit_by_c.append(float(pnl.get("profit_and_loss", {}).get("net_profit", 0)))
        cash_by_c.append(float(cb.get("consolidated", {}).get("net_liquid_funds", 0)))
        rec_by_c.append(float(rec.get("total_outstanding", 0)))
        ts = pnl.get("last_sync_at") or ""
        if ts > latest_sync:
            latest_sync = ts

    fig = plt.figure(figsize=(12.5, 8.2), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"All Companies Executive Dashboard ({len(comp_names)} Companies)",
        f"Consolidated Multi-Company View  •  {fy} (as of {as_of.isoformat()})",
        right_badge=fy,
    )
    _draw_kpi_cards(
        fig,
        [
            ("TOTAL FY SALES", tot["total_fy_sales"], f"{len(comp_names)} Companies", C_BLUE),
            ("TOTAL NET PROFIT", tot["total_fy_net_profit"], "Consolidated FY", C_GREEN if not tot["total_fy_net_profit"].startswith("-") else C_RED),
            ("TOTAL CASH & BANK", tot["total_cash_and_bank"], "Net Liquid Funds", C_RED if tot["total_cash_and_bank"].startswith("-") else C_TEAL),
            ("TOTAL RECEIVABLES", tot["total_receivables"], "Sundry Debtors", C_AMBER),
            ("TOTAL PAYABLES", tot["total_payables"], "Sundry Creditors", C_VIOLET),
        ],
    )

    short_names = [_trunc(n, 20) for n in comp_names]
    x = np.arange(len(short_names))
    w = 0.36

    ax1 = fig.add_axes([0.065, 0.13, 0.42, 0.52])
    _style_chart_ax(ax1, "FY Sales vs Net Profit by Company")
    b1 = ax1.bar(x - w / 2, sales_by_c, width=w, color=C_BLUE, label="FY Sales", zorder=3)
    p_colors = [C_GREEN if v >= 0 else C_RED for v in profit_by_c]
    b2 = ax1.bar(x + w / 2, profit_by_c, width=w, color=p_colors, label="Net Profit / Loss", zorder=3)
    ax1.axhline(0, color=TEXT_SECONDARY, linewidth=0.8)
    ax1.margins(y=0.18)
    ax1.set_xticks(x)
    ax1.set_xticklabels(short_names, fontsize=8.5, rotation=10, ha="right")
    ax1.yaxis.set_major_formatter(lambda v, _: _short_inr(v))
    ax1.legend(frameon=False, fontsize=8.5)
    for bar in list(b1) + list(b2):
        h = bar.get_height()
        va = "bottom" if h >= 0 else "top"
        ax1.text(bar.get_x() + bar.get_width() / 2, h, _short_inr(h), ha="center", va=va, fontsize=7.8, fontweight="bold")

    ax2 = fig.add_axes([0.56, 0.13, 0.41, 0.52])
    _style_chart_ax(ax2, "Cash & Bank vs Receivables by Company")
    c_colors = [C_TEAL if v >= 0 else C_RED for v in cash_by_c]
    b3 = ax2.bar(x - w / 2, cash_by_c, width=w, color=c_colors, label="Cash & Bank", zorder=3)
    b4 = ax2.bar(x + w / 2, rec_by_c, width=w, color=C_AMBER, label="Receivables", zorder=3)
    ax2.axhline(0, color=TEXT_SECONDARY, linewidth=0.8)
    ax2.margins(y=0.18)
    ax2.set_xticks(x)
    ax2.set_xticklabels(short_names, fontsize=8.5, rotation=10, ha="right")
    ax2.yaxis.set_major_formatter(lambda v, _: _short_inr(v))
    ax2.legend(frameon=False, fontsize=8.5)
    for bar in list(b3) + list(b4):
        h = bar.get_height()
        va = "bottom" if h >= 0 else "top"
        ax2.text(bar.get_x() + bar.get_width() / 2, h, _short_inr(h), ha="center", va=va, fontsize=7.8, fontweight="bold")

    _draw_footer(fig, f"Latest sync: {latest_sync or 'N/A'}")
    png = _fig_to_png(fig)

    caption = (
        f"Consolidated Dashboard ({len(comp_names)} Companies — {fy})\n"
        f"Sales: {tot['total_fy_sales']} | Net Profit: {tot['total_fy_net_profit']}\n"
        f"Cash & Bank: {tot['total_cash_and_bank']} | Recv: {tot['total_receivables']} | Pay: {tot['total_payables']}"
    )
    return png, caption, {"chart": "executive_dashboard", **ov}


# ----------------------------------------------------------------------
# 2. Sales vs Purchases Trend & Top Customers Chart
# ----------------------------------------------------------------------
def render_sales_trend_chart(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    comp_name, _cnt, err = _resolve_target_company(engine, company_query)
    if err:
        return None, err, {"error": err}
    if comp_name is None:
        info = engine.list_companies()
        comp_name = info["companies"][0]["name"]

    as_of = as_of_date or date.today()
    s_m = engine.get_sales_purchase_summary(comp_name, "sales", to_date=as_of, group_by="month")
    p_m = engine.get_sales_purchase_summary(comp_name, "purchase", to_date=as_of, group_by="month")
    s_party = engine.get_sales_purchase_summary(comp_name, "sales", to_date=as_of, group_by="party", limit=7)

    tot_sales = float(s_m.get("total_value", 0))
    tot_purch = float(p_m.get("total_value", 0))
    sync_ts = s_m.get("last_sync_at") or "N/A"

    fig = plt.figure(figsize=(12.2, 8.2), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"Sales & Purchases Trend — {_trunc(comp_name, 38)}",
        f"Period: {s_m.get('period', '')}",
        right_badge=f"Sales: {_short_inr(tot_sales)}",
    )
    _draw_kpi_cards(
        fig,
        [
            ("GROSS SALES", _short_inr(tot_sales), f"{s_m.get('voucher_count', 0)} Invoices", C_BLUE),
            ("GROSS PURCHASES", _short_inr(tot_purch), f"{p_m.get('voucher_count', 0)} Bills", C_INDIGO),
            ("SALES - PURCHASES", _short_inr(tot_sales - tot_purch), "Net Trade Difference", C_GREEN if tot_sales >= tot_purch else C_RED),
        ],
    )

    # Top chart: Monthly trend
    ax1 = fig.add_axes([0.075, 0.43, 0.895, 0.27])
    s_map = {r["key"]: float(r["amount"]) for r in s_m.get("breakdown", [])}
    p_map = {r["key"]: float(r["amount"]) for r in p_m.get("breakdown", [])}
    months = sorted(set(s_map.keys()) | set(p_map.keys()))[-12:]
    if months:
        _style_chart_ax(ax1, "Month-by-Month Sales vs Purchases")
        x = np.arange(len(months))
        w = 0.38
        sv = [s_map.get(m, 0.0) for m in months]
        pv = [p_map.get(m, 0.0) for m in months]
        b1 = ax1.bar(x - w / 2, sv, width=w, color=C_BLUE, label="Sales", zorder=3)
        b2 = ax1.bar(x + w / 2, pv, width=w, color=C_INDIGO, alpha=0.75, label="Purchases", zorder=3)
        ax1.set_xticks(x)
        ax1.set_xticklabels([_month_label(m) for m in months], fontsize=8.5)
        ax1.yaxis.set_major_formatter(lambda v, _: _short_inr(v))
        ax1.legend(frameon=False, fontsize=9, loc="upper left")
        max_y = max(sv + pv + [1.0])
        ax1.set_ylim(0, max_y * 1.24)
        for bar in b1:
            h = bar.get_height()
            if h > 0:
                ax1.text(bar.get_x() + bar.get_width() / 2, h + max_y * 0.02, _short_inr(h), ha="center", va="bottom", fontsize=7.8, fontweight="bold", color=C_BLUE)
    else:
        _empty_panel(ax1, "Month-by-Month Sales vs Purchases", "No monthly vouchers found")

    # Bottom chart: Top Customers
    ax2 = fig.add_axes([0.24, 0.08, 0.73, 0.27])
    parties = [r for r in s_party.get("breakdown", []) if r["amount"] > 0][:6]
    if parties:
        _style_chart_ax(ax2, "Top Customers by Sales Value")
        ax2.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax2.grid(axis="y", visible=False)
        labels = [_trunc(r["key"], 28) for r in reversed(parties)]
        vals = [float(r["amount"]) for r in reversed(parties)]
        bars = ax2.barh(labels, vals, color=C_TEAL, height=0.58, zorder=3)
        max_v = max(vals) if vals else 1.0
        ax2.set_xlim(0, max_v * 1.22)
        ax2.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, vals):
            ax2.text(v + max_v * 0.015, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="left", fontsize=8.8, fontweight="bold", color=TEXT_PRIMARY)
    else:
        _empty_panel(ax2, "Top Customers by Sales Value", "No customer sales data found")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = (
        f"Sales & Purchases Trend — {comp_name}\n"
        f"Gross Sales: {format_inr_short(tot_sales)} | Gross Purchases: {format_inr_short(tot_purch)}\n"
        f"Data as of: {sync_ts}"
    )
    return png, caption, {
        "chart": "sales_trend",
        "company_name": comp_name,
        "gross_sales": format_inr_short(tot_sales),
        "gross_purchases": format_inr_short(tot_purch),
        "last_sync_at": sync_ts,
    }


# ----------------------------------------------------------------------
# 3. Receivables / Payables Ageing & Top Parties Chart
# ----------------------------------------------------------------------
def render_ageing_chart(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    report_type: str = "receivables",
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    comp_name, _cnt, err = _resolve_target_company(engine, company_query)
    if err:
        return None, err, {"error": err}
    if comp_name is None:
        comp_name = engine.list_companies()["companies"][0]["name"]

    as_of = as_of_date or date.today()
    is_rec = report_type.lower().startswith("rec") or "debt" in report_type.lower()
    title_kind = "Receivables (Debtors)" if is_rec else "Payables (Creditors)"
    res = engine.get_outstanding_bills(comp_name, "receivables" if is_rec else "payables", as_of_date=as_of, limit=10)

    total_out = float(res.get("total_outstanding", 0))
    party_count = int(res.get("party_count", 0))
    sync_ts = res.get("last_sync_at") or "N/A"
    age = res.get("billwise_ageing", {})
    bucket_keys = ["not_due", "0_30_days", "31_60_days", "61_90_days", "over_90_days"]
    bucket_labels = ["Not Due", "0–30d", "31–60d", "61–90d", "90+ Days"]
    bucket_vals = [float(age.get(k, {}).get("amount", 0)) for k in bucket_keys]
    has_billwise = sum(bucket_vals) > 0.01
    overdue_total = sum(bucket_vals[1:])

    fig = plt.figure(figsize=(12.2, 7.6), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"{title_kind} — {_trunc(comp_name, 38)}",
        f"Outstanding & Overdue Ageing  •  as of {as_of.isoformat()}",
        right_badge=f"Total: {_short_inr(total_out)}",
    )
    _draw_kpi_cards(
        fig,
        [
            (f"TOTAL {'RECEIVABLES' if is_rec else 'PAYABLES'}", _short_inr(total_out), f"{party_count} Active Parties", C_AMBER if is_rec else C_VIOLET),
            ("BILL-WISE OVERDUE", _short_inr(overdue_total) if has_billwise else "Not Tracked", "Past Due Date" if has_billwise else "Ledger-balance mode", C_RED if overdue_total > 0 else C_SLATE),
            ("90+ DAYS CRITICAL", _short_inr(bucket_vals[-1]) if has_billwise else "N/A", "Oldest Ageing Bucket", C_RED if bucket_vals[-1] > 0 else C_GREEN),
        ],
    )

    parties = res.get("top_parties", [])[:8]
    if has_billwise:
        ax1 = fig.add_axes([0.065, 0.11, 0.39, 0.56])
        _style_chart_ax(ax1, "Bill-wise Overdue Ageing")
        bars = ax1.bar(bucket_labels, bucket_vals, color=AGEING_COLORS, width=0.56, zorder=3)
        max_b = max(bucket_vals + [1.0])
        ax1.set_ylim(0, max_b * 1.24)
        ax1.yaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, bucket_vals):
            if v > 0:
                ax1.text(bar.get_x() + bar.get_width() / 2, v + max_b * 0.02, _short_inr(v), ha="center", va="bottom", fontsize=8.2, fontweight="bold", color=TEXT_PRIMARY)

        ax2 = fig.add_axes([0.625, 0.11, 0.345, 0.56])
    else:
        # Full-width top parties chart when Tally company doesn't track bill-by-bill allocations
        ax2 = fig.add_axes([0.26, 0.11, 0.70, 0.56])

    if parties:
        _style_chart_ax(ax2, f"Top {len(parties)} {title_kind}", "By closing balance")
        ax2.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax2.grid(axis="y", visible=False)
        labels = [_trunc(p["party_name"], 28 if not has_billwise else 22) for p in reversed(parties)]
        vals = [float(p["outstanding"]) for p in reversed(parties)]
        bars = ax2.barh(labels, vals, color=C_AMBER if is_rec else C_VIOLET, height=0.58, zorder=3)
        max_v = max(vals) if vals else 1.0
        ax2.set_xlim(0, max_v * 1.28)
        ax2.xaxis.set_major_locator(plt.MaxNLocator(4))
        ax2.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, vals):
            ax2.text(v + max_v * 0.02, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="left", fontsize=8.5, fontweight="bold", color=TEXT_PRIMARY)
    else:
        _empty_panel(ax2, f"Top {title_kind}", "No outstanding balances found")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = (
        f"{title_kind} — {comp_name}\n"
        f"Total Outstanding: {format_inr_short(total_out)} across {party_count} parties"
        + (f" | 90+ Days: {format_inr_short(bucket_vals[-1])}" if has_billwise else "")
        + f"\nData as of: {sync_ts}"
    )
    return png, caption, {
        "chart": "receivables_ageing" if is_rec else "payables_ageing",
        "company_name": comp_name,
        "total_outstanding": format_inr_short(total_out),
        "party_count": party_count,
        "over_90_days": format_inr_short(bucket_vals[-1]) if has_billwise else None,
        "last_sync_at": sync_ts,
    }


# ----------------------------------------------------------------------
# 4. Cash & Bank Accounts Visual Chart
# ----------------------------------------------------------------------
def render_cash_bank_chart(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    as_of = as_of_date or date.today()
    res = engine.get_cash_and_bank_balances(company_query, as_of_date=as_of)
    if "error" in res:
        return None, res["error"], res

    cons = res["consolidated"]
    comps = res["companies"]
    multi = len(comps) > 1
    title_scope = "All Companies" if multi else comps[0]["company_name"]
    sync_ts = max((c.get("last_sync_at") or "" for c in comps), default="N/A")

    accounts: list[tuple[str, float, str]] = []
    for c in comps:
        prefix = f"[{_trunc(c['company_name'], 12)}] " if multi else ""
        for acc in c["cash_accounts"] + c["bank_accounts"] + c["od_accounts"]:
            if abs(float(acc["balance"])) > 0.01:
                accounts.append((f"{prefix}{_trunc(acc['ledger_name'], 24)}", float(acc["balance"]), acc["group"] or ""))
    accounts.sort(key=lambda x: x[1])
    if len(accounts) > 12:
        # Keep top positive & top OD/negative accounts
        accounts = accounts[:4] + accounts[-8:]

    fig = plt.figure(figsize=(12.2, 7.6), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"Cash & Bank Position — {_trunc(title_scope, 38)}",
        f"All Cash-in-Hand, Bank & OD/OCC Accounts  •  as of {as_of.isoformat()}",
        right_badge=f"Net: {cons['net_liquid_short']}",
    )
    _draw_kpi_cards(
        fig,
        [
            ("CASH IN HAND", _short_inr(cons["total_cash"]), "Physical Cash", C_GREEN),
            ("BANK ACCOUNTS", _short_inr(cons["total_bank"]), "Current / Savings", C_BLUE),
            ("BANK OD / OCC", _short_inr(cons["total_od_net"]), "Overdraft Facilities", C_RED if cons["total_od_net"] < 0 else C_SLATE),
            ("NET LIQUID FUNDS", _short_inr(cons["net_liquid_funds"]), "Cash + Bank + OD", C_TEAL if cons["net_liquid_funds"] >= 0 else C_RED),
        ],
    )

    ax = fig.add_axes([0.28, 0.11, 0.68, 0.56])
    if accounts:
        _style_chart_ax(ax, "Balance by Account", "Green = funds available  |  Red = overdraft / credit balance")
        ax.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax.grid(axis="y", visible=False)
        labels = [a[0] for a in accounts]
        vals = [a[1] for a in accounts]
        colors = [C_TEAL if v >= 0 else C_RED for v in vals]
        bars = ax.barh(labels, vals, color=colors, height=0.58, zorder=3)
        ax.axvline(0, color=TEXT_SECONDARY, linewidth=0.9)
        min_v = min(vals + [0.0])
        max_v = max(vals + [0.0])
        span = max(max_v - min_v, 1.0)
        ax.set_xlim(min_v - span * 0.22 if min_v < 0 else 0, max_v + span * 0.22 if max_v > 0 else span * 0.1)
        ax.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, vals):
            offset = span * 0.02
            if v >= 0:
                ax.text(v + offset, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="left", fontsize=8.6, fontweight="bold", color=TEXT_PRIMARY)
            else:
                ax.text(v - offset, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="right", fontsize=8.6, fontweight="bold", color=C_RED)
    else:
        _empty_panel(ax, "Balance by Account", "No non-zero cash/bank accounts found")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = (
        f"Cash & Bank — {title_scope}\n"
        f"Cash: {cons['total_cash_formatted']} | Bank: {cons['total_bank_formatted']}\n"
        f"Net Liquid Funds: {cons['net_liquid_formatted']} ({cons['net_liquid_short']})"
    )
    return png, caption, {
        "chart": "cash_bank",
        "scope": title_scope,
        "net_liquid_funds": cons["net_liquid_formatted"],
        "last_sync_at": sync_ts,
    }


# ----------------------------------------------------------------------
# 5. Profit & Loss + Top Expenses Visual Chart
# ----------------------------------------------------------------------
def render_pnl_expenses_chart(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    comp_name, _cnt, err = _resolve_target_company(engine, company_query)
    if err:
        return None, err, {"error": err}
    if comp_name is None:
        comp_name = engine.list_companies()["companies"][0]["name"]

    as_of = as_of_date or date.today()
    pnl = engine.get_profit_and_loss(comp_name, to_date=as_of)
    if "error" in pnl:
        return None, pnl["error"], pnl

    tr = pnl["trading_account"]
    pl = pnl["profit_and_loss"]
    sync_ts = pnl.get("last_sync_at") or "N/A"
    fy = pnl.get("financial_year", "")

    sales = float(tr["sales"])
    purch = float(tr["purchases"])
    dir_exp = float(tr["direct_expenses"])
    gp = float(tr["gross_profit"])
    ind_exp = float(pl["indirect_expenses"])
    np_val = float(pl["net_profit"])

    fig = plt.figure(figsize=(12.2, 7.8), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"Profit & Loss Breakdown — {_trunc(comp_name, 34)}",
        f"Period: {pnl['period']} ({fy})",
        right_badge=f"{pl['status']}: {_short_inr(np_val)}",
    )
    _draw_kpi_cards(
        fig,
        [
            ("SALES", _short_inr(sales), "Trading Revenue", C_BLUE),
            ("GROSS PROFIT", _short_inr(gp), f"Margin {tr['gross_margin_pct']:.1f}%", C_GREEN if gp >= 0 else C_RED),
            ("INDIRECT EXPENSES", _short_inr(ind_exp), "Operating Overheads", C_AMBER),
            (pl["status"].upper(), _short_inr(np_val), f"Net Margin {pl['net_margin_pct']:.1f}%", C_GREEN if np_val >= 0 else C_RED),
        ],
    )

    # Left: P&L Summary Bars
    ax1 = fig.add_axes([0.07, 0.12, 0.41, 0.55])
    _style_chart_ax(ax1, "P&L Summary Components")
    cats = ["Sales", "Purchases", "Direct\nExp", "Gross\nProfit", "Indirect\nExp", "Net\nProfit"]
    vals = [sales, purch, dir_exp, gp, ind_exp, np_val]
    cols = [C_BLUE, C_INDIGO, C_AMBER, C_GREEN if gp >= 0 else C_RED, "#F97316", C_GREEN if np_val >= 0 else C_RED]
    bars = ax1.bar(cats, vals, color=cols, width=0.56, zorder=3)
    ax1.axhline(0, color=TEXT_SECONDARY, linewidth=0.8)
    min_y = min(vals + [0.0])
    max_y = max(vals + [1.0])
    span = max(max_y - min_y, 1.0)
    ax1.set_ylim(min_y - span * 0.16 if min_y < 0 else 0, max_y + span * 0.18)
    ax1.yaxis.set_major_formatter(lambda v, _: _short_inr(v))
    for bar, v in zip(bars, vals):
        va = "bottom" if v >= 0 else "top"
        y_pos = v + span * 0.02 if v >= 0 else v - span * 0.02
        ax1.text(bar.get_x() + bar.get_width() / 2, y_pos, _short_inr(v), ha="center", va=va, fontsize=7.8, fontweight="bold", color=TEXT_PRIMARY)

    # Right: Top Expense Ledgers
    ax2 = fig.add_axes([0.64, 0.12, 0.33, 0.55])
    exps = (
        pnl.get("breakdown", {}).get("indirect_expense_ledgers", [])
        + pnl.get("breakdown", {}).get("direct_expense_ledgers", [])
    )
    exps = [e for e in exps if e["amount"] > 0]
    exps.sort(key=lambda e: e["amount"], reverse=True)
    top_exps = exps[:8]

    if top_exps:
        _style_chart_ax(ax2, "Top Expense Ledgers", "Direct + Indirect expenses")
        ax2.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax2.grid(axis="y", visible=False)
        labels = [_trunc(e["ledger"], 22) for e in reversed(top_exps)]
        ev = [float(e["amount"]) for e in reversed(top_exps)]
        bars = ax2.barh(labels, ev, color="#F97316", height=0.58, zorder=3)
        max_e = max(ev) if ev else 1.0
        ax2.set_xlim(0, max_e * 1.32)
        ax2.xaxis.set_major_locator(plt.MaxNLocator(4))
        ax2.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, ev):
            ax2.text(v + max_e * 0.025, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="left", fontsize=8.3, fontweight="bold", color=TEXT_PRIMARY)
    else:
        _empty_panel(ax2, "Top Expense Ledgers", "No expense entries in period")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = (
        f"Profit & Loss — {comp_name} ({fy})\n"
        f"Sales: {tr['sales_formatted']} | Gross Profit: {tr['gross_profit_formatted']}\n"
        f"{pl['status']}: {pl['net_profit_formatted']} ({pl['net_margin_pct']}%)"
    )
    return png, caption, {
        "chart": "pnl_expenses",
        "company_name": comp_name,
        "sales": tr["sales_formatted"],
        "net_profit": pl["net_profit_formatted"],
        "status": pl["status"],
        "last_sync_at": sync_ts,
    }


# ----------------------------------------------------------------------
# 6. Party / Ledger Statement Visual Card
# ----------------------------------------------------------------------
def render_ledger_card(
    engine: TallyAccountingEngine,
    company_query: Optional[str],
    ledger_query: str,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    stmt = engine.get_ledger_statement(
        company_query=company_query,
        ledger_query=ledger_query,
        from_date=from_date,
        to_date=to_date,
        limit=12,
    )
    if "error" in stmt:
        return None, stmt["error"], stmt

    comp_name = stmt["company_name"]
    ldg_name = stmt["ledger_name"]
    sync_ts = stmt.get("last_sync_at") or "N/A"
    closing_signed = float(stmt.get("closing_balance_signed", 0))
    closing_color = C_AMBER if closing_signed < 0 else (C_GREEN if closing_signed > 0 else C_SLATE)

    meta_parts = [comp_name]
    if stmt.get("group"):
        meta_parts.append(_trunc(stmt["group"], 35))
    if stmt.get("gstin"):
        meta_parts.append(f"GSTIN: {stmt['gstin']}")

    fig = plt.figure(figsize=(12.2, 7.8), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"Ledger: {_trunc(ldg_name, 46)}",
        "  •  ".join(meta_parts),
        right_badge=stmt["period"],
    )
    _draw_kpi_cards(
        fig,
        [
            ("OPENING BALANCE", stmt["opening_balance"], "Period Start", C_SLATE),
            ("TOTAL DEBIT", _short_inr(stmt["period_debit"]), "Dr Entries", C_BLUE),
            ("TOTAL CREDIT", _short_inr(stmt["period_credit"]), "Cr Entries", C_TEAL),
            ("CLOSING BALANCE", stmt["closing_balance"], f"{stmt['total_transactions']} Entries", closing_color),
        ],
    )

    ax = fig.add_axes([0.03, 0.07, 0.94, 0.63])
    ax.set_facecolor(BG_CARD)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    txns = stmt.get("transactions", [])[-11:]
    ax.text(
        0.01,
        0.96,
        f"Recent Transactions (showing {len(txns)} of {stmt['total_transactions']})",
        fontsize=11.5,
        fontweight="bold",
        color=TEXT_PRIMARY,
        va="top",
    )

    if not txns:
        ax.text(0.5, 0.48, "No transactions recorded in this period.", ha="center", va="center", fontsize=11, color=TEXT_MUTED)
    else:
        # Column X positions & alignments
        cols = [
            ("Date", 0.015, "left"),
            ("Voucher Type", 0.145, "left"),
            ("Vch No.", 0.305, "left"),
            ("Narration / Ref", 0.435, "left"),
            ("Debit", 0.72, "right"),
            ("Credit", 0.84, "right"),
            ("Balance", 0.985, "right"),
        ]
        # Header bar
        ax.add_patch(
            patches.FancyBboxPatch(
                (0.005, 0.825),
                0.99,
                0.085,
                boxstyle="round,pad=0.0,rounding_size=0.012",
                facecolor="#1E293B",
                edgecolor="none",
            )
        )
        for col_label, cx, ha in cols:
            ax.text(cx, 0.868, col_label, color="#FFFFFF", fontsize=9.2, fontweight="bold", ha=ha, va="center")

        row_h = min(0.072, 0.78 / max(len(txns), 1))
        for idx, t in enumerate(txns):
            y_top = 0.815 - (idx + 1) * row_h
            bg = "#F8FAFC" if idx % 2 == 1 else "#FFFFFF"
            ax.add_patch(
                patches.Rectangle(
                    (0.005, y_top),
                    0.99,
                    row_h,
                    facecolor=bg,
                    edgecolor="#E2E8F0",
                    linewidth=0.5,
                )
            )
            yc = y_top + row_h / 2
            dr_txt = _short_inr(t["debit"]) if float(t["debit"]) > 0 else "—"
            cr_txt = _short_inr(t["credit"]) if float(t["credit"]) > 0 else "—"
            narr = _trunc(t.get("narration") or t.get("party_or_ref") or "—", 28)
            row_vals = [
                (t["date"], 0.015, "left", TEXT_PRIMARY, "normal"),
                (_trunc(t["voucher_type"], 16), 0.145, "left", TEXT_SECONDARY, "normal"),
                (_trunc(t.get("voucher_number") or "—", 13), 0.305, "left", TEXT_SECONDARY, "normal"),
                (narr, 0.435, "left", TEXT_MUTED, "normal"),
                (dr_txt, 0.72, "right", C_BLUE if dr_txt != "—" else TEXT_MUTED, "bold" if dr_txt != "—" else "normal"),
                (cr_txt, 0.84, "right", C_GREEN if cr_txt != "—" else TEXT_MUTED, "bold" if cr_txt != "—" else "normal"),
                (t["running_balance"], 0.985, "right", TEXT_PRIMARY, "bold"),
            ]
            for txt, cx, ha, col, weight in row_vals:
                ax.text(cx, yc, txt, color=col, fontsize=8.5, fontweight=weight, ha=ha, va="center")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = (
        f"{ldg_name} ({comp_name})\n"
        f"Opening: {stmt['opening_balance']} | Closing: {stmt['closing_balance']}\n"
        f"Dr: {stmt['period_debit_formatted']} | Cr: {stmt['period_credit_formatted']} ({stmt['total_transactions']} entries)"
    )
    return png, caption, {
        "chart": "ledger_statement",
        "company_name": comp_name,
        "ledger_name": ldg_name,
        "closing_balance": stmt["closing_balance"],
        "last_sync_at": sync_ts,
    }


# ----------------------------------------------------------------------
# 7. Balance Sheet Visual Chart
# ----------------------------------------------------------------------
def render_balance_sheet_chart(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    comp_name, _cnt, err = _resolve_target_company(engine, company_query)
    if err:
        return None, err, {"error": err}
    if comp_name is None:
        comp_name = engine.list_companies()["companies"][0]["name"]

    as_of = as_of_date or date.today()
    bs = engine.get_balance_sheet(comp_name, as_of_date=as_of)
    if "error" in bs:
        return None, bs["error"], bs

    sync_ts = bs.get("last_sync_at") or "N/A"
    fy = bs.get("financial_year", "")
    tot_a = float(bs["assets"]["total"])
    tot_l = float(bs["liabilities_and_equity"]["total"])
    bc = bs["balance_check"]

    fig = plt.figure(figsize=(12.2, 7.6), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"Balance Sheet — {_trunc(comp_name, 40)}",
        f"As of {bs['as_of_date']}  •  {fy}",
        right_badge="Tallied ✓" if bc["is_tallied"] else f"Diff: {_short_inr(bc['difference'])}",
    )
    _draw_kpi_cards(
        fig,
        [
            ("TOTAL ASSETS", _short_inr(tot_a), bs["assets"]["total_short"], C_BLUE),
            ("LIABILITIES & EQUITY", _short_inr(tot_l), bs["liabilities_and_equity"]["total_short"], C_VIOLET),
            ("BALANCE CHECK", "Tallied" if bc["is_tallied"] else _short_inr(bc["difference"]), "Assets vs Liabilities", C_GREEN if bc["is_tallied"] else C_AMBER),
        ],
    )

    # Left: Assets sections
    ax1 = fig.add_axes([0.19, 0.11, 0.29, 0.56])
    a_secs = bs["assets"]["sections"][:8]
    if a_secs:
        _style_chart_ax(ax1, "Assets Breakdown")
        ax1.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax1.grid(axis="y", visible=False)
        labels = [_trunc(s["head"], 20) for s in reversed(a_secs)]
        vals = [float(s["amount"]) for s in reversed(a_secs)]
        cols = [C_BLUE if v >= 0 else C_RED for v in vals]
        bars = ax1.barh(labels, vals, color=cols, height=0.56, zorder=3)
        min_v, max_v = min(vals + [0.0]), max(vals + [1.0])
        span = max(max_v - min_v, 1.0)
        ax1.set_xlim(min_v - span * 0.2 if min_v < 0 else 0, max_v + span * 0.34)
        ax1.xaxis.set_major_locator(plt.MaxNLocator(3))
        ax1.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, vals):
            ax1.text(v + span * 0.025 if v >= 0 else v - span * 0.025, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="left" if v >= 0 else "right", fontsize=8.4, fontweight="bold")
    else:
        _empty_panel(ax1, "Assets Breakdown", "No asset balances")

    # Right: Liabilities & Equity sections
    ax2 = fig.add_axes([0.67, 0.11, 0.30, 0.56])
    l_secs = bs["liabilities_and_equity"]["sections"][:8]
    if l_secs:
        _style_chart_ax(ax2, "Liabilities & Equity Breakdown")
        ax2.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax2.grid(axis="y", visible=False)
        labels = [_trunc(s["head"], 20) for s in reversed(l_secs)]
        vals = [float(s["amount"]) for s in reversed(l_secs)]
        cols = [C_VIOLET if v >= 0 else C_RED for v in vals]
        bars = ax2.barh(labels, vals, color=cols, height=0.56, zorder=3)
        min_v, max_v = min(vals + [0.0]), max(vals + [1.0])
        span = max(max_v - min_v, 1.0)
        ax2.set_xlim(min_v - span * 0.42 if min_v < 0 else 0, max_v + span * 0.34)
        ax2.xaxis.set_major_locator(plt.MaxNLocator(3))
        ax2.xaxis.set_major_formatter(lambda v, _: _short_inr(v))
        for bar, v in zip(bars, vals):
            ax2.text(v + span * 0.025 if v >= 0 else v - span * 0.025, bar.get_y() + bar.get_height() / 2, _short_inr(v), va="center", ha="left" if v >= 0 else "right", fontsize=8.4, fontweight="bold")
    else:
        _empty_panel(ax2, "Liabilities & Equity Breakdown", "No liability balances")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = (
        f"Balance Sheet — {comp_name} (as of {bs['as_of_date']})\n"
        f"Assets: {bs['assets']['total_short']} | Liabilities & Equity: {bs['liabilities_and_equity']['total_short']}"
    )
    return png, caption, {
        "chart": "balance_sheet",
        "company_name": comp_name,
        "total_assets": bs["assets"]["total_short"],
        "total_liabilities": bs["liabilities_and_equity"]["total_short"],
        "last_sync_at": sync_ts,
    }


# ----------------------------------------------------------------------
# 8. Daybook Activity Visual Card
# ----------------------------------------------------------------------
def render_daybook_chart(
    engine: TallyAccountingEngine,
    company_query: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    voucher_type: Optional[str] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    comp_name, _cnt, err = _resolve_target_company(engine, company_query)
    if err:
        return None, err, {"error": err}
    if comp_name is None:
        comp_name = engine.list_companies()["companies"][0]["name"]

    db = engine.get_daybook(comp_name, from_date=from_date, to_date=to_date, voucher_type=voucher_type, limit=12)
    if "error" in db:
        return None, db["error"], db

    sync_ts = db.get("last_sync_at") or "N/A"
    vchs = db.get("vouchers", [])
    by_type = db.get("summary_by_type", {})

    fig = plt.figure(figsize=(12.2, 7.6), facecolor=BG_CANVAS)
    _draw_header(
        fig,
        f"Daybook — {_trunc(comp_name, 42)}",
        f"Period: {db['period']}" + (f"  •  Type: {voucher_type}" if voucher_type else ""),
        right_badge=f"{db['total_vouchers']} Vouchers",
    )

    # Left: Count by Voucher Type
    ax1 = fig.add_axes([0.07, 0.11, 0.32, 0.72])
    if by_type:
        _style_chart_ax(ax1, "Vouchers by Type", "Count per voucher type")
        t_names = [_trunc(k, 16) for k in by_type.keys()]
        t_counts = [int(v["count"]) for v in by_type.values()]
        bars = ax1.barh(t_names, t_counts, color=C_BLUE, height=0.45, zorder=3)
        ax1.grid(axis="x", linestyle="--", linewidth=0.6, color=GRID_COLOR, alpha=0.8)
        ax1.grid(axis="y", visible=False)
        ax1.xaxis.set_major_locator(plt.MaxNLocator(integer=True))
        if len(t_names) < 3:
            ax1.set_ylim(-0.6, 2.6)
        max_c = max(t_counts) if t_counts else 1
        ax1.set_xlim(0, max_c * 1.28)
        for bar, c in zip(bars, t_counts):
            ax1.text(c + max_c * 0.03, bar.get_y() + bar.get_height() / 2, str(c), va="center", ha="left", fontsize=9, fontweight="bold")
    else:
        _empty_panel(ax1, "Vouchers by Type", "No entries on this date")

    # Right: Recent Voucher Table
    ax2 = fig.add_axes([0.43, 0.08, 0.54, 0.76])
    ax2.set_facecolor(BG_CARD)
    ax2.set_xlim(0, 1)
    ax2.set_ylim(0, 1)
    ax2.axis("off")
    ax2.text(0.01, 0.98, f"Latest Entries ({len(vchs[:10])} shown)", fontsize=11.5, fontweight="bold", color=TEXT_PRIMARY, va="top")

    if not vchs:
        ax2.text(0.5, 0.5, "No vouchers recorded for this date.", ha="center", va="center", fontsize=10.5, color=TEXT_MUTED)
    else:
        shown = vchs[:10]
        ax2.add_patch(patches.FancyBboxPatch((0.0, 0.85), 1.0, 0.08, boxstyle="round,pad=0.0,rounding_size=0.015", facecolor="#1E293B", edgecolor="none"))
        for lbl, cx, ha in [("Date", 0.02, "left"), ("Type", 0.21, "left"), ("Party / Ledger", 0.42, "left"), ("Amount", 0.98, "right")]:
            ax2.text(cx, 0.89, lbl, color="#FFFFFF", fontsize=9, fontweight="bold", ha=ha, va="center")
        rh = min(0.08, 0.81 / max(len(shown), 1))
        for idx, v in enumerate(shown):
            yt = 0.84 - (idx + 1) * rh
            ax2.add_patch(patches.Rectangle((0.0, yt), 1.0, rh, facecolor="#F8FAFC" if idx % 2 else "#FFFFFF", edgecolor="#E2E8F0", linewidth=0.5))
            yc = yt + rh / 2
            ax2.text(0.02, yc, v["date"], fontsize=8.3, color=TEXT_SECONDARY, ha="left", va="center")
            ax2.text(0.21, yc, _trunc(v["voucher_type"], 13), fontsize=8.3, color=C_BLUE, fontweight="bold", ha="left", va="center")
            ax2.text(0.42, yc, _trunc(v.get("party") or v.get("narration") or "—", 24), fontsize=8.3, color=TEXT_PRIMARY, ha="left", va="center")
            ax2.text(0.98, yc, _short_inr(v["amount"]), fontsize=8.5, color=TEXT_PRIMARY, fontweight="bold", ha="right", va="center")

    _draw_footer(fig, f"Data synced as of: {sync_ts}")
    png = _fig_to_png(fig)
    caption = f"Daybook — {comp_name} ({db['period']})\nTotal Entries: {db['total_vouchers']}"
    return png, caption, {
        "chart": "daybook",
        "company_name": comp_name,
        "period": db["period"],
        "total_vouchers": db["total_vouchers"],
        "last_sync_at": sync_ts,
    }


def generate_visual_by_type(
    engine: TallyAccountingEngine,
    chart_type: str,
    company_query: Optional[str] = None,
    as_of_date: Optional[date] = None,
    ledger_query: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    voucher_type: Optional[str] = None,
) -> tuple[Optional[bytes], str, dict[str, Any]]:
    """Unified dispatcher for both Telegram commands and Gemini AI tool calls."""
    ct = (chart_type or "executive_dashboard").strip().lower()
    if ct in ("ledger", "ledger_statement") and ledger_query:
        return render_ledger_card(engine, company_query=company_query, ledger_query=ledger_query, from_date=from_date, to_date=to_date)
    if ct in ("balance_sheet", "bs"):
        return render_balance_sheet_chart(engine, company_query=company_query, as_of_date=as_of_date)
    if ct in ("daybook", "today"):
        return render_daybook_chart(engine, company_query=company_query, from_date=from_date, to_date=to_date, voucher_type=voucher_type)
    if ct in ("executive_dashboard", "dashboard", "overview"):
        return render_executive_dashboard(engine, company_query=company_query, as_of_date=as_of_date)
    if ct in ("sales_trend", "sales", "purchases", "sales_purchases"):
        return render_sales_trend_chart(engine, company_query=company_query, as_of_date=as_of_date)
    if ct in ("receivables_ageing", "receivables", "debtors", "ageing"):
        return render_ageing_chart(engine, company_query=company_query, report_type="receivables", as_of_date=as_of_date)
    if ct in ("payables_ageing", "payables", "creditors"):
        return render_ageing_chart(engine, company_query=company_query, report_type="payables", as_of_date=as_of_date)
    if ct in ("cash_bank", "cash", "bank"):
        return render_cash_bank_chart(engine, company_query=company_query, as_of_date=as_of_date)
    if ct in ("pnl_expenses", "pnl", "expenses", "profit_loss"):
        return render_pnl_expenses_chart(engine, company_query=company_query, as_of_date=as_of_date)
    return render_executive_dashboard(engine, company_query=company_query, as_of_date=as_of_date)


# ======================================================================
# 10. Real-Time Live Sales Invoice Visual Card (Mobile-First PNG)
# ======================================================================
def render_live_invoice_card_png(
    events: list[dict[str, Any]],
    time_label: str = "",
) -> Optional[bytes]:
    """Render a crisp, high-contrast mobile PNG card for 1 or more live finalized Sales Invoices."""
    if not events:
        return None

    sym = events[0].get("currency_symbol") or SYM
    # Use SYM when currency is INR so matplotlib renders '₹' cleanly
    disp_sym = SYM if sym in ("₹", "Rs.", "INR") else sym

    def _fmt_dt(iso_str: Optional[str]) -> str:
        if not iso_str:
            return ""
        try:
            return date.fromisoformat(str(iso_str)).strftime("%d %b %Y")
        except Exception:
            return str(iso_str)

    fig = plt.figure(figsize=(9.2, 5.2), facecolor=BG_CANVAS)

    # ------------------------------------------------------------------
    # Single Invoice Card (90%+ of live alerts)
    # ------------------------------------------------------------------
    if len(events) == 1:
        ev = events[0]
        action = ev.get("action") or "finalized_invoice"
        comp = _trunc(ev.get("company_name") or "Tally Company", 52)
        vno = ev.get("voucher_number") or "—"
        dt_lbl = _fmt_dt(ev.get("voucher_date"))
        party = _trunc(ev.get("party") or "Cash / Walk-in Party", 34)
        amt = float(ev.get("amount") or 0.0)
        old_amt = ev.get("old_amount")
        products = ev.get("products") or []
        accounts = ev.get("accounts") or []

        # Dynamic compact height so 1-item bills have zero awkward empty whitespace
        n_items = min(len(products), 4) if products else min(len(accounts), 4)
        fig_h = 4.35 if n_items <= 2 else 5.05
        plt.close(fig)
        fig = plt.figure(figsize=(9.2, fig_h), facecolor=BG_CANVAS)

        if action == "edited_billing":
            accent, soft_bg, title_txt, badge_txt = (
                C_AMBER, "#FEF3C7", "SALES INVOICE UPDATED", "EDITED",
            )
            amt_eyebrow = "UPDATED INVOICE AMOUNT"
        elif action in ("cancelled", "deleted"):
            accent, soft_bg, title_txt, badge_txt = (
                C_RED, "#FEE2E2",
                "SALES INVOICE CANCELLED" if action == "cancelled" else "SALES INVOICE DELETED",
                "CANCELLED" if action == "cancelled" else "DELETED",
            )
            amt_eyebrow = "CANCELLED AMOUNT" if action == "cancelled" else "DELETED AMOUNT"
        else:
            accent, soft_bg, title_txt, badge_txt = (
                C_GREEN, "#ECFDF5", "SALES INVOICE FINALIZED",
                "IRN VERIFIED" if (ev.get("irn") or ev.get("irn_ack_no")) else "E-WAY VERIFIED",
            )
            amt_eyebrow = "FINAL INVOICE AMOUNT"

        # Top dark header banner (explicit dark-navy fill patch so axis('off') never hides background!)
        hdr = fig.add_axes([0.0, 0.835, 1.0, 0.165])
        hdr.set_xlim(0, 1)
        hdr.set_ylim(0, 1)
        hdr.axis("off")
        hdr.add_patch(patches.Rectangle((0.0, 0.0), 1.0, 1.0, facecolor=BG_HEADER, edgecolor="none"))
        hdr.add_patch(patches.Rectangle((0.0, 0.0), 0.014, 1.0, facecolor=accent, edgecolor="none"))
        hdr.text(0.036, 0.66, title_txt, color="#FFFFFF", fontsize=15.5, fontweight="bold", va="center")
        hdr.text(0.036, 0.25, comp, color="#CBD5E1", fontsize=9.5, va="center")
        hdr.text(
            0.965, 0.50, badge_txt,
            color="#FFFFFF", fontsize=9.5, fontweight="bold", ha="right", va="center",
            bbox=dict(boxstyle="round,pad=0.42", facecolor=accent, edgecolor="none"),
        )

        # Row 1 Left Card: Party & Bill Metadata
        c_left = fig.add_axes([0.03, 0.565, 0.555, 0.235])
        c_left.set_facecolor(BG_CANVAS)
        c_left.set_xlim(0, 1)
        c_left.set_ylim(0, 1)
        c_left.axis("off")
        c_left.add_patch(
            patches.FancyBboxPatch(
                (0.005, 0.03), 0.99, 0.94,
                boxstyle="round,pad=0.015,rounding_size=0.06",
                facecolor=BG_CARD, edgecolor=BORDER_COLOR, linewidth=1.1,
            )
        )
        c_left.add_patch(
            patches.FancyBboxPatch(
                (0.012, 0.91), 0.976, 0.06,
                boxstyle="round,pad=0.0,rounding_size=0.03",
                facecolor=C_BLUE, edgecolor="none",
            )
        )
        c_left.text(0.045, 0.76, "PARTY / CUSTOMER", color=TEXT_MUTED, fontsize=8.5, fontweight="bold", va="center")
        c_left.text(0.045, 0.48, party, color=TEXT_PRIMARY, fontsize=13.5, fontweight="bold", va="center")
        bill_meta = f"Bill #{vno}   •   {dt_lbl}" if dt_lbl else f"Bill #{vno}"
        c_left.text(0.045, 0.19, bill_meta, color=TEXT_SECONDARY, fontsize=9.8, fontweight="bold", va="center")

        # Row 1 Right Card: Hero Final Amount
        c_right = fig.add_axes([0.605, 0.565, 0.365, 0.235])
        c_right.set_facecolor(BG_CANVAS)
        c_right.set_xlim(0, 1)
        c_right.set_ylim(0, 1)
        c_right.axis("off")
        c_right.add_patch(
            patches.FancyBboxPatch(
                (0.008, 0.03), 0.984, 0.94,
                boxstyle="round,pad=0.015,rounding_size=0.06",
                facecolor=BG_CARD, edgecolor=BORDER_COLOR, linewidth=1.1,
            )
        )
        c_right.add_patch(
            patches.FancyBboxPatch(
                (0.016, 0.91), 0.968, 0.06,
                boxstyle="round,pad=0.0,rounding_size=0.03",
                facecolor=accent, edgecolor="none",
            )
        )
        c_right.text(0.065, 0.76, amt_eyebrow, color=TEXT_MUTED, fontsize=8.5, fontweight="bold", va="center")
        c_right.text(
            0.065, 0.46, format_inr(amt, disp_sym),
            color=accent, fontsize=17.5, fontweight="bold", va="center",
        )
        if old_amt is not None and abs(amt - float(old_amt)) > 0.005:
            diff = amt - float(old_amt)
            arrow = "▲ +" if diff > 0 else "▼ -"
            sub_amt = f"Was {_short_inr(old_amt, disp_sym)}  ({arrow}{_short_inr(abs(diff), disp_sym)})"
        else:
            sub_amt = format_inr_short(amt, disp_sym)
        c_right.text(0.065, 0.19, sub_amt, color=TEXT_SECONDARY, fontsize=9.5, fontweight="bold", va="center")

        # Row 2: Items & Tax Breakdown Table Card
        tbl = fig.add_axes([0.03, 0.125, 0.94, 0.405])
        tbl.set_facecolor(BG_CANVAS)
        tbl.set_xlim(0, 1)
        tbl.set_ylim(0, 1)
        tbl.axis("off")
        tbl.add_patch(
            patches.FancyBboxPatch(
                (0.003, 0.02), 0.994, 0.96,
                boxstyle="round,pad=0.008,rounding_size=0.03",
                facecolor=BG_CARD, edgecolor=BORDER_COLOR, linewidth=1.1,
            )
        )
        # Table Header Bar
        tbl.add_patch(
            patches.FancyBboxPatch(
                (0.012, 0.80), 0.976, 0.15,
                boxstyle="round,pad=0.0,rounding_size=0.02",
                facecolor="#1E293B", edgecolor="none",
            )
        )

        if products:
            tbl.text(0.03, 0.875, "PRODUCT / ITEM", color="#FFFFFF", fontsize=9.2, fontweight="bold", va="center")
            tbl.text(0.68, 0.875, "QUANTITY", color="#FFFFFF", fontsize=9.2, fontweight="bold", ha="right", va="center")
            tbl.text(0.965, 0.875, f"VALUE ({disp_sym})", color="#FFFFFF", fontsize=9.2, fontweight="bold", ha="right", va="center")

            max_rows = 4
            shown = products[:max_rows]
            extra_n = max(0, len(products) - max_rows)
            row_count = len(shown) + (1 if extra_n else 0)
            avail_h = 0.51
            rh = min(0.24, avail_h / max(row_count, 1))

            for idx, p in enumerate(shown):
                yb = 0.78 - (idx + 1) * rh
                tbl.add_patch(
                    patches.Rectangle(
                        (0.012, yb), 0.976, rh,
                        facecolor="#F8FAFC" if idx % 2 else "#FFFFFF",
                        edgecolor="#E2E8F0", linewidth=0.5,
                    )
                )
                yc = yb + rh / 2
                qty_val = float(p.get("quantity") or 0)
                unit_s = f" {p['unit']}" if p.get("unit") else ""
                p_amt = float(p.get("amount") or 0)
                tbl.text(0.03, yc, _trunc(p.get("item_name") or "Item", 42), color=TEXT_PRIMARY, fontsize=10.5, fontweight="bold", va="center")
                tbl.text(0.68, yc, f"{qty_val:g}{unit_s}", color=C_BLUE, fontsize=10.5, fontweight="bold", ha="right", va="center")
                tbl.text(0.965, yc, format_inr(p_amt, disp_sym), color=TEXT_PRIMARY, fontsize=10.5, fontweight="bold", ha="right", va="center")

            if extra_n:
                yb = 0.78 - (len(shown) + 1) * rh
                tbl.text(0.03, yb + rh / 2, f"+ {extra_n} more product(s) — reply 'todays billing pdf' for full list", color=TEXT_MUTED, fontsize=9, style="italic", va="center")

            # Compute taxable vs GST summary cleanly
            taxable_sum = sum(float(p.get("amount") or 0) for p in products)
            gst_sum = sum(
                float(a.get("amount") or 0)
                for a in accounts
                if "duties" in (a.get("group") or "").lower() or "gst" in (a.get("ledger_name") or "").lower()
            )
            if gst_sum <= 0 and amt > taxable_sum > 0:
                gst_sum = amt - taxable_sum
            left_summary = (
                f"Taxable: {format_inr(taxable_sum, disp_sym)}   +   GST: {format_inr(gst_sum, disp_sym)}"
                if gst_sum > 0.01
                else f"Items: {len(products)} product(s)"
            )
        else:
            # Accounting-only invoice fallback
            tbl.text(0.03, 0.875, "PARTICULARS", color="#FFFFFF", fontsize=9.2, fontweight="bold", va="center")
            tbl.text(0.965, 0.875, f"AMOUNT ({disp_sym})", color="#FFFFFF", fontsize=9.2, fontweight="bold", ha="right", va="center")
            non_party = [a for a in accounts if (a.get("ledger_name") or "").lower() != (ev.get("party") or "").lower()]
            shown_a = (non_party or accounts)[:4]
            rh = min(0.24, 0.51 / max(len(shown_a), 1))
            for idx, a in enumerate(shown_a):
                yb = 0.78 - (idx + 1) * rh
                tbl.add_patch(
                    patches.Rectangle(
                        (0.012, yb), 0.976, rh,
                        facecolor="#F8FAFC" if idx % 2 else "#FFFFFF",
                        edgecolor="#E2E8F0", linewidth=0.5,
                    )
                )
                yc = yb + rh / 2
                tbl.text(0.03, yc, _trunc(a.get("ledger_name") or "Ledger", 48), color=TEXT_PRIMARY, fontsize=10.5, fontweight="bold", va="center")
                tbl.text(0.965, yc, format_inr(float(a.get("amount") or 0), disp_sym), color=TEXT_PRIMARY, fontsize=10.5, fontweight="bold", ha="right", va="center")
            left_summary = f"Voucher: {ev.get('voucher_type') or 'Sales'} #{vno}"

        # Bottom highlighted Total bar inside Table Card
        tbl.add_patch(
            patches.FancyBboxPatch(
                (0.012, 0.06), 0.976, 0.175,
                boxstyle="round,pad=0.0,rounding_size=0.02",
                facecolor=soft_bg, edgecolor=accent, linewidth=1.0,
            )
        )
        tbl.text(0.03, 0.148, left_summary, color=TEXT_SECONDARY, fontsize=9.4, fontweight="bold", va="center")
        tbl.text(0.965, 0.148, f"TOTAL: {format_inr(amt, disp_sym)}", color=accent, fontsize=11.2, fontweight="bold", ha="right", va="center")

        # Bottom Verification & Timestamp Footer
        ver_parts: list[str] = []
        if ev.get("irn_ack_no"):
            ver_parts.append(f"e-Invoice Ack: {ev['irn_ack_no']}")
        elif ev.get("irn"):
            ver_parts.append("e-Invoice IRN Verified")
        if ev.get("eway_bill_no"):
            ver_parts.append(f"e-Way Bill: {ev['eway_bill_no']}")
        left_foot = "  |  ".join(ver_parts) if ver_parts else "Live Tally Notification"
        right_foot = f"Live at {time_label}  •  Read-Only Tally AI" if time_label else "Read-Only Tally AI"
        fig.text(0.03, 0.052, left_foot, color=accent if ver_parts else TEXT_MUTED, fontsize=9.2, fontweight="bold", ha="left", va="center")
        fig.text(0.97, 0.052, right_foot, color=TEXT_MUTED, fontsize=8.8, ha="right", va="center")

        return _fig_to_png(fig, dpi=160)

    # ------------------------------------------------------------------
    # Grouped Multi-Invoice Card (2+ invoices finalized in the same 20s poll)
    # ------------------------------------------------------------------
    comp_names = sorted({ev.get("company_name") or "Tally" for ev in events})
    comp_title = _trunc(comp_names[0] if len(comp_names) == 1 else f"{len(comp_names)} Companies", 52)
    total_val = sum(float(ev.get("amount") or 0.0) for ev in events)
    total_qty = sum(
        sum(float(p.get("quantity") or 0) for p in (ev.get("products") or []))
        for ev in events
    )

    hdr = fig.add_axes([0.0, 0.845, 1.0, 0.155])
    hdr.set_xlim(0, 1)
    hdr.set_ylim(0, 1)
    hdr.axis("off")
    hdr.add_patch(patches.Rectangle((0.0, 0.0), 1.0, 1.0, facecolor=BG_HEADER, edgecolor="none"))
    hdr.add_patch(patches.Rectangle((0.0, 0.0), 0.014, 1.0, facecolor=C_GREEN, edgecolor="none"))
    hdr.text(0.036, 0.65, f"{len(events)} SALES INVOICES FINALIZED", color="#FFFFFF", fontsize=15, fontweight="bold", va="center")
    hdr.text(0.036, 0.25, comp_title, color="#CBD5E1", fontsize=9.5, va="center")
    hdr.text(
        0.965, 0.50, format_inr_short(total_val, disp_sym),
        color="#FFFFFF", fontsize=10, fontweight="bold", ha="right", va="center",
        bbox=dict(boxstyle="round,pad=0.42", facecolor=C_GREEN, edgecolor="none"),
    )

    _draw_kpi_cards(
        fig,
        [
            ("FINALIZED BILLS", str(len(events)), "Verified Invoices", C_BLUE),
            ("TOTAL VALUE", format_inr_short(total_val, disp_sym), format_inr(total_val, disp_sym), C_GREEN),
            ("TOTAL QTY", f"{total_qty:g} units" if total_qty > 0 else "—", time_label or "Live Sync", C_TEAL),
        ],
        y_bottom=0.645,
        height=0.17,
    )

    tbl = fig.add_axes([0.03, 0.10, 0.94, 0.515])
    tbl.set_facecolor(BG_CANVAS)
    tbl.set_xlim(0, 1)
    tbl.set_ylim(0, 1)
    tbl.axis("off")
    tbl.add_patch(
        patches.FancyBboxPatch(
            (0.003, 0.02), 0.994, 0.96,
            boxstyle="round,pad=0.008,rounding_size=0.025",
            facecolor=BG_CARD, edgecolor=BORDER_COLOR, linewidth=1.1,
        )
    )
    tbl.add_patch(
        patches.FancyBboxPatch(
            (0.012, 0.84), 0.976, 0.12,
            boxstyle="round,pad=0.0,rounding_size=0.018",
            facecolor="#1E293B", edgecolor="none",
        )
    )
    tbl.text(0.025, 0.90, "BILL #", color="#FFFFFF", fontsize=8.8, fontweight="bold", va="center")
    tbl.text(0.20, 0.90, "PARTY", color="#FFFFFF", fontsize=8.8, fontweight="bold", va="center")
    tbl.text(0.58, 0.90, "ITEMS", color="#FFFFFF", fontsize=8.8, fontweight="bold", va="center")
    tbl.text(0.97, 0.90, f"AMOUNT ({disp_sym})", color="#FFFFFF", fontsize=8.8, fontweight="bold", ha="right", va="center")

    shown_e = events[:5]
    rh = min(0.145, 0.76 / max(len(shown_e) + (1 if len(events) > 5 else 0), 1))
    for idx, ev in enumerate(shown_e):
        yb = 0.82 - (idx + 1) * rh
        tbl.add_patch(
            patches.Rectangle(
                (0.012, yb), 0.976, rh,
                facecolor="#F8FAFC" if idx % 2 else "#FFFFFF",
                edgecolor="#E2E8F0", linewidth=0.5,
            )
        )
        yc = yb + rh / 2
        prods = ev.get("products") or []
        p_lbl = ", ".join(
            f"{_trunc(p['item_name'], 14)} ×{float(p.get('quantity') or 0):g}" for p in prods[:2]
        ) or "—"
        if len(prods) > 2:
            p_lbl += f" +{len(prods) - 2}"
        tbl.text(0.025, yc, _trunc(ev.get("voucher_number") or "—", 14), color=C_BLUE, fontsize=8.8, fontweight="bold", va="center")
        tbl.text(0.20, yc, _trunc(ev.get("party") or "—", 30), color=TEXT_PRIMARY, fontsize=9, fontweight="bold", va="center")
        tbl.text(0.58, yc, _trunc(p_lbl, 24), color=TEXT_SECONDARY, fontsize=8.8, va="center")
        tbl.text(0.97, yc, format_inr(float(ev.get("amount") or 0), disp_sym), color=C_GREEN, fontsize=9.2, fontweight="bold", ha="right", va="center")

    if len(events) > 5:
        yb = 0.82 - 6 * rh
        tbl.text(0.025, yb + rh / 2, f"+ {len(events) - 5} more invoice(s) — reply 'todays billing pdf' for complete list", color=TEXT_MUTED, fontsize=8.8, style="italic", va="center")

    _draw_footer(fig, f"Live at {time_label}" if time_label else "Live Tally Sync")
    return _fig_to_png(fig, dpi=160)

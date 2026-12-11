"""Gemini Function Calling tool definitions and dispatcher for TallyAccountingEngine."""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Optional

from google.genai import types
from sqlalchemy.orm import Session

from backend.accounting.engine import TallyAccountingEngine
from shared.formatting import parse_tally_date

logger = logging.getLogger(__name__)


def _opt_date(raw: Optional[str]) -> Optional[date]:
    if not raw:
        return None
    return parse_tally_date(str(raw))


def build_gemini_tools() -> list[types.Tool]:
    """Declare deterministic financial reporting tools + strictly read-only SQL fallback."""
    s_str = types.Schema(type=types.Type.STRING)
    s_int = types.Schema(type=types.Type.INTEGER)

    declarations = [
        types.FunctionDeclaration(
            name="list_companies",
            description=(
                "List all synced Tally companies with their GSTIN, voucher counts, date ranges, "
                "last sync timestamps, and whether the office Tally Sync Agent is currently online or offline."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="get_multi_company_overview",
            description=(
                "Get a consolidated executive overview across ALL companies: FY Sales, FY Net Profit, "
                "Cash & Bank balances, Receivables, Payables, and last sync timestamps."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "as_of_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional YYYY-MM-DD date (defaults to today).",
                    ),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="get_cash_and_bank_balances",
            description=(
                "Get Cash-in-Hand, Bank Accounts, and Bank OD/OCC balances for a specific company "
                "or consolidated across ALL companies."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": types.Schema(
                        type=types.Type.STRING,
                        description="Company name (or leave empty / 'all' for all companies consolidated).",
                    ),
                    "as_of_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional YYYY-MM-DD date (defaults to today).",
                    ),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="get_profit_and_loss",
            description=(
                "Get Profit & Loss (Trading A/c + P&L A/c) including Sales, Purchases, Opening/Closing Stock, "
                "Gross Profit, Direct & Indirect Expenses, Indirect Incomes, and Net Profit/Loss."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": types.Schema(
                        type=types.Type.STRING,
                        description="Company name (supports partial/fuzzy matching).",
                    ),
                    "from_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional YYYY-MM-DD start date (defaults to Indian FY start April 1).",
                    ),
                    "to_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional YYYY-MM-DD end date (defaults to today).",
                    ),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_balance_sheet",
            description=(
                "Get Balance Sheet as of a date with Liabilities & Equity (Capital, Loans, Current Liabilities, "
                "Current Period Net Profit) and Assets (Fixed Assets, Investments, Current Assets, Closing Stock), "
                "plus double-entry balance check."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": types.Schema(
                        type=types.Type.STRING,
                        description="Company name (supports partial/fuzzy matching).",
                    ),
                    "as_of_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional YYYY-MM-DD date (defaults to today).",
                    ),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_trial_balance",
            description="Get group-wise Trial Balance (Debit and Credit totals) for a company and date range.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "from_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "to_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_ledger_statement",
            description=(
                "Get detailed Ledger statement for any party, bank, expense, or income ledger with opening balance, "
                "chronological vouchers, narration, running balance, and closing balance. Supports fuzzy ledger search."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "ledger_name": types.Schema(
                        type=types.Type.STRING,
                        description="Ledger/party name (supports partial/fuzzy match, e.g. 'Sharma', 'HDFC', 'Rent').",
                    ),
                    "from_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "to_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "limit": types.Schema(type=types.Type.INTEGER, description="Max recent transactions to return (default 30)."),
                },
                required=["company_name", "ledger_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_outstanding_bills",
            description=(
                "Get Receivables (Sundry Debtors) or Payables (Sundry Creditors) with bill-by-bill overdue ageing "
                "(Not Due, 0-30, 31-60, 61-90, 90+ days). Can filter by minimum overdue days or a specific party."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "report_type": types.Schema(
                        type=types.Type.STRING,
                        description="'receivables' (money customers owe us) or 'payables' (money we owe suppliers).",
                    ),
                    "as_of_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "min_overdue_days": types.Schema(
                        type=types.Type.INTEGER,
                        description="Filter bills overdue by at least this many days (e.g. 30, 60, 90). Default 0.",
                    ),
                    "party_name": types.Schema(
                        type=types.Type.STRING,
                        description="Optional specific customer/supplier name filter.",
                    ),
                },
                required=["company_name", "report_type"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_sales_purchase_summary",
            description=(
                "Summarize Sales or Purchases for a company grouped by 'month', 'party', or 'item' over a date range."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "mode": types.Schema(type=types.Type.STRING, description="'sales' or 'purchase'"),
                    "from_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "to_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "group_by": types.Schema(
                        type=types.Type.STRING,
                        description="'month', 'party', or 'item'. Defaults to 'month'.",
                    ),
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Optional max rows to return (e.g. 10 for top 10 customers/products; default 25).",
                    ),
                },
                required=["company_name", "mode"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_daybook",
            description=(
                "Get Daybook vouchers for a specific date or date range (defaults to the latest date with matching entries). "
                "To get 'last N receipts' or 'last N payments', pass voucher_type='Receipt' or 'Payment' with from_date=<FY start>, to_date=<today>, limit=N. "
                "Returns total entries, voucher types, AND for each voucher: affected ledger accounts (Dr/Cr), "
                "Account Groups, Financial Statement format ('Balance Sheet' vs 'Profit & Loss'), and product items. "
                "Use whenever asked 'how many entries made today and in which account/format'."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "from_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "to_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "voucher_type": types.Schema(type=types.Type.STRING, description="Optional voucher type filter (e.g. Sales, Purchase, Receipt, Payment, Contra, Journal)."),
                    "limit": types.Schema(type=types.Type.INTEGER, description="Optional max recent vouchers to return (default 50)."),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_daily_billing",
            description=(
                "Get daily Sales billing summary for a specific date or date range (defaults to the latest date with Sales bills). "
                "Returns exact bill count, total billing value, total products & quantities billed, aggregated product summary, "
                "and per-bill party + product names & quantities. Use whenever asked 'today's billing', 'how many bills today', "
                "or 'billing with product names'."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "from_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "to_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_stock_summary",
            description="Get Inventory / Stock Summary showing closing quantities, rates, and total valuation by group/item.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "item_name": types.Schema(type=types.Type.STRING, description="Optional item name filter."),
                    "group_name": types.Schema(type=types.Type.STRING, description="Optional stock group filter."),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_gst_summary",
            description="Get GST summary (Output GST, Input Tax Credit / ITC, and Net GST Payable) for a company and period.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "company_name": s_str,
                    "from_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    "to_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                },
                required=["company_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="generate_dashboard_chart",
            description=(
                "Generate a high-resolution PNG visual dashboard or chart to send directly to the user on Telegram. "
                "Use whenever the user asks for a dashboard, chart, graph, visual report, or 'chart dikhao / dashboard bhejo'. "
                "chart_type options: 'executive_dashboard' (full CEO KPIs + trends), 'sales_trend' (monthly sales vs purchases + top customers), "
                "'receivables_ageing' (debtors overdue ageing + top debtors), 'payables_ageing' (creditors ageing + top creditors), "
                "'cash_bank' (cash, bank & OD accounts visual), 'pnl_expenses' (P&L summary + top expenses)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "chart_type": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "One of: executive_dashboard, sales_trend, receivables_ageing, "
                            "payables_ageing, cash_bank, pnl_expenses"
                        ),
                    ),
                    "company_name": types.Schema(
                        type=types.Type.STRING,
                        description="Optional company name (omit or 'all' for consolidated/default).",
                    ),
                    "as_of_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional YYYY-MM-DD date (defaults to today).",
                    ),
                },
                required=["chart_type"],
            ),
        ),
        types.FunctionDeclaration(
            name="generate_pdf_report",
            description=(
                "Generate a complete multi-page printable PDF report (with ALL rows, no truncation) and attach it "
                "directly to the Telegram reply. Use whenever the user asks for a PDF ('in pdf', 'pdf bhejo', "
                "'export pdf') OR asks for a complete/full list that has too many rows for a single chat message "
                "(e.g. 'all 86 debtors', 'full ledger statement', 'all stock items', 'full daybook'). "
                "report_type options: 'daily_billing', 'receivables', 'payables', 'ledger', 'pnl', 'balance_sheet', 'trial_balance', "
                "'cash_bank', 'sales', 'purchase', 'daybook', 'stock', 'gst', 'overview'."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "report_type": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "One of: daily_billing, receivables, payables, ledger, pnl, balance_sheet, trial_balance, "
                            "cash_bank, sales, purchase, daybook, stock, gst, overview"
                        ),
                    ),
                    "company_name": types.Schema(
                        type=types.Type.STRING,
                        description="Optional company name (omit or 'all' for default/consolidated).",
                    ),
                    "ledger_name": types.Schema(
                        type=types.Type.STRING,
                        description="Required when report_type is 'ledger' (party/ledger name).",
                    ),
                    "from_date": types.Schema(type=types.Type.STRING, description="Optional YYYY-MM-DD start date."),
                    "to_date": types.Schema(type=types.Type.STRING, description="Optional YYYY-MM-DD end date."),
                    "as_of_date": types.Schema(type=types.Type.STRING, description="Optional YYYY-MM-DD as-of date."),
                    "voucher_type": types.Schema(type=types.Type.STRING, description="Optional voucher type filter for daybook."),
                    "min_overdue_days": types.Schema(type=types.Type.INTEGER, description="Optional minimum overdue days filter."),
                },
                required=["report_type"],
            ),
        ),
        types.FunctionDeclaration(
            name="run_safe_readonly_sql",
            description=(
                "Fallback tool ONLY when none of the specialized accounting tools can answer a custom analytical "
                "or cross-company query. Executes a strictly read-only SELECT query (PostgreSQL syntax; default max 50 rows, up to 500 when exporting full lists). "
                "Exact tables & columns: "
                "companies(id, name, is_active); "
                "ledgers(id, company_id, name, name_lower, primary_group, parent_group_name, opening_balance, is_revenue, is_debtor, is_creditor, is_cash, is_bank); "
                "vouchers(id, company_id, voucher_date, voucher_type, base_voucher_type, voucher_number, party_ledger_name, total_amount, narration, is_deleted, is_cancelled, is_optional, is_postdated) "
                "— ALWAYS filter vouchers with: is_deleted=false AND is_cancelled=false AND is_optional=false AND is_postdated=false AND base_voucher_type NOT IN ('Memo','Sales Order','Purchase Order','Delivery Note','Receipt Note','Reversing Journal'); "
                "voucher_ledger_entries(id, voucher_id, ledger_id, ledger_name, amount, debit_amount, credit_amount) [amount<0 is Dr, amount>0 is Cr]; "
                "voucher_inventory_entries(id, voucher_id, stock_item_name, quantity, unit, rate, amount); "
                "bill_allocations(id, voucher_id, ledger_id, bill_name, amount, voucher_date, due_date); "
                "stock_items(id, company_id, name, parent_name, base_unit, closing_qty, closing_value)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "sql_query": types.Schema(
                        type=types.Type.STRING,
                        description="Single read-only SELECT or WITH query without semicolons or comments.",
                    ),
                    "max_rows": types.Schema(
                        type=types.Type.INTEGER,
                        description="Optional row cap (default 50; set up to 500 for full PDF exports).",
                    ),
                },
                required=["sql_query"],
            ),
        ),
    ]

    return [types.Tool(function_declarations=declarations)]


def execute_tool(
    session: Session,
    tool_name: str,
    args: dict[str, Any],
    media_out: Optional[list[tuple[bytes, str]]] = None,
) -> dict[str, Any]:
    """Dispatch a Gemini function call to TallyAccountingEngine safely."""
    engine = TallyAccountingEngine(session)
    args = args or {}

    try:
        if tool_name == "generate_dashboard_chart":
            from backend.visuals.charts import generate_visual_by_type

            png_bytes, caption, summary = generate_visual_by_type(
                engine,
                chart_type=str(args.get("chart_type") or "executive_dashboard"),
                company_query=args.get("company_name"),
                as_of_date=_opt_date(args.get("as_of_date")),
            )
            if png_bytes is None:
                return summary
            if media_out is not None:
                media_out.append((png_bytes, caption))
            return {**summary, "image_attached": True}
        if tool_name == "generate_pdf_report":
            from backend.visuals.pdf_reports import generate_pdf_by_type

            pdf_bytes, filename, caption, summary = generate_pdf_by_type(
                engine,
                report_type=str(args.get("report_type") or "overview"),
                company_query=args.get("company_name"),
                ledger_query=args.get("ledger_name"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
                as_of_date=_opt_date(args.get("as_of_date")),
                voucher_type=args.get("voucher_type"),
                min_overdue_days=int(args.get("min_overdue_days") or 0),
            )
            if pdf_bytes is None:
                return summary
            if media_out is not None:
                media_out.append((pdf_bytes, filename))
            return {**summary, "pdf_attached": True, "filename": filename, "caption_hint": caption}
        if tool_name == "list_companies":
            return engine.list_companies()
        if tool_name == "get_multi_company_overview":
            return engine.get_multi_company_overview(as_of_date=_opt_date(args.get("as_of_date")))
        if tool_name == "get_cash_and_bank_balances":
            return engine.get_cash_and_bank_balances(
                company_query=args.get("company_name"),
                as_of_date=_opt_date(args.get("as_of_date")),
            )
        if tool_name == "get_profit_and_loss":
            return engine.get_profit_and_loss(
                company_query=args.get("company_name"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
            )
        if tool_name == "get_balance_sheet":
            return engine.get_balance_sheet(
                company_query=args.get("company_name"),
                as_of_date=_opt_date(args.get("as_of_date")),
            )
        if tool_name == "get_trial_balance":
            return engine.get_trial_balance(
                company_query=args.get("company_name"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
            )
        if tool_name == "get_ledger_statement":
            return engine.get_ledger_statement(
                company_query=args.get("company_name"),
                ledger_query=str(args.get("ledger_name", "")),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
                limit=int(args.get("limit") or 30),
            )
        if tool_name == "get_outstanding_bills":
            return engine.get_outstanding_bills(
                company_query=args.get("company_name"),
                report_type=str(args.get("report_type") or "receivables"),
                as_of_date=_opt_date(args.get("as_of_date")),
                min_overdue_days=int(args.get("min_overdue_days") or 0),
                party_query=args.get("party_name"),
            )
        if tool_name == "get_sales_purchase_summary":
            return engine.get_sales_purchase_summary(
                company_query=args.get("company_name"),
                mode=str(args.get("mode") or "sales"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
                group_by=str(args.get("group_by") or "month"),
                limit=int(args.get("limit") or 25),
            )
        if tool_name == "get_daybook":
            return engine.get_daybook(
                company_query=args.get("company_name"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
                voucher_type=args.get("voucher_type"),
                limit=int(args.get("limit") or 50),
            )
        if tool_name == "get_daily_billing":
            return engine.get_daily_billing(
                company_query=args.get("company_name"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
            )
        if tool_name == "get_stock_summary":
            return engine.get_stock_summary(
                company_query=args.get("company_name"),
                item_query=args.get("item_name"),
                group_query=args.get("group_name"),
            )
        if tool_name == "get_gst_summary":
            return engine.get_gst_summary(
                company_query=args.get("company_name"),
                from_date=_opt_date(args.get("from_date")),
                to_date=_opt_date(args.get("to_date")),
            )
        if tool_name == "run_safe_readonly_sql":
            raw_max = int(args.get("max_rows") or 50)
            capped_max = max(1, min(raw_max, 500))
            return engine.run_safe_readonly_sql(
                sql_query=str(args.get("sql_query", "")),
                max_rows=capped_max,
            )

        return {"error": f"Unknown tool '{tool_name}'."}
    except Exception as exc:
        logger.exception("Tool '%s' failed with args=%s", tool_name, args)
        return {"error": f"Tool execution error: {exc}"}


def serialize_tool_result(result: dict[str, Any], max_chars: int = 12000) -> str:
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > max_chars:
        return text[:max_chars] + "... [truncated for brevity]"
    return text

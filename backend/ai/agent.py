"""Fast Google Gemini Financial Analyst Agent with Auto-Contextual PNG Dashboards.

Optimizations for sub-5s mobile Telegram UX:
1. Fast `gemini-3.5-flash-lite` primary model with `thinking_budget=0` (no 20s thinking stall).
2. Pre-injects synced company names into the system prompt (eliminates wasted `list_companies` round).
3. Auto-attaches the matching PNG visual dashboard for EVERY data answer with ZERO extra LLM round!
4. Enforces concise (<750 char) replies so text + visual always fit in ONE single Telegram message.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from datetime import date
from typing import Any, Optional

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.fast_router import (
    try_fast_route,
    wants_full_list_request,
    wants_pdf_request,
)
from backend.ai.tools import build_gemini_tools, execute_tool
from backend.config import get_settings
from backend.db.schema import Company
from backend.visuals.charts import generate_visual_by_type
from backend.visuals.pdf_reports import (
    generate_pdf_by_type,
    make_pdf_filename,
    render_generic_text_pdf,
    render_table_pdf,
)
from shared.formatting import fy_label, get_indian_fy, parse_tally_date

logger = logging.getLogger(__name__)

PDF_MAGIC = b"%PDF-"
AUTO_PDF_TEXT_THRESHOLD = 950


def _get_company_context_line(session: Session) -> str:
    """1 fast query so Gemini immediately knows available companies without burning an extra tool round."""
    companies = list(
        session.execute(
            select(Company).where(Company.is_active.is_(True)).order_by(Company.name)
        ).scalars()
    )
    if not companies:
        return "Synced companies: NONE YET (0 companies in database)."
    parts = []
    for c in companies:
        ts = c.last_sync_at.strftime("%Y-%m-%d %H:%M UTC") if c.last_sync_at else "unknown"
        parts.append(f"'{c.name}' (last synced {ts})")
    return f"Synced companies ({len(companies)}): " + ", ".join(parts)


def _build_system_instruction(company_context: str, today: Optional[date] = None) -> str:
    today = today or date.today()
    fy_start, fy_end = get_indian_fy(today)
    return f"""You are a fast, accurate Indian Business Financial Assistant connected read-only to the owner's TallyPrime database.

Today's date (IST): {today.isoformat()}
Current Indian Financial Year: {fy_label(today)} ({fy_start.isoformat()} to {fy_end.isoformat()})
{company_context}

STRICT RULES:
1. ZERO HALLUCINATION: NEVER guess or invent any financial figure, balance, party name, or date. Always call the matching tool directly (do NOT call `list_companies` first since synced companies are already listed above!).
2. ONE SINGLE DIRECT CALL: Call the exact tool for the question in 1 step:
   - Daily billing ("today's billing", "how many bills today", "billing with product name"): call `get_daily_billing` and report exact bill count, total billing value, total products/units billed, and product name(s) per bill. If today has 0 bills, state that clearly.
   - Daily entries + account/format ("how many entries made today and in which account/format"): call `get_daybook` and report exact entry count, voucher types, and affected ledger accounts + whether each hits **Balance Sheet** or **Profit & Loss**.
   - Top customers / suppliers / products ("top 10 customers", "product wise sales", "top suppliers"): call `get_sales_purchase_summary(mode='sales'|'purchase', group_by='party'|'item', limit=10)` in 1 call!
   - Last N receipts / payments / vouchers ("last 5 receipts", "recent payments"): call `get_daybook(voucher_type='Receipt'|'Payment', from_date='{fy_start.isoformat()}', to_date='{today.isoformat()}', limit=10)` in 1 call!
   - Specific expense category ("salary paid this year", "rent expenses", "electricity"): call `get_profit_and_loss` (which includes top expenses) OR `get_ledger_statement(ledger_name=...)` OR a single `run_safe_readonly_sql` summing `ledgers` matching `name_lower LIKE '%salary%'`.
   - Monthly/date-range reports ("October sales", "November 2026 expenses", "cash received in December"): ALWAYS pass exact `from_date` and `to_date`!
3. VISUAL DASHBOARD & PDF REPORTS:
   - For normal concise answers, our system AUTOMATICALLY attaches the matching PNG visual dashboard — do NOT call `generate_dashboard_chart` unless the user asks for a specific chart type.
   - Whenever the user explicitly asks for a **PDF** ("in pdf", "pdf format", "pdf bhejo", "export pdf") OR asks for a **full/complete long list** (>10 parties/items/entries that won't fit in one chat message), call `generate_pdf_report` directly (or `run_safe_readonly_sql` with `max_rows=500` for custom filtered lists — our system automatically converts large SQL results to a multi-page PDF!).
4. ULTRA-CONCISE SINGLE-MESSAGE FORMAT (CRITICAL — MUST STAY UNDER 750 CHARACTERS):
   - Match the user's exact language: if they write in English, reply strictly in English; if they write in Hindi or Hinglish, reply in Hindi/Hinglish.
   - Answer ONLY what was asked in 3–6 crisp lines (so it fits neatly as a single Telegram photo or PDF caption).
   - NEVER paste 20–80 rows into chat text; give the headline total + top 3–5 highlights and attach the PDF for complete lists!
   - Use Indian Rupee formatting (₹12,45,670 / ₹12.46 Lakh / ₹1.25 Cr).
5. IF YOU CANNOT ANSWER:
   - If data is missing, no entries exist on that date, or a feature isn't supported (e.g. Payroll, e-Way Bill, or editing Tally), clearly state WHY in 1–2 plain sentences.
6. DATA FRESHNESS:
   - End with one short line: _Data as of: <last_sync_at>_"""


def _auto_render_visual_for_tools(
    session: Session,
    called_tools: list[tuple[str, dict[str, Any], dict[str, Any]]],
) -> Optional[tuple[bytes, str]]:
    """Render the exact matching PNG dashboard for the data tool Gemini just executed (0 extra LLM calls)."""
    if not called_tools:
        return None

    # Prefer the most specific successful accounting tool called (scan in reverse)
    for t_name, t_args, t_res in reversed(called_tools):
        if not isinstance(t_res, dict) or "error" in t_res:
            continue
        engine = TallyAccountingEngine(session)
        comp = t_args.get("company_name") or t_res.get("company_name")
        as_of = parse_tally_date(t_args.get("as_of_date")) if t_args.get("as_of_date") else None
        from_dt = parse_tally_date(t_args.get("from_date")) if t_args.get("from_date") else None
        to_dt = parse_tally_date(t_args.get("to_date")) if t_args.get("to_date") else None

        try:
            if t_name == "get_ledger_statement":
                ldg = t_res.get("ledger_name") or t_args.get("ledger_name")
                if ldg:
                    png, cap, _ = generate_visual_by_type(
                        engine, "ledger_statement", company_query=comp, ledger_query=ldg, from_date=from_dt, to_date=to_dt
                    )
                    if png:
                        return png, cap
            elif t_name == "get_outstanding_bills":
                rtype = str(t_args.get("report_type") or "receivables").lower()
                ct = "payables_ageing" if ("pay" in rtype or "cred" in rtype) else "receivables_ageing"
                png, cap, _ = generate_visual_by_type(engine, ct, company_query=comp, as_of_date=as_of)
                if png:
                    return png, cap
            elif t_name == "get_profit_and_loss":
                png, cap, _ = generate_visual_by_type(engine, "pnl_expenses", company_query=comp, as_of_date=to_dt)
                if png:
                    return png, cap
            elif t_name == "get_balance_sheet":
                png, cap, _ = generate_visual_by_type(engine, "balance_sheet", company_query=comp, as_of_date=as_of)
                if png:
                    return png, cap
            elif t_name == "get_cash_and_bank_balances":
                png, cap, _ = generate_visual_by_type(engine, "cash_bank", company_query=comp, as_of_date=as_of)
                if png:
                    return png, cap
            elif t_name == "get_sales_purchase_summary":
                png, cap, _ = generate_visual_by_type(engine, "sales_trend", company_query=comp, as_of_date=to_dt)
                if png:
                    return png, cap
            elif t_name in ("get_daybook", "get_daily_billing"):
                vtype = "Sales" if t_name == "get_daily_billing" else t_args.get("voucher_type")
                png, cap, _ = generate_visual_by_type(
                    engine,
                    "daybook",
                    company_query=comp,
                    from_date=from_dt,
                    to_date=to_dt,
                    voucher_type=vtype,
                )
                if png:
                    return png, cap
            elif t_name in (
                "get_multi_company_overview",
                "get_trial_balance",
                "get_stock_summary",
                "get_gst_summary",
                "run_safe_readonly_sql",
                "list_companies",
            ):
                png, cap, _ = generate_visual_by_type(engine, "executive_dashboard", company_query=comp, as_of_date=as_of)
                if png:
                    return png, cap
        except Exception:
            logger.exception("Auto visual rendering failed for tool=%s", t_name)
    return None


def _auto_render_pdf_for_tools(
    session: Session,
    called_tools: list[tuple[str, dict[str, Any], dict[str, Any]]],
    user_message: str,
    final_text: str,
) -> Optional[tuple[bytes, str, Optional[str]]]:
    """Generate a full multi-page PDF from executed tools or long AI text.

    Returns `(pdf_bytes, filename, optional_caption)` or `None`.
    """
    engine = TallyAccountingEngine(session)
    sync_ts = ""
    comp_name: Optional[str] = None

    for t_name, t_args, t_res in reversed(called_tools):
        if not isinstance(t_res, dict) or "error" in t_res:
            continue
        comp = t_args.get("company_name") or t_res.get("company_name")
        if comp and not comp_name:
            comp_name = str(comp)
        if t_res.get("last_sync_at") and not sync_ts:
            sync_ts = str(t_res["last_sync_at"])

        as_of = parse_tally_date(t_args.get("as_of_date")) if t_args.get("as_of_date") else None
        from_dt = parse_tally_date(t_args.get("from_date")) if t_args.get("from_date") else None
        to_dt = parse_tally_date(t_args.get("to_date")) if t_args.get("to_date") else None

        try:
            if t_name == "run_safe_readonly_sql" and t_res.get("rows") and t_res.get("columns"):
                title = (user_message or "Custom Tally Report").strip()[:75]
                pdf_bytes = render_table_pdf(
                    title=title,
                    columns=t_res["columns"],
                    rows=t_res["rows"],
                    subtitle=f"{comp_name or 'Tally Database'}  |  {t_res.get('row_count', len(t_res['rows']))} matching rows",
                    sync_ts=sync_ts or "Latest Sync",
                )
                fname = make_pdf_filename(comp_name, "Custom_Report")
                return pdf_bytes, fname, None

            report_map = {
                "get_profit_and_loss": "pnl",
                "get_balance_sheet": "balance_sheet",
                "get_trial_balance": "trial_balance",
                "get_cash_and_bank_balances": "cash_bank",
                "get_daybook": "daybook",
                "get_daily_billing": "daily_billing",
                "get_stock_summary": "stock",
                "get_gst_summary": "gst",
                "get_multi_company_overview": "overview",
            }
            if t_name == "get_outstanding_bills":
                rtype = str(t_args.get("report_type") or "receivables").lower()
                rt = "payables" if ("pay" in rtype or "cred" in rtype) else "receivables"
                pdf_b, fname, cap, _ = generate_pdf_by_type(
                    engine,
                    rt,
                    company_query=comp,
                    as_of_date=as_of,
                    min_overdue_days=int(t_args.get("min_overdue_days") or 0),
                    party_query=t_args.get("party_name"),
                )
                if pdf_b:
                    return pdf_b, fname, cap
            elif t_name == "get_ledger_statement":
                ldg = t_res.get("ledger_name") or t_args.get("ledger_name")
                if ldg:
                    pdf_b, fname, cap, _ = generate_pdf_by_type(
                        engine, "ledger", company_query=comp, ledger_query=ldg, from_date=from_dt, to_date=to_dt
                    )
                    if pdf_b:
                        return pdf_b, fname, cap
            elif t_name == "get_sales_purchase_summary":
                mode = str(t_args.get("mode") or "sales").lower()
                rt = "purchase" if mode.startswith("pur") else "sales"
                pdf_b, fname, cap, _ = generate_pdf_by_type(
                    engine, rt, company_query=comp, from_date=from_dt, to_date=to_dt
                )
                if pdf_b:
                    return pdf_b, fname, cap
            elif t_name in report_map:
                pdf_b, fname, cap, _ = generate_pdf_by_type(
                    engine,
                    report_map[t_name],
                    company_query=comp,
                    from_date=from_dt,
                    to_date=to_dt,
                    as_of_date=as_of,
                    voucher_type=t_args.get("voucher_type"),
                )
                if pdf_b:
                    return pdf_b, fname, cap
        except Exception:
            logger.exception("Auto PDF rendering failed for tool=%s", t_name)

    # Generic long-text PDF fallback (e.g., custom multi-paragraph analysis or comparison)
    if final_text and len(final_text.strip()) > 20:
        try:
            title = (user_message or "Tally AI Financial Report").strip()[:75]
            pdf_bytes = render_generic_text_pdf(
                title=title,
                body_text=final_text,
                subtitle=comp_name or "Tally AI Assistant Report",
                sync_ts=sync_ts or "Latest Sync",
            )
            fname = make_pdf_filename(comp_name, "AI_Report")
            return pdf_bytes, fname, None
        except Exception:
            logger.exception("Generic text PDF rendering failed")
    return None


def _condense_caption_for_pdf(text: str, max_len: int = 760) -> str:
    """Keep Telegram PDF caption crisp and well inside Telegram's 1024-char caption limit."""
    s = (text or "").strip()
    if len(s) <= max_len:
        return s
    cut = s.rfind("\n", 0, max_len - 70)
    if cut <= 0:
        cut = max_len - 70
    return s[:cut].rstrip() + "\n\n_Full details exceed message limits — complete report attached as PDF._"


class TallyAIAgent:
    """Fast multi-turn Gemini tool-calling agent with automatic PNG visual dashboards."""

    def __init__(self, max_history_turns: int = 4, max_tool_rounds: int = 5):
        self.settings = get_settings()
        self.max_history_turns = max_history_turns
        self.max_tool_rounds = max_tool_rounds
        self._tools = build_gemini_tools()
        self._histories: dict[str, deque[types.Content]] = defaultdict(
            lambda: deque(maxlen=max_history_turns * 2)
        )
        self._client: Optional[genai.Client] = None
        if self.settings.gemini_api_key and self.settings.gemini_api_key != "your-gemini-api-key-here":
            self._client = genai.Client(api_key=self.settings.gemini_api_key)

    @property
    def is_configured(self) -> bool:
        return self._client is not None

    def clear_history(self, session_key: str) -> None:
        self._histories.pop(session_key, None)

    def _call_gemini_with_fallback(
        self,
        contents: list[types.Content],
        system_instruction: str,
        allow_tools: bool = True,
    ) -> types.GenerateContentResponse:
        assert self._client is not None
        candidates = [
            self.settings.gemini_model,
            self.settings.gemini_fallback_model,
            "gemini-3.5-flash-lite",
            "gemini-3.6-flash",
            "gemini-3.8-flash",
            "gemini-4-hydrogen",
        ]
        models_to_try: list[str] = []
        for m in candidates:
            if m and m not in models_to_try:
                models_to_try.append(m)

        tool_list = self._tools if allow_tools else None
        # Disable slow thinking tokens where supported; always fall back cleanly to plain_config on any 400
        fast_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=tool_list,
            temperature=0.0,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
        )
        plain_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=tool_list,
            temperature=0.0,
        )

        errors_by_model: list[str] = []
        for model_name in models_to_try:
            for cfg in (fast_config, plain_config):
                try:
                    return self._client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=cfg,
                    )
                except genai_errors.APIError as exc:
                    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                    # If fast_config returned 400 (e.g. thinking_budget unsupported), ALWAYS retry plain_config
                    if cfg is fast_config and status_code == 400:
                        logger.info("Gemini '%s' rejected thinking_budget=0 (400); retrying standard config...", model_name)
                        continue
                    short_msg = str(exc).split("\n")[0][:120]
                    errors_by_model.append(f"{model_name}: {status_code} ({short_msg})")
                    if status_code in (429, 503):
                        logger.warning("Gemini '%s' rate-limited (%s); trying next model...", model_name, status_code)
                        time.sleep(0.3)
                        break
                    logger.warning("Gemini '%s' error (%s): %s", model_name, status_code, exc)
                    break
                except Exception as exc:
                    errors_by_model.append(f"{model_name}: {exc}")
                    logger.warning("Unexpected Gemini error on '%s': %s", model_name, exc)
                    break

        summary = "; ".join(errors_by_model) if errors_by_model else "Unknown error"
        raise RuntimeError(f"All free-tier Gemini models hit quota or errored [{summary}]")

    def ask(self, session: Session, user_message: str, session_key: str = "default") -> str:
        """Process a natural-language question and return text only."""
        text, _media = self.ask_with_media(session, user_message, session_key=session_key)
        return text

    def ask_with_media(
        self, session: Session, user_message: str, session_key: str = "default"
    ) -> tuple[str, list[tuple[bytes, str]]]:
        """Process a natural-language question and return (text, [matching PNG visual])."""
        # Layer 1: Zero-AI Instant Router (~1-2s, 0 Gemini quota spent, full PNG visual attached!)
        fast_res = try_fast_route(session, user_message)
        if fast_res is not None:
            logger.info("Answered via Zero-AI Fast Router in 0 LLM calls: %r", user_message)
            text_out, media_out = fast_res
            self._histories[session_key].append(
                types.Content(role="user", parts=[types.Part.from_text(text=user_message)])
            )
            self._histories[session_key].append(
                types.Content(role="model", parts=[types.Part.from_text(text=text_out)])
            )
            return text_out, media_out

        # Layer 2: Gemini AI for complex / custom analytical queries
        media_out = []
        called_tools: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

        if not self.is_configured:
            return (
                "Gemini API key is not configured yet.\n\n"
                "Tip: Instant commands like /dashboard, /overview, /cash, /pnl, and /bs "
                "work immediately without an AI key!",
                media_out,
            )

        company_context = _get_company_context_line(session)
        today_ist = TallyAccountingEngine(session).today_local()
        system_instruction = _build_system_instruction(company_context, today=today_ist)

        history = list(self._histories[session_key])
        user_content = types.Content(
            role="user", parts=[types.Part.from_text(text=user_message)]
        )
        working_contents = history + [user_content]

        user_wants_pdf = wants_pdf_request(user_message)
        user_wants_full = wants_full_list_request(user_message)

        final_text = ""
        for _round in range(self.max_tool_rounds):
            response = self._call_gemini_with_fallback(working_contents, system_instruction)

            function_calls = response.function_calls or []
            if not function_calls:
                final_text = (response.text or "").strip()
                break

            if response.candidates and response.candidates[0].content:
                working_contents.append(response.candidates[0].content)

            tool_response_parts: list[types.Part] = []
            for fc in function_calls:
                t_name = fc.name
                t_args = dict(fc.args) if fc.args else {}
                # When exporting PDF / full list via custom SQL, allow up to 500 rows cleanly
                if t_name == "run_safe_readonly_sql" and (user_wants_pdf or user_wants_full) and "max_rows" not in t_args:
                    t_args["max_rows"] = 500
                logger.info("AI calling tool: %s(%s)", t_name, t_args)
                result = execute_tool(session, t_name, t_args, media_out=media_out)
                called_tools.append((t_name, t_args, result))
                tool_response_parts.append(
                    types.Part.from_function_response(
                        name=t_name,
                        response={"result": result},
                    )
                )

            working_contents.append(types.Content(role="user", parts=tool_response_parts))
        else:
            # Never discard fetched tool data: force one final answer-only synthesis turn (no tools)
            try:
                synth_resp = self._call_gemini_with_fallback(
                    working_contents, system_instruction, allow_tools=False
                )
                final_text = (synth_resp.text or "").strip()
            except Exception:
                logger.warning("Final synthesis turn failed after %d tool rounds", self.max_tool_rounds)
                final_text = ""
            if not final_text:
                final_text = (
                    "I fetched your accounting data, please ask a more specific question "
                    "(e.g. a single report or party name)."
                )

        has_pdf = any(b.startswith(PDF_MAGIC) for b, _ in media_out)
        sql_overflow = any(
            tn == "run_safe_readonly_sql"
            and isinstance(tr, dict)
            and int(tr.get("row_count") or 0) > 10
            for tn, _, tr in called_tools
        )
        text_overflow = len(final_text) > AUTO_PDF_TEXT_THRESHOLD

        # Auto-upgrade to complete multi-page PDF when:
        # 1) User explicitly requested PDF, OR
        # 2) Response text exceeds Telegram's single-message caption limit, OR
        # 3) User asked for a full list and SQL returned >10 rows.
        if not has_pdf and (user_wants_pdf or text_overflow or (user_wants_full and sql_overflow)):
            pdf_auto = _auto_render_pdf_for_tools(session, called_tools, user_message, final_text)
            if pdf_auto is not None:
                pdf_bytes, pdf_fname, pdf_cap = pdf_auto
                media_out = [(pdf_bytes, pdf_fname)]
                has_pdf = True
                if not final_text and pdf_cap:
                    final_text = pdf_cap
                elif len(final_text) > AUTO_PDF_TEXT_THRESHOLD:
                    final_text = _condense_caption_for_pdf(final_text)

        # Auto-attach ONE contextual PNG dashboard whenever data was fetched and no PDF/image yet (0 extra LLM calls!)
        if not media_out and called_tools:
            auto_visual = _auto_render_visual_for_tools(session, called_tools)
            if auto_visual is not None:
                media_out.append(auto_visual)

        if not final_text:
            final_text = media_out[0][1] if media_out else "I couldn't fetch data for that question. Please try rephrasing."

        # Keep only the single best media attachment (prefer PDF if present) so bot ALWAYS replies in 1 clean message
        if len(media_out) > 1:
            pdfs = [m for m in media_out if m[0].startswith(PDF_MAGIC)]
            media_out = [pdfs[-1]] if pdfs else [media_out[-1]]

        self._histories[session_key].append(user_content)
        self._histories[session_key].append(
            types.Content(role="model", parts=[types.Part.from_text(text=final_text)])
        )
        return final_text, media_out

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
from backend.ai.fast_router import try_fast_route
from backend.ai.tools import build_gemini_tools, execute_tool
from backend.config import get_settings
from backend.db.schema import Company
from backend.visuals.charts import generate_visual_by_type
from shared.formatting import fy_label, get_indian_fy, parse_tally_date

logger = logging.getLogger(__name__)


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


def _build_system_instruction(company_context: str) -> str:
    today = date.today()
    fy_start, fy_end = get_indian_fy(today)
    return f"""You are a fast, accurate Indian Business Financial Assistant connected read-only to the owner's TallyPrime database.

Today's date: {today.isoformat()}
Current Indian Financial Year: {fy_label(today)} ({fy_start.isoformat()} to {fy_end.isoformat()})
{company_context}

STRICT RULES:
1. ZERO HALLUCINATION: NEVER guess or invent any financial figure, balance, party name, or date. Always call the matching tool directly (do NOT call `list_companies` first since synced companies are already listed above!).
2. ONE SINGLE DIRECT CALL: Call the exact tool for the question in 1 step (e.g., `get_outstanding_bills`, `get_ledger_statement`, `get_cash_and_bank_balances`, `get_profit_and_loss`, `get_balance_sheet`, `get_sales_purchase_summary`, `get_daybook`, `get_stock_summary`, `get_gst_summary`).
3. VISUAL DASHBOARD IS AUTO-ATTACHED: Our system AUTOMATICALLY attaches the matching PNG visual dashboard image to every data answer — you do NOT need to call `generate_dashboard_chart` separately unless the user explicitly asks for a different chart type!
4. ULTRA-CONCISE SINGLE-MESSAGE FORMAT (CRITICAL — MUST STAY UNDER 750 CHARACTERS):
   - Reply in the same language the user writes in (simple English, Hindi, or Hinglish).
   - Answer ONLY what was asked in 3–6 crisp lines (so it fits neatly as a single Telegram photo caption).
   - NEVER list 20–30 rows; give the headline total + top 3–5 items only (the attached visual shows the full chart!).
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
            elif t_name == "get_daybook":
                png, cap, _ = generate_visual_by_type(
                    engine,
                    "daybook",
                    company_query=comp,
                    from_date=from_dt,
                    to_date=to_dt,
                    voucher_type=t_args.get("voucher_type"),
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


class TallyAIAgent:
    """Fast multi-turn Gemini tool-calling agent with automatic PNG visual dashboards."""

    def __init__(self, max_history_turns: int = 4, max_tool_rounds: int = 3):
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

        # Disable slow thinking tokens where supported; always fall back cleanly to plain_config on any 400
        fast_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=self._tools,
            temperature=0.0,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
        )
        plain_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=self._tools,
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
        system_instruction = _build_system_instruction(company_context)

        history = list(self._histories[session_key])
        user_content = types.Content(
            role="user", parts=[types.Part.from_text(text=user_message)]
        )
        working_contents = history + [user_content]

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
            final_text = (
                "I fetched your accounting data, please ask a more specific question "
                "(e.g. a single report or party name)."
            )

        # Auto-attach ONE contextual PNG dashboard whenever data was fetched (0 extra LLM calls!)
        if not media_out and called_tools:
            auto_visual = _auto_render_visual_for_tools(session, called_tools)
            if auto_visual is not None:
                media_out.append(auto_visual)

        if not final_text:
            final_text = media_out[0][1] if media_out else "I couldn't fetch data for that question. Please try rephrasing."

        # Keep only the single best visual so the bot ALWAYS responds in 1 clean message
        if len(media_out) > 1:
            media_out = [media_out[-1]]

        self._histories[session_key].append(user_content)
        self._histories[session_key].append(
            types.Content(role="model", parts=[types.Part.from_text(text=final_text)])
        )
        return final_text, media_out

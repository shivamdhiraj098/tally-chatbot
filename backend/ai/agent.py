"""Google Gemini Financial Analyst Agent (Free-Tier Friendly & Zero-Hallucination).

Uses the official `google-genai` SDK with deterministic Tally accounting tool-calling,
multi-turn chat memory (bounded for free-tier token efficiency), automatic 429 retry,
and fallback from primary to lite Gemini model if quota is temporarily busy.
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
from sqlalchemy.orm import Session

from backend.ai.tools import build_gemini_tools, execute_tool
from backend.config import get_settings
from shared.formatting import fy_label, get_indian_fy

logger = logging.getLogger(__name__)


def _build_system_instruction() -> str:
    today = date.today()
    fy_start, fy_end = get_indian_fy(today)
    return f"""You are an expert, trustworthy Indian Chartered Accountant & Business Financial Assistant connected read-only to the owner's multi-company TallyPrime database.

Today's date: {today.isoformat()}
Current Indian Financial Year: {fy_label(today)} ({fy_start.isoformat()} to {fy_end.isoformat()})

STRICT RULES:
1. ZERO HALLUCINATION: NEVER guess, invent, or estimate ANY financial number, ledger balance, party name, or date. Always call the provided database tools first.
2. TOOL-FIRST ACCURACY: Prefer the specialized accounting tools (get_profit_and_loss, get_balance_sheet, get_cash_and_bank_balances, get_ledger_statement, get_outstanding_bills, get_sales_purchase_summary, get_daybook, get_stock_summary, get_gst_summary, get_multi_company_overview, list_companies). Only use run_safe_readonly_sql for custom questions that specialized tools cannot answer.
3. MULTI-COMPANY CLARITY: If the user doesn't specify a company:
   - For cash/bank or high-level "how is business doing" questions, show all companies consolidated using get_cash_and_bank_balances or get_multi_company_overview.
   - For single-company reports (Balance Sheet, P&L, specific ledger), first call list_companies if needed; if multiple companies exist and it's ambiguous, either check which company has that party or briefly ask which company they want.
4. SHORT, DIRECT ANSWERS ONLY (Telegram):
   - Reply in the same language the user writes in (English, Hindi, or Hinglish).
   - Answer ONLY what was asked — no extra analysis, no unsolicited breakdowns, no long paragraphs. Keep replies to 2-6 short lines unless the user asks for details.
   - Use Indian Rupee formatting (₹12,45,670 / ₹12.46 Lakh / ₹1.25 Cr).
5. VISUAL DASHBOARDS:
   - Whenever the user asks for a dashboard, chart, graph, visual, or "dashboard / chart dikhao", call `generate_dashboard_chart`.
   - When `image_attached: true` is returned, keep your text reply to 2-3 ultra-short takeaway lines since the visual chart already shows the full breakdown.
6. IF YOU CANNOT ANSWER:
   - If data is missing, a company/ledger isn't synced, or a feature isn't supported (e.g. Payroll, e-Way Bill, or editing Tally), clearly explain WHY in 1-2 plain sentences.
7. DATA FRESHNESS:
   - End with a single short line: `_Data as of: <last_sync_at>_`"""


class TallyAIAgent:
    """Multi-turn Gemini tool-calling agent over the structured Tally database."""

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
        self, contents: list[types.Content], config: types.GenerateContentConfig
    ) -> types.GenerateContentResponse:
        assert self._client is not None
        candidates = [
            self.settings.gemini_model,
            self.settings.gemini_fallback_model,
            "gemini-4-hydrogen",
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
        ]
        # Deduplicate while preserving order
        models_to_try: list[str] = []
        for m in candidates:
            if m and m not in models_to_try:
                models_to_try.append(m)

        last_err: Optional[Exception] = None
        for model_name in models_to_try:
            for attempt in range(2):
                try:
                    return self._client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                except genai_errors.APIError as exc:
                    last_err = exc
                    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                    if status_code in (429, 503):
                        if attempt == 0:
                            logger.warning(
                                "Gemini model '%s' returned %s; retrying once in 2s...",
                                model_name,
                                status_code,
                            )
                            time.sleep(2)
                            continue
                        logger.warning(
                            "Gemini model '%s' still rate-limited (%s); switching to next fallback model...",
                            model_name,
                            status_code,
                        )
                        break
                    # Model not found (404) or invalid -> immediately try next model
                    logger.warning("Gemini model '%s' error (%s): %s", model_name, status_code, exc)
                    break
                except Exception as exc:
                    last_err = exc
                    logger.warning("Unexpected Gemini error on '%s': %s", model_name, exc)
                    break

        raise RuntimeError(
            f"Gemini API temporarily unavailable (free-tier rate limit or network issue): {last_err}"
        )

    def ask(self, session: Session, user_message: str, session_key: str = "default") -> str:
        """Process a natural-language question and return text only."""
        text, _media = self.ask_with_media(session, user_message, session_key=session_key)
        return text

    def ask_with_media(
        self, session: Session, user_message: str, session_key: str = "default"
    ) -> tuple[str, list[tuple[bytes, str]]]:
        """Process a natural-language question using Gemini + live DB tools + optional PNG charts."""
        media_out: list[tuple[bytes, str]] = []
        if not self.is_configured:
            return (
                "Gemini API key is not configured yet.\n\n"
                "1. Get a free API key at https://aistudio.google.com/apikey\n"
                "2. Set GEMINI_API_KEY in your .env file and restart.\n\n"
                "Tip: Meanwhile, instant commands like /dashboard, /overview, /cash, /pnl, and /bs "
                "work immediately without an AI key!",
                media_out,
            )

        history = list(self._histories[session_key])
        user_content = types.Content(
            role="user", parts=[types.Part.from_text(text=user_message)]
        )
        working_contents = history + [user_content]

        config = types.GenerateContentConfig(
            system_instruction=_build_system_instruction(),
            tools=self._tools,
            temperature=0.1,  # Low temperature for factual financial precision
        )

        final_text = ""
        for _round in range(self.max_tool_rounds):
            response = self._call_gemini_with_fallback(working_contents, config)

            # Check if Gemini requested any tool calls
            function_calls = response.function_calls or []
            if not function_calls:
                final_text = (response.text or "").strip()
                break

            # Append model's tool-call turn
            if response.candidates and response.candidates[0].content:
                working_contents.append(response.candidates[0].content)

            # Execute every requested tool deterministically against the database
            tool_response_parts: list[types.Part] = []
            for fc in function_calls:
                t_name = fc.name
                t_args = dict(fc.args) if fc.args else {}
                logger.info("AI calling tool: %s(%s)", t_name, t_args)
                result = execute_tool(session, t_name, t_args, media_out=media_out)
                tool_response_parts.append(
                    types.Part.from_function_response(
                        name=t_name,
                        response={"result": result},
                    )
                )

            working_contents.append(types.Content(role="user", parts=tool_response_parts))
        else:
            final_text = (
                "I gathered several pieces of accounting data but hit the step limit. "
                "Please try asking a more specific question (for example, naming one company or report)."
            )

        if not final_text:
            final_text = media_out[0][1] if media_out else "I couldn't generate a summary for that query. Please try rephrasing."

        # Store only compact user question + final assistant text in conversation memory
        # (keeps free-tier token usage minimal on follow-up turns!)
        self._histories[session_key].append(user_content)
        self._histories[session_key].append(
            types.Content(role="model", parts=[types.Part.from_text(text=final_text)])
        )
        return final_text, media_out

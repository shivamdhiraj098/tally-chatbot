"""Owners/Admins Telegram Chatbot for 24/7 Multi-Company Tally Access Across India.

Features:
- Strict numeric Telegram User ID whitelist (ALLOWED_TELEGRAM_IDS + DB authorized_users).
- `/myid` utility (returns only caller's Telegram User ID for effortless onboarding).
- Instant zero-AI-quota slash commands: /overview, /companies, /status, /cash, /pnl, /bs, /clear.
- Natural-language Q&A via Google Gemini AI Financial Analyst (plain English + ₹ Lakhs/Crores).
- Works 24/7 even when office PCs and TallyPrime are powered off.
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import re
from typing import Optional

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.agent import TallyAIAgent
from backend.config import get_settings
from backend.db.engine import get_db_session, init_db
from backend.db.repository import TallyRepository
from backend.visuals.charts import generate_visual_by_type

logger = logging.getLogger("tally_telegram_bot")

MAX_TG_MESSAGE_LEN = 4000
MAX_TG_CAPTION_LEN = 1000


def markdown_to_telegram_html(text: str) -> str:
    """Convert common LLM Markdown (**bold**, _italic_, `code`) into clean Telegram HTML."""
    escaped = html.escape(text or "")
    # Inline code first
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    # Bold: **text** or __text__
    escaped = re.sub(r"\*\*([^\*\n]+)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"__([^_\n]+)__", r"<b>\1</b>", escaped)
    # Italic: _text_ (word boundaries so snake_case isn't broken) and *text*
    escaped = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"<i>\1</i>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^\*\n]+)\*(?!\*)", r"<i>\1</i>", escaped)
    return escaped


def trim_for_caption(text: str, max_len: int = MAX_TG_CAPTION_LEN) -> str:
    """Trim plain text cleanly along line breaks to fit in ONE Telegram photo caption."""
    s = (text or "").strip()
    if len(s) <= max_len:
        return s
    cut = s.rfind("\n", 0, max_len - 20)
    if cut <= 0:
        cut = max_len - 20
    return s[:cut].rstrip() + "\n…"


def split_telegram_message(text: str, max_len: int = MAX_TG_MESSAGE_LEN) -> list[str]:
    """Safely split long responses along line breaks to stay under Telegram's 4096-char limit."""
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        cut = remaining.rfind("\n", 0, max_len)
        if cut <= 0:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class TallyTelegramBot:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.ai_agent = TallyAIAgent()

    def _is_authorized(self, user_id: Optional[int]) -> bool:
        if user_id is None:
            return False
        with get_db_session() as session:
            repo = TallyRepository(session)
            return repo.is_user_authorized(user_id, self.settings.allowed_telegram_id_set)

    async def _guard(self, update: Update) -> bool:
        user = update.effective_user
        uid = user.id if user else None
        if self._is_authorized(uid):
            return True
        logger.warning(
            "Blocked unauthorized Telegram access attempt from user_id=%s username=%s",
            uid,
            user.username if user else None,
        )
        if update.effective_message:
            await update.effective_message.reply_text(
                f"Access denied.\n"
                f"Your Telegram User ID ({uid}) is not on the authorized Owners/Admins whitelist.\n\n"
                f"If you are an owner, add {uid} to ALLOWED_TELEGRAM_IDS in .env or ask an existing owner to run:\n"
                f"/adduser {uid}"
            )
        return False

    async def _send(self, update: Update, text: str) -> None:
        if not update.effective_message:
            return
        for chunk in split_telegram_message(text):
            await update.effective_message.reply_text(chunk)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    async def cmd_myid(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        uid = user.id if user else "Unknown"
        await self._send(
            update,
            f"Your Telegram User ID is: {uid}\n\n"
            f"Add this number to ALLOWED_TELEGRAM_IDS in your .env file to grant owner access.",
        )

    async def cmd_start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        msg = (
            "Welcome to your Multi-Company Tally AI Assistant!\n\n"
            "Ask me anything in plain English about any of your companies — 24/7, even when office Tally is turned off.\n\n"
            "Example questions:\n"
            "• How much total cash & bank balance do we have across all companies?\n"
            "• What is Bharat Steel's Profit & Loss this year?\n"
            "• Show Balance Sheet of Shree Ganesh Agro\n"
            "• Who owes Bharat Steel money overdue by more than 30 days?\n"
            "• Show Sharma Infrastructure's ledger statement\n"
            "• Compare monthly sales of Bharat Steel\n"
            "• What is our GST summary for Bharat Steel?\n\n"
            "Visual Dashboards (Instant PNG Images):\n"
            "/dashboard [company] — Full CEO visual dashboard\n"
            "/saleschart [company] — Monthly Sales vs Purchases & top customers\n"
            "/ageing [company] — Overdue Receivables ageing & top debtors\n"
            "/cashchart [company] — Cash, Bank & OD accounts visual\n"
            "/pnlchart [company] — Profit & Loss & top expenses chart\n\n"
            "Instant Quick Commands (zero AI wait):\n"
            "/overview — Consolidated CEO snapshot (all companies)\n"
            "/companies — Synced companies & last sync times\n"
            "/status — Office Tally online/offline status\n"
            "/cash [company] — Cash & Bank balances\n"
            "/pnl <company> — Profit & Loss summary\n"
            "/bs <company> — Balance Sheet summary\n"
            "/adduser <id> [name] — Whitelist another owner/admin\n"
            "/clear — Reset chat memory"
        )
        await self._send(update, msg)

    async def cmd_companies(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        with get_db_session() as session:
            data = TallyAccountingEngine(session).list_companies()

        if not data["companies"]:
            await self._send(update, "No Tally companies have been synced yet.")
            return

        lines = [f"Synced Tally Companies ({data['company_count']}):\n"]
        for idx, c in enumerate(data["companies"], start=1):
            lines.append(
                f"{idx}. {c['name']}\n"
                f"   • Vouchers: {c['voucher_count']} | Ledgers: {c['ledger_count']} | Stock Items: {c['stock_item_count']}\n"
                f"   • Data range: {c['earliest_voucher_date'] or 'N/A'} to {c['latest_voucher_date'] or 'N/A'}\n"
                f"   • Last synced: {c['last_sync_at'] or 'Never'}"
            )
        await self._send(update, "\n".join(lines))

    async def cmd_status(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        with get_db_session() as session:
            data = TallyAccountingEngine(session).list_companies()

        lines = ["Tally Sync System Status:\n"]
        agents = data.get("sync_agents", [])
        if not agents:
            lines.append("• Office Sync Agent: No heartbeat recorded yet.")
        else:
            for a in agents:
                state_str = "ONLINE (Live Sync Active)" if a["tally_online"] else "OFFLINE (Serving Last Saved Snapshot)"
                lines.append(
                    f"• Agent '{a['agent_id']}' ({a['hostname']})\n"
                    f"  TallyPrime: {state_str}\n"
                    f"  Agent last seen: {a['last_seen_at']}\n"
                    f"  Tally last online: {a['last_tally_online_at'] or 'Never'}"
                )
        lines.append("")
        for c in data["companies"]:
            lines.append(f"• {c['name']} — synced {c['last_sync_at']} ({c['voucher_count']} vouchers)")
        await self._send(update, "\n".join(lines))

    async def cmd_overview(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        with get_db_session() as session:
            ov = TallyAccountingEngine(session).get_multi_company_overview()
        if "error" in ov:
            await self._send(update, ov["error"])
            return

        tot = ov["consolidated_totals"]
        lines = [
            f"Multi-Company Executive Overview ({ov['financial_year']} as of {ov['as_of_date']})\n",
            "CONSOLIDATED TOTALS:",
            f"• Total FY Sales: {tot['total_fy_sales']}",
            f"• Total FY Net Profit: {tot['total_fy_net_profit']}",
            f"• Total Cash & Bank: {tot['total_cash_and_bank']}",
            f"• Total Receivables: {tot['total_receivables']}",
            f"• Total Payables: {tot['total_payables']}\n",
            "BY COMPANY:",
        ]
        for c in ov["companies"]:
            lines.append(
                f"\n{c['company_name']}\n"
                f"  Sales: {c['fy_sales']} | Net Profit: {c['fy_net_profit']}\n"
                f"  Cash/Bank: {c['cash_and_bank']} | Recv: {c['receivables']} | Pay: {c['payables']}\n"
                f"  Synced: {c['last_sync_at']}"
            )
        await self._send(update, "\n".join(lines))

    async def cmd_cash(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        query = " ".join(context.args).strip() if context.args else None
        with get_db_session() as session:
            res = TallyAccountingEngine(session).get_cash_and_bank_balances(query)
        if "error" in res:
            await self._send(update, res["error"])
            return

        cons = res["consolidated"]
        lines = [
            f"Cash & Bank Balances (as of {res['as_of_date']})\n",
            f"Total Cash: {cons['total_cash_formatted']}",
            f"Total Bank: {cons['total_bank_formatted']}",
            f"Total Bank OD/OCC: {cons['total_od_formatted']}",
            f"Net Liquid Funds: {cons['net_liquid_formatted']} ({cons['net_liquid_short']})\n",
        ]
        for c in res["companies"]:
            lines.append(f"--- {c['company_name']} ---")
            for acc in c["cash_accounts"] + c["bank_accounts"] + c["od_accounts"]:
                lines.append(f"• {acc['ledger_name']}: {acc['formatted']} ({acc['dr_cr']})")
            lines.append(f"  Synced: {c['last_sync_at']}\n")
        await self._send(update, "\n".join(lines))

    async def cmd_pnl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        query = " ".join(context.args).strip() if context.args else None
        with get_db_session() as session:
            res = TallyAccountingEngine(session).get_profit_and_loss(query)
        if "error" in res:
            await self._send(update, res["error"] + "\nUsage: /pnl <company name>")
            return

        tr = res["trading_account"]
        pl = res["profit_and_loss"]
        msg = (
            f"Profit & Loss — {res['company_name']}\n"
            f"Period: {res['period']} ({res['financial_year']})\n\n"
            f"Trading Account:\n"
            f"• Sales: {tr['sales_formatted']}\n"
            f"• Opening Stock: {tr['opening_stock_formatted']}\n"
            f"• Purchases: {tr['purchases_formatted']}\n"
            f"• Direct Expenses: {tr['direct_expenses_formatted']}\n"
            f"• Closing Stock: {tr['closing_stock_formatted']}\n"
            f"• Gross Profit: {tr['gross_profit_formatted']} ({tr['gross_margin_pct']}%)\n\n"
            f"Profit & Loss:\n"
            f"• Indirect Incomes: {pl['indirect_incomes_formatted']}\n"
            f"• Indirect Expenses: {pl['indirect_expenses_formatted']}\n"
            f"• {pl['status']}: {pl['net_profit_formatted']} ({pl['net_profit_short']}, {pl['net_margin_pct']}%)\n\n"
            f"Data synced: {res['last_sync_at']}"
        )
        await self._send(update, msg)

    async def cmd_bs(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        query = " ".join(context.args).strip() if context.args else None
        with get_db_session() as session:
            res = TallyAccountingEngine(session).get_balance_sheet(query)
        if "error" in res:
            await self._send(update, res["error"] + "\nUsage: /bs <company name>")
            return

        lines = [
            f"Balance Sheet — {res['company_name']}",
            f"As of: {res['as_of_date']} ({res['financial_year']})\n",
            f"LIABILITIES & EQUITY ({res['liabilities_and_equity']['total_formatted']}):",
        ]
        for sec in res["liabilities_and_equity"]["sections"]:
            lines.append(f"• {sec['head']}: {sec['formatted']}")
        lines.append(f"\nASSETS ({res['assets']['total_formatted']}):")
        for sec in res["assets"]["sections"]:
            lines.append(f"• {sec['head']}: {sec['formatted']}")

        bc = res["balance_check"]
        tally_ok = "Tallied (₹0.00 diff)" if bc["is_tallied"] else f"Diff: ₹{bc['difference']}"
        lines.append(f"\nCheck: {tally_ok}\nData synced: {res['last_sync_at']}")
        await self._send(update, "\n".join(lines))

    async def cmd_adduser(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        if not context.args or not context.args[0].isdigit():
            await self._send(update, "Usage: /adduser <telegram_numeric_id> [full_name]")
            return
        new_id = int(context.args[0])
        name = " ".join(context.args[1:]).strip() or None
        with get_db_session() as session:
            TallyRepository(session).add_authorized_user(new_id, full_name=name, role="owner")
        await self._send(update, f"Authorized Telegram User ID {new_id} ({name or 'Owner/Admin'}).")

    async def cmd_clear(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        chat_id = str(update.effective_chat.id) if update.effective_chat else "default"
        self.ai_agent.clear_history(chat_id)
        await self._send(update, "Conversation memory cleared. Ask me a fresh question!")

    async def _send_html_text(self, update: Update, text: str) -> None:
        if not update.effective_message:
            return
        html_text = markdown_to_telegram_html(text)
        try:
            await update.effective_message.reply_text(html_text[:MAX_TG_MESSAGE_LEN], parse_mode=ParseMode.HTML)
        except BadRequest:
            await update.effective_message.reply_text(text[:MAX_TG_MESSAGE_LEN])

    async def _send_single_photo(self, update: Update, png_bytes: bytes, caption: str, filename: str = "dashboard.png") -> None:
        """Send strictly ONE Telegram message: high-res PNG dashboard + clean HTML caption."""
        if not update.effective_message:
            return
        trimmed = trim_for_caption(caption, max_len=920)
        html_caption = markdown_to_telegram_html(trimmed)
        if len(html_caption) > 1020:
            html_caption = markdown_to_telegram_html(trim_for_caption(caption, max_len=780))

        bio = io.BytesIO(png_bytes)
        bio.name = filename
        try:
            await update.effective_message.reply_photo(
                photo=bio,
                caption=html_caption,
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            bio2 = io.BytesIO(png_bytes)
            bio2.name = filename
            await update.effective_message.reply_photo(photo=bio2, caption=trimmed)

    async def _send_visual_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, chart_type: str
    ) -> None:
        if not await self._guard(update):
            return
        if not update.effective_message or not update.effective_chat:
            return
        query = " ".join(context.args).strip() if context.args else None
        await context.bot.send_chat_action(
            chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_PHOTO
        )

        def _render():
            with get_db_session() as session:
                eng = TallyAccountingEngine(session)
                return generate_visual_by_type(eng, chart_type=chart_type, company_query=query)

        png_bytes, caption, _summary = await asyncio.to_thread(_render)
        if png_bytes is None:
            await self._send_html_text(update, caption)
            return
        await self._send_single_photo(update, png_bytes, caption, filename=f"{chart_type}.png")

    async def cmd_dashboard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "executive_dashboard")

    async def cmd_saleschart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "sales_trend")

    async def cmd_ageing(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "receivables_ageing")

    async def cmd_cashchart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "cash_bank")

    async def cmd_pnlchart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "pnl_expenses")

    # ------------------------------------------------------------------
    # Free-Form Natural Language Question Handler (STRICTLY 1 Message + Visual!)
    # ------------------------------------------------------------------
    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        if not update.effective_message or not update.effective_message.text:
            return

        question = update.effective_message.text.strip()
        chat_id = str(update.effective_chat.id) if update.effective_chat else "default"

        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)

        def _run_ai() -> tuple[str, list[tuple[bytes, str]]]:
            with get_db_session() as session:
                return self.ai_agent.ask_with_media(session, question, session_key=chat_id)

        try:
            answer, images = await asyncio.to_thread(_run_ai)
        except Exception as exc:
            logger.exception("AI answer failed for chat_id=%s", chat_id)
            await self._send_html_text(
                update,
                f"Sorry, I couldn't complete that query right now ({exc}).\n"
                "You can still use instant commands like /dashboard, /ageing, /cashchart, or /pnlchart.",
            )
            return

        # Always respond with ONE single message (PNG visual dashboard + formatted HTML caption)
        if images:
            await self._send_single_photo(update, images[0][0], answer, filename="tally_dashboard.png")
        else:
            await self._send_html_text(update, answer)

    def build_application(self) -> Application:
        token = self.settings.telegram_bot_token
        if not token or token == "your-telegram-bot-token-here":
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN is not set. Create a bot via @BotFather on Telegram and add the token to .env."
            )

        init_db()
        app = Application.builder().token(token).build()
        app.add_handler(CommandHandler("myid", self.cmd_myid))
        app.add_handler(CommandHandler(["start", "help"], self.cmd_start))
        app.add_handler(CommandHandler("dashboard", self.cmd_dashboard))
        app.add_handler(CommandHandler("saleschart", self.cmd_saleschart))
        app.add_handler(CommandHandler("ageing", self.cmd_ageing))
        app.add_handler(CommandHandler("cashchart", self.cmd_cashchart))
        app.add_handler(CommandHandler("pnlchart", self.cmd_pnlchart))
        app.add_handler(CommandHandler("companies", self.cmd_companies))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("overview", self.cmd_overview))
        app.add_handler(CommandHandler("cash", self.cmd_cash))
        app.add_handler(CommandHandler("pnl", self.cmd_pnl))
        app.add_handler(CommandHandler("bs", self.cmd_bs))
        app.add_handler(CommandHandler("adduser", self.cmd_adduser))
        app.add_handler(CommandHandler("clear", self.cmd_clear))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_message))
        return app

    def run_polling(self) -> None:
        logger.info("Starting Tally Telegram Bot (polling mode)...")
        app = self.build_application()
        app.run_polling(allowed_updates=Update.ALL_TYPES)

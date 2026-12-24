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
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.agent import TallyAIAgent
from backend.ai.fast_router import match_bulk_party_statements_query, try_fast_route
from backend.bot.notifications import (
    DEFAULT_NOTIFY_TIME_IST,
    build_daily_notification_items,
    deliver_digest_to_user,
    format_time_12h,
    parse_notify_time_str,
)
from backend.config import get_settings
from backend.db.engine import get_database_diagnostics, get_db_session, init_db
from backend.db.repository import TallyRepository
from backend.visuals.charts import generate_visual_by_type
from backend.visuals.pdf_reports import (
    generate_pdf_by_type,
    render_single_party_statement_pdf,
)

logger = logging.getLogger("tally_telegram_bot")

MAX_TG_MESSAGE_LEN = 4000
MAX_TG_CAPTION_LEN = 1000
PDF_MAGIC = b"%PDF-"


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
        self._active_bulk_sends: set[int] = set()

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
            "Ask me anything in plain English or Hinglish about your Tally data — 24/7, even when office Tally is turned off.\n\n"
            "Example questions:\n"
            "• Today's billing (with product names) / How many bills today?\n"
            "• How many entries made today and in which account?\n"
            "• Cash & bank balance / Profit & Loss / Balance Sheet / Trial Balance\n"
            "• All debtors (or debtors overdue more than 30 days)\n"
            "• <Party name> ledger (or add 'pdf' for full statement)\n"
            "• October sales / Product wise sales / Top 10 customers / Last 5 receipts\n"
            "• GST summary / Stock summary\n\n"
            "Visual Dashboards (Instant PNG Images):\n"
            "/dashboard [company] — Full CEO visual dashboard\n"
            "/saleschart [company] — Monthly Sales vs Purchases & top customers\n"
            "/ageing [company] — Overdue Receivables ageing & top debtors\n"
            "/cashchart [company] — Cash, Bank & OD accounts visual\n"
            "/pnlchart [company] — Profit & Loss & top expenses chart\n\n"
            "Complete Printable PDF Reports (No Row Limits):\n"
            "/pdf billing — Today's billing & product register PDF\n"
            "/pdf debtors — All debtors & overdue bills PDF\n"
            "/pdf creditors — All creditors & payables PDF\n"
            "/pdf ledger <party> — Full party ledger statement PDF\n"
            "/pdf pnl | bs | tb | cash | sales | purchase | stock | daybook | gst\n"
            "Or simply add \"pdf\" to any message (e.g. \"all debtors pdf\", \"Das tractors pdf\")!\n"
            "Long lists that exceed Telegram's limit also switch to PDF automatically.\n\n"
            "Live Invoice Alerts & Evening PDF Digest:\n"
            "• Finalized Sales Invoices: instant live alert as soon as e-Invoice / e-Way Bill is generated (zero draft/edit spam!)\n"
            "• Receipts, Payments & Purchases: sent together in PDF format at 7:30 PM IST (alongside full daily billing PDF)\n"
            "/notify — View Live Invoice Alerts + Evening PDF Digest status\n"
            "/notify live on | off — Toggle instant finalized-invoice alerts\n"
            "/notify daily on | off — Toggle 7:30 PM evening PDF summary\n"
            "/notify now — Send today's Billing + Entries PDFs right now\n"
            "/notify latest — Preview 2-PDF digest using latest active Tally date\n"
            "/notify 19:30 (or 8:30pm) — Change evening summary time (IST)\n"
            "/notify on | off — Enable or pause ALL notifications\n\n"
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
        db_diag = get_database_diagnostics()
        db_line = (
            f"• **Database:** PostgreSQL ({db_diag['host']}) — Persistent ✅"
            if db_diag["persistent"]
            else "• **Database:** SQLite (TEMPORARY ⚠️ — set DATABASE_URL to Supabase in Render!)"
        )

        lines = ["**Tally Sync System Status:**\n", db_line]
        agents = data.get("sync_agents", [])
        if not agents:
            lines.append("• **Office Sync Agent:** No heartbeat recorded yet.")
        else:
            for a in agents:
                state_str = "ONLINE (Live Sync Active)" if a["tally_online"] else "OFFLINE (Serving Last Saved Snapshot)"
                lines.append(
                    f"• **Agent `{a['agent_id']}`** ({a['hostname']})\n"
                    f"  TallyPrime: {state_str}\n"
                    f"  Last heartbeat: {a['last_seen_at']}"
                )
        lines.append("")
        for c in data["companies"]:
            lines.append(f"• **{c['name']}** — {c['voucher_count']} vouchers (synced {c['last_sync_at']})")
        await self._send_html_text(update, "\n".join(lines))

    async def cmd_overview(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "executive_dashboard")

    async def cmd_cash(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "cash_bank")

    async def cmd_pnl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "pnl_expenses")

    async def cmd_bs(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send_visual_command(update, context, "balance_sheet")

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

    async def cmd_notify(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Manage Live Tally Entry Alerts & Evening PDF Digest (/notify [on|off|live on/off|daily on/off|HH:MM|now|latest])."""
        if not await self._guard(update):
            return
        if not update.effective_user or not update.effective_chat:
            return
        uid = update.effective_user.id
        arg_str = " ".join(context.args).strip() if context.args else ""
        arg_low = " ".join(arg_str.lower().split())

        if not arg_low:
            def _load_pref():
                with get_db_session() as session:
                    p = TallyRepository(session).get_or_create_notification_pref(
                        uid, default_time_ist=DEFAULT_NOTIFY_TIME_IST
                    )
                    return p.enabled, p.live_alerts_enabled, p.notify_time_ist, p.last_sent_date

            enabled, live_on, t_ist, last_dt = await asyncio.to_thread(_load_pref)
            live_lbl = "ON (Finalized Sales Invoices only — e-Invoice / e-Way Bill)" if live_on else "OFF (Paused)"
            daily_lbl = f"ON at **{format_time_12h(t_ist)}** (`{t_ist}` — Billing + Receipts/Payments/Purchases PDFs)" if enabled else "OFF (Paused)"
            msg = (
                "**Tally Notification Settings**\n\n"
                f"• **✅ Live Invoice Alerts:** **{live_lbl}**\n"
                f"• **📄 Evening PDF Digest:** {daily_lbl}\n"
                f"• **Last Evening Digest:** {last_dt.isoformat() if last_dt else 'Not sent yet'}\n\n"
                "**Commands:**\n"
                "• `/notify live on` / `/notify live off` — Toggle instant finalized-invoice alerts\n"
                "• `/notify daily on` / `/notify daily off` — Toggle 7:30 PM evening PDF wrap-up\n"
                "• `/notify on` / `/notify off` — Turn BOTH on or off\n"
                "• `/notify now` — Send today's Billing + Entries PDFs right now\n"
                "• `/notify latest` — Preview 2-PDF digest using latest active Tally date\n"
                "• `/notify 19:30` _(or `/notify 8:30pm`)_ — Change evening digest time (IST)"
            )
            await self._send_html_text(update, msg)
            return

        if arg_low in ("live on", "live enable", "live start", "instant on"):
            def _live_on():
                with get_db_session() as session:
                    TallyRepository(session).update_notification_pref(uid, live_alerts_enabled=True)

            await asyncio.to_thread(_live_on)
            await self._send_html_text(
                update,
                "✅ **Live Invoice Alerts enabled!** You will be notified within ~20 seconds whenever a Sales Invoice is finalized (e-Invoice / e-Way Bill) in Tally — Receipts, Payments & Purchases arrive together in your 7:30 PM evening PDF.",
            )
            return

        if arg_low in ("live off", "live disable", "live stop", "live mute", "instant off"):
            def _live_off():
                with get_db_session() as session:
                    TallyRepository(session).update_notification_pref(uid, live_alerts_enabled=False)

            await asyncio.to_thread(_live_off)
            await self._send_html_text(
                update,
                "Live Tally Alerts **paused** for your account. Evening PDF digest remains unchanged. Send `/notify live on` anytime to re-enable.",
            )
            return

        if arg_low in ("daily on", "daily enable", "evening on"):
            def _daily_on():
                with get_db_session() as session:
                    p = TallyRepository(session).update_notification_pref(uid, enabled=True)
                    return p.notify_time_ist

            t_ist = await asyncio.to_thread(_daily_on)
            await self._send_html_text(
                update,
                f"📄 **Evening PDF Digest enabled** — Today's Billing (Msg + PDF) & Today's Entries (Msg + PDF) will arrive daily at **{format_time_12h(t_ist)}**.",
            )
            return

        if arg_low in ("daily off", "daily disable", "evening off"):
            def _daily_off():
                with get_db_session() as session:
                    TallyRepository(session).update_notification_pref(uid, enabled=False)

            await asyncio.to_thread(_daily_off)
            await self._send_html_text(
                update,
                "Evening PDF Digest **paused**. Live real-time alerts remain unchanged. Send `/notify daily on` anytime to re-enable.",
            )
            return

        if arg_low in ("on", "enable", "start"):
            def _enable():
                with get_db_session() as session:
                    p = TallyRepository(session).update_notification_pref(
                        uid, enabled=True, live_alerts_enabled=True
                    )
                    return p.notify_time_ist

            t_ist = await asyncio.to_thread(_enable)
            await self._send_html_text(
                update,
                f"All notifications **enabled** — ⚡ **Live Tally Alerts** (instant on every new bill/entry/edit) + 📄 **Evening PDF Digest** at **{format_time_12h(t_ist)}**.",
            )
            return

        if arg_low in ("off", "disable", "stop", "mute"):
            def _disable():
                with get_db_session() as session:
                    TallyRepository(session).update_notification_pref(
                        uid, enabled=False, live_alerts_enabled=False
                    )

            await asyncio.to_thread(_disable)
            await self._send_html_text(
                update,
                "All notifications (Live Alerts + Evening PDF Digest) **paused** for your account. Send `/notify on` or `/notify live on` anytime to re-enable.",
            )
            return

        if arg_low in ("now", "test", "send", "latest", "preview"):
            use_latest = arg_low in ("latest", "preview")
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_DOCUMENT
            )

            def _build():
                with get_db_session() as session:
                    return build_daily_notification_items(
                        session, use_latest_active_date=use_latest
                    )

            items = await asyncio.to_thread(_build)
            if not items:
                await self._send_html_text(update, "No synced Tally companies found yet.")
                return
            ok = await deliver_digest_to_user(context.bot, update.effective_chat.id, items)
            if not ok:
                await self._send_html_text(
                    update,
                    "Could not deliver the digest right now due to a Telegram API error. Please try `/notify now` again in a moment.",
                )
                return
            if not use_latest and all(i["kind"] == "zero_day" for i in items):
                await self._send_html_text(
                    update,
                    "_Tip: Send `/notify latest` to preview the full 2-PDF notification format using your latest active Tally date!_",
                )
            return

        parsed_time = parse_notify_time_str(arg_str)
        if parsed_time:
            def _set_time():
                with get_db_session() as session:
                    TallyRepository(session).update_notification_pref(
                        uid, enabled=True, notify_time_ist=parsed_time
                    )

            await asyncio.to_thread(_set_time)
            await self._send_html_text(
                update,
                f"Daily notification time updated to **{format_time_12h(parsed_time)}** (`{parsed_time}` IST).",
            )
            return

        await self._send_html_text(
            update,
            "Invalid option. Try `/notify`, `/notify live on`, `/notify live off`, `/notify daily on`, `/notify daily off`, `/notify now`, `/notify latest`, `/notify 19:30`, `/notify on`, or `/notify off`.",
        )

    async def _send_html_text(self, update: Update, text: str) -> None:
        if not update.effective_message:
            return
        for chunk in split_telegram_message(text, max_len=3600):
            html_chunk = markdown_to_telegram_html(chunk)
            try:
                await update.effective_message.reply_text(
                    html_chunk[:MAX_TG_MESSAGE_LEN],
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except BadRequest:
                await update.effective_message.reply_text(
                    chunk[:MAX_TG_MESSAGE_LEN],
                    disable_web_page_preview=True,
                )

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

    async def _send_single_document(
        self, update: Update, pdf_bytes: bytes, filename: str, caption: str
    ) -> None:
        """Send strictly ONE Telegram message: multi-page PDF document + clean HTML caption."""
        if not update.effective_message:
            return
        safe_fname = filename if filename and filename.lower().endswith(".pdf") else "tally_report.pdf"
        trimmed = trim_for_caption(caption, max_len=920)
        html_caption = markdown_to_telegram_html(trimmed)
        if len(html_caption) > 1020:
            html_caption = markdown_to_telegram_html(trim_for_caption(caption, max_len=780))

        bio = io.BytesIO(pdf_bytes)
        bio.name = safe_fname
        try:
            await update.effective_message.reply_document(
                document=bio,
                filename=safe_fname,
                caption=html_caption,
                parse_mode=ParseMode.HTML,
            )
        except BadRequest:
            bio2 = io.BytesIO(pdf_bytes)
            bio2.name = safe_fname
            await update.effective_message.reply_document(
                document=bio2,
                filename=safe_fname,
                caption=trimmed,
            )

    async def cmd_pdf(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Instant zero-AI command to generate complete printable PDF reports."""
        if not await self._guard(update):
            return
        if not update.effective_message or not update.effective_chat:
            return

        if not context.args:
            guide = (
                "**PDF Report Generator** (Zero-AI, Instant, Full Data):\n\n"
                "• `/pdf billing` — Today's billing & product register PDF\n"
                "• `/pdf debtors` — Complete list of ALL Sundry Debtors + ageing\n"
                "• `/pdf debtors_statements` — Send 1 separate Ledger Statement PDF per active debtor\n"
                "• `/pdf creditors` — Complete list of ALL Sundry Creditors\n"
                "• `/pdf ledger <party name>` — Complete chronological party ledger\n"
                "• `/pdf pnl` — Full Profit & Loss with ledger breakdown\n"
                "• `/pdf bs` — Complete Balance Sheet\n"
                "• `/pdf tb` — Group-wise Trial Balance\n"
                "• `/pdf cash` — Cash, Bank & OD accounts\n"
                "• `/pdf sales` / `/pdf purchase` — Monthly, Party & Item register\n"
                "• `/pdf stock` — Complete inventory valuation\n"
                "• `/pdf daybook` — Full Daybook vouchers\n"
                "• `/pdf gst` — GST Output / ITC / Net Payable\n"
                "• `/pdf overview` — Executive multi-company overview\n\n"
                "_Tip: You can also add \"pdf\" to any normal chat message!_"
            )
            await self._send_html_text(update, guide)
            return

        await context.bot.send_chat_action(
            chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_DOCUMENT
        )

        sub = context.args[0].strip().lower()
        rest = " ".join(context.args[1:]).strip() or None
        full_arg = " ".join(context.args).strip()

        if sub in ("debtors_statements", "debtor_statements", "all_debtors_statements"):
            await self._send_bulk_party_statement_pdfs(update, context, party_group="debtors", company_query=rest)
            return
        if sub in ("creditors_statements", "creditor_statements", "all_creditors_statements"):
            await self._send_bulk_party_statement_pdfs(update, context, party_group="creditors", company_query=rest)
            return

        direct_types = {
            "billing", "daily_billing", "bills",
            "debtors_statements", "debtor_statements", "all_debtors_statements",
            "creditors_statements", "creditor_statements", "all_creditors_statements",
            "debtors", "debtor", "receivables", "receivable", "ageing", "aging", "overdue",
            "creditors", "creditor", "payables", "payable",
            "pnl", "p&l", "profit", "expenses",
            "bs", "balance_sheet", "balancesheet",
            "tb", "trial_balance", "trialbalance",
            "cash", "bank", "cash_bank",
            "sales", "sale", "purchase", "purchases",
            "daybook", "entries", "vouchers",
            "stock", "inventory", "items",
            "gst", "tax",
            "overview", "dashboard", "summary",
        }

        def _render_pdf() -> tuple[Optional[bytes], str, str]:
            with get_db_session() as session:
                eng = TallyAccountingEngine(session)
                if sub in ("ledger", "party", "khata", "statement"):
                    if not rest:
                        return None, "", "Usage: `/pdf ledger <party name>` (e.g. `/pdf ledger Das Tractors`)"
                    pdf_b, fname, cap, _ = generate_pdf_by_type(eng, "ledger", ledger_query=rest)
                    return pdf_b, fname, cap
                if sub in direct_types:
                    pdf_b, fname, cap, _ = generate_pdf_by_type(eng, sub, company_query=rest)
                    return pdf_b, fname, cap

                # Smart natural fallback (e.g. `/pdf balance sheet`, `/pdf profit and loss`, `/pdf Das tractors`)
                routed = try_fast_route(session, f"{full_arg} pdf")
                if routed is not None:
                    text_out, media_out = routed
                    if media_out and media_out[0][0].startswith(PDF_MAGIC):
                        return media_out[0][0], media_out[0][1], text_out
                    return None, "", text_out

                return (
                    None,
                    "",
                    f"Could not match PDF report for `{full_arg}`. Try `/pdf debtors`, `/pdf ledger <party>`, `/pdf pnl`, `/pdf bs`, `/pdf cash`, `/pdf sales`, `/pdf stock`, `/pdf daybook`, or `/pdf gst`.",
                )

        pdf_bytes, filename, caption = await asyncio.to_thread(_render_pdf)
        if pdf_bytes is None:
            await self._send_html_text(update, caption)
            return
        await self._send_single_document(update, pdf_bytes, filename, caption)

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

    async def _send_bulk_party_statement_pdfs(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        party_group: str = "debtors",
        company_query: Optional[str] = None,
        pace_seconds: float = 0.35,
    ) -> int:
        """Stream 1 dedicated standalone PDF per active party with Telegram RetryAfter flood-control safety."""
        if not update.effective_chat or not update.effective_message:
            return 0
        chat_id = update.effective_chat.id

        if chat_id in self._active_bulk_sends:
            await self._send_html_text(
                update,
                "Already sending your individual party statement PDFs — please wait for the current batch to finish.",
            )
            return 0

        self._active_bulk_sends.add(chat_id)
        sent_count = 0
        try:
            try:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
            except Exception:
                pass

            def _fetch_all():
                with get_db_session() as session:
                    return TallyAccountingEngine(session).get_all_party_statements(
                        company_query, party_group=party_group
                    )

            data = await asyncio.to_thread(_fetch_all)
            if "error" in data:
                await self._send_html_text(update, data["error"])
                return 0

            parties = data.get("parties", [])
            comp = data["company_name"]
            group_label = data["party_group"]
            period = data["period"]
            sync_ts = data.get("last_sync_at") or "N/A"
            total_n = len(parties)

            if total_n == 0:
                await self._send_html_text(
                    update,
                    f"**{comp}** — No active {group_label} with non-zero closing balance found for {period}.",
                )
                return 0

            metric_lbl = "Receivables" if party_group.startswith("deb") else "Payables"
            await self._send_html_text(
                update,
                f"**{comp}** — Sending **{total_n} individual {group_label} Statement PDFs** "
                f"(Total {metric_lbl}: **{data['total_outstanding_short']}**)...\n"
                f"_Each party's statement arrives as its own separate PDF so you can forward it directly._",
            )

            failed_parties: list[str] = []
            for idx, party in enumerate(parties, start=1):
                try:
                    pdf_bytes, filename, caption = await asyncio.to_thread(
                        render_single_party_statement_pdf,
                        comp,
                        period,
                        sync_ts,
                        party,
                        party_group=party_group,
                        index=idx,
                        total_parties=total_n,
                    )
                except Exception:
                    logger.exception("Failed rendering PDF for party %s", party.get("ledger_name"))
                    failed_parties.append(party.get("ledger_name") or f"Party #{idx}")
                    continue

                trimmed = trim_for_caption(caption, max_len=920)
                html_cap = markdown_to_telegram_html(trimmed)
                if len(html_cap) > 1020:
                    html_cap = markdown_to_telegram_html(trim_for_caption(caption, max_len=780))

                delivered = False
                for attempt in range(4):
                    try:
                        bio = io.BytesIO(pdf_bytes)
                        bio.name = filename
                        try:
                            await context.bot.send_document(
                                chat_id=chat_id,
                                document=bio,
                                filename=filename,
                                caption=html_cap,
                                parse_mode=ParseMode.HTML,
                            )
                        except BadRequest:
                            bio2 = io.BytesIO(pdf_bytes)
                            bio2.name = filename
                            await context.bot.send_document(
                                chat_id=chat_id,
                                document=bio2,
                                filename=filename,
                                caption=trimmed,
                            )
                        delivered = True
                        sent_count += 1
                        break
                    except RetryAfter as exc:
                        raw_ra = getattr(exc, "retry_after", 3)
                        wait_s = (raw_ra.total_seconds() if hasattr(raw_ra, "total_seconds") else float(raw_ra)) + 1.0
                        logger.info(
                            "Telegram rate-limit on bulk PDF %d/%d (%s); waiting %.1fs...",
                            idx,
                            total_n,
                            party["ledger_name"],
                            wait_s,
                        )
                        await asyncio.sleep(wait_s)
                    except TelegramError as exc:
                        logger.warning(
                            "Failed sending party PDF %d/%d (%s) attempt %d: %s",
                            idx,
                            total_n,
                            party["ledger_name"],
                            attempt + 1,
                            exc,
                        )
                        await asyncio.sleep(1.5)

                if not delivered:
                    failed_parties.append(party["ledger_name"])

                if pace_seconds > 0 and idx < total_n:
                    await asyncio.sleep(pace_seconds)

            done_lines = [
                f"✅ **Completed!** Sent **{sent_count}/{total_n}** individual {group_label} Statement PDFs.",
                f"• **Total {metric_lbl}:** **{data['total_outstanding_short']}** ({data['total_outstanding_formatted']})",
                f"_Data as of: {sync_ts}_",
            ]
            if failed_parties:
                done_lines.append(
                    f"\n⚠️ Could not deliver {len(failed_parties)} PDF(s): "
                    + ", ".join(failed_parties[:5])
                )
            await self._send_html_text(update, "\n".join(done_lines))
            return sent_count
        except Exception as exc:
            logger.exception("Bulk party PDF send failed for chat_id=%s", chat_id)
            try:
                await self._send_html_text(
                    update,
                    f"⚠️ Could not complete sending individual party PDFs (sent {sent_count} so far): `{str(exc)[:180]}`",
                )
            except Exception:
                pass
            return sent_count
        finally:
            self._active_bulk_sends.discard(chat_id)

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

        # Dedicated 1-PDF-per-party streaming for "all debtors statement" / "all creditors statement"
        bulk_group = match_bulk_party_statements_query(question)
        if bulk_group is not None:
            await self._send_bulk_party_statement_pdfs(update, context, party_group=bulk_group)
            return

        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)

        def _run_ai() -> tuple[str, list[tuple[bytes, str]]]:
            with get_db_session() as session:
                return self.ai_agent.ask_with_media(session, question, session_key=chat_id)

        try:
            answer, images = await asyncio.to_thread(_run_ai)
        except Exception as exc:
            logger.exception("AI answer failed for chat_id=%s", chat_id)
            err_s = str(exc)
            if "429" in err_s or "RESOURCE_EXHAUSTED" in err_s or "quota" in err_s.lower():
                friendly = (
                    "**Complex AI quota limit reached for today** (Google Gemini free-tier daily limit).\n"
                    "Standard queries still work instantly with visuals: ask for any party ledger, debtors, creditors, cash, P&L, balance sheet, sales, GST, stock, or daybook!"
                )
            else:
                friendly = (
                    "Could not answer that custom query right now. "
                    "Try asking directly for a ledger, debtors, cash, P&L, balance sheet, or /dashboard."
                )
            await self._send_html_text(update, friendly)
            return

        # Always respond with ONE single message (PDF document OR PNG visual dashboard + formatted HTML caption)
        if images:
            media_bytes, media_meta = images[0]
            if media_bytes.startswith(PDF_MAGIC):
                await context.bot.send_chat_action(
                    chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_DOCUMENT
                )
                fname = media_meta if media_meta and media_meta.lower().endswith(".pdf") else "tally_report.pdf"
                await self._send_single_document(update, media_bytes, fname, answer)
            else:
                await self._send_single_photo(update, media_bytes, answer, filename="tally_dashboard.png")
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
        app.add_handler(CommandHandler("pdf", self.cmd_pdf))
        app.add_handler(CommandHandler("notify", self.cmd_notify))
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

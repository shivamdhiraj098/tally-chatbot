"""Daily Telegram Notification System (7:30 PM IST Default — Message + PDF Together).

Automatically sends every authorized user (owners/admins):
  1. Today's Billing (summary message + Daily Billing & Product Register PDF together)
  2. Today's Entries & Accounts (summary message + Daybook Entries-by-Account PDF together)
  (On Sundays / zero-entry days, sends a single concise "0 bills / 0 entries today" summary.)

Idempotency & Reliability:
- Per-user schedule (`enabled`, `notify_time_ist`, `last_sent_date`) is persisted in
  PostgreSQL (`notification_preferences`), so Render restarts NEVER cause duplicate alerts.
- Uses a 2-hour catch-up window after the scheduled IST time so brief Render restarts still
  deliver reliably without firing unexpectedly at the wrong hour.
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

from backend.accounting.engine import TallyAccountingEngine, _valid_voucher_filter
from backend.db.engine import get_db_session
from backend.db.repository import TallyRepository
from backend.db.schema import Company, Voucher
from backend.visuals.pdf_reports import render_daily_billing_pdf, render_daybook_pdf
from shared.formatting import format_inr, format_inr_short

logger = logging.getLogger("tally_daily_notifications")

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_NOTIFY_TIME_IST = "19:30"
CATCHUP_WINDOW_MINUTES = 120


def now_ist() -> datetime:
    return datetime.now(IST)


def parse_notify_time_str(raw: str) -> Optional[str]:
    """Parse '19:30', '7:30pm', '7:30 pm', '8pm', '09:00' -> normalized 'HH:MM' (24h)."""
    s = (raw or "").strip().lower().replace(" ", "")
    if not s:
        return None

    m = re.match(r"^(\d{1,2})(?::(\d{2}))?(am|pm)?$", s)
    if not m:
        return None

    hour = int(m.group(1))
    minute = int(m.group(2)) if m.group(2) is not None else 0
    meridiem = m.group(3)

    if minute < 0 or minute > 59:
        return None

    if meridiem:
        if hour < 1 or hour > 12:
            return None
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if hour < 0 or hour > 23:
            return None

    return f"{hour:02d}:{minute:02d}"


def format_time_12h(hhmm: str) -> str:
    """Format '19:30' -> '7:30 PM IST'."""
    try:
        h_s, m_s = hhmm.split(":")
        h, m = int(h_s), int(m_s)
        suffix = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        return f"{h12}:{m:02d} {suffix} IST"
    except Exception:
        return f"{hhmm} IST"


def is_within_delivery_window(
    current_ist: datetime,
    notify_time_ist: str,
    catchup_minutes: int = CATCHUP_WINDOW_MINUTES,
) -> bool:
    """Return True if current_ist is within [notify_time, notify_time + catchup_minutes]."""
    try:
        h_s, m_s = notify_time_ist.split(":")
        target = current_ist.replace(hour=int(h_s), minute=int(m_s), second=0, microsecond=0)
    except Exception:
        target = current_ist.replace(hour=19, minute=30, second=0, microsecond=0)

    return target <= current_ist <= target + timedelta(minutes=catchup_minutes)


def _md_to_html(text: str) -> str:
    escaped = html.escape(text or "")
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^\*\n]+)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"__([^_\n]+)__", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"<i>\1</i>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^\*\n]+)\*(?!\*)", r"<i>\1</i>", escaped)
    return escaped


def _trim_caption(text: str, max_len: int = 920) -> str:
    s = (text or "").strip()
    if len(s) <= max_len:
        return s
    cut = s.rfind("\n", 0, max_len - 20)
    if cut <= 0:
        cut = max_len - 20
    return s[:cut].rstrip() + "\n…"


def build_daily_notification_items(
    session: Session,
    target_date: Optional[date] = None,
    use_latest_active_date: bool = False,
) -> list[dict[str, Any]]:
    """Build the 2-part daily digest (1. Billing Msg+PDF, 2. Entries Msg+PDF) for each company.

    On zero-entry days (Sundays/holidays), returns 1 clean short text notice per company.
    """
    engine = TallyAccountingEngine(session)
    companies = list(
        session.execute(
            select(Company).where(Company.is_active.is_(True)).order_by(Company.name)
        ).scalars()
    )
    if not companies:
        return []

    base_date = target_date or engine.today_local()
    items: list[dict[str, Any]] = []

    for comp in companies:
        dt = base_date
        if use_latest_active_date:
            latest_vdt = session.execute(
                select(func.max(Voucher.voucher_date)).where(_valid_voucher_filter(comp.id))
            ).scalar_one()
            if latest_vdt is not None:
                dt = latest_vdt

        bill_data = engine.get_daily_billing(comp.name, from_date=dt, to_date=dt, limit=10)
        db_data = engine.get_daybook(comp.name, from_date=dt, to_date=dt, limit=10)
        bill_count = int(bill_data.get("bill_count", 0)) if "error" not in bill_data else 0
        vch_count = int(db_data.get("total_vouchers", 0)) if "error" not in db_data else 0
        sync_ts = (
            db_data.get("last_sync_at")
            or bill_data.get("last_sync_at")
            or (comp.last_sync_at.strftime("%Y-%m-%d %H:%M:%S UTC") if comp.last_sync_at else "N/A")
        )
        day_label = dt.strftime("%d %b %Y (%A)")

        # Case 1: Zero entries & zero billing today (Sunday / holiday / no entries posted)
        if bill_count == 0 and vch_count == 0:
            caption = "\n".join(
                [
                    f"**Daily Tally Summary — {day_label}**",
                    f"**{comp.name}**",
                    "• **Today's Billing:** 0 bills (₹0.00)",
                    "• **Today's Entries:** 0 entries recorded today.",
                    f"\n_Data as of: {sync_ts}_",
                ]
            )
            items.append(
                {
                    "kind": "zero_day",
                    "company_name": comp.name,
                    "date": dt.isoformat(),
                    "caption": caption,
                    "pdf_bytes": None,
                    "filename": "",
                }
            )
            continue

        # Case 2a: Today's Billing (Message + PDF together!)
        if bill_count > 0:
            b_pdf, b_fname, b_cap, _ = render_daily_billing_pdf(
                engine, comp.name, from_date=dt, to_date=dt
            )
            items.append(
                {
                    "kind": "billing",
                    "company_name": comp.name,
                    "date": dt.isoformat(),
                    "caption": f"**Daily Notification (1/2) — Today's Billing**\n{b_cap}",
                    "pdf_bytes": b_pdf,
                    "filename": b_fname,
                }
            )
        else:
            items.append(
                {
                    "kind": "billing",
                    "company_name": comp.name,
                    "date": dt.isoformat(),
                    "caption": (
                        f"**Daily Notification (1/2) — Today's Billing ({day_label})**\n"
                        f"**{comp.name}**\n"
                        f"• **Total Bills:** 0 sales bills recorded today (₹0.00).\n\n"
                        f"_Data as of: {sync_ts}_"
                    ),
                    "pdf_bytes": None,
                    "filename": "",
                }
            )

        # Case 2b: Today's Entries & Accounts (Message + PDF together!)
        if vch_count > 0:
            e_pdf, e_fname, e_cap, _ = render_daybook_pdf(
                engine, comp.name, from_date=dt, to_date=dt
            )
            items.append(
                {
                    "kind": "entries",
                    "company_name": comp.name,
                    "date": dt.isoformat(),
                    "caption": f"**Daily Notification (2/2) — Today's Entries & Accounts**\n{e_cap}",
                    "pdf_bytes": e_pdf,
                    "filename": e_fname,
                }
            )

    return items


async def deliver_digest_to_user(bot: Bot, user_id: int, items: list[dict[str, Any]]) -> bool:
    """Deliver all daily digest items (Message + PDF together) to a single Telegram user."""
    if not items:
        return False

    sent_any = False
    for item in items:
        caption = item["caption"]
        pdf_bytes: Optional[bytes] = item.get("pdf_bytes")
        filename: str = item.get("filename") or "tally_daily_report.pdf"

        try:
            if pdf_bytes:
                trimmed = _trim_caption(caption, max_len=920)
                html_cap = _md_to_html(trimmed)
                if len(html_cap) > 1020:
                    html_cap = _md_to_html(_trim_caption(caption, max_len=780))

                bio = io.BytesIO(pdf_bytes)
                bio.name = filename
                try:
                    await bot.send_document(
                        chat_id=user_id,
                        document=bio,
                        filename=filename,
                        caption=html_cap,
                        parse_mode=ParseMode.HTML,
                    )
                except BadRequest:
                    bio2 = io.BytesIO(pdf_bytes)
                    bio2.name = filename
                    await bot.send_document(
                        chat_id=user_id,
                        document=bio2,
                        filename=filename,
                        caption=trimmed,
                    )
            else:
                html_msg = _md_to_html(caption)
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=html_msg[:4000],
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except BadRequest:
                    await bot.send_message(
                        chat_id=user_id,
                        text=caption[:4000],
                        disable_web_page_preview=True,
                    )
            sent_any = True
        except TelegramError as exc:
            logger.warning(
                "Could not deliver daily notification (%s) to Telegram user %s: %s",
                item.get("kind"),
                user_id,
                exc,
            )
            return False
    return sent_any


async def run_notification_tick(
    bot: Bot,
    env_allowed_ids: set[int],
    current_ist: Optional[datetime] = None,
) -> int:
    """Check all authorized users and deliver daily digest to any user whose IST time is due.

    Returns the number of users notified on this tick.
    """
    now = current_ist or now_ist()
    today_dt = now.date()

    # Step 1: Identify due users (fast DB read)
    def _find_due_users() -> list[int]:
        with get_db_session() as session:
            repo = TallyRepository(session)
            all_ids = repo.list_all_authorized_user_ids(env_allowed_ids)
            due: list[int] = []
            for uid in all_ids:
                pref = repo.get_or_create_notification_pref(
                    uid, default_time_ist=DEFAULT_NOTIFY_TIME_IST
                )
                if not pref.enabled:
                    continue
                if pref.last_sent_date == today_dt:
                    continue
                if is_within_delivery_window(now, pref.notify_time_ist):
                    due.append(uid)
            return due

    due_users = await asyncio.to_thread(_find_due_users)
    if not due_users:
        return 0

    # Step 2: Render PDFs ONCE for all due users
    def _build_items() -> list[dict[str, Any]]:
        with get_db_session() as session:
            return build_daily_notification_items(session, target_date=today_dt)

    items = await asyncio.to_thread(_build_items)
    if not items:
        return 0

    # Step 3: Deliver to each due user and persist idempotent `last_sent_date`
    notified = 0
    for uid in due_users:
        ok = await deliver_digest_to_user(bot, uid, items)
        if ok:
            def _mark_sent(target_uid: int = uid) -> None:
                with get_db_session() as session:
                    TallyRepository(session).update_notification_pref(
                        target_uid, last_sent_date=today_dt
                    )

            await asyncio.to_thread(_mark_sent)
            notified += 1
            logger.info("Sent daily Tally notification (%s) to Telegram user %s", today_dt, uid)

    return notified


async def daily_notification_loop(
    bot: Bot,
    env_allowed_ids: set[int],
    poll_seconds: int = 45,
) -> None:
    """Background asyncio scheduler loop running inside the FastAPI lifespan."""
    logger.info(
        "Daily Telegram Notification Scheduler started (default %s IST, checking every %ds).",
        DEFAULT_NOTIFY_TIME_IST,
        poll_seconds,
    )
    # Short startup delay so webhook initialization finishes cleanly first
    await asyncio.sleep(5)
    while True:
        try:
            await run_notification_tick(bot, env_allowed_ids)
        except asyncio.CancelledError:
            logger.info("Daily Telegram Notification Scheduler stopped.")
            raise
        except Exception:
            logger.exception("Daily notification scheduler tick failed")
        await asyncio.sleep(poll_seconds)


# ======================================================================
# Real-Time Live Tally Event Alerts (New Billing / Entry / Edit / Delete)
# ======================================================================
def _format_event_date(iso_date: Optional[str]) -> str:
    if not iso_date:
        return "Today"
    try:
        return date.fromisoformat(iso_date).strftime("%d %b %Y")
    except Exception:
        return str(iso_date)


def _event_header(ev: dict[str, Any]) -> str:
    action = ev.get("action") or "new_entry"
    vtype = (ev.get("voucher_type") or "Entry").strip()
    base = (ev.get("base_voucher_type") or vtype).strip().lower()

    if action == "finalized_invoice":
        return "✅ **Finalized Sales Invoice**"
    if action == "new_billing":
        return "🧾 **New Billing in Tally**"
    if action == "edited_billing":
        return "✏️ **Finalized Invoice Edited in Tally**"
    if action == "cancelled":
        return f"❌ **{vtype} Invoice Cancelled in Tally**" if base == "sales" else f"❌ **{vtype} Cancelled in Tally**"
    if action == "deleted":
        return f"🗑️ **{vtype} Invoice Deleted in Tally**" if base == "sales" else f"🗑️ **{vtype} Deleted in Tally**"
    if action == "edited_entry":
        return f"✏️ **{vtype} Edited in Tally**"

    # action == "new_entry"
    if base == "receipt":
        return "📥 **New Receipt in Tally**"
    if base == "payment":
        return "📤 **New Payment in Tally**"
    if base == "purchase":
        return "📦 **New Purchase in Tally**"
    if base == "contra":
        return "🏦 **New Contra Entry in Tally**"
    if base in ("credit note", "debit note"):
        return f"📝 **New {vtype} in Tally**"
    return f"📒 **New {vtype} Entry in Tally**"


def _event_short_tag(ev: dict[str, Any]) -> str:
    action = ev.get("action") or "new_entry"
    vtype = (ev.get("voucher_type") or "Entry").strip()
    base = (ev.get("base_voucher_type") or vtype).strip().lower()
    if action == "finalized_invoice":
        return "✅ Invoice"
    if action == "new_billing":
        return "🧾 New Bill"
    if action == "edited_billing":
        return "✏️ Invoice Edited"
    if action == "edited_entry":
        return f"✏️ {vtype} Edited"
    if action == "cancelled":
        return "❌ Invoice Cancelled" if base == "sales" else f"❌ {vtype} Cancelled"
    if action == "deleted":
        return "🗑️ Invoice Deleted" if base == "sales" else f"🗑️ {vtype} Deleted"
    if base == "receipt":
        return "📥 Receipt"
    if base == "payment":
        return "📤 Payment"
    if base == "purchase":
        return "📦 Purchase"
    return f"📒 {vtype}"


def _format_products_inline(products: list[dict[str, Any]], max_items: int = 4) -> str:
    if not products:
        return ""
    parts = []
    for p in products[:max_items]:
        qty = p.get("quantity") or 0
        unit = f" {p['unit']}" if p.get("unit") else ""
        parts.append(f"{p['item_name']} ({qty:g}{unit})")
    if len(products) > max_items:
        parts.append(f"+{len(products) - max_items} more")
    return ", ".join(parts)


def _format_amount_change(ev: dict[str, Any]) -> str:
    sym = ev.get("currency_symbol") or "₹"
    amt = float(ev.get("amount") or 0.0)
    old_amt = ev.get("old_amount")
    if old_amt is not None and abs(amt - float(old_amt)) > 0.005:
        diff = amt - float(old_amt)
        sign = "+" if diff > 0 else "-"
        return (
            f"{format_inr(old_amt, sym)} → **{format_inr(amt, sym)}** "
            f"({sign}{format_inr(abs(diff), sym)})"
        )
    return f"**{format_inr(amt, sym)}** ({format_inr_short(amt, sym)})"


def format_live_tally_alert(
    events: list[dict[str, Any]],
    current_ist: Optional[datetime] = None,
) -> str:
    """Format 1 or more real-time Tally voucher changes into a single crisp, engaging Telegram alert."""
    if not events:
        return ""

    now = current_ist or now_ist()
    time_lbl = now.strftime("%I:%M %p IST").lstrip("0")

    # Case 1: Single live event (90% of day-to-day office activity) -> rich individual card
    if len(events) == 1:
        ev = events[0]
        comp = ev.get("company_name") or "Tally Company"
        vtype = ev.get("voucher_type") or "Entry"
        vno = f" #{ev['voucher_number']}" if ev.get("voucher_number") else ""
        dt_lbl = _format_event_date(ev.get("voucher_date"))
        party = (ev.get("party") or "").strip()
        action = ev.get("action") or "new_entry"

        lines = [
            _event_header(ev),
            f"**{comp}**",
            f"• **Invoice:** {vtype}{vno} | **Date:** {dt_lbl}"
            if action == "finalized_invoice"
            else f"• **Voucher:** {vtype}{vno} | **Date:** {dt_lbl}",
        ]
        if party:
            lines.append(f"• **Party:** {party}")
        amt_label = "Final Amount" if action == "finalized_invoice" else "Amount"
        lines.append(f"• **{amt_label}:** {_format_amount_change(ev)}")

        if action in ("edited_billing", "edited_entry"):
            non_amt_changes = [c for c in (ev.get("changes") or []) if c != "amount"]
            if non_amt_changes:
                lines.append("• **Updated:** " + "; ".join(non_amt_changes[:3]))
            elif "amount" not in (ev.get("changes") or []):
                lines.append("• **Updated:** Line items, accounts, or narration modified")

        prod_str = _format_products_inline(ev.get("products") or [], max_items=4)
        if prod_str:
            lines.append(f"• **Products:** {prod_str}")

        # Show e-Invoice Ack / e-Way Bill proof on finalized invoices
        inv_badges: list[str] = []
        if ev.get("irn_ack_no"):
            inv_badges.append(f"e-Invoice Ack `{ev['irn_ack_no']}`")
        elif ev.get("irn"):
            inv_badges.append("e-Invoice IRN Verified")
        if ev.get("eway_bill_no"):
            inv_badges.append(f"e-Way Bill `{ev['eway_bill_no']}`")
        if inv_badges:
            lines.append("• **Verified:** " + " | ".join(inv_badges))

        accts = ev.get("accounts") or []
        if accts:
            stmts = sorted({a["statement"] for a in accts if a.get("statement")})
            if stmts:
                lines.append("• **Format:** " + " + ".join(stmts))
            acct_tags = [
                f"{a['side']} {a['ledger_name']} [{'P&L' if a.get('statement') == 'Profit & Loss' else 'B/S'}]"
                for a in accts[:4]
            ]
            if len(accts) > 4:
                acct_tags.append(f"+{len(accts) - 4} more")
            lines.append("• **Accounts:** " + ", ".join(acct_tags))

        narr = (ev.get("narration") or "").strip()
        if narr:
            short_narr = narr if len(narr) <= 110 else narr[:107].rstrip() + "…"
            lines.append(f"• **Note:** {short_narr}")

        # Interactive engagement prompt so the owner can immediately drill deeper
        quick_hint = (
            'Reply "todays billing"'
            if action in ("finalized_invoice", "new_billing", "edited_billing")
            else 'Reply "todays entries"'
        )
        if party:
            short_p = party.split(",")[0].strip()[:26].rstrip()
            quick_hint += f' or "{short_p} ledger"'
        lines.append(f"\n_Live at {time_lbl} • {quick_hint} anytime_")
        return "\n".join(lines)

    # Case 2: Multiple live events in the same 20s sync batch -> single grouped alert (zero phone spam!)
    companies = sorted({ev.get("company_name") or "Tally" for ev in events})
    comp_title = companies[0] if len(companies) == 1 else f"{len(companies)} Companies"
    sym = events[0].get("currency_symbol") or "₹"
    total_val = sum(float(ev.get("amount") or 0.0) for ev in events)

    counts: dict[str, int] = {}
    for ev in events:
        act = ev.get("action") or "new_entry"
        label = {
            "finalized_invoice": "Finalized Invoices",
            "new_billing": "New Billing",
            "edited_billing": "Invoice Edited",
            "new_entry": "New Entry",
            "edited_entry": "Entry Edited",
            "cancelled": "Cancelled",
            "deleted": "Deleted",
        }.get(act, "Update")
        counts[label] = counts.get(label, 0) + 1
    summary_str = ", ".join(f"{k}: {v}" for k, v in counts.items())

    lines = [
        f"⚡ **{len(events)} Live Tally Updates**",
        f"**{comp_title}**",
        f"• **Summary:** {summary_str} | **Total:** **{format_inr_short(total_val, sym)}**",
        "",
    ]

    max_show = 5
    for ev in events[:max_show]:
        tag = _event_short_tag(ev)
        vno = f" #{ev['voucher_number']}" if ev.get("voucher_number") else ""
        party = (ev.get("party") or "—").strip()
        amt_str = _format_amount_change(ev)
        detail = _format_products_inline(ev.get("products") or [], max_items=2)
        if not detail and ev.get("accounts"):
            stmts = sorted(
                {"P&L" if a.get("statement") == "Profit & Loss" else "B/S" for a in ev["accounts"]}
            )
            detail = "/".join(stmts)
        extra = f" — {detail}" if detail else ""
        lines.append(f"• **{tag}{vno}** | {party}: {amt_str}{extra}")

    if len(events) > max_show:
        lines.append(
            f"\n_…and {len(events) - max_show} more update(s). Reply \"todays entries\" or `/pdf daybook` for all._"
        )
    lines.append(f"\n_Live at {time_lbl} • Reply \"todays billing\" or \"todays entries\" anytime_")
    return "\n".join(lines)


async def dispatch_live_tally_events(
    bot: Bot,
    env_allowed_ids: set[int],
    events: list[dict[str, Any]],
    current_ist: Optional[datetime] = None,
) -> int:
    """Send real-time Tally change alerts to all authorized users who have live alerts enabled."""
    if not events:
        return 0

    def _find_live_recipients() -> list[int]:
        with get_db_session() as session:
            repo = TallyRepository(session)
            all_ids = repo.list_all_authorized_user_ids(env_allowed_ids)
            recipients: list[int] = []
            for uid in all_ids:
                pref = repo.get_or_create_notification_pref(
                    uid, default_time_ist=DEFAULT_NOTIFY_TIME_IST
                )
                if pref.live_alerts_enabled:
                    recipients.append(uid)
            return recipients

    recipients = await asyncio.to_thread(_find_live_recipients)
    if not recipients:
        return 0

    msg_text = format_live_tally_alert(events, current_ist=current_ist)
    if not msg_text:
        return 0

    html_msg = _md_to_html(msg_text)
    notified = 0
    for uid in recipients:
        try:
            try:
                await bot.send_message(
                    chat_id=uid,
                    text=html_msg[:4000],
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except BadRequest:
                await bot.send_message(
                    chat_id=uid,
                    text=msg_text[:4000],
                    disable_web_page_preview=True,
                )
            notified += 1
        except TelegramError as exc:
            logger.warning("Could not deliver live Tally alert to Telegram user %s: %s", uid, exc)

    logger.info(
        "Dispatched live Tally alert (%d event(s)) to %d/%d authorized user(s).",
        len(events),
        notified,
        len(recipients),
    )
    return notified

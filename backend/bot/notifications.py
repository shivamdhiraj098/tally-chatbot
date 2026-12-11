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

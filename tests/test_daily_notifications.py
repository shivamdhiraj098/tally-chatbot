"""Tests for Daily Telegram Notification System (7:30 PM IST, Message + PDF, Idempotency)."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from backend.bot.notifications import (
    IST,
    build_daily_notification_items,
    format_time_12h,
    is_within_delivery_window,
    parse_notify_time_str,
    run_notification_tick,
)
from backend.db.engine import get_db_session, init_db, reset_engine
from backend.db.repository import TallyRepository
from shared.models import VouchersSyncRequest
from sync_agent.tally_xml import parse_companies_xml, parse_masters_xml, parse_vouchers_xml
from tally_simulator.server import (
    TallySimulatorState,
    _render_companies_xml,
    _render_masters_xml,
    _render_vouchers_xml,
)

PDF_MAGIC = b"%PDF-"


class _FakeTelegramBot:
    def __init__(self) -> None:
        self.documents: list[dict] = []
        self.messages: list[dict] = []

    async def send_document(self, chat_id, document, filename, caption, parse_mode=None):
        data = document.read()
        self.documents.append(
            {"chat_id": chat_id, "filename": filename, "caption": caption, "size": len(data), "data": data}
        )

    async def send_message(self, chat_id, text, parse_mode=None, disable_web_page_preview=True):
        self.messages.append({"chat_id": chat_id, "text": text})


def test_parse_notify_time_and_window():
    assert parse_notify_time_str("19:30") == "19:30"
    assert parse_notify_time_str("7:30pm") == "19:30"
    assert parse_notify_time_str("7:30 PM") == "19:30"
    assert parse_notify_time_str("8pm") == "20:00"
    assert parse_notify_time_str("12:00am") == "00:00"
    assert parse_notify_time_str("9:05am") == "09:05"
    assert parse_notify_time_str("25:00") is None
    assert parse_notify_time_str("not-a-time") is None

    assert format_time_12h("19:30") == "7:30 PM IST"
    assert format_time_12h("09:05") == "9:05 AM IST"

    # Delivery window: [19:30, 21:30]
    assert is_within_delivery_window(datetime(2026, 12, 11, 19, 29, tzinfo=IST), "19:30") is False
    assert is_within_delivery_window(datetime(2026, 12, 11, 19, 30, tzinfo=IST), "19:30") is True
    assert is_within_delivery_window(datetime(2026, 12, 11, 20, 45, tzinfo=IST), "19:30") is True
    assert is_within_delivery_window(datetime(2026, 12, 11, 21, 31, tzinfo=IST), "19:30") is False


@pytest.mark.asyncio
async def test_daily_notification_digest_and_idempotent_scheduler(tmp_path):
    db_file = tmp_path / "notify_test.db"
    reset_engine(f"sqlite:///{db_file.as_posix()}")
    init_db()

    sim = TallySimulatorState()
    meta = parse_companies_xml(_render_companies_xml(sim))[0]  # Bharat Steel
    sc = sim.companies[meta.name]
    vchs = parse_vouchers_xml(_render_vouchers_xml(sc))
    # Pick a date that definitely has a Sales voucher with products
    sales_date = max(v.voucher_date for v in vchs if "sale" in v.voucher_type.lower())

    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_masters(parse_masters_xml(_render_masters_xml(sc), meta, is_full_sync=True))
        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=vchs, max_vch_alter_id=meta.last_vch_alter_id)
        )
        # Add a second authorized user (company owner) + a 3rd user who muted notifications
        repo.add_authorized_user(222222, full_name="Company Owner", role="owner")
        repo.add_authorized_user(333333, full_name="Muted User", role="owner")
        repo.update_notification_pref(333333, enabled=False)

    # 1. Verify active-day digest builds BOTH (1) Billing Msg+PDF and (2) Entries Msg+PDF
    with get_db_session() as session:
        items = build_daily_notification_items(session, target_date=sales_date)
    assert len(items) == 2
    assert items[0]["kind"] == "billing"
    assert items[0]["pdf_bytes"].startswith(PDF_MAGIC)
    assert items[0]["filename"].endswith(".pdf")
    assert "today's billing" in items[0]["caption"].lower()

    assert items[1]["kind"] == "entries"
    assert items[1]["pdf_bytes"].startswith(PDF_MAGIC)
    assert items[1]["filename"].endswith(".pdf")
    assert "today's entries" in items[1]["caption"].lower()
    assert ("balance sheet" in items[1]["caption"].lower()) or ("profit & loss" in items[1]["caption"].lower())

    # 2. Verify zero-entry day (Sunday/holiday) produces 1 clean short notice without blank PDFs
    with get_db_session() as session:
        zero_items = build_daily_notification_items(session, target_date=date(2026, 12, 6))
    assert len(zero_items) == 1
    assert zero_items[0]["kind"] == "zero_day"
    assert zero_items[0]["pdf_bytes"] is None
    assert "0 bills" in zero_items[0]["caption"].lower()
    assert "0 entries" in zero_items[0]["caption"].lower()

    # 3. Scheduler tick BEFORE 19:30 IST -> sends nothing
    bot = _FakeTelegramBot()
    env_ids = {111111}
    sent_early = await run_notification_tick(
        bot, env_ids, current_ist=datetime(sales_date.year, sales_date.month, sales_date.day, 19, 15, tzinfo=IST)
    )
    assert sent_early == 0
    assert len(bot.documents) == 0

    # 4. Scheduler tick AT 19:30 IST -> delivers Billing PDF + Entries PDF to user 111111 & owner 222222 (NOT muted 333333!)
    sent_now = await run_notification_tick(
        bot, env_ids, current_ist=datetime(sales_date.year, sales_date.month, sales_date.day, 19, 30, tzinfo=IST)
    )
    assert sent_now == 2
    assert len(bot.documents) == 4  # 2 PDFs x 2 active users
    assert {d["chat_id"] for d in bot.documents} == {111111, 222222}

    # 5. Second tick at 19:35 IST (e.g. after Render restart) -> 0 duplicates!
    sent_again = await run_notification_tick(
        bot, env_ids, current_ist=datetime(sales_date.year, sales_date.month, sales_date.day, 19, 35, tzinfo=IST)
    )
    assert sent_again == 0
    assert len(bot.documents) == 4

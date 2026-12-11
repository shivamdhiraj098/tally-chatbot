"""Tests for Daily Telegram Notification System (7:30 PM IST, Message + PDF, Idempotency)."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from backend.bot.notifications import (
    IST,
    build_daily_notification_items,
    dispatch_live_tally_events,
    format_live_tally_alert,
    format_time_12h,
    is_within_delivery_window,
    parse_notify_time_str,
    run_notification_tick,
)
from backend.db.engine import build_engine, get_db_session, init_db, reset_engine
from backend.db.repository import TallyRepository
from shared.models import (
    ReconcileVouchersRequest,
    VoucherInventoryEntryPayload,
    VoucherLedgerEntryPayload,
    VoucherPayload,
    VouchersSyncRequest,
)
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


@pytest.mark.asyncio
async def test_live_tally_alerts_for_new_billing_entry_edit_cancel_delete_and_migration(tmp_path):
    from decimal import Decimal
    from sqlalchemy import inspect, text

    # 1. Verify additive column migration on an existing table lacking `live_alerts_enabled`
    mig_db = tmp_path / "legacy_migrate.db"
    eng_mig = build_engine(f"sqlite:///{mig_db.as_posix()}")
    with eng_mig.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE notification_preferences ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "telegram_user_id BIGINT UNIQUE NOT NULL, "
                "enabled BOOLEAN NOT NULL DEFAULT 1, "
                "notify_time_ist VARCHAR(5) NOT NULL DEFAULT '19:30', "
                "last_sent_date DATE, "
                "updated_at DATETIME)"
            )
        )
        conn.execute(text("INSERT INTO notification_preferences (telegram_user_id) VALUES (999001)"))
    init_db(eng_mig)
    cols = {c["name"] for c in inspect(eng_mig).get_columns("notification_preferences")}
    assert "live_alerts_enabled" in cols
    with eng_mig.connect() as conn:
        val = conn.execute(
            text("SELECT live_alerts_enabled FROM notification_preferences WHERE telegram_user_id = 999001")
        ).scalar_one()
        assert bool(val) is True
    eng_mig.dispose()

    # 2. Boot clean DB and run initial sync (chunk_label='2026-04' -> MUST emit 0 live alerts!)
    db_file = tmp_path / "live_alerts.db"
    reset_engine(f"sqlite:///{db_file.as_posix()}")
    init_db()

    sim = TallySimulatorState()
    meta = parse_companies_xml(_render_companies_xml(sim))[0]  # Bharat Steel
    sc = sim.companies[meta.name]
    vchs = parse_vouchers_xml(_render_vouchers_xml(sc))
    base_alter = max(v.alter_id for v in vchs)

    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_masters(parse_masters_xml(_render_masters_xml(sc), meta, is_full_sync=True))
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=vchs,
                max_vch_alter_id=base_alter,
                chunk_label="2026-04",
            )
        )
        assert repo.last_voucher_events == []  # Initial bulk sync NEVER spams!

        # Reconcile-heal chunk also NEVER spams!
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[vchs[0]],
                max_vch_alter_id=base_alter,
                chunk_label="reconcile-heal",
            )
        )
        assert repo.last_voucher_events == []

        # Users: 111111 (env), 222222 (owner, live ON), 333333 (live OFF, daily ON)
        repo.add_authorized_user(222222, full_name="Company Owner", role="owner")
        repo.add_authorized_user(333333, full_name="Daily Only User", role="owner")
        repo.update_notification_pref(333333, enabled=True, live_alerts_enabled=False)

    bot = _FakeTelegramBot()
    env_ids = {111111}
    ts = datetime(2026, 12, 11, 15, 25, tzinfo=IST)

    # 3. Live delta NEW BILLING (with 2 lines of same product -> aggregated cleanly!)
    new_bill_guid = "LIVE-BILL-GUID-001"
    new_bill = VoucherPayload(
        guid=new_bill_guid,
        alter_id=base_alter + 10,
        voucher_date=date(2026, 12, 11),
        voucher_type="GST Sales",
        voucher_number="KAI/901",
        party_ledger_name="Sharma Infrastructure Pvt Ltd",
        narration="Dispatched 12 units via Transport",
        ledger_entries=[
            VoucherLedgerEntryPayload(
                ledger_name="Sharma Infrastructure Pvt Ltd",
                amount=Decimal("-525000.00"),
                is_party_ledger=True,
            ),
            VoucherLedgerEntryPayload(
                ledger_name="Sales - Steel & Hardware",
                amount=Decimal("500000.00"),
            ),
            VoucherLedgerEntryPayload(
                ledger_name="Output CGST",
                amount=Decimal("12500.00"),
            ),
            VoucherLedgerEntryPayload(
                ledger_name="Output SGST",
                amount=Decimal("12500.00"),
            ),
        ],
        inventory_entries=[
            VoucherInventoryEntryPayload(
                stock_item_name="TMT Steel Bars 12mm",
                quantity=Decimal("5"),
                unit="MT",
                rate=Decimal("50000"),
                amount=Decimal("250000"),
            ),
            VoucherInventoryEntryPayload(
                stock_item_name="TMT Steel Bars 12mm",
                quantity=Decimal("5"),
                unit="MT",
                rate=Decimal("50000"),
                amount=Decimal("250000"),
            ),
        ],
    )
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[new_bill],
                max_vch_alter_id=base_alter + 10,
                chunk_label="delta",
            )
        )
        bill_events = list(repo.last_voucher_events)

    assert len(bill_events) == 1
    assert bill_events[0]["action"] == "new_billing"
    assert bill_events[0]["products"] == [
        {"item_name": "TMT Steel Bars 12mm", "quantity": 10.0, "unit": "MT", "amount": 500000.0}
    ]
    sent_bill = await dispatch_live_tally_events(bot, env_ids, bill_events, current_ist=ts)
    assert sent_bill == 2
    assert {m["chat_id"] for m in bot.messages} == {111111, 222222}  # 333333 skipped!
    bill_txt = bot.messages[0]["text"]
    assert "New Billing in Tally" in bill_txt
    assert "KAI/901" in bill_txt
    assert "TMT Steel Bars 12mm (10 MT)" in bill_txt
    assert "[B/S]" in bill_txt and "[P&amp;L]" in bill_txt

    # 4. Re-sending exact same alter_id -> 0 duplicate events!
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[new_bill],
                max_vch_alter_id=base_alter + 10,
                chunk_label="delta",
            )
        )
        assert repo.last_voucher_events == []

    # 5. Live delta EDIT of that bill (higher alter_id, amount 5.25L -> 6.30L)
    edited_bill = new_bill.model_copy(
        update={
            "alter_id": base_alter + 20,
            "ledger_entries": [
                VoucherLedgerEntryPayload(
                    ledger_name="Sharma Infrastructure Pvt Ltd",
                    amount=Decimal("-630000.00"),
                    is_party_ledger=True,
                ),
                VoucherLedgerEntryPayload(
                    ledger_name="Sales - Steel & Hardware",
                    amount=Decimal("600000.00"),
                ),
                VoucherLedgerEntryPayload(ledger_name="Output CGST", amount=Decimal("15000.00")),
                VoucherLedgerEntryPayload(ledger_name="Output SGST", amount=Decimal("15000.00")),
            ],
        }
    )
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[edited_bill],
                max_vch_alter_id=base_alter + 20,
                chunk_label="delta",
            )
        )
        edit_events = list(repo.last_voucher_events)

    assert len(edit_events) == 1
    assert edit_events[0]["action"] == "edited_billing"
    assert edit_events[0]["old_amount"] == 525000.0
    assert edit_events[0]["amount"] == 630000.0
    edit_msg = format_live_tally_alert(edit_events, current_ist=ts)
    assert "Billing Edited in Tally" in edit_msg
    assert "₹5,25,000.00" in edit_msg and "₹6,30,000.00" in edit_msg and "+₹1,05,000.00" in edit_msg

    # 6. Live delta NEW RECEIPT + CANCELLED + RECONCILE DELETED
    rcpt_guid = "LIVE-RCPT-GUID-002"
    new_rcpt = VoucherPayload(
        guid=rcpt_guid,
        alter_id=base_alter + 30,
        voucher_date=date(2026, 12, 11),
        voucher_type="Receipt",
        voucher_number="RCP/777",
        party_ledger_name="Sharma Infrastructure Pvt Ltd",
        ledger_entries=[
            VoucherLedgerEntryPayload(ledger_name="HDFC Bank Current A/c", amount=Decimal("-400000.00")),
            VoucherLedgerEntryPayload(
                ledger_name="Sharma Infrastructure Pvt Ltd",
                amount=Decimal("400000.00"),
                is_party_ledger=True,
            ),
        ],
    )
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[new_rcpt],
                max_vch_alter_id=base_alter + 30,
                chunk_label="delta",
            )
        )
        rcpt_events = list(repo.last_voucher_events)
    assert len(rcpt_events) == 1 and rcpt_events[0]["action"] == "new_entry"
    assert "New Receipt in Tally" in format_live_tally_alert(rcpt_events, current_ist=ts)

    # Cancel the bill in Tally
    cancelled_bill = edited_bill.model_copy(update={"alter_id": base_alter + 40, "is_cancelled": True})
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[cancelled_bill],
                max_vch_alter_id=base_alter + 40,
                chunk_label="delta",
            )
        )
        cancel_events = list(repo.last_voucher_events)
    assert len(cancel_events) == 1 and cancel_events[0]["action"] == "cancelled"
    assert "Cancelled in Tally" in format_live_tally_alert(cancel_events, current_ist=ts)

    # Delete the receipt via reconcile_vouchers (omit rcpt_guid from active_guids)
    keep_guids = [v.guid for v in vchs] + [new_bill_guid]
    with get_db_session() as session:
        repo = TallyRepository(session)
        _, del_cnt, _ = repo.reconcile_vouchers(
            ReconcileVouchersRequest(company_guid=meta.guid, active_guids=keep_guids)
        )
        del_events = list(repo.last_voucher_events)
    assert del_cnt == 1
    assert len(del_events) == 1 and del_events[0]["action"] == "deleted"
    assert "Deleted in Tally" in format_live_tally_alert(del_events, current_ist=ts)

    # 7. Multi-event grouping (8 events -> 1 compact message with top 5 + "…and 3 more")
    many_events = [dict(rcpt_events[0], voucher_number=f"RCP/{i}") for i in range(1, 9)]
    grouped_msg = format_live_tally_alert(many_events, current_ist=ts)
    assert "8 Live Tally Updates" in grouped_msg
    assert "and 3 more update(s)" in grouped_msg

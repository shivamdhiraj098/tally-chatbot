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
        self.photos: list[dict] = []
        self.messages: list[dict] = []

    async def send_document(self, chat_id, document, filename, caption, parse_mode=None):
        data = document.read()
        self.documents.append(
            {"chat_id": chat_id, "filename": filename, "caption": caption, "size": len(data), "data": data}
        )

    async def send_photo(self, chat_id, photo, caption=None, parse_mode=None):
        data = photo.read()
        self.photos.append(
            {"chat_id": chat_id, "caption": caption or "", "size": len(data), "data": data}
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
async def test_live_tally_alerts_only_fire_on_finalized_sales_invoices_and_migrate(tmp_path):
    from decimal import Decimal
    from sqlalchemy import inspect, text

    # 1. Verify TallyPrime XML parser extracts IRN, IRNACKNO, IRNACKDATE & EWAYBILLDETAILS.LIST
    sample_einvoice_xml = """<ENVELOPE><BODY><DATA><COLLECTION>
      <VOUCHER VCHTYPE="Sales">
        <GUID>XML-EINV-001</GUID>
        <ALTERID>50001</ALTERID>
        <DATE>20261211</DATE>
        <VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>
        <VOUCHERNUMBER>KAI/26-27/316</VOUCHERNUMBER>
        <PARTYLEDGERNAME>Kushal Tractors, Bhatapara</PARTYLEDGERNAME>
        <IRN>4b3f11223344556677889900aabbccddeeff0011223344556677889900aabbcc</IRN>
        <IRNACKNO>112610045678901</IRNACKNO>
        <IRNACKDATE>20261211</IRNACKDATE>
        <EWAYBILLDETAILS.LIST>
          <BILLNUMBER>541098765432</BILLNUMBER>
        </EWAYBILLDETAILS.LIST>
        <ALLLEDGERENTRIES.LIST>
          <LEDGERNAME>Kushal Tractors, Bhatapara</LEDGERNAME>
          <ISPARTYLEDGER>Yes</ISPARTYLEDGER>
          <AMOUNT>-145000.00</AMOUNT>
        </ALLLEDGERENTRIES.LIST>
        <ALLLEDGERENTRIES.LIST>
          <LEDGERNAME>Tanker Sales @ 18%</LEDGERNAME>
          <AMOUNT>145000.00</AMOUNT>
        </ALLLEDGERENTRIES.LIST>
      </VOUCHER>
    </COLLECTION></DATA></BODY></ENVELOPE>"""
    parsed_einv = parse_vouchers_xml(sample_einvoice_xml)
    assert len(parsed_einv) == 1
    assert parsed_einv[0].irn.startswith("4b3f1122")
    assert parsed_einv[0].irn_ack_no == "112610045678901"
    assert parsed_einv[0].irn_ack_date == date(2026, 12, 11)
    assert parsed_einv[0].eway_bill_no == "541098765432"

    # 2. Verify additive column migration on legacy tables lacking `live_alerts_enabled` & `irn`/`eway_bill_no`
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
        conn.execute(
            text(
                "CREATE TABLE vouchers ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "company_id INTEGER NOT NULL, "
                "guid VARCHAR(128) NOT NULL, "
                "voucher_date DATE NOT NULL, "
                "voucher_type VARCHAR(128) NOT NULL, "
                "base_voucher_type VARCHAR(64) NOT NULL, "
                "total_amount NUMERIC(18,2) NOT NULL DEFAULT 0, "
                "is_cancelled BOOLEAN NOT NULL DEFAULT 0, "
                "is_optional BOOLEAN NOT NULL DEFAULT 0, "
                "is_postdated BOOLEAN NOT NULL DEFAULT 0, "
                "is_deleted BOOLEAN NOT NULL DEFAULT 0)"
            )
        )
    init_db(eng_mig)
    np_cols = {c["name"] for c in inspect(eng_mig).get_columns("notification_preferences")}
    v_cols = {c["name"] for c in inspect(eng_mig).get_columns("vouchers")}
    assert "live_alerts_enabled" in np_cols
    assert {"irn", "irn_ack_no", "irn_ack_date", "eway_bill_no"}.issubset(v_cols)
    with eng_mig.connect() as conn:
        val = conn.execute(
            text("SELECT live_alerts_enabled FROM notification_preferences WHERE telegram_user_id = 999001")
        ).scalar_one()
        assert bool(val) is True
    eng_mig.dispose()

    # 3. Boot clean DB and run initial bulk sync (MUST emit 0 live alerts)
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
        assert repo.last_voucher_events == []

        # Users: 111111 (env), 222222 (owner, live ON), 333333 (live OFF, daily ON)
        repo.add_authorized_user(222222, full_name="Company Owner", role="owner")
        repo.add_authorized_user(333333, full_name="Daily Only User", role="owner")
        repo.update_notification_pref(333333, enabled=True, live_alerts_enabled=False)

    bot = _FakeTelegramBot()
    env_ids = {111111}
    ts = datetime(2026, 12, 11, 16, 19, tzinfo=IST)

    def _make_bill(alter: int, amt: Decimal, *, irn=None, ack=None, ewb=None, cancelled=False):
        return VoucherPayload(
            guid="LIVE-BILL-GUID-316",
            alter_id=alter,
            voucher_date=date(2026, 12, 11),
            voucher_type="GST Sales",
            voucher_number="KAI/26-27/316",
            party_ledger_name="Sharma Infrastructure Pvt Ltd",
            narration="Tanker dispatch confirmed",
            is_cancelled=cancelled,
            irn=irn,
            irn_ack_no=ack,
            irn_ack_date=date(2026, 12, 11) if ack else None,
            eway_bill_no=ewb,
            ledger_entries=[
                VoucherLedgerEntryPayload(
                    ledger_name="Sharma Infrastructure Pvt Ltd",
                    amount=-amt,
                    is_party_ledger=True,
                ),
                VoucherLedgerEntryPayload(
                    ledger_name="Sales - Steel & Hardware",
                    amount=amt,
                ),
            ],
            inventory_entries=[
                VoucherInventoryEntryPayload(
                    stock_item_name="TMT Steel Bars 12mm",
                    quantity=Decimal("1"),
                    unit="PCS",
                    rate=amt,
                    amount=amt,
                ),
            ],
        )

    # 4. Exact cashier workflow: Draft save (1.13L) -> Price edit (1.55L) -> Manager price edit (1.45L)
    #    ALL 3 have NO IRN / e-Way Bill yet -> MUST emit ZERO live Telegram alerts!
    for step_alter, step_amt in [
        (base_alter + 10, Decimal("113000.00")),
        (base_alter + 20, Decimal("155000.00")),
        (base_alter + 30, Decimal("145000.00")),
    ]:
        with get_db_session() as session:
            repo = TallyRepository(session)
            repo.sync_vouchers(
                VouchersSyncRequest(
                    company_guid=meta.guid,
                    vouchers=[_make_bill(step_alter, step_amt)],
                    max_vch_alter_id=step_alter,
                    chunk_label="delta",
                )
            )
            assert repo.last_voucher_events == [], "Un-invoiced draft/edit must NOT trigger live alert!"

    # 5. Non-Sales entries (Receipts / Payments / Purchases) MUST stay silent during the day (sent in 7:30 PM PDF only!)
    new_rcpt = VoucherPayload(
        guid="LIVE-RCPT-GUID-768",
        alter_id=base_alter + 35,
        voucher_date=date(2026, 12, 11),
        voucher_type="Receipt",
        voucher_number="768",
        party_ledger_name="Sharma Infrastructure Pvt Ltd",
        ledger_entries=[
            VoucherLedgerEntryPayload(ledger_name="HDFC Bank Current A/c", amount=Decimal("-100000.00")),
            VoucherLedgerEntryPayload(
                ledger_name="Sharma Infrastructure Pvt Ltd",
                amount=Decimal("100000.00"),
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
                max_vch_alter_id=base_alter + 35,
                chunk_label="delta",
            )
        )
        assert repo.last_voucher_events == []

    # 6. Cashier clicks Generate e-Invoice at 4:19 PM (IRN + Ack No stamped!) -> fires ONCE!
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[
                    _make_bill(
                        base_alter + 40,
                        Decimal("145000.00"),
                        irn="4b3f11223344556677889900aabbccddeeff",
                        ack="112610045678901",
                    )
                ],
                max_vch_alter_id=base_alter + 40,
                chunk_label="delta",
            )
        )
        fin_events = list(repo.last_voucher_events)

    assert len(fin_events) == 1
    assert fin_events[0]["action"] == "finalized_invoice"
    assert fin_events[0]["amount"] == 145000.0
    sent_cnt = await dispatch_live_tally_events(bot, env_ids, fin_events, current_ist=ts)
    assert sent_cnt == 2
    assert len(bot.photos) == 2
    assert {p["chat_id"] for p in bot.photos} == {111111, 222222}  # 333333 skipped!
    assert bot.photos[0]["data"].startswith(b"\x89PNG\r\n\x1a\n")
    txt = bot.photos[0]["caption"]
    assert "Sales Invoice Finalized" in txt
    assert "KAI/26-27/316" in txt
    assert "₹1,45,000.00" in txt
    assert "112610045678901" in txt
    assert "[B/S]" not in txt  # Simplified live caption stays clean & jargon-free!

    # 7. Adding e-Way Bill 30s later with NO amount/party change -> MUST NOT send a duplicate alert!
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[
                    _make_bill(
                        base_alter + 50,
                        Decimal("145000.00"),
                        irn="4b3f11223344556677889900aabbccddeeff",
                        ack="112610045678901",
                        ewb="541098765432",
                    )
                ],
                max_vch_alter_id=base_alter + 50,
                chunk_label="delta",
            )
        )
        assert repo.last_voucher_events == []

    # 8. Cancelling an already-finalized invoice -> DOES notify owner!
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid=meta.guid,
                vouchers=[
                    _make_bill(
                        base_alter + 60,
                        Decimal("145000.00"),
                        irn="4b3f11223344556677889900aabbccddeeff",
                        ack="112610045678901",
                        ewb="541098765432",
                        cancelled=True,
                    )
                ],
                max_vch_alter_id=base_alter + 60,
                chunk_label="delta",
            )
        )
        cancel_events = list(repo.last_voucher_events)
    assert len(cancel_events) == 1 and cancel_events[0]["action"] == "cancelled"
    assert "Sales Invoice Cancelled" in format_live_tally_alert(cancel_events, current_ist=ts)

    # 9. Deleting a Receipt via reconcile -> silent (Receipts/Payments/Purchases stay in 7:30 PM PDF!)
    keep_guids = [v.guid for v in vchs] + ["LIVE-BILL-GUID-316"]
    with get_db_session() as session:
        repo = TallyRepository(session)
        _, del_cnt, _ = repo.reconcile_vouchers(
            ReconcileVouchersRequest(company_guid=meta.guid, active_guids=keep_guids)
        )
        assert del_cnt == 1
        assert repo.last_voucher_events == []

    # 10. Multi-invoice grouping (8 finalized invoices -> 1 compact summary + valid grouped PNG card)
    from backend.visuals.charts import render_live_invoice_card_png

    many_events = [dict(fin_events[0], voucher_number=f"KAI/{i}") for i in range(1, 9)]
    grouped_msg = format_live_tally_alert(many_events, current_ist=ts)
    assert "8 Sales Invoices Finalized" in grouped_msg
    assert "and 3 more" in grouped_msg
    grouped_png = render_live_invoice_card_png(many_events, "4:19 PM IST")
    assert grouped_png is not None and grouped_png.startswith(b"\x89PNG\r\n\x1a\n")

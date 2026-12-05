"""Regression tests for exact Tally accounting accuracy & self-healing read-only sync."""

from __future__ import annotations

import threading
import time
from datetime import date
from decimal import Decimal

import httpx
import pytest
import uvicorn
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.accounting.engine import TallyAccountingEngine
from backend.config import get_settings
from backend.db.engine import build_engine, get_db_session, init_db, reset_engine
from backend.db.repository import TallyRepository
from backend.db.schema import Company, Ledger, Voucher
from backend.main import create_app
from shared.models import (
    CompanySyncMeta,
    LedgerPayload,
    MastersSyncRequest,
    StockItemPayload,
    VoucherInventoryEntryPayload,
    VoucherLedgerEntryPayload,
    VoucherPayload,
    VouchersSyncRequest,
)
from sync_agent.agent import TallySyncAgent, _merge_dates_to_windows
from sync_agent.config import AgentConfig
from sync_agent.tally_xml import (
    assert_readonly_tally_xml,
    build_voucher_guids_xml,
    build_vouchers_xml,
    parse_companies_xml,
    parse_masters_xml,
    parse_voucher_guids_with_dates_xml,
    parse_vouchers_xml,
)
from tally_simulator.server import (
    TallySimulatorState,
    _render_companies_xml,
    _render_masters_xml,
    _render_vouchers_xml,
    create_simulator_app,
)


def _boot(app, port: int) -> uvicorn.Server:
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(50):
        try:
            httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.4)
            return srv
        except Exception:
            try:
                httpx.get(f"http://127.0.0.1:{port}/sim/status", timeout=0.4)
                return srv
            except Exception:
                time.sleep(0.1)
    return srv


def test_parse_vouchers_never_double_counts_allinventory_and_inventory_tags():
    """If Tally emits BOTH ALLINVENTORYENTRIES.LIST and INVENTORYENTRIES.LIST, parse ONLY once."""
    raw = """<ENVELOPE><BODY><DATA><COLLECTION>
      <VOUCHER VCHTYPE="Sales">
        <GUID>dup-inv-001</GUID>
        <MASTERID>501</MASTERID>
        <ALTERID>900</ALTERID>
        <DATE>20261120</DATE>
        <VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>
        <VOUCHERNUMBER>INV/501</VOUCHERNUMBER>
        <PARTYLEDGERNAME>Agro Buyer</PARTYLEDGERNAME>
        <LEDGERENTRIES.LIST>
          <LEDGERNAME>Agro Buyer</LEDGERNAME>
          <ISPARTYLEDGER>Yes</ISPARTYLEDGER>
          <AMOUNT>-118000.00</AMOUNT>
        </LEDGERENTRIES.LIST>
        <LEDGERENTRIES.LIST>
          <LEDGERNAME>Output IGST @ 18%</LEDGERNAME>
          <AMOUNT>18000.00</AMOUNT>
        </LEDGERENTRIES.LIST>
        <ALLINVENTORYENTRIES.LIST>
          <STOCKITEMNAME>Tractor Trolley 10T</STOCKITEMNAME>
          <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
          <RATE>100000.00/Nos</RATE>
          <AMOUNT>100000.00</AMOUNT>
          <BILLEDQTY>1 Nos</BILLEDQTY>
          <ACCOUNTINGALLOCATIONS.LIST>
            <LEDGERNAME>Sales Account</LEDGERNAME>
            <AMOUNT>100000.00</AMOUNT>
          </ACCOUNTINGALLOCATIONS.LIST>
        </ALLINVENTORYENTRIES.LIST>
        <INVENTORYENTRIES.LIST>
          <STOCKITEMNAME>Tractor Trolley 10T</STOCKITEMNAME>
          <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
          <RATE>100000.00/Nos</RATE>
          <AMOUNT>100000.00</AMOUNT>
          <BILLEDQTY>1 Nos</BILLEDQTY>
          <ACCOUNTINGALLOCATIONS.LIST>
            <LEDGERNAME>Sales Account</LEDGERNAME>
            <AMOUNT>100000.00</AMOUNT>
          </ACCOUNTINGALLOCATIONS.LIST>
        </INVENTORYENTRIES.LIST>
      </VOUCHER>
    </COLLECTION></DATA></BODY></ENVELOPE>"""

    vouchers = parse_vouchers_xml(raw)
    assert len(vouchers) == 1
    v = vouchers[0]
    # Must NOT double-count inventory or accounting allocations!
    assert len(v.inventory_entries) == 1
    assert v.inventory_entries[0].quantity == Decimal("1")
    assert v.inventory_entries[0].amount == Decimal("100000.00")
    assert len(v.ledger_entries) == 3
    assert sum(e.amount for e in v.ledger_entries) == Decimal("0.00")


def test_build_vouchers_xml_omits_redundant_inventoryentries_and_passes_readonly_firewall():
    xml_delta = build_vouchers_xml(
        "KUSHAL AGRO INDUSTRIES (2026-2027)",
        from_date=date(2026, 4, 1),
        to_date=date(2027, 3, 31),
        min_alter_id=34000,
    )
    assert_readonly_tally_xml(xml_delta)
    assert "<SVFROMDATE>20260401</SVFROMDATE>" in xml_delta
    assert "<SVTODATE>20270331</SVTODATE>" in xml_delta
    assert "ChangedVouchersFilter" in xml_delta
    assert "ALLINVENTORYENTRIES.*" in xml_delta
    assert ", INVENTORYENTRIES.*" not in xml_delta

    # Chunked date-range export (min_alter_id=0) uses Tally's universal DD-MMM-YYYY TDL literal
    xml_chunk = build_vouchers_xml(
        "KUSHAL AGRO INDUSTRIES (2026-2027)",
        from_date=date(2026, 4, 1),
        to_date=date(2026, 4, 7),
    )
    assert_readonly_tally_xml(xml_chunk)
    assert '$$Date:"01-Apr-2026"' in xml_chunk
    assert '$$Date:"07-Apr-2026"' in xml_chunk

    xml_guids = build_voucher_guids_xml("KUSHAL AGRO INDUSTRIES (2026-2027)")
    assert_readonly_tally_xml(xml_guids)
    assert "<NATIVEMETHOD>GUID, DATE</NATIVEMETHOD>" in xml_guids
    assert "GuidFromDateFilter" not in xml_guids

    parsed = parse_voucher_guids_with_dates_xml(
        "<ENVELOPE><VOUCHER><GUID>g1</GUID><DATE>20260512</DATE></VOUCHER></ENVELOPE>"
    )
    assert parsed == {"g1": date(2026, 5, 12)}


def test_non_accounting_vouchers_postdated_and_credit_notes_in_item_sales():
    """Memo, Orders, Delivery Notes & Post-dated vouchers MUST NOT distort Cash, Sales, or Salary."""
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with Session() as session:
        sim = TallySimulatorState()
        repo = TallyRepository(session)
        meta = parse_companies_xml(_render_companies_xml(sim))[0]  # Bharat Steel
        sc = sim.companies[meta.name]
        repo.sync_masters(parse_masters_xml(_render_masters_xml(sc), meta, is_full_sync=True))
        vchs = parse_vouchers_xml(_render_vouchers_xml(sc))
        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=vchs, max_vch_alter_id=meta.last_vch_alter_id)
        )
        session.commit()

        eng = TallyAccountingEngine(session)
        cash_before = eng.get_cash_and_bank_balances("Bharat Steel", as_of_date=date(2026, 12, 1))["consolidated"]["total_cash"]
        sales_before = eng.get_profit_and_loss("Bharat Steel", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))["trading_account"]["sales"]
        sal_before = eng.get_ledger_statement("Bharat Steel", "Staff Salaries", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))["period_debit"]
        item_before = {
            r["item_name"]: (r["quantity"], r["amount"])
            for r in eng.get_sales_purchase_summary("Bharat Steel", mode="sales", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1), group_by="item")["breakdown"]
        }

        # Inject Memo (₹40L fake cash!), Sales Order (₹10L), Delivery Note, Post-dated salary (₹2L)
        noise_vouchers = [
            VoucherPayload(
                guid="memo-cash-40l",
                alter_id=99001,
                voucher_date=date(2026, 11, 10),
                voucher_type="Memo",
                voucher_number="MEMO/1",
                ledger_entries=[
                    VoucherLedgerEntryPayload(ledger_name="Cash", amount=Decimal("-4000000.00")),
                    VoucherLedgerEntryPayload(ledger_name="Sales - Steel & Hardware", amount=Decimal("4000000.00")),
                ],
            ),
            VoucherPayload(
                guid="so-10l",
                alter_id=99002,
                voucher_date=date(2026, 11, 12),
                voucher_type="Sales Order",
                voucher_number="SO/1",
                ledger_entries=[
                    VoucherLedgerEntryPayload(ledger_name="Sharma Infrastructure Pvt Ltd", amount=Decimal("-1000000.00")),
                    VoucherLedgerEntryPayload(ledger_name="Sales - Steel & Hardware", amount=Decimal("1000000.00")),
                ],
            ),
            VoucherPayload(
                guid="postdated-sal-2l",
                alter_id=99003,
                voucher_date=date(2026, 11, 15),
                voucher_type="Payment",
                voucher_number="PAY/PD/1",
                is_postdated=True,
                ledger_entries=[
                    VoucherLedgerEntryPayload(ledger_name="Staff Salaries", amount=Decimal("-200000.00")),
                    VoucherLedgerEntryPayload(ledger_name="Cash", amount=Decimal("200000.00")),
                ],
            ),
        ]
        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=noise_vouchers, max_vch_alter_id=99003)
        )
        session.commit()

        # Verify ZERO distortion on Cash, Sales, Salary, and Balance Sheet!
        cash_after = eng.get_cash_and_bank_balances("Bharat Steel", as_of_date=date(2026, 12, 1))["consolidated"]["total_cash"]
        sales_after = eng.get_profit_and_loss("Bharat Steel", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))["trading_account"]["sales"]
        sal_after = eng.get_ledger_statement("Bharat Steel", "Staff Salaries", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))["period_debit"]
        assert cash_after == cash_before
        assert sales_after == sales_before
        assert sal_after == sal_before

        # Now add a Credit Note (Sales Return of 2 MT TMT Steel Bar 12mm worth ₹1,20,000)
        tmt_qty_before, tmt_amt_before = item_before["TMT Steel Bar 12mm"]
        cn = VoucherPayload(
            guid="cn-return-001",
            alter_id=99004,
            voucher_date=date(2026, 11, 20),
            voucher_type="Credit Note",
            voucher_number="CN/001",
            party_ledger_name="Sharma Infrastructure Pvt Ltd",
            ledger_entries=[
                VoucherLedgerEntryPayload(ledger_name="Sales - Steel & Hardware", amount=Decimal("-120000.00")),
                VoucherLedgerEntryPayload(ledger_name="Sharma Infrastructure Pvt Ltd", amount=Decimal("120000.00")),
            ],
            inventory_entries=[
                VoucherInventoryEntryPayload(
                    stock_item_name="TMT Steel Bar 12mm",
                    is_inward=True,
                    quantity=Decimal("2"),
                    unit="MT",
                    rate=Decimal("60000.00"),
                    amount=Decimal("120000.00"),
                )
            ],
        )
        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=[cn], max_vch_alter_id=99004)
        )
        session.commit()

        item_after = {
            r["item_name"]: (r["quantity"], r["amount"])
            for r in eng.get_sales_purchase_summary("Bharat Steel", mode="sales", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1), group_by="item")["breakdown"]
        }
        # Credit Note MUST reduce quantity by 2 MT and value by ₹1,20,000 (not add!)
        assert item_after["TMT Steel Bar 12mm"][0] == pytest.approx(tmt_qty_before - 2.0)
        assert item_after["TMT Steel Bar 12mm"][1] == pytest.approx(tmt_amt_before - 120000.0)


def test_ledger_rename_matched_by_guid_preserves_history_and_checkpoint_hold():
    """Renaming a ledger in Tally (same GUID) updates in-place; advance_checkpoint=False holds alter_id."""
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with Session() as session:
        repo = TallyRepository(session)
        meta = CompanySyncMeta(guid="comp-ren-1", name="Test Agro", books_from=date(2026, 4, 1))
        repo.sync_masters(
            MastersSyncRequest(
                company=meta,
                ledgers=[
                    LedgerPayload(guid="ldg-cash", name="Cash", parent_name="Cash-in-Hand", opening_balance=Decimal("-500000.00")),
                    LedgerPayload(guid="ldg-emp-1", name="Ramesh Salary", parent_name="Indirect Expenses", opening_balance=Decimal("0.00")),
                ],
                is_full_sync=True,
            )
        )
        # Push intermediate chunk with advance_checkpoint=False -> last_vch_alter_id MUST stay 0!
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid="comp-ren-1",
                vouchers=[
                    VoucherPayload(
                        guid="v-sal-1",
                        alter_id=500,
                        voucher_date=date(2026, 5, 1),
                        voucher_type="Payment",
                        ledger_entries=[
                            VoucherLedgerEntryPayload(ledger_name="Ramesh Salary", amount=Decimal("-25000.00")),
                            VoucherLedgerEntryPayload(ledger_name="Cash", amount=Decimal("25000.00")),
                        ],
                    )
                ],
                max_vch_alter_id=500,
                advance_checkpoint=False,
            )
        )
        session.commit()

        comp = session.execute(select(Company).where(Company.guid == "comp-ren-1")).scalar_one()
        assert comp.last_vch_alter_id == 0

        # Now rename "Ramesh Salary" -> "Ramesh Kumar Salary A/c" keeping the same Tally GUID
        repo.sync_masters(
            MastersSyncRequest(
                company=meta,
                ledgers=[
                    LedgerPayload(guid="ldg-emp-1", name="Ramesh Kumar Salary A/c", parent_name="Indirect Expenses", alter_id=10),
                ],
                is_full_sync=False,
            )
        )
        session.commit()

        ledgers = list(session.execute(select(Ledger).where(Ledger.company_id == comp.id)).scalars())
        names = [l.name for l in ledgers]
        assert "Ramesh Kumar Salary A/c" in names
        assert "Ramesh Salary" not in names  # No duplicate split row!

        eng = TallyAccountingEngine(session)
        stmt = eng.get_ledger_statement("Test Agro", "Ramesh Kumar Salary A/c", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))
        assert stmt["period_debit"] == 25000.0
        assert stmt["total_transactions"] == 1


def test_merge_dates_to_windows_groups_compactly():
    dates = [date(2026, 4, 2), date(2026, 4, 5), date(2026, 4, 8), date(2026, 6, 15), date(2026, 6, 18)]
    windows = _merge_dates_to_windows(dates, max_span_days=7)
    assert windows == [
        (date(2026, 4, 2), date(2026, 4, 8)),
        (date(2026, 6, 15), date(2026, 6, 18)),
    ]


def test_query_tally_retries_transient_winerror_10054(monkeypatch):
    """TallyPrime dropping an idle socket (WinError 10054 / ConnectionResetError) must retry cleanly."""
    cfg = AgentConfig(tally_endpoints=["http://127.0.0.1:9000"])
    agent = TallySyncAgent(cfg)
    calls = {"n": 0}

    class _FakeResp:
        text = "<ENVELOPE><OK/></ENVELOPE>"

        def raise_for_status(self):
            return None

    def _flaky_post(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host")
        return _FakeResp()

    monkeypatch.setattr(agent._tally_client, "post", _flaky_post)
    monkeypatch.setattr("sync_agent.agent.time.sleep", lambda _s: None)
    try:
        out = agent._query_tally(
            "http://127.0.0.1:9000",
            build_vouchers_xml("Demo Co", from_date=date(2026, 4, 1), to_date=date(2026, 4, 7)),
            timeout=10.0,
            retries=3,
        )
        assert out == "<ENVELOPE><OK/></ENVELOPE>"
        assert calls["n"] == 2
    finally:
        agent.close()


def test_balance_sheet_tallies_to_zero_with_manual_stock_in_hand_ledger_and_partial_stock_items():
    """Reproduces Kushal Agro's exact setup: ₹5.20 Cr Stock-in-Hand ledger + partial ₹3.27L StockItems."""
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with Session() as session:
        repo = TallyRepository(session)
        meta = CompanySyncMeta(guid="comp-stock-mode", name="Kushal Agro Test", books_from=date(2026, 4, 1))
        repo.sync_masters(
            MastersSyncRequest(
                company=meta,
                ledgers=[
                    LedgerPayload(
                        guid="ldg-cap",
                        name="Capital Account",
                        parent_name="Capital Account",
                        opening_balance=Decimal("52954308.00"),  # Cr
                    ),
                    LedgerPayload(
                        guid="ldg-cash",
                        name="Cash",
                        parent_name="Cash-in-Hand",
                        opening_balance=Decimal("-1000000.00"),  # Dr ₹10L
                    ),
                    LedgerPayload(
                        guid="ldg-stock",
                        name="Taxpaid Goods Stock",
                        parent_name="Stock-in-Hand",
                        opening_balance=Decimal("-51954308.00"),  # Dr ₹5,19,54,308.00
                    ),
                    LedgerPayload(
                        guid="ldg-sales",
                        name="Sales Account",
                        parent_name="Sales Accounts",
                        opening_balance=Decimal("0.00"),
                    ),
                ],
                stock_items=[
                    StockItemPayload(
                        guid="si-1",
                        name="PLOUGH",
                        parent_name="Primary",
                        base_unit="PCS",
                        opening_qty=Decimal("6"),
                        opening_value=Decimal("279890.48"),
                        closing_qty=Decimal("8"),
                        closing_value=Decimal("326890.48"),
                    )
                ],
                is_full_sync=True,
            )
        )
        repo.sync_vouchers(
            VouchersSyncRequest(
                company_guid="comp-stock-mode",
                vouchers=[
                    VoucherPayload(
                        guid="v-1",
                        alter_id=10,
                        voucher_date=date(2026, 6, 1),
                        voucher_type="Sales",
                        ledger_entries=[
                            VoucherLedgerEntryPayload(ledger_name="Cash", amount=Decimal("-500000.00")),
                            VoucherLedgerEntryPayload(ledger_name="Sales Account", amount=Decimal("500000.00")),
                        ],
                    )
                ],
                max_vch_alter_id=10,
            )
        )
        session.commit()

        eng = TallyAccountingEngine(session)
        tb = eng.get_trial_balance("Kushal Agro Test", to_date=date(2026, 12, 4))
        assert tb["is_balanced"] is True
        assert tb["difference"] == 0.0

        bs = eng.get_balance_sheet("Kushal Agro Test", as_of_date=date(2026, 12, 4))
        assert bs["balance_check"]["is_tallied"] is True, f"BS diff: {bs['balance_check']}"
        assert bs["balance_check"]["difference"] == 0.0
        # Total assets = ₹5,19,54,308 stock + ₹15,00,000 cash = ₹5,34,54,308
        assert bs["assets"]["total"] == pytest.approx(53454308.0)


def test_reconcile_empty_active_guids_safety_guard():
    """An empty active_guids response MUST NOT wipe a populated company (>10 vouchers)."""
    from shared.models import ReconcileVouchersRequest

    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with Session() as session:
        sim = TallySimulatorState()
        repo = TallyRepository(session)
        meta = parse_companies_xml(_render_companies_xml(sim))[0]  # Bharat Steel (>10 vouchers)
        sc = sim.companies[meta.name]
        repo.sync_masters(parse_masters_xml(_render_masters_xml(sc), meta, is_full_sync=True))
        vchs = parse_vouchers_xml(_render_vouchers_xml(sc))
        assert len(vchs) > 10
        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=vchs, max_vch_alter_id=meta.last_vch_alter_id)
        )
        session.commit()

        _comp, deleted, missing = repo.reconcile_vouchers(
            ReconcileVouchersRequest(company_guid=meta.guid, active_guids=[])
        )
        session.commit()
        assert deleted == 0
        assert missing == []

        still_active = list(
            session.execute(
                select(Voucher).where(Voucher.is_deleted.is_(False))
            ).scalars()
        )
        assert len(still_active) == len(vchs)


def test_reconcile_self_heals_missing_vouchers_end_to_end(tmp_path):
    """Simulate missing vouchers in Cloud DB (from an earlier skipped chunk) -> reconcile auto-heals them!"""
    db_file = tmp_path / "heal_e2e.db"
    reset_engine(f"sqlite:///{db_file.as_posix()}")
    init_db()

    sim_state = TallySimulatorState()
    sim_srv = _boot(create_simulator_app(sim_state), 29011)
    api_srv = _boot(create_app(), 28011)

    try:
        cfg = AgentConfig(
            agent_id="heal-test-agent",
            cloud_api_url="http://127.0.0.1:28011",
            sync_api_key=get_settings().sync_api_key,
            tally_endpoints=["http://127.0.0.1:29011"],
            reconcile_interval_minutes=0,
            inter_chunk_delay_seconds=0.0,
        )
        agent = TallySyncAgent(cfg)

        # 1. Clean initial sync
        res1 = agent.run_cycle()
        assert res1["tally_online"] is True

        # 2. Simulate 2 vouchers missing in Cloud DB (hard-deleted from DB as if skipped during initial sync)
        with get_db_session() as session:
            bharat = session.execute(
                select(Company).where(Company.name.like("%Bharat Steel%"))
            ).scalar_one()
            v_list = list(
                session.execute(
                    select(Voucher).where(Voucher.company_id == bharat.id, Voucher.is_deleted.is_(False))
                ).scalars()
            )
            orig_count = len(v_list)
            assert orig_count >= 5
            for victim in v_list[:2]:
                session.delete(victim)
            session.commit()

        # 3. Next cycle: ALTVCHID unchanged, so delta skips — reconciliation MUST detect & self-heal the 2 missing vouchers!
        res2 = agent.run_cycle()
        bharat_stats = next(c for c in res2["companies_synced"] if "Bharat" in c["company"])
        assert bharat_stats["reconciled_healed"] == 2

        # 4. Verify exact voucher count restored and Balance Sheet tallies to ₹0.00!
        with get_db_session() as session:
            bharat = session.execute(
                select(Company).where(Company.name.like("%Bharat Steel%"))
            ).scalar_one()
            restored_count = len(
                list(
                    session.execute(
                        select(Voucher).where(Voucher.company_id == bharat.id, Voucher.is_deleted.is_(False))
                    ).scalars()
                )
            )
            assert restored_count == orig_count
            bs = TallyAccountingEngine(session).get_balance_sheet("Bharat Steel", as_of_date=date(2026, 12, 1))
            assert bs["balance_check"]["is_tallied"] is True
            assert bs["balance_check"]["difference"] == 0.0

        # 5. Run --full-resync (force_full=True) over ALL existing vouchers -> zero duplicates, BS stays ₹0.00!
        res_full = agent.run_cycle(force_full=True)
        bharat_full = next(c for c in res_full["companies_synced"] if "Bharat" in c["company"])
        assert "error" not in bharat_full
        assert bharat_full["vouchers_synced"] == orig_count
        with get_db_session() as session:
            eng = TallyAccountingEngine(session)
            bs2 = eng.get_balance_sheet("Bharat Steel", as_of_date=date(2026, 12, 1))
            assert bs2["balance_check"]["is_tallied"] is True
            assert bs2["balance_check"]["difference"] == 0.0
            pnl2 = eng.get_profit_and_loss("Bharat Steel", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))
            assert pnl2["trading_account"]["sales"] == 5980000.0

        agent.close()
    finally:
        sim_srv.should_exit = True
        api_srv.should_exit = True

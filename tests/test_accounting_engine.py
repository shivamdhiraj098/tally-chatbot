"""Audit-grade tests for Multi-Company Accounting Engine (Balance Sheet, P&L, Ageing, GST, SQL Guard)."""

from datetime import date
from decimal import Decimal

import pytest

from backend.accounting.engine import TallyAccountingEngine
from backend.db.engine import build_engine, init_db
from backend.db.repository import TallyRepository
from sqlalchemy.orm import sessionmaker
from sync_agent.tally_xml import parse_companies_xml, parse_masters_xml, parse_vouchers_xml
from tally_simulator.server import (
    TallySimulatorState,
    _render_companies_xml,
    _render_masters_xml,
    _render_vouchers_xml,
)


@pytest.fixture
def seeded_session():
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()

    sim = TallySimulatorState()
    repo = TallyRepository(session)
    comps_meta = parse_companies_xml(_render_companies_xml(sim), source_host="http://sim:9000")
    for meta in comps_meta:
        sim_comp = sim.companies[meta.name]
        mst_req = parse_masters_xml(_render_masters_xml(sim_comp), meta, is_full_sync=True)
        repo.sync_masters(mst_req)
        vchs = parse_vouchers_xml(_render_vouchers_xml(sim_comp))
        from shared.models import VouchersSyncRequest

        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=vchs, max_vch_alter_id=meta.last_vch_alter_id)
        )
    session.commit()
    yield session
    session.close()
    engine.dispose()


def test_all_three_companies_balance_sheets_tally_to_zero(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    for name in ("Bharat Steel", "Shree Ganesh", "Apex Logistics"):
        bs = eng.get_balance_sheet(name, as_of_date=date(2026, 12, 1))
        assert "error" not in bs
        assert bs["balance_check"]["is_tallied"] is True, f"{name} BS failed: {bs['balance_check']}"
        assert bs["balance_check"]["difference"] == 0.0


def test_trial_balance_is_balanced_for_all_companies(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    for name in ("Bharat Steel", "Shree Ganesh", "Apex Logistics"):
        tb = eng.get_trial_balance(name, to_date=date(2026, 12, 1))
        assert tb["is_balanced"] is True
        assert tb["difference"] == 0.0


def test_cancelled_voucher_is_excluded_from_sales(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    pnl = eng.get_profit_and_loss("Bharat Steel", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))
    # Actual taxable sales: 12L + 9.6L + 8.5L + 7.2L + 13.5L + 9L = 59,80,000 (cancelled 9,99,999 MUST be excluded!)
    assert pnl["trading_account"]["sales"] == 5980000.0


def test_nested_custom_group_debtors_and_ageing_buckets(seeded_session):
    """Debtors under 'Current Assets > Sundry Debtors > North/West Zone Debtors' must resolve accurately."""
    eng = TallyAccountingEngine(seeded_session)
    rec = eng.get_outstanding_bills("Bharat Steel", report_type="receivables", as_of_date=date(2026, 12, 1))
    assert rec["party_count"] == 4
    # Overdue > 90 days must include Sharma Infra bill BS/26-27/001 (₹4,16,000 pending)
    over_90 = rec["billwise_ageing"]["over_90_days"]["amount"]
    assert over_90 == 416000.0

    rec_30 = eng.get_outstanding_bills(
        "Bharat Steel", report_type="receivables", as_of_date=date(2026, 12, 1), min_overdue_days=30
    )
    party_names = {p["party_name"] for p in rec_30["top_parties"]}
    assert "Sharma Infrastructure Pvt Ltd" in party_names
    assert "Metro Hardware Syndicate" in party_names
    assert "Apex Construction Co" in party_names


def test_consolidated_cash_bank_includes_bank_od(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    cb = eng.get_cash_and_bank_balances(None, as_of_date=date(2026, 12, 1))
    assert len(cb["companies"]) == 3
    # Shree Ganesh has Axis Bank CC/OD A/c (negative available liquid balance = -6,45,000)
    assert cb["consolidated"]["total_od_net"] == -645000.0


def test_fuzzy_ledger_statement_running_balance(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    stmt = eng.get_ledger_statement("Bharat", "Sharma Infra", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))
    assert stmt["ledger_name"] == "Sharma Infrastructure Pvt Ltd"
    assert stmt["total_transactions"] == 3  # 2 sales + 1 receipt
    assert "Dr" in stmt["closing_balance"]


def test_gst_summary(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    gst = eng.get_gst_summary("Bharat Steel", from_date=date(2026, 4, 1), to_date=date(2026, 12, 1))
    assert gst["output_gst"] > 0
    assert gst["input_gst_credit"] > 0
    assert gst["net_gst_payable"] == round(gst["output_gst"] - gst["input_gst_credit"], 2)


def test_readonly_sql_blocks_mutations_and_allows_select(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    ok = eng.run_safe_readonly_sql("SELECT name FROM companies ORDER BY name")
    assert ok["row_count"] == 3

    for bad_sql in [
        "DELETE FROM vouchers",
        "UPDATE ledgers SET opening_balance = 0",
        "DROP TABLE companies",
        "SELECT * FROM companies; DROP TABLE ledgers",
        "SELECT * FROM companies -- comment",
        "PRAGMA table_info(companies)",
    ]:
        res = eng.run_safe_readonly_sql(bad_sql)
        assert "error" in res

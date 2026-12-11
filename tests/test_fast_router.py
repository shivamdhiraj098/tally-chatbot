"""Tests for Zero-AI Instant Natural-Language Router (English, Hindi, Hinglish, typos & visual attachment)."""

import pytest
from sqlalchemy.orm import sessionmaker

from backend.ai.fast_router import try_fast_route
from backend.db.engine import build_engine, init_db
from backend.db.repository import TallyRepository
from shared.models import VouchersSyncRequest
from sync_agent.tally_xml import parse_companies_xml, parse_masters_xml, parse_vouchers_xml
from tally_simulator.server import (
    TallySimulatorState,
    _render_companies_xml,
    _render_masters_xml,
    _render_vouchers_xml,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def single_company_session():
    """Matches real production setup with 1 synced company (e.g. Kushal Agro Industries)."""
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()

    sim = TallySimulatorState()
    repo = TallyRepository(session)
    meta = parse_companies_xml(_render_companies_xml(sim))[0]  # Bharat Steel only
    sc = sim.companies[meta.name]
    repo.sync_masters(parse_masters_xml(_render_masters_xml(sc), meta, is_full_sync=True))
    vchs = parse_vouchers_xml(_render_vouchers_xml(sc))
    repo.sync_vouchers(
        VouchersSyncRequest(company_guid=meta.guid, vouchers=vchs, max_vch_alter_id=meta.last_vch_alter_id)
    )
    session.commit()
    yield session
    session.close()
    engine.dispose()


@pytest.mark.parametrize(
    "query,expected_substring",
    [
        ("Stament all debtors", "Receivables"),
        ("all debtors overdue 30 days", "Receivables"),
        ("kis se paisa lena hai", "Receivables"),
        ("all creditors", "Payables"),
        ("Sharma infra ledger", "Sharma Infrastructure Pvt Ltd"),
        ("Patel builders ka khata", "Patel Builders & Developers"),
        ("Sharma Infrastructure", "Sharma Infrastructure Pvt Ltd"),
        ("Today's entries ?", "Daybook"),
        ("aaj ki entry", "Daybook"),
        ("Cash balance", "Cash & Bank"),
        ("bank me kitna paisa hai", "Cash & Bank"),
        ("Profit and loss", "Profit & Loss"),
        ("Balance sheet", "Balance Sheet"),
        ("total sales", "Sales"),
        ("gst payable", "GST Summary"),
        ("stock summary", "Stock Summary"),
        ("show dashboard", "Dashboard"),
    ],
)
def test_fast_router_handles_everyday_queries_with_zero_ai_and_png(
    single_company_session, query, expected_substring
):
    res = try_fast_route(single_company_session, query)
    assert res is not None, f"Fast router did not match: {query!r}"
    text, media = res
    assert expected_substring.lower() in text.lower()
    assert len(media) == 1
    assert media[0][0].startswith(PNG_MAGIC)


@pytest.mark.parametrize(
    "complex_query",
    [
        "Compare October vs November sales and explain why profit changed",
        "Which month had the highest sales between May and October?",
        "Explain the difference in our expenses",
    ],
)
def test_complex_analytical_queries_pass_through_to_gemini(single_company_session, complex_query):
    assert try_fast_route(single_company_session, complex_query) is None


def test_daily_billing_and_entries_by_account_format(single_company_session):
    from backend.accounting.engine import TallyAccountingEngine
    from backend.ai.tools import build_gemini_tools, execute_tool

    # 1. Engine get_daily_billing returns bill count + per-bill products
    eng = TallyAccountingEngine(single_company_session)
    bill = eng.get_daily_billing("Bharat Steel")
    assert "error" not in bill
    assert bill["bill_count"] >= 1
    assert bill["unique_product_count"] >= 1
    assert any(len(b["products"]) >= 1 for b in bill["bills"])

    # 2. Enriched get_daybook returns accounts + Balance Sheet / Profit & Loss statement classification
    db = eng.get_daybook("Bharat Steel")
    assert "error" not in db
    assert db["total_vouchers"] >= 1
    assert "summary_by_statement" in db
    v0 = db["vouchers"][0]
    assert len(v0["accounts"]) >= 2
    assert all(a["statement"] in ("Balance Sheet", "Profit & Loss") for a in v0["accounts"])

    # 3. Fast router answers both exact user prompts with 0 Gemini calls + PNG visual
    res_bill = try_fast_route(single_company_session, "todays billing with product name")
    assert res_bill is not None
    txt_b, media_b = res_bill
    assert "daily billing" in txt_b.lower()
    assert "total bills" in txt_b.lower()
    assert len(media_b) == 1 and media_b[0][0].startswith(PNG_MAGIC)

    res_cnt = try_fast_route(single_company_session, "how many bills today?")
    assert res_cnt is not None
    assert "total bills" in res_cnt[0].lower()

    res_ent = try_fast_route(
        single_company_session, "how many entries made today and in which account?"
    )
    assert res_ent is not None
    txt_e, media_e = res_ent
    assert "daybook" in txt_e.lower()
    assert "balance sheet" in txt_e.lower() or "profit & loss" in txt_e.lower()
    assert len(media_e) == 1 and media_e[0][0].startswith(PNG_MAGIC)

    # 4. Gemini tool schema & dispatcher include get_daily_billing
    tool_names = {fd.name for fd in build_gemini_tools()[0].function_declarations}
    assert "get_daily_billing" in tool_names
    t_res = execute_tool(single_company_session, "get_daily_billing", {"company_name": "Bharat Steel"})
    assert t_res["bill_count"] >= 1


@pytest.mark.parametrize(
    "specific_query",
    [
        "October sales",
        "November 2026 expenses",
        "product wise sales",
        "how much cash received in december",
        "salary paid this year",
        "top 10 customers",
        "last 5 receipts",
    ],
)
def test_specific_date_breakdown_and_expense_queries_pass_to_gemini(
    single_company_session, specific_query
):
    """Fast router must NOT hijack month-filtered, breakdown, or specific expense/receipt queries."""
    assert try_fast_route(single_company_session, specific_query) is None


def test_greetings_language_match_and_daybook_voucher_type_and_caption_limit(single_company_session):
    from backend.accounting.engine import TallyAccountingEngine

    # English greeting replies in English (not Hinglish), Hinglish greeting in Hinglish
    hi_res = try_fast_route(single_company_session, "hi")
    assert hi_res is not None
    assert "hello" in hi_res[0].lower() and "namaste" not in hi_res[0].lower()
    assert hi_res[1] == []

    nam_res = try_fast_route(single_company_session, "namaste")
    assert nam_res is not None
    assert "namaste" in nam_res[0].lower()

    thx_res = try_fast_route(single_company_session, "ok thanks")
    assert thx_res is not None
    assert "welcome" in thx_res[0].lower()

    # Daybook filtered by voucher_type without explicit dates finds latest date of THAT voucher type
    eng = TallyAccountingEngine(single_company_session)
    pay_db = eng.get_daybook("Bharat Steel", voucher_type="Payment")
    assert "error" not in pay_db
    assert pay_db["total_vouchers"] >= 1
    assert all(v["voucher_type"].lower() == "payment" for v in pay_db["vouchers"])

    # Entries-by-account caption stays cleanly under Telegram's 1024-char photo caption limit
    ent_res = try_fast_route(
        single_company_session, "how many entries made today and in which account?"
    )
    assert ent_res is not None
    assert len(ent_res[0]) <= 950

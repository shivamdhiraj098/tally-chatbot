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

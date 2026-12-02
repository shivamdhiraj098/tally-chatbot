"""Automated tests for PNG Visual Dashboards & Gemini generate_dashboard_chart tool."""

from datetime import date

import pytest
from sqlalchemy.orm import sessionmaker

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.tools import build_gemini_tools, execute_tool
from backend.db.engine import build_engine, init_db
from backend.db.repository import TallyRepository
from backend.visuals.charts import generate_visual_by_type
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
def seeded_session():
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()

    sim = TallySimulatorState()
    repo = TallyRepository(session)
    for meta in parse_companies_xml(_render_companies_xml(sim)):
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
    "chart_type,company",
    [
        ("executive_dashboard", "Bharat Steel"),
        ("executive_dashboard", None),
        ("sales_trend", "Bharat Steel"),
        ("receivables_ageing", "Bharat Steel"),
        ("payables_ageing", "Bharat Steel"),
        ("cash_bank", None),
        ("cash_bank", "Shree Ganesh"),
        ("pnl_expenses", "Bharat Steel"),
    ],
)
def test_all_visual_dashboards_produce_valid_png(seeded_session, chart_type, company):
    eng = TallyAccountingEngine(seeded_session)
    png, caption, summary = generate_visual_by_type(
        eng, chart_type=chart_type, company_query=company, as_of_date=date(2026, 12, 2)
    )
    assert png is not None
    assert png.startswith(PNG_MAGIC)
    assert len(png) > 15_000
    assert caption and len(caption) <= 1000
    assert "error" not in summary


def test_ledger_balance_sheet_and_daybook_visuals(seeded_session):
    eng = TallyAccountingEngine(seeded_session)
    for ct, kwargs in [
        ("ledger_statement", {"company_query": "Bharat Steel", "ledger_query": "Sharma Infra"}),
        ("balance_sheet", {"company_query": "Bharat Steel", "as_of_date": date(2026, 12, 2)}),
        ("daybook", {"company_query": "Bharat Steel"}),
    ]:
        png, caption, summary = generate_visual_by_type(eng, chart_type=ct, **kwargs)
        assert png is not None and png.startswith(PNG_MAGIC)
        assert len(png) > 15_000
        assert caption and "error" not in summary


def test_auto_render_visual_matches_called_tool(seeded_session):
    from backend.ai.agent import _auto_render_visual_for_tools

    res = _auto_render_visual_for_tools(
        seeded_session,
        [("get_ledger_statement", {"company_name": "Bharat Steel", "ledger_name": "Sharma Infra"}, {"ledger_name": "Sharma Infrastructure Pvt Ltd"})],
    )
    assert res is not None and res[0].startswith(PNG_MAGIC)


def test_markdown_to_telegram_html_and_caption_trim():
    from backend.bot.telegram_bot import markdown_to_telegram_html, trim_for_caption

    html_out = markdown_to_telegram_html("**Kushal Agro** — _Data as of: 2026-12-02_ <script>")
    assert "<b>Kushal Agro</b>" in html_out
    assert "<i>Data as of: 2026-12-02</i>" in html_out
    assert "&lt;script&gt;" in html_out
    assert "**" not in html_out

    long_text = "\n".join(f"Line {i}: ₹1,00,000" for i in range(100))
    trimmed = trim_for_caption(long_text, max_len=500)
    assert len(trimmed) <= 500


def test_ai_tool_generate_dashboard_chart_collects_media(seeded_session):
    tools = build_gemini_tools()
    names = {fd.name for fd in tools[0].function_declarations}
    assert "generate_dashboard_chart" in names

    media_out: list[tuple[bytes, str]] = []
    res = execute_tool(
        seeded_session,
        "generate_dashboard_chart",
        {"chart_type": "executive_dashboard", "company_name": "Bharat Steel"},
        media_out=media_out,
    )
    assert res.get("image_attached") is True
    assert len(media_out) == 1
    assert media_out[0][0].startswith(PNG_MAGIC)

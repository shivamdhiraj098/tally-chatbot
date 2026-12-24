"""Comprehensive tests for Multi-Page PDF Reports, Explicit PDF Routing & Auto-Overflow PDFs."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.agent import _auto_render_pdf_for_tools, _condense_caption_for_pdf
from backend.ai.fast_router import try_fast_route
from backend.ai.tools import build_gemini_tools, execute_tool
from backend.db.engine import build_engine, init_db
from backend.db.repository import TallyRepository
from backend.db.schema import Company, Ledger, StockItem
from backend.visuals.pdf_reports import (
    generate_pdf_by_type,
    render_generic_text_pdf,
    render_table_pdf,
)
from shared.models import VouchersSyncRequest
from sync_agent.tally_xml import parse_companies_xml, parse_masters_xml, parse_vouchers_xml
from tally_simulator.server import (
    TallySimulatorState,
    _render_companies_xml,
    _render_masters_xml,
    _render_vouchers_xml,
)

PDF_MAGIC = b"%PDF-"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def single_company_session():
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()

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
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def large_86_debtors_session(single_company_session):
    """Add 86 active Sundry Debtors + 20 Stock Items to verify multi-page PDF & auto-overflow."""
    session = single_company_session
    comp = session.query(Company).first()
    assert comp is not None

    for i in range(1, 87):
        # Negative opening balance = Dr = receivable owed by customer
        amt = Decimal(str(15000 + i * 12500))
        session.add(
            Ledger(
                company_id=comp.id,
                name=f"Agro Dealer Party {i:02d} Traders",
                name_lower=f"agro dealer party {i:02d} traders",
                parent_group_name="Sundry Debtors",
                primary_group="Sundry Debtors",
                top_group="Current Assets",
                nature="Assets",
                is_revenue=False,
                is_debtor=True,
                opening_balance=-amt,
                phone=f"98260{i:05d}",
                credit_period_days=30,
            )
        )

    for i in range(1, 21):
        session.add(
            StockItem(
                company_id=comp.id,
                name=f"Tractor Trolley Part {i:02d}",
                name_lower=f"tractor trolley part {i:02d}",
                parent_name="Trolley Spares",
                base_unit="Nos",
                closing_qty=Decimal(str(10 + i)),
                closing_rate=Decimal("2500.00"),
                closing_value=Decimal(str((10 + i) * 2500)),
                hsn_code="8716",
            )
        )
    session.commit()
    return session


@pytest.mark.parametrize(
    "report_type,extra_kwargs",
    [
        ("receivables", {}),
        ("payables", {}),
        ("ledger", {"ledger_query": "Sharma Infrastructure Pvt Ltd"}),
        ("pnl", {}),
        ("balance_sheet", {}),
        ("trial_balance", {}),
        ("cash_bank", {}),
        ("sales", {}),
        ("purchase", {}),
        ("daybook", {}),
        ("stock", {}),
        ("gst", {}),
        ("overview", {}),
    ],
)
def test_all_pdf_report_types_render_valid_pdf(single_company_session, report_type, extra_kwargs):
    eng = TallyAccountingEngine(single_company_session)
    pdf_bytes, filename, caption, summary = generate_pdf_by_type(eng, report_type, **extra_kwargs)
    assert pdf_bytes is not None, f"PDF failed for {report_type}: {caption}"
    assert pdf_bytes.startswith(PDF_MAGIC)
    assert len(pdf_bytes) > 1500
    assert filename.endswith(".pdf")
    assert caption.strip() != ""
    assert "error" not in summary


@pytest.mark.parametrize(
    "query,expected_substr",
    [
        ("all debtors pdf", "Debtors"),
        ("receivables in pdf", "Debtors"),
        ("creditors pdf", "Creditors"),
        ("Sharma infra ledger pdf", "Sharma Infrastructure Pvt Ltd"),
        ("Sharma Infrastructure in pdf", "Sharma Infrastructure Pvt Ltd"),
        ("profit and loss pdf", "Profit & Loss"),
        ("balance sheet pdf", "Balance Sheet"),
        ("trial balance pdf", "Trial Balance"),
        ("cash balance pdf", "Cash & Bank"),
        ("sales report pdf", "Sales"),
        ("purchase pdf", "Purchase"),
        ("daybook pdf", "Daybook"),
        ("stock summary pdf", "Stock"),
        ("gst pdf", "GST"),
        ("dashboard pdf", "Overview"),
    ],
)
def test_fast_router_explicit_pdf_requests_zero_ai(single_company_session, query, expected_substr):
    res = try_fast_route(single_company_session, query)
    assert res is not None, f"Fast router missed explicit PDF query: {query!r}"
    caption, media = res
    assert expected_substr.lower() in caption.lower()
    assert len(media) == 1
    pdf_bytes, filename = media[0]
    assert pdf_bytes.startswith(PDF_MAGIC)
    assert filename.endswith(".pdf")


def test_auto_overflow_switches_to_multipage_pdf_for_86_debtors(large_86_debtors_session):
    # Exact user phrasing from Telegram screenshot (NO word 'pdf'!)
    res = try_fast_route(large_86_debtors_session, "please give me list of all 86 debtors")
    assert res is not None
    caption, media = res
    assert len(media) == 1
    pdf_bytes, filename = media[0]
    assert pdf_bytes.startswith(PDF_MAGIC)
    assert filename.endswith(".pdf")
    assert "exceeds telegram" in caption.lower()
    # Multi-page PDF for 86+ rows should be substantially larger than 1 page
    assert len(pdf_bytes) > 8000

    # Normal short query ("debtors") MUST still return fast PNG dashboard + helpful PDF tip!
    res_short = try_fast_route(large_86_debtors_session, "debtors")
    assert res_short is not None
    cap_short, media_short = res_short
    assert len(media_short) == 1
    assert media_short[0][0].startswith(PNG_MAGIC)
    assert "all debtors pdf" in cap_short.lower()


def test_auto_overflow_switches_to_pdf_for_all_stock_items(large_86_debtors_session):
    res = try_fast_route(large_86_debtors_session, "give me list of all stock items")
    assert res is not None
    caption, media = res
    assert len(media) == 1
    assert media[0][0].startswith(PDF_MAGIC)
    assert "stock" in caption.lower()


def test_gemini_generate_pdf_report_tool_declared_and_executes(single_company_session):
    tools = build_gemini_tools()
    names = {fd.name for fd in tools[0].function_declarations}
    assert "generate_pdf_report" in names

    media_out: list[tuple[bytes, str]] = []
    res = execute_tool(
        single_company_session,
        "generate_pdf_report",
        {"report_type": "receivables"},
        media_out=media_out,
    )
    assert res.get("pdf_attached") is True
    assert res.get("filename", "").endswith(".pdf")
    assert len(media_out) == 1
    assert media_out[0][0].startswith(PDF_MAGIC)


def test_render_table_pdf_and_generic_text_pdf():
    cols = ["party_name", "voucher_count", "total_amount"]
    rows = [{"party_name": f"Party {i}", "voucher_count": i, "total_amount": i * 25000.5} for i in range(1, 55)]
    tbl_pdf = render_table_pdf("Custom SQL Debtors > ₹5 Lakh", cols, rows, subtitle="Kushal Agro", sync_ts="2026-12-03")
    assert tbl_pdf.startswith(PDF_MAGIC)
    assert len(tbl_pdf) > 4000

    long_md = "# Financial Analysis\n\n" + "\n".join(
        f"• **Point {i}:** Sales grew by ₹{i},25,000.00 compared to last month ✅" for i in range(1, 80)
    )
    txt_pdf = render_generic_text_pdf("Custom Financial Comparison", long_md, subtitle="FY 2026-27")
    assert txt_pdf.startswith(PDF_MAGIC)
    assert len(txt_pdf) > 4000


def test_agent_auto_pdf_helper_handles_sql_and_long_text(single_company_session):
    sql_result = {
        "columns": ["name", "balance"],
        "row_count": 25,
        "rows": [{"name": f"Customer {i}", "balance": i * 10000.0} for i in range(1, 26)],
    }
    auto = _auto_render_pdf_for_tools(
        single_company_session,
        [("run_safe_readonly_sql", {"sql_query": "SELECT 1"}, sql_result)],
        "List all customers above 1 lakh",
        "Here are your 25 customers...",
    )
    assert auto is not None
    pdf_bytes, fname, _ = auto
    assert pdf_bytes.startswith(PDF_MAGIC)
    assert fname.endswith(".pdf")

    # Long text without tools falls back cleanly to generic PDF
    very_long = "\n".join(f"Line {i}: Detailed analytical breakdown of ₹1,25,000.00" for i in range(40))
    auto_txt = _auto_render_pdf_for_tools(single_company_session, [], "Explain profit variance", very_long)
    assert auto_txt is not None
    assert auto_txt[0].startswith(PDF_MAGIC)

    condensed = _condense_caption_for_pdf(very_long, max_len=760)
    assert len(condensed) <= 820
    assert "pdf" in condensed.lower()


def test_all_debtors_dedicated_statements_pdf_one_page_per_party(single_company_session):
    """'all debtors statement' (and typos) must return ONE PDF with dedicated page(s) per debtor."""
    for q in ("all debtors statement", "all debotrs statement", "all debtors statements"):
        res = try_fast_route(single_company_session, q)
        assert res is not None, f"Fast router missed {q!r}"
        caption, media = res
        assert len(media) == 1
        pdf_bytes, fname = media[0]
        assert pdf_bytes.startswith(b"%PDF-")
        assert "Debtors_Statements" in fname
        assert "dedicated" in caption.lower()

    # Verify page count >= number of active debtors (Page 1 starts directly with Party #1, 1+ dedicated page per party!)
    eng = TallyAccountingEngine(single_company_session)
    data = eng.get_all_party_statements("Bharat Steel", party_group="debtors")
    assert data["party_count"] >= 2
    page_count = pdf_bytes.count(b"/Type /Page") - pdf_bytes.count(b"/Type /Pages")
    assert page_count >= data["party_count"]


@pytest.mark.asyncio
async def test_telegram_bot_sends_one_separate_pdf_per_debtor_with_retry_after(tmp_path):
    """'all debtors statement' in Telegram must send N individual party PDFs and survive RetryAfter."""
    from types import SimpleNamespace
    from telegram.error import RetryAfter

    from backend.bot.telegram_bot import TallyTelegramBot
    from backend.db.engine import get_db_session, init_db, reset_engine

    db_file = tmp_path / "bulk_pdfs.db"
    reset_engine(f"sqlite:///{db_file.as_posix()}")
    init_db()

    sim = TallySimulatorState()
    meta = parse_companies_xml(_render_companies_xml(sim))[0]
    sc = sim.companies[meta.name]
    with get_db_session() as session:
        repo = TallyRepository(session)
        repo.sync_masters(parse_masters_xml(_render_masters_xml(sc), meta, is_full_sync=True))
        vchs = parse_vouchers_xml(_render_vouchers_xml(sc))
        repo.sync_vouchers(
            VouchersSyncRequest(company_guid=meta.guid, vouchers=vchs, max_vch_alter_id=meta.last_vch_alter_id)
        )
        expected_parties = TallyAccountingEngine(session).get_all_party_statements("Bharat Steel", "debtors")["party_count"]

    assert expected_parties >= 2

    sent_docs: list[dict] = []
    sent_texts: list[str] = []
    injected_retry = {"fired": False}

    class _FakeBot:
        async def send_chat_action(self, chat_id, action):
            return None

        async def send_document(self, chat_id, document, filename, caption=None, parse_mode=None):
            # Simulate a Telegram flood-control RetryAfter on the 2nd PDF to prove zero drops!
            if len(sent_docs) == 1 and not injected_retry["fired"]:
                injected_retry["fired"] = True
                raise RetryAfter(0.01)
            raw = document.read()
            sent_docs.append({"filename": filename, "caption": caption or "", "bytes": raw})

    class _FakeMsg:
        text = "all debtors statement"

        async def reply_text(self, text, **kwargs):
            sent_texts.append(text)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=555555),
        effective_message=_FakeMsg(),
    )
    ctx = SimpleNamespace(bot=_FakeBot())

    bot_handler = TallyTelegramBot()
    sent_count = await bot_handler._send_bulk_party_statement_pdfs(
        update, ctx, party_group="debtors", pace_seconds=0.0
    )

    assert injected_retry["fired"] is True
    assert sent_count == expected_parties
    assert len(sent_docs) == expected_parties
    # Every single party got its own valid standalone PDF with party name in filename!
    assert all(d["bytes"].startswith(b"%PDF-") for d in sent_docs)
    assert all("_Statement_" in d["filename"] and d["filename"].endswith(".pdf") for d in sent_docs)
    assert f"1/{expected_parties}" in sent_docs[0]["caption"]
    assert f"{expected_parties}/{expected_parties}" in sent_docs[-1]["caption"]
    assert any("Completed!" in t for t in sent_texts)

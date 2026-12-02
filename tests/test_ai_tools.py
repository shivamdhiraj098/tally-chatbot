"""Tests for AI Tool Dispatcher, Gemini tool schemas, Telegram message splitter & Auth whitelist."""

from backend.ai.tools import build_gemini_tools, execute_tool
from backend.bot.telegram_bot import split_telegram_message
from backend.db.engine import build_engine, init_db
from backend.db.repository import TallyRepository
from sqlalchemy.orm import sessionmaker


def test_gemini_tools_declaration_schema():
    tools = build_gemini_tools()
    assert len(tools) == 1
    names = {fd.name for fd in tools[0].function_declarations}
    expected = {
        "list_companies",
        "get_multi_company_overview",
        "get_cash_and_bank_balances",
        "get_profit_and_loss",
        "get_balance_sheet",
        "get_trial_balance",
        "get_ledger_statement",
        "get_outstanding_bills",
        "get_sales_purchase_summary",
        "get_daybook",
        "get_stock_summary",
        "get_gst_summary",
        "run_safe_readonly_sql",
    }
    assert expected.issubset(names)


def test_telegram_authorization_whitelist_and_db_users():
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        repo = TallyRepository(session)
        env_allowed = {111222333}
        assert repo.is_user_authorized(111222333, env_allowed) is True
        assert repo.is_user_authorized(999888777, env_allowed) is False

        repo.add_authorized_user(999888777, full_name="Partner B", role="owner")
        session.commit()
        assert repo.is_user_authorized(999888777, env_allowed) is True


def test_execute_unknown_tool_returns_error():
    engine = build_engine("sqlite:///:memory:")
    init_db(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        res = execute_tool(session, "non_existent_tool", {})
        assert "error" in res


def test_split_telegram_message():
    long_msg = "\n".join(f"Line {i}: ₹1,00,000.00" for i in range(400))
    chunks = split_telegram_message(long_msg, max_len=1000)
    assert len(chunks) > 1
    assert all(len(c) <= 1000 for c in chunks)


def test_postgres_url_normalization_for_neon_and_render():
    from backend.db.engine import _normalize_db_url

    assert _normalize_db_url("postgres://u:p@host/db?sslmode=require").startswith(
        "postgresql+psycopg://u:p@host/db?sslmode=require"
    )
    assert _normalize_db_url(
        "postgresql://postgres.abcd:pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?pgbouncer=true&sslmode=require"
    ) == "postgresql+psycopg://postgres.abcd:pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres?sslmode=require"
    assert _normalize_db_url("sqlite:///./local.db") == "sqlite:///./local.db"


def test_telegram_webhook_secret_validation():
    from fastapi.testclient import TestClient
    from backend.main import _compute_webhook_secret, create_app

    secret = _compute_webhook_secret("my-secret-key")
    assert len(secret) == 48
    assert secret.isalnum()

    app = create_app()
    with TestClient(app) as client:
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert r_root.json()["status"] == "ok"

        # Missing or wrong secret MUST be rejected with 403
        r_bad = client.post("/telegram/webhook", json={"update_id": 1})
        assert r_bad.status_code == 403
        r_wrong = client.post(
            "/telegram/webhook",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        assert r_wrong.status_code == 403

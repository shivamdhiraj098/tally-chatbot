"""SQLAlchemy 2.0 engine & session management (PostgreSQL production + SQLite local dev)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Generator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from backend.config import get_settings
from backend.db.schema import Base


def _normalize_db_url(url: str) -> str:
    """Normalize Railway/Render/Supabase postgres URLs for psycopg v3 safely."""
    url = (url or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://") and "+psycopg" not in url:
        url = "postgresql+psycopg://" + url[len("postgresql://"):]

    # Strip unsupported Prisma-only query params (e.g. ?pgbouncer=true) from Supabase copy-paste URIs
    if url.startswith("postgresql") and "?" in url:
        parts = urlsplit(url)
        filtered = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in ("pgbouncer", "connection_limit")
        ]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered), parts.fragment))
    return url


def get_database_diagnostics() -> dict[str, str | bool]:
    """Return safe, redacted DB backend info (never exposes credentials)."""
    raw = _normalize_db_url(get_settings().database_url)
    if raw.startswith("postgresql"):
        parts = urlsplit(raw)
        return {
            "backend": "postgresql",
            "persistent": True,
            "host": parts.hostname or "postgres",
        }
    return {
        "backend": "sqlite",
        "persistent": False,
        "host": "local-ephemeral-disk",
    }


def build_engine(database_url: str | None = None) -> Engine:
    url = _normalize_db_url(database_url or get_settings().database_url)
    connect_args: dict = {}
    engine_kwargs: dict = {"pool_pre_ping": True}

    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    else:
        # Optimized for Supabase (Session/Transaction Pooler) & Neon Serverless PostgreSQL
        engine_kwargs["pool_size"] = 5
        engine_kwargs["max_overflow"] = 10
        engine_kwargs["pool_recycle"] = 240
        if "supabase.com" in url or ":6543" in url:
            # Disable server-side prepared statements for PgBouncer compatibility
            connect_args["prepare_threshold"] = None
            if "sslmode=" not in url:
                connect_args["sslmode"] = "require"

    engine = create_engine(url, connect_args=connect_args, **engine_kwargs)

    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.close()

    return engine


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = build_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)
    return _SessionLocal


def reset_engine(database_url: str | None = None) -> Engine:
    """Re-initialize global engine (useful for tests or switching DB URLs)."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = build_engine(database_url)
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _engine


def init_db(engine: Engine | None = None) -> None:
    """Create all tables and indexes if they do not exist, and apply safe additive column migrations."""
    target = engine or get_engine()
    Base.metadata.create_all(bind=target)

    # Safe idempotent additive migrations for existing Supabase/SQLite databases
    insp = inspect(target)
    if insp.has_table("notification_preferences"):
        cols = {c["name"] for c in insp.get_columns("notification_preferences")}
        if "live_alerts_enabled" not in cols:
            with target.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE notification_preferences "
                        "ADD COLUMN live_alerts_enabled BOOLEAN NOT NULL DEFAULT TRUE"
                    )
                )

    if insp.has_table("vouchers"):
        v_cols = {c["name"] for c in insp.get_columns("vouchers")}
        v_migrations = [
            ("irn", "VARCHAR(128)"),
            ("irn_ack_no", "VARCHAR(64)"),
            ("irn_ack_date", "DATE"),
            ("eway_bill_no", "VARCHAR(64)"),
        ]
        missing_v = [(col, col_type) for col, col_type in v_migrations if col not in v_cols]
        if missing_v:
            with target.begin() as conn:
                for col, col_type in missing_v:
                    conn.execute(text(f"ALTER TABLE vouchers ADD COLUMN {col} {col_type}"))


@contextmanager
def get_db_session() -> Generator[Session, None, None]:
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

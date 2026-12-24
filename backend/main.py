"""Cloud FastAPI Server: Sync Ingestion API + Health + Optional HTTP AI Q&A."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import logging
import os
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.agent import TallyAIAgent
from backend.config import get_settings
from backend.db.engine import get_database_diagnostics, get_db_session, init_db
from backend.db.repository import TallyRepository
from shared.models import (
    AgentHeartbeatRequest,
    CompanySyncStateResponse,
    MastersSyncRequest,
    ReconcileVouchersRequest,
    SyncAckResponse,
    VouchersSyncRequest,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("tally_cloud_api")


class GzipRequestMiddleware:
    """Pure ASGI middleware to transparently decompress gzip-encoded sync payloads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers_map = {k.lower(): v for k, v in scope.get("headers", [])}
            if headers_map.get(b"content-encoding", b"").lower() == b"gzip":
                chunks: list[bytes] = []
                while True:
                    message = await receive()
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body", False):
                        break
                decompressed = gzip.decompress(b"".join(chunks))

                body_sent = False

                async def decompressed_receive():
                    nonlocal body_sent
                    if not body_sent:
                        body_sent = True
                        return {"type": "http.request", "body": decompressed, "more_body": False}
                    return {"type": "http.request", "body": b"", "more_body": False}

                new_headers = [
                    (k, v)
                    for k, v in scope.get("headers", [])
                    if k.lower() not in (b"content-encoding", b"content-length")
                ]
                new_headers.append((b"content-length", str(len(decompressed)).encode("ascii")))
                scope = {**scope, "headers": new_headers}
                await self.app(scope, decompressed_receive, send)
                return

        await self.app(scope, receive, send)


def verify_sync_api_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    expected = get_settings().sync_api_key
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


_ai_agent: Optional[TallyAIAgent] = None


def get_ai_agent() -> TallyAIAgent:
    global _ai_agent
    if _ai_agent is None:
        _ai_agent = TallyAIAgent()
    return _ai_agent


def _compute_webhook_secret(sync_api_key: str) -> str:
    """Derive a valid Telegram webhook secret token from SYNC_API_KEY (zero extra config)."""
    return hashlib.sha256(f"tally-tg-webhook:{sync_api_key}".encode("utf-8")).hexdigest()[:48]


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    db_diag = get_database_diagnostics()
    if os.getenv("RENDER") and not db_diag["persistent"]:
        logger.critical(
            "CRITICAL: Running on Render with EPHEMERAL SQLite! "
            "All synced Tally data WILL BE WIPED on every deploy/restart. "
            "Set DATABASE_URL to your Supabase PostgreSQL Session Pooler URI in Render Environment!"
        )
    else:
        logger.info("Database initialized successfully (%s @ %s).", db_diag["backend"], db_diag["host"])

    bot_app = None
    notify_task: Optional[asyncio.Task] = None
    telegram_mode = "disabled"
    settings = get_settings()
    has_token = bool(
        settings.telegram_bot_token
        and settings.telegram_bot_token != "your-telegram-bot-token-here"
    )
    webhook_base = (
        settings.webhook_base_url or os.getenv("RENDER_EXTERNAL_URL") or ""
    ).strip().rstrip("/")
    webhook_secret = _compute_webhook_secret(settings.sync_api_key)

    app.state.bot_app = None
    app.state.webhook_secret = webhook_secret
    app.state.telegram_mode = telegram_mode
    app.state.notifications_active = False
    app.state.seen_update_ids = OrderedDict()
    app.state.bg_tasks = set()

    if has_token and (webhook_base or settings.run_bot_with_api):
        from backend.bot.notifications import daily_notification_loop
        from backend.bot.telegram_bot import TallyTelegramBot

        bot_app = TallyTelegramBot().build_application()
        await bot_app.initialize()
        await bot_app.start()
        app.state.bot_app = bot_app

        if webhook_base:
            webhook_url = f"{webhook_base}/telegram/webhook"
            try:
                await bot_app.bot.set_webhook(
                    url=webhook_url,
                    secret_token=webhook_secret,
                    drop_pending_updates=False,
                )
                telegram_mode = "webhook"
                logger.info("Telegram Webhook auto-registered at %s", webhook_url)
            except Exception as exc:
                logger.error("Failed to auto-register Telegram Webhook at %s: %s", webhook_url, exc)
                telegram_mode = "webhook_error"
        else:
            if bot_app.updater:
                await bot_app.bot.delete_webhook(drop_pending_updates=False)
                await bot_app.updater.start_polling()
            telegram_mode = "polling"
            logger.info("Telegram Bot polling active.")

        app.state.telegram_mode = telegram_mode
        notify_task = asyncio.create_task(
            daily_notification_loop(bot_app.bot, settings.allowed_telegram_id_set)
        )
        app.state.notifications_active = True

    try:
        yield
    finally:
        if notify_task is not None:
            notify_task.cancel()
            try:
                await notify_task
            except asyncio.CancelledError:
                pass
            app.state.notifications_active = False
        if bot_app is not None:
            logger.info("Stopping embedded Telegram Bot...")
            if telegram_mode == "polling" and bot_app.updater:
                await bot_app.updater.stop()
            await bot_app.stop()
            await bot_app.shutdown()


class AskRequest(BaseModel):
    question: str
    session_id: str = "api-default"


def create_app() -> FastAPI:
    app = FastAPI(
        title="Tally AI Cloud Sync & Financial Query API",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(GzipRequestMiddleware)

    @app.get("/")
    def root():
        return {
            "service": "Tally AI Cloud Sync & Telegram Bot",
            "status": "ok",
            "telegram_mode": getattr(app.state, "telegram_mode", "disabled"),
        }

    @app.get("/health")
    def health():
        with get_db_session() as session:
            engine = TallyAccountingEngine(session)
            info = engine.list_companies()
        db_diag = get_database_diagnostics()
        return {
            "status": "ok",
            "database_backend": db_diag["backend"],
            "database_persistent": db_diag["persistent"],
            "database_host": db_diag["host"],
            "telegram_mode": getattr(app.state, "telegram_mode", "disabled"),
            "daily_notifications": "active" if getattr(app.state, "notifications_active", False) else "disabled",
            "live_alerts": "active" if getattr(app.state, "notifications_active", False) else "disabled",
            "companies_synced": info["company_count"],
            "agents": info["sync_agents"],
        }

    @app.post("/telegram/webhook")
    async def telegram_webhook(
        request: Request,
        x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
    ):
        expected_secret = getattr(app.state, "webhook_secret", "")
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, expected_secret
        ):
            raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")

        bot_app = getattr(app.state, "bot_app", None)
        if bot_app is None:
            raise HTTPException(status_code=503, detail="Telegram bot is not initialized")

        from telegram import Update

        payload = await request.json()
        update_id = payload.get("update_id")

        # Deduplicate retried updates so the bot NEVER replies twice to the same message
        seen: OrderedDict = app.state.seen_update_ids
        if update_id is not None:
            if update_id in seen:
                logger.info("Ignoring duplicate Telegram update_id=%s", update_id)
                return {"ok": True}
            seen[update_id] = True
            while len(seen) > 2000:
                seen.popitem(last=False)

        update = Update.de_json(payload, bot_app.bot)
        if update is not None:
            # Return 200 OK to Telegram immediately (<5ms) so Telegram never times out & retries!
            async def _process_safe(upd: Update) -> None:
                try:
                    await bot_app.process_update(upd)
                except Exception:
                    logger.exception("Background Telegram update %s failed", upd.update_id)

            task = asyncio.create_task(_process_safe(update))
            app.state.bg_tasks.add(task)
            task.add_done_callback(app.state.bg_tasks.discard)

        return {"ok": True}

    # ------------------------------------------------------------------
    # Sync Ingestion Endpoints (called outbound over HTTPS by Office Agent)
    # ------------------------------------------------------------------
    @app.get(
        "/api/v1/sync/state/{company_guid}",
        response_model=CompanySyncStateResponse,
        dependencies=[Depends(verify_sync_api_key)],
    )
    def get_sync_state(company_guid: str):
        with get_db_session() as session:
            repo = TallyRepository(session)
            state = repo.get_company_sync_state(company_guid)
            if state is None:
                raise HTTPException(status_code=404, detail="Company not yet synced")
            return state

    @app.post(
        "/api/v1/sync/masters",
        response_model=SyncAckResponse,
        dependencies=[Depends(verify_sync_api_key)],
    )
    def sync_masters(payload: MastersSyncRequest):
        with get_db_session() as session:
            repo = TallyRepository(session)
            company, processed = repo.sync_masters(payload)
            return SyncAckResponse(
                company_guid=company.guid,
                processed=processed,
                last_mst_alter_id=company.last_mst_alter_id,
                last_vch_alter_id=company.last_vch_alter_id,
                message=f"Synced {processed} masters for {company.name}",
            )

    def _schedule_live_alerts(events: list[dict]) -> None:
        """Fire-and-forget Telegram alerts for live Tally changes (0ms added to office sync)."""
        if not events:
            return
        bot_app = getattr(app.state, "bot_app", None)
        if bot_app is None:
            return
        from backend.bot.notifications import dispatch_live_tally_events

        env_ids = get_settings().allowed_telegram_id_set

        async def _send_safe() -> None:
            try:
                await dispatch_live_tally_events(bot_app.bot, env_ids, events)
            except Exception:
                logger.exception("Live Tally Telegram alert dispatch failed")

        task = asyncio.create_task(_send_safe())
        app.state.bg_tasks.add(task)
        task.add_done_callback(app.state.bg_tasks.discard)

    @app.post(
        "/api/v1/sync/vouchers",
        response_model=SyncAckResponse,
        dependencies=[Depends(verify_sync_api_key)],
    )
    async def sync_vouchers(payload: VouchersSyncRequest):
        def _do_sync():
            with get_db_session() as session:
                repo = TallyRepository(session)
                company, processed = repo.sync_vouchers(payload)
                ack = SyncAckResponse(
                    company_guid=company.guid,
                    processed=processed,
                    last_mst_alter_id=company.last_mst_alter_id,
                    last_vch_alter_id=company.last_vch_alter_id,
                    message=f"Synced {processed} vouchers for {company.name}",
                )
                return ack, list(repo.last_voucher_events)

        try:
            ack, events = await asyncio.to_thread(_do_sync)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        _schedule_live_alerts(events)
        return ack

    @app.post(
        "/api/v1/sync/reconcile",
        response_model=SyncAckResponse,
        dependencies=[Depends(verify_sync_api_key)],
    )
    async def reconcile_vouchers(payload: ReconcileVouchersRequest):
        def _do_reconcile():
            with get_db_session() as session:
                repo = TallyRepository(session)
                company, deleted, missing_guids = repo.reconcile_vouchers(payload)
                ack = SyncAckResponse(
                    company_guid=company.guid,
                    processed=len(payload.active_guids),
                    deleted=deleted,
                    missing_guids=missing_guids,
                    last_mst_alter_id=company.last_mst_alter_id,
                    last_vch_alter_id=company.last_vch_alter_id,
                    message=(
                        f"Reconciled {company.name}: marked {deleted} deleted, "
                        f"detected {len(missing_guids)} missing"
                    ),
                )
                return ack, list(repo.last_voucher_events)

        try:
            ack, events = await asyncio.to_thread(_do_reconcile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        _schedule_live_alerts(events)
        return ack

    @app.post(
        "/api/v1/sync/heartbeat",
        dependencies=[Depends(verify_sync_api_key)],
    )
    def record_heartbeat(payload: AgentHeartbeatRequest):
        with get_db_session() as session:
            repo = TallyRepository(session)
            repo.record_heartbeat(payload)
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # Query / Admin API Endpoints
    # ------------------------------------------------------------------
    @app.get("/api/v1/companies", dependencies=[Depends(verify_sync_api_key)])
    def list_companies():
        with get_db_session() as session:
            return TallyAccountingEngine(session).list_companies()

    @app.get("/api/v1/telegram/status", dependencies=[Depends(verify_sync_api_key)])
    async def telegram_status():
        bot_app = getattr(app.state, "bot_app", None)
        if bot_app is None:
            return {"telegram_mode": getattr(app.state, "telegram_mode", "disabled"), "initialized": False}
        try:
            info = await bot_app.bot.get_webhook_info()
            return {
                "telegram_mode": getattr(app.state, "telegram_mode", "disabled"),
                "initialized": True,
                "webhook_url": info.url,
                "pending_update_count": info.pending_update_count,
                "last_error_date": str(info.last_error_date) if info.last_error_date else None,
                "last_error_message": info.last_error_message,
                "max_connections": info.max_connections,
                "active_bg_tasks": len(getattr(app.state, "bg_tasks", set())),
            }
        except Exception as exc:
            return {"telegram_mode": getattr(app.state, "telegram_mode", "disabled"), "error": str(exc)}

    @app.post("/api/v1/ask", dependencies=[Depends(verify_sync_api_key)])
    def ask_question(body: AskRequest):
        with get_db_session() as session:
            answer = get_ai_agent().ask(session, body.question, session_key=body.session_id)
        return {"question": body.question, "answer": answer}

    return app


app = create_app()

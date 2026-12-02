"""End-to-End Integration Tests: Tally Simulator -> Sync Agent -> FastAPI Cloud Server -> DB."""

from __future__ import annotations

import threading
import time

import httpx
import pytest
import uvicorn

from backend.accounting.engine import TallyAccountingEngine
from backend.config import get_settings
from backend.db.engine import get_db_session, init_db, reset_engine
from backend.main import create_app
from sync_agent.agent import TallySyncAgent
from sync_agent.config import AgentConfig
from tally_simulator.server import TallySimulatorState, create_simulator_app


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


def test_full_sync_delta_reconcile_and_offline_resilience(tmp_path):
    db_file = tmp_path / "e2e_test.db"
    reset_engine(f"sqlite:///{db_file.as_posix()}")
    init_db()

    sim_state = TallySimulatorState()
    sim_srv = _boot(create_simulator_app(sim_state), 29001)
    api_srv = _boot(create_app(), 28001)

    try:
        cfg = AgentConfig(
            agent_id="test-agent",
            cloud_api_url="http://127.0.0.1:28001",
            sync_api_key=get_settings().sync_api_key,
            tally_endpoints=["http://127.0.0.1:29001"],
            reconcile_interval_minutes=0,  # Force reconciliation every cycle for test
            inter_chunk_delay_seconds=0.0,
        )
        agent = TallySyncAgent(cfg)

        # 1. Initial sync of all 3 companies
        res1 = agent.run_cycle()
        assert res1["tally_online"] is True
        assert len(res1["companies_synced"]) == 3
        total_vch = sum(c["vouchers_synced"] for c in res1["companies_synced"])
        assert total_vch > 50

        # 2. Immediate re-sync -> 0 changes fetched!
        res2 = agent.run_cycle()
        assert all(c["vouchers_synced"] == 0 for c in res2["companies_synced"])

        # 3. Employee enters 2 evening vouchers -> ONLY 2 vouchers fetched via ALTERID delta!
        sim_state.add_evening_vouchers()
        res3 = agent.run_cycle()
        bharat_res = next(c for c in res3["companies_synced"] if "Bharat" in c["company"])
        assert bharat_res["vouchers_synced"] == 2

        # 4. Employee deletes a voucher -> GUID reconciliation soft-deletes it in Cloud DB!
        sim_state.delete_last_voucher("Bharat Steel & Hardware Traders Pvt. Ltd.")
        res4 = agent.run_cycle()
        bharat_rec = next(c for c in res4["companies_synced"] if "Bharat" in c["company"])
        assert bharat_rec["reconciled_deleted"] == 1

        # 5. Office shuts off Tally at evening -> Sync agent handles gracefully & Cloud DB keeps serving!
        sim_state.online = False
        res5 = agent.run_cycle()
        assert res5["tally_online"] is False

        with get_db_session() as session:
            eng = TallyAccountingEngine(session)
            info = eng.list_companies()
            assert info["company_count"] == 3
            assert info["sync_agents"][0]["tally_online"] is False
            bs = eng.get_balance_sheet("Bharat Steel")
            assert bs["balance_check"]["is_tallied"] is True

        # 6. Verify invalid API key is rejected with 401
        r = httpx.get("http://127.0.0.1:28001/api/v1/companies", headers={"X-API-Key": "wrong-key"})
        assert r.status_code == 401

        agent.close()
    finally:
        sim_srv.should_exit = True
        api_srv.should_exit = True

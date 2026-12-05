"""Smart Read-Only Windows Office Sync Agent for TallyPrime (Single-PC & Multi-PC LAN).

Workflow:
1. Probes configured TallyPrime HTTP XML endpoints on the office LAN every N seconds (default 60s).
   - If Tally is OFF / all PCs shut down: zero load, sends lightweight offline heartbeat, waits.
2. When Tally is ON:
   - Fetches loaded companies and their live `ALTMSTID` & `ALTVCHID` (<2 KB XML).
   - Compares against Cloud DB's last synced `ALTERID`s:
       * If unchanged -> skips immediately (0 heavy queries to Tally!).
       * If masters changed -> syncs Masters (Groups, Ledgers, Stock Items, Voucher Types).
       * If initial voucher sync -> chunks month-by-month from `books_from` to today so huge
         multi-year datasets never time out Tally, resuming seamlessly if interrupted!
       * If incremental update -> fetches ONLY vouchers with `ALTERID > last_vch_alter_id`!
   - Periodically reconciles voucher GUIDs to reflect deleted vouchers in the Cloud DB.
"""

from __future__ import annotations

import argparse
import calendar
import logging
import time
from datetime import date, datetime, timedelta
from typing import Optional

import httpx

from shared.formatting import get_indian_fy
from shared.models import (
    AgentHeartbeatRequest,
    CompanySyncMeta,
    ReconcileVouchersRequest,
    VouchersSyncRequest,
)
from sync_agent.client import CloudSyncClient
from sync_agent.config import AgentConfig, load_agent_config
from sync_agent.tally_xml import (
    assert_readonly_tally_xml,
    build_list_companies_xml,
    build_masters_xml,
    build_voucher_guids_xml,
    build_vouchers_xml,
    parse_companies_xml,
    parse_masters_xml,
    parse_voucher_guids_with_dates_xml,
    parse_voucher_guids_xml,
    parse_vouchers_xml,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("tally_sync_agent")


def _date_chunks(start_date: date, end_date: date, chunk_days: int = 7) -> list[tuple[date, date]]:
    """Split [start_date, end_date] into 7-day chunks so huge Tally companies never time out."""
    ranges: list[tuple[date, date]] = []
    cur = start_date
    while cur <= end_date:
        chunk_end = min(cur + timedelta(days=chunk_days - 1), end_date)
        ranges.append((cur, chunk_end))
        cur = chunk_end + timedelta(days=1)
    return ranges


def _merge_dates_to_windows(dates: list[date], max_span_days: int = 7) -> list[tuple[date, date]]:
    """Collapse a set of missing voucher dates into minimal <=7-day contiguous fetch windows."""
    unique = sorted(set(dates))
    if not unique:
        return []
    windows: list[tuple[date, date]] = []
    win_start = unique[0]
    win_end = unique[0]
    for d in unique[1:]:
        if (d - win_start).days < max_span_days:
            win_end = d
        else:
            windows.append((win_start, win_end))
            win_start = d
            win_end = d
    windows.append((win_start, win_end))
    return windows


class TallySyncAgent:
    def __init__(self, config: AgentConfig):
        self.config = config
        self.cloud = CloudSyncClient(config)
        # Disable HTTP keep-alive for TallyPrime localhost:9000 — Tally drops idle TCP sockets
        # abruptly, which otherwise triggers [WinError 10054] when reusing a pooled socket.
        self._tally_client = httpx.Client(
            timeout=config.tally_fetch_timeout_seconds,
            headers={
                "Content-Type": "application/xml; charset=utf-8",
                "Connection": "close",
            },
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._last_reconcile_at: dict[str, datetime] = {}

    def close(self) -> None:
        self._tally_client.close()
        self.cloud.close()

    def _query_tally(
        self, endpoint: str, xml_body: str, timeout: float, retries: int = 3
    ) -> str:
        # HARD SAFETY GATE: Refuse to transmit anything other than read-only Tally Export XML
        assert_readonly_tally_xml(xml_body)
        payload = xml_body.encode("utf-8")
        last_exc: Optional[Exception] = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                resp = self._tally_client.post(
                    endpoint,
                    content=payload,
                    timeout=timeout,
                )
                resp.raise_for_status()
                return resp.text
            except (httpx.RequestError, OSError) as exc:
                last_exc = exc
                if attempt < retries:
                    wait_s = min(1.5 * attempt, 5.0)
                    logger.warning(
                        "Tally query to %s failed (attempt %d/%d: %s); retrying in %.1fs...",
                        endpoint,
                        attempt,
                        retries,
                        exc,
                        wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def discover_companies(self) -> tuple[list[str], dict[str, tuple[str, CompanySyncMeta]]]:
        """Probe all configured LAN TallyPrime endpoints.

        Returns:
            active_endpoints: list of reachable Tally endpoints
            companies_by_guid: mapping guid -> (best_endpoint, CompanySyncMeta)
        """
        active_endpoints: list[str] = []
        companies_by_guid: dict[str, tuple[str, CompanySyncMeta]] = {}
        ping_xml = build_list_companies_xml()

        for ep in self.config.tally_endpoints:
            try:
                raw = self._query_tally(
                    ep, ping_xml, timeout=self.config.tally_probe_timeout_seconds, retries=1
                )
                comps = parse_companies_xml(raw, source_host=ep)
                active_endpoints.append(ep)
                for c in comps:
                    prev = companies_by_guid.get(c.guid)
                    # If multiple LAN PCs have the same company open, pick the one with highest ALTERID
                    if prev is None or (c.last_vch_alter_id, c.last_mst_alter_id) > (
                        prev[1].last_vch_alter_id,
                        prev[1].last_mst_alter_id,
                    ):
                        companies_by_guid[c.guid] = (ep, c)
            except (httpx.RequestError, httpx.HTTPStatusError):
                logger.debug("Tally endpoint %s is currently offline.", ep)
            except Exception as exc:
                logger.warning("Failed parsing company list from %s: %s", ep, exc)

        return active_endpoints, companies_by_guid

    def _sync_single_company(
        self, endpoint: str, comp: CompanySyncMeta, force_full: bool = False
    ) -> dict:
        stats = {
            "company": comp.name,
            "masters_synced": 0,
            "vouchers_synced": 0,
            "reconciled_deleted": 0,
            "reconciled_healed": 0,
        }
        cloud_state = self.cloud.get_company_state(comp.guid)
        cloud_mst_id = cloud_state.last_mst_alter_id if cloud_state else 0
        cloud_vch_id = cloud_state.last_vch_alter_id if cloud_state else 0
        is_first_sync = cloud_state is None

        fy_start_default, fy_end_default = get_indian_fy()
        sync_start = comp.books_from or comp.starting_from or fy_start_default
        sync_end = max(date.today(), fy_end_default)

        # 1. Masters sync (first sync, forced full resync, or Tally's ALTMSTID advanced)
        need_masters = (
            force_full
            or is_first_sync
            or comp.last_mst_alter_id > cloud_mst_id
            or comp.last_mst_alter_id == 0
        )
        if need_masters:
            min_mst = 0 if (force_full or is_first_sync or comp.last_mst_alter_id == 0) else cloud_mst_id
            logger.info(
                "Syncing masters for '%s' (cloud_mst=%d -> tally_mst=%d, full=%s)...",
                comp.name,
                cloud_mst_id,
                comp.last_mst_alter_id,
                min_mst == 0,
            )
            mst_xml = self._query_tally(
                endpoint,
                build_masters_xml(comp.name, min_alter_id=min_mst),
                timeout=self.config.tally_fetch_timeout_seconds,
            )
            mst_req = parse_masters_xml(mst_xml, comp, is_full_sync=(min_mst == 0))
            ack = self.cloud.push_masters(mst_req)
            stats["masters_synced"] = ack.processed
            logger.info("Synced %d masters for '%s'.", ack.processed, comp.name)

        # 2. Vouchers sync (Chunked Initial/Full Sync vs Explicit-FY ALTERID Delta Sync)
        need_vouchers = force_full or is_first_sync or cloud_vch_id == 0 or comp.last_vch_alter_id > cloud_vch_id
        if need_vouchers:
            if force_full or is_first_sync or cloud_vch_id == 0:
                today_dt = date.today()
                chunks = _date_chunks(sync_start, min(today_dt, sync_end), chunk_days=7)
                if sync_end > today_dt:
                    # Single lightweight tail chunk for any post/future-dated vouchers in current FY
                    chunks.append((today_dt + timedelta(days=1), sync_end))
                logger.info(
                    "%s chunked voucher sync for '%s': %s to %s (%d chunks)...",
                    "Full" if force_full else "Initial",
                    comp.name,
                    sync_start,
                    sync_end,
                    len(chunks),
                )
                seen_guids: set[str] = set()
                for idx_chunk, (c_start, c_end) in enumerate(chunks):
                    if idx_chunk > 0 and self.config.inter_chunk_delay_seconds > 0:
                        # Polite pause so TallyPrime never lags for employees during chunked sync
                        time.sleep(self.config.inter_chunk_delay_seconds)
                    vch_xml = self._query_tally(
                        endpoint,
                        build_vouchers_xml(comp.name, from_date=c_start, to_date=c_end),
                        timeout=self.config.tally_fetch_timeout_seconds,
                    )
                    vouchers = [
                        v for v in parse_vouchers_xml(vch_xml) if v.guid not in seen_guids
                    ]
                    if not vouchers:
                        continue
                    seen_guids.update(v.guid for v in vouchers)
                    # CRITICAL: advance_checkpoint=False on intermediate chunks so an interruption
                    # NEVER skips remaining weeks on retry!
                    pushed = self._push_voucher_batches(
                        comp.guid,
                        vouchers,
                        endpoint,
                        chunk_label=f"{c_start.strftime('%Y-%m')}",
                        target_max_alter=0,
                        advance_checkpoint=False,
                    )
                    stats["vouchers_synced"] += pushed
                    logger.info(
                        "Chunk %d/%d (%s..%s): synced %d vouchers for '%s'.",
                        idx_chunk + 1,
                        len(chunks),
                        c_start,
                        c_end,
                        pushed,
                        comp.name,
                    )
                # ONLY advance company checkpoint AFTER every chunk has succeeded!
                if comp.last_vch_alter_id > 0:
                    self.cloud.push_vouchers(
                        VouchersSyncRequest(
                            company_guid=comp.guid,
                            vouchers=[],
                            max_vch_alter_id=comp.last_vch_alter_id,
                            chunk_label="full-checkpoint" if force_full else "initial-checkpoint",
                            source_host=endpoint,
                            advance_checkpoint=True,
                        )
                    )
            else:
                logger.info(
                    "Incremental delta voucher sync for '%s' (%s..%s, ALTERID %d -> %d)...",
                    comp.name,
                    sync_start,
                    sync_end,
                    cloud_vch_id,
                    comp.last_vch_alter_id,
                )
                # Always pass explicit full-FY dates so Tally's active UI period never hides backdated edits!
                vch_xml = self._query_tally(
                    endpoint,
                    build_vouchers_xml(
                        comp.name,
                        from_date=sync_start,
                        to_date=sync_end,
                        min_alter_id=cloud_vch_id,
                    ),
                    timeout=self.config.tally_fetch_timeout_seconds,
                )
                vouchers = parse_vouchers_xml(vch_xml)
                stats["vouchers_synced"] += self._push_voucher_batches(
                    comp.guid,
                    vouchers,
                    endpoint,
                    chunk_label="delta",
                    target_max_alter=comp.last_vch_alter_id,
                    advance_checkpoint=True,
                )
                logger.info("Synced %d delta vouchers for '%s'.", stats["vouchers_synced"], comp.name)
        else:
            logger.debug("Company '%s' is up to date (ALTVCHID=%d).", comp.name, cloud_vch_id)

        # 3. Fast Deletion & Missing-Voucher Self-Healing Reconciliation
        # Runs automatically after any voucher delta sync (so delete+edit reflects within 20s!)
        # AND periodically every `reconcile_interval_minutes` (catches pure deletes too).
        last_rec = self._last_reconcile_at.get(comp.guid)
        now = datetime.now()
        due_reconcile = (
            force_full
            or stats["vouchers_synced"] > 0
            or last_rec is None
            or (now - last_rec).total_seconds() >= self.config.reconcile_interval_minutes * 60
        )
        if due_reconcile:
            try:
                # Full-company GUID-only export (~1s, no TDL date filter overhead)
                guids_xml = self._query_tally(
                    endpoint,
                    build_voucher_guids_xml(comp.name),
                    timeout=self.config.tally_fetch_timeout_seconds,
                )
                guid_date_map = parse_voucher_guids_with_dates_xml(guids_xml)
                active_guids = list(guid_date_map.keys())
                if not active_guids and cloud_state and cloud_state.voucher_count > 10:
                    logger.warning(
                        "Reconciliation skipped for '%s': Tally returned 0 GUIDs against %d cloud vouchers.",
                        comp.name,
                        cloud_state.voucher_count,
                    )
                    return stats

                ack = self.cloud.push_reconcile(
                    ReconcileVouchersRequest(
                        company_guid=comp.guid,
                        active_guids=active_guids,
                        from_date=None,
                        to_date=None,
                    )
                )
                stats["reconciled_deleted"] = ack.deleted
                if ack.deleted > 0:
                    logger.info(
                        "Reconciled '%s': marked %d deleted vouchers.", comp.name, ack.deleted
                    )

                # Self-heal ANY voucher present in Tally but missing from Cloud DB!
                if ack.missing_guids:
                    missing_set = set(ack.missing_guids)
                    missing_dates = [
                        guid_date_map[g] for g in missing_set if guid_date_map.get(g) is not None
                    ]
                    heal_windows = (
                        _merge_dates_to_windows(missing_dates, max_span_days=7)
                        if missing_dates
                        else _date_chunks(sync_start, sync_end, chunk_days=7)
                    )
                    logger.info(
                        "Reconcile detected %d missing vouchers for '%s'; self-healing across %d window(s)...",
                        len(missing_set),
                        comp.name,
                        len(heal_windows),
                    )
                    healed = 0
                    for w_idx, (w_start, w_end) in enumerate(heal_windows):
                        if w_idx > 0 and self.config.inter_chunk_delay_seconds > 0:
                            time.sleep(self.config.inter_chunk_delay_seconds)
                        heal_xml = self._query_tally(
                            endpoint,
                            build_vouchers_xml(comp.name, from_date=w_start, to_date=w_end),
                            timeout=self.config.tally_fetch_timeout_seconds,
                        )
                        fetched = parse_vouchers_xml(heal_xml)
                        to_upload = [v for v in fetched if v.guid in missing_set]
                        if to_upload:
                            healed += self._push_voucher_batches(
                                comp.guid,
                                to_upload,
                                endpoint,
                                chunk_label="reconcile-heal",
                                target_max_alter=0,
                                advance_checkpoint=False,
                            )
                    stats["reconciled_healed"] = healed
                    logger.info(
                        "Reconcile self-healed %d/%d missing vouchers for '%s'.",
                        healed,
                        len(missing_set),
                        comp.name,
                    )

                self._last_reconcile_at[comp.guid] = now
            except Exception as exc:
                logger.warning("Reconciliation skipped for '%s': %s", comp.name, exc)

        return stats

    def _push_voucher_batches(
        self,
        company_guid: str,
        vouchers: list,
        endpoint: str,
        chunk_label: str,
        target_max_alter: int,
        advance_checkpoint: bool = True,
    ) -> int:
        total = 0
        bs = max(1, self.config.batch_size)
        if not vouchers and target_max_alter > 0:
            self.cloud.push_vouchers(
                VouchersSyncRequest(
                    company_guid=company_guid,
                    vouchers=[],
                    max_vch_alter_id=target_max_alter,
                    chunk_label=chunk_label,
                    source_host=endpoint,
                    advance_checkpoint=advance_checkpoint,
                )
            )
            return 0

        for idx in range(0, len(vouchers), bs):
            batch = vouchers[idx : idx + bs]
            is_last = idx + bs >= len(vouchers)
            batch_max_alter = max((v.alter_id for v in batch), default=0)
            if is_last:
                batch_max_alter = max(batch_max_alter, target_max_alter)
            ack = self.cloud.push_vouchers(
                VouchersSyncRequest(
                    company_guid=company_guid,
                    vouchers=batch,
                    max_vch_alter_id=batch_max_alter,
                    chunk_label=chunk_label,
                    source_host=endpoint,
                    advance_checkpoint=(advance_checkpoint and is_last),
                )
            )
            total += ack.processed
        return total

    def run_cycle(self, force_full: bool = False) -> dict:
        """Execute one full discovery + smart incremental (or forced full) sync cycle."""
        active_endpoints, companies_by_guid = self.discover_companies()
        tally_online = len(active_endpoints) > 0
        loaded_names = [meta.name for _, meta in companies_by_guid.values()]

        self.cloud.send_heartbeat(
            AgentHeartbeatRequest(
                agent_id=self.config.agent_id,
                hostname=self.config.hostname,
                tally_online=tally_online,
                active_endpoints=active_endpoints,
                loaded_companies=loaded_names,
            )
        )

        if not tally_online:
            logger.info(
                "TallyPrime offline across %d configured endpoint(s). Cloud DB continues serving last synced data.",
                len(self.config.tally_endpoints),
            )
            return {"tally_online": False, "companies_synced": []}

        if not companies_by_guid:
            logger.info("TallyPrime is running on %s, but no company is currently open.", active_endpoints)
            return {"tally_online": True, "companies_synced": []}

        results = []
        for guid, (ep, comp) in companies_by_guid.items():
            try:
                res = self._sync_single_company(ep, comp, force_full=force_full)
                results.append(res)
            except Exception as exc:
                logger.error("Failed syncing company '%s' from %s: %s", comp.name, ep, exc)
                results.append({"company": comp.name, "error": str(exc)})

        return {"tally_online": True, "companies_synced": results}

    def run_forever(self) -> None:
        logger.info(
            "Starting Tally Office Sync Agent [%s] | Endpoints=%s | Cloud=%s | Poll=%ds",
            self.config.agent_id,
            self.config.tally_endpoints,
            self.config.cloud_api_url,
            self.config.poll_interval_seconds,
        )
        try:
            while True:
                self.run_cycle()
                time.sleep(self.config.poll_interval_seconds)
        except KeyboardInterrupt:
            logger.info("Sync agent stopped by user.")
        finally:
            self.close()


    def verify_only(self) -> int:
        """Safe read-only pre-flight diagnostic for the office PC (writes zero data anywhere)."""
        print("=" * 64)
        print("  Tally Read-Only Sync Agent — Pre-Flight Safety & Connectivity Check")
        print("=" * 64)
        print(f"Configured Tally LAN endpoints : {self.config.tally_endpoints}")
        print(f"Configured Cloud API URL       : {self.config.cloud_api_url}")
        print("Safety mode                    : STRICT READ-ONLY (Export XML only; zero file-system access)")
        print()

        # 1. Check TallyPrime LAN connectivity
        active_eps, companies = self.discover_companies()
        if not active_eps:
            print("[WARN] No TallyPrime instance responded on the configured endpoints.")
            print("       Make sure TallyPrime is open and F1 -> Settings -> Connectivity ->")
            print("       Client/Server Configuration has 'TallyPrime acts as: Both' & Port 9000.")
        else:
            print(f"[OK] Reachable TallyPrime endpoints: {active_eps}")
            if not companies:
                print("[WARN] TallyPrime is running, but no company is currently open.")
            else:
                print(f"[OK] Found {len(companies)} open company/companies:")
                for _guid, (ep, meta) in companies.items():
                    print(
                        f"     • {meta.name} (from {ep} | BooksFrom={meta.books_from} "
                        f"| ALTMSTID={meta.last_mst_alter_id} | ALTVCHID={meta.last_vch_alter_id})"
                    )

        # 2. Check Cloud API reachability & API Key auth
        print()
        print("Contacting Cloud API (free-tier cloud may take ~25s to wake up on first call)...")
        try:
            health_resp = httpx.get(
                f"{self.config.cloud_api_url.rstrip('/')}/health", timeout=60.0
            )
            health_resp.raise_for_status()
            print(f"[OK] Cloud API reachable: {health_resp.json()}")

            auth_resp = httpx.get(
                f"{self.config.cloud_api_url.rstrip('/')}/api/v1/companies",
                headers={"X-API-Key": self.config.sync_api_key},
                timeout=30.0,
            )
            if auth_resp.status_code == 200:
                print("[OK] Cloud API key authentication PASSED.")
            elif auth_resp.status_code == 401:
                print("[FAIL] Cloud API rejected SYNC_API_KEY (401 Unauthorized). Check agent_config.yaml!")
                return 2
            else:
                print(f"[WARN] Cloud API returned status {auth_resp.status_code}.")
        except Exception as exc:
            print(f"[FAIL] Could not reach Cloud API at {self.config.cloud_api_url}: {exc}")
            return 1

        print("\nPre-flight check complete!")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only TallyPrime Office Sync Agent")
    parser.add_argument("--config", type=str, default=None, help="Path to agent_config.yaml")
    parser.add_argument("--once", action="store_true", help="Run a single sync cycle and exit")
    parser.add_argument(
        "--full-resync",
        action="store_true",
        help="Read-only full refresh of all masters, FY vouchers, and reconciliation, then exit",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Read-only diagnostic: test Tally LAN & Cloud connectivity without syncing any data",
    )
    args = parser.parse_args()

    cfg = load_agent_config(args.config)
    agent = TallySyncAgent(cfg)
    if args.verify_only:
        try:
            code = agent.verify_only()
            raise SystemExit(code)
        finally:
            agent.close()
    elif args.full_resync:
        try:
            summary = agent.run_cycle(force_full=True)
            logger.info("Full read-only resync completed: %s", summary)
        finally:
            agent.close()
    elif args.once:
        try:
            summary = agent.run_cycle()
            logger.info("Single cycle completed: %s", summary)
        finally:
            agent.close()
    else:
        agent.run_forever()


if __name__ == "__main__":
    main()

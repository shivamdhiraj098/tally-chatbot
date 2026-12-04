"""Resilient HTTPS client for pushing compressed Tally sync batches to the Cloud Backend."""

from __future__ import annotations

import gzip
import logging
from typing import Optional

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from shared.models import (
    AgentHeartbeatRequest,
    CompanySyncStateResponse,
    MastersSyncRequest,
    ReconcileVouchersRequest,
    SyncAckResponse,
    VouchersSyncRequest,
)
from sync_agent.config import AgentConfig

logger = logging.getLogger(__name__)


class CloudSyncClient:
    """Outbound-only HTTPS sync client (works behind office NAT/Wi-Fi without port forwarding)."""

    def __init__(self, config: AgentConfig):
        self.config = config
        self.base_url = config.cloud_api_url.rstrip("/")
        self.headers = {
            "X-API-Key": config.sync_api_key,
            "Content-Type": "application/json",
            "User-Agent": f"TallySyncAgent/{config.agent_id}",
        }
        self._client = httpx.Client(
            timeout=config.cloud_timeout_seconds,
            headers=self.headers,
            limits=httpx.Limits(max_keepalive_connections=2, keepalive_expiry=15.0),
        )

    def close(self) -> None:
        self._client.close()

    def _post_json(self, path: str, json_bytes: bytes) -> dict:
        headers = dict(self.headers)
        body = json_bytes
        if self.config.enable_gzip and len(json_bytes) > 1024:
            body = gzip.compress(json_bytes)
            headers["Content-Encoding"] = "gzip"

        resp = self._client.post(f"{self.base_url}{path}", content=body, headers=headers)
        resp.raise_for_status()
        return resp.json()

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=1, max=15),
        retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError, OSError)),
        reraise=True,
    )
    def get_company_state(self, company_guid: str) -> Optional[CompanySyncStateResponse]:
        resp = self._client.get(f"{self.base_url}/api/v1/sync/state/{company_guid}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return CompanySyncStateResponse(**resp.json())

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=1, max=20),
        retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError, OSError)),
        reraise=True,
    )
    def push_masters(self, payload: MastersSyncRequest) -> SyncAckResponse:
        data = self._post_json(
            "/api/v1/sync/masters", payload.model_dump_json().encode("utf-8")
        )
        return SyncAckResponse(**data)

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=1, max=20),
        retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError, OSError)),
        reraise=True,
    )
    def push_vouchers(self, payload: VouchersSyncRequest) -> SyncAckResponse:
        data = self._post_json(
            "/api/v1/sync/vouchers", payload.model_dump_json().encode("utf-8")
        )
        return SyncAckResponse(**data)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError, OSError)),
        reraise=True,
    )
    def push_reconcile(self, payload: ReconcileVouchersRequest) -> SyncAckResponse:
        data = self._post_json(
            "/api/v1/sync/reconcile", payload.model_dump_json().encode("utf-8")
        )
        return SyncAckResponse(**data)

    def send_heartbeat(self, payload: AgentHeartbeatRequest) -> None:
        try:
            self._post_json(
                "/api/v1/sync/heartbeat", payload.model_dump_json().encode("utf-8")
            )
        except Exception as exc:
            logger.debug("Heartbeat failed (cloud unreachable?): %s", exc)

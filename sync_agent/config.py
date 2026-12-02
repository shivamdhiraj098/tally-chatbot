"""Configuration loader for the Office Tally Sync Agent."""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class AgentConfig(BaseModel):
    agent_id: str = Field(default_factory=lambda: f"office-agent-{socket.gethostname().lower()}")
    hostname: str = Field(default_factory=socket.gethostname)
    cloud_api_url: str = "http://localhost:8000"
    sync_api_key: str = "dev-sync-secret-change-me"
    tally_endpoints: list[str] = Field(default_factory=lambda: ["http://localhost:9000"])
    poll_interval_seconds: int = 60
    reconcile_interval_minutes: int = 30
    batch_size: int = 150
    tally_probe_timeout_seconds: float = 3.0
    tally_fetch_timeout_seconds: float = 120.0
    inter_chunk_delay_seconds: float = 0.5
    cloud_timeout_seconds: float = 90.0
    enable_gzip: bool = True


def load_agent_config(config_path: Optional[str] = None) -> AgentConfig:
    load_dotenv()
    data: dict = {}

    # Environment defaults (only applied when not overridden by explicit config file)
    if os.getenv("CLOUD_API_URL"):
        data["cloud_api_url"] = os.environ["CLOUD_API_URL"].rstrip("/")
    if os.getenv("SYNC_API_KEY"):
        data["sync_api_key"] = os.environ["SYNC_API_KEY"]
    if os.getenv("TALLY_ENDPOINTS"):
        endpoints = [
            e.strip().rstrip("/")
            for e in os.environ["TALLY_ENDPOINTS"].split(",")
            if e.strip()
        ]
        if endpoints:
            data["tally_endpoints"] = endpoints
    if os.getenv("SYNC_INTERVAL_SECONDS"):
        data["poll_interval_seconds"] = int(os.environ["SYNC_INTERVAL_SECONDS"])
    if os.getenv("RECONCILE_INTERVAL_MINUTES"):
        data["reconcile_interval_minutes"] = int(os.environ["RECONCILE_INTERVAL_MINUTES"])
    if os.getenv("SYNC_BATCH_SIZE"):
        data["batch_size"] = int(os.environ["SYNC_BATCH_SIZE"])

    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path))
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "agent_config.yaml")
    candidates.extend([Path("agent_config.yaml"), Path("sync_agent/agent_config.yaml")])

    for path in candidates:
        if path.exists():
            with path.open("r", encoding="utf-8") as fh:
                loaded = yaml.safe_load(fh) or {}
                if isinstance(loaded, dict):
                    data.update(loaded)
            break

    return AgentConfig(**data)

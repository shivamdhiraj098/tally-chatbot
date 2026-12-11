"""Shared Pydantic models for Tally Sync Agent <-> Cloud Backend communication."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field


class CompanySyncMeta(BaseModel):
    guid: str
    name: str
    formal_name: Optional[str] = None
    company_number: Optional[str] = None
    starting_from: Optional[date] = None
    books_from: Optional[date] = None
    currency_symbol: str = "₹"
    gstin: Optional[str] = None
    state: Optional[str] = None
    last_mst_alter_id: int = 0
    last_vch_alter_id: int = 0
    source_host: Optional[str] = None


class GroupPayload(BaseModel):
    guid: Optional[str] = None
    name: str
    parent_name: Optional[str] = None
    primary_group: Optional[str] = None
    nature: Optional[str] = None  # Assets, Liabilities, Income, Expenses
    is_revenue: Optional[bool] = None
    affects_gross_profit: Optional[bool] = None
    alter_id: int = 0


class LedgerPayload(BaseModel):
    guid: Optional[str] = None
    name: str
    parent_name: Optional[str] = None
    opening_balance: Decimal = Decimal("0.00")  # Tally convention: negative=Dr, positive=Cr
    credit_period_days: Optional[int] = None
    credit_limit: Optional[Decimal] = None
    gstin: Optional[str] = None
    pan: Optional[str] = None
    state: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    is_billwise_on: bool = False
    alter_id: int = 0


class VoucherTypePayload(BaseModel):
    guid: Optional[str] = None
    name: str
    parent_name: Optional[str] = None
    alter_id: int = 0


class StockGroupPayload(BaseModel):
    guid: Optional[str] = None
    name: str
    parent_name: Optional[str] = None
    alter_id: int = 0


class StockItemPayload(BaseModel):
    guid: Optional[str] = None
    name: str
    parent_name: Optional[str] = None
    base_unit: Optional[str] = None
    opening_qty: Decimal = Decimal("0.000")
    opening_rate: Decimal = Decimal("0.00")
    opening_value: Decimal = Decimal("0.00")
    closing_qty: Decimal = Decimal("0.000")
    closing_rate: Decimal = Decimal("0.00")
    closing_value: Decimal = Decimal("0.00")
    hsn_code: Optional[str] = None
    gst_rate: Optional[Decimal] = None
    alter_id: int = 0


class BillAllocationPayload(BaseModel):
    bill_name: str
    bill_type: str = "New Ref"  # New Ref, Agst Ref, Advance, On Account
    amount: Decimal = Decimal("0.00")  # Tally signed: negative=Dr, positive=Cr
    credit_period_days: Optional[int] = None
    due_date: Optional[date] = None


class VoucherLedgerEntryPayload(BaseModel):
    ledger_name: str
    amount: Decimal = Decimal("0.00")  # Tally signed: negative=Dr, positive=Cr
    is_party_ledger: bool = False
    cost_centre: Optional[str] = None
    bill_allocations: list[BillAllocationPayload] = Field(default_factory=list)


class VoucherInventoryEntryPayload(BaseModel):
    stock_item_name: str
    godown_name: Optional[str] = None
    batch_name: Optional[str] = None
    is_inward: bool = False
    quantity: Decimal = Decimal("0.000")
    unit: Optional[str] = None
    rate: Decimal = Decimal("0.00")
    amount: Decimal = Decimal("0.00")
    discount_pct: Decimal = Decimal("0.00")


class VoucherPayload(BaseModel):
    guid: str
    master_id: Optional[int] = None
    alter_id: int = 0
    voucher_date: date
    voucher_type: str
    voucher_number: Optional[str] = None
    reference: Optional[str] = None
    party_ledger_name: Optional[str] = None
    narration: Optional[str] = None
    is_cancelled: bool = False
    is_optional: bool = False
    is_postdated: bool = False
    irn: Optional[str] = None
    irn_ack_no: Optional[str] = None
    irn_ack_date: Optional[date] = None
    eway_bill_no: Optional[str] = None
    ledger_entries: list[VoucherLedgerEntryPayload] = Field(default_factory=list)
    inventory_entries: list[VoucherInventoryEntryPayload] = Field(default_factory=list)


class StockSnapshotPayload(BaseModel):
    as_of_date: date
    opening_stock_value: Decimal = Decimal("0.00")
    closing_stock_value: Decimal = Decimal("0.00")


class MastersSyncRequest(BaseModel):
    company: CompanySyncMeta
    groups: list[GroupPayload] = Field(default_factory=list)
    ledgers: list[LedgerPayload] = Field(default_factory=list)
    voucher_types: list[VoucherTypePayload] = Field(default_factory=list)
    stock_groups: list[StockGroupPayload] = Field(default_factory=list)
    stock_items: list[StockItemPayload] = Field(default_factory=list)
    stock_snapshot: Optional[StockSnapshotPayload] = None
    max_mst_alter_id: int = 0
    is_full_sync: bool = False


class VouchersSyncRequest(BaseModel):
    company_guid: str
    vouchers: list[VoucherPayload] = Field(default_factory=list)
    max_vch_alter_id: int = 0
    chunk_label: Optional[str] = None
    source_host: Optional[str] = None
    advance_checkpoint: bool = True


class ReconcileVouchersRequest(BaseModel):
    company_guid: str
    active_guids: list[str] = Field(default_factory=list)
    from_date: Optional[date] = None
    to_date: Optional[date] = None


class AgentHeartbeatRequest(BaseModel):
    agent_id: str
    hostname: str
    tally_online: bool
    active_endpoints: list[str] = Field(default_factory=list)
    loaded_companies: list[str] = Field(default_factory=list)


class CompanySyncStateResponse(BaseModel):
    company_guid: str
    company_name: str
    last_mst_alter_id: int
    last_vch_alter_id: int
    last_sync_at: Optional[datetime] = None
    voucher_count: int = 0
    ledger_count: int = 0


class SyncAckResponse(BaseModel):
    status: str = "ok"
    company_guid: str
    processed: int = 0
    deleted: int = 0
    missing_guids: list[str] = Field(default_factory=list)
    last_mst_alter_id: int = 0
    last_vch_alter_id: int = 0
    message: str = ""

"""Normalized Multi-Company Tally Accounting Schema (PostgreSQL & SQLite compatible).

Accounting Sign Convention (Matches TallyPrime XML natively):
- Signed `amount` and `opening_balance`:
    * Negative (< 0) = Debit (Dr)
    * Positive (> 0) = Credit (Cr)
- Explicit `debit_amount` (>= 0) and `credit_amount` (>= 0) are stored alongside `amount`
  on every `voucher_ledger_entries` row so analytical queries and ad-hoc AI SQL are unambiguous.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guid: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    name_lower: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    formal_name: Mapped[Optional[str]] = mapped_column(String(255))
    company_number: Mapped[Optional[str]] = mapped_column(String(32))
    starting_from: Mapped[Optional[date]] = mapped_column(Date)
    books_from: Mapped[Optional[date]] = mapped_column(Date)
    currency_symbol: Mapped[str] = mapped_column(String(16), default="₹")
    gstin: Mapped[Optional[str]] = mapped_column(String(32))
    state: Mapped[Optional[str]] = mapped_column(String(100))

    # Incremental sync checkpoints (Tally ALTERID tracking)
    last_mst_alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_vch_alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_reconcile_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    source_host: Mapped[Optional[str]] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    groups: Mapped[list[AccountGroup]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    ledgers: Mapped[list[Ledger]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    vouchers: Mapped[list[Voucher]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )


class AccountGroup(Base):
    __tablename__ = "account_groups"
    __table_args__ = (
        UniqueConstraint("company_id", "name_lower", name="uq_group_company_name"),
        Index("ix_group_company_primary", "company_id", "primary_group"),
        Index("ix_group_company_nature", "company_id", "nature"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[Optional[str]] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    name_lower: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_name: Mapped[Optional[str]] = mapped_column(String(255))

    # Resolved canonical Tally classification (auto-computed on sync)
    primary_group: Mapped[Optional[str]] = mapped_column(String(128))
    top_group: Mapped[Optional[str]] = mapped_column(String(128))
    nature: Mapped[Optional[str]] = mapped_column(String(32))  # Assets, Liabilities, Income, Expenses
    is_revenue: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    affects_gross_profit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    hierarchy_path: Mapped[Optional[str]] = mapped_column(Text)
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    company: Mapped[Company] = relationship(back_populates="groups")


class Ledger(Base):
    __tablename__ = "ledgers"
    __table_args__ = (
        UniqueConstraint("company_id", "name_lower", name="uq_ledger_company_name"),
        Index("ix_ledger_company_nature", "company_id", "nature", "top_group"),
        Index("ix_ledger_company_flags", "company_id", "is_cash_or_bank", "is_debtor", "is_creditor"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[Optional[str]] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    name_lower: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_group_name: Mapped[Optional[str]] = mapped_column(String(255))
    group_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("account_groups.id", ondelete="SET NULL")
    )

    # Denormalized resolved classification for sub-15ms reporting across millions of rows
    primary_group: Mapped[Optional[str]] = mapped_column(String(128))
    top_group: Mapped[Optional[str]] = mapped_column(String(128))
    nature: Mapped[Optional[str]] = mapped_column(String(32))
    is_revenue: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    affects_gross_profit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_cash_or_bank: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_debtor: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_creditor: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_gst_ledger: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    hierarchy_path: Mapped[Optional[str]] = mapped_column(Text)

    # Signed Tally Opening Balance: negative = Dr, positive = Cr
    opening_balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), nullable=False
    )
    credit_period_days: Mapped[Optional[int]] = mapped_column(Integer)
    credit_limit: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 2))
    gstin: Mapped[Optional[str]] = mapped_column(String(32))
    pan: Mapped[Optional[str]] = mapped_column(String(32))
    state: Mapped[Optional[str]] = mapped_column(String(100))
    phone: Mapped[Optional[str]] = mapped_column(String(64))
    email: Mapped[Optional[str]] = mapped_column(String(255))
    address: Mapped[Optional[str]] = mapped_column(Text)
    is_billwise_on: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    company: Mapped[Company] = relationship(back_populates="ledgers")


class VoucherType(Base):
    __tablename__ = "voucher_types"
    __table_args__ = (
        UniqueConstraint("company_id", "name_lower", name="uq_vchtype_company_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[Optional[str]] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    name_lower: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_name: Mapped[Optional[str]] = mapped_column(String(128))
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)


class StockGroup(Base):
    __tablename__ = "stock_groups"
    __table_args__ = (
        UniqueConstraint("company_id", "name_lower", name="uq_stockgroup_company_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[Optional[str]] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    name_lower: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_name: Mapped[Optional[str]] = mapped_column(String(255))
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)


class StockItem(Base):
    __tablename__ = "stock_items"
    __table_args__ = (
        UniqueConstraint("company_id", "name_lower", name="uq_stockitem_company_name"),
        Index("ix_stockitem_company_parent", "company_id", "parent_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[Optional[str]] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    name_lower: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_name: Mapped[Optional[str]] = mapped_column(String(255))
    base_unit: Mapped[Optional[str]] = mapped_column(String(64))
    opening_qty: Mapped[Decimal] = mapped_column(Numeric(18, 3), default=Decimal("0.000"))
    opening_rate: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    opening_value: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    closing_qty: Mapped[Decimal] = mapped_column(Numeric(18, 3), default=Decimal("0.000"))
    closing_rate: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    closing_value: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    hsn_code: Mapped[Optional[str]] = mapped_column(String(32))
    gst_rate: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2))
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)


class StockSnapshot(Base):
    """Stores Tally's exact Opening & Closing Stock valuation per company & date."""

    __tablename__ = "stock_snapshots"
    __table_args__ = (
        UniqueConstraint("company_id", "as_of_date", name="uq_stocksnap_company_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    opening_stock_value: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), nullable=False
    )
    closing_stock_value: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class Voucher(Base):
    __tablename__ = "vouchers"
    __table_args__ = (
        UniqueConstraint("company_id", "guid", name="uq_voucher_company_guid"),
        Index("ix_voucher_company_date", "company_id", "voucher_date"),
        Index("ix_voucher_company_type_date", "company_id", "base_voucher_type", "voucher_date"),
        Index("ix_voucher_company_alter", "company_id", "alter_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[str] = mapped_column(String(128), nullable=False)
    master_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    voucher_type: Mapped[str] = mapped_column(String(128), nullable=False)
    base_voucher_type: Mapped[str] = mapped_column(String(128), nullable=False)
    voucher_number: Mapped[Optional[str]] = mapped_column(String(128))
    reference: Mapped[Optional[str]] = mapped_column(String(128))
    party_ledger_name: Mapped[Optional[str]] = mapped_column(String(255))
    narration: Mapped[Optional[str]] = mapped_column(Text)
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), nullable=False
    )
    is_cancelled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_optional: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_postdated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    irn: Mapped[Optional[str]] = mapped_column(String(128))
    irn_ack_no: Mapped[Optional[str]] = mapped_column(String(64))
    irn_ack_date: Mapped[Optional[date]] = mapped_column(Date)
    eway_bill_no: Mapped[Optional[str]] = mapped_column(String(64))
    synced_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    company: Mapped[Company] = relationship(back_populates="vouchers")
    ledger_entries: Mapped[list[VoucherLedgerEntry]] = relationship(
        back_populates="voucher", cascade="all, delete-orphan"
    )
    inventory_entries: Mapped[list[VoucherInventoryEntry]] = relationship(
        back_populates="voucher", cascade="all, delete-orphan"
    )


class VoucherLedgerEntry(Base):
    __tablename__ = "voucher_ledger_entries"
    __table_args__ = (
        Index("ix_vle_company_ledger_date", "company_id", "ledger_id", "voucher_date"),
        Index("ix_vle_company_date", "company_id", "voucher_date"),
        Index("ix_vle_voucher_id", "voucher_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    voucher_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("vouchers.id", ondelete="CASCADE"), nullable=False
    )
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    ledger_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("ledgers.id", ondelete="SET NULL")
    )
    ledger_name: Mapped[str] = mapped_column(String(255), nullable=False)

    # Signed Tally amount (negative = Debit, positive = Credit)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    debit_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), nullable=False
    )
    credit_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), nullable=False
    )
    is_party_ledger: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cost_centre: Mapped[Optional[str]] = mapped_column(String(255))

    voucher: Mapped[Voucher] = relationship(back_populates="ledger_entries")
    bill_allocations: Mapped[list[BillAllocation]] = relationship(
        back_populates="ledger_entry", cascade="all, delete-orphan"
    )


class BillAllocation(Base):
    __tablename__ = "bill_allocations"
    __table_args__ = (
        Index("ix_bill_company_ledger_bill", "company_id", "ledger_id", "bill_name"),
        Index("ix_bill_company_due", "company_id", "due_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    voucher_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("vouchers.id", ondelete="CASCADE"), nullable=False
    )
    ledger_entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("voucher_ledger_entries.id", ondelete="CASCADE"), nullable=False
    )
    ledger_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("ledgers.id", ondelete="SET NULL")
    )
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    bill_name: Mapped[str] = mapped_column(String(255), nullable=False)
    bill_type: Mapped[str] = mapped_column(String(64), default="New Ref", nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    credit_period_days: Mapped[Optional[int]] = mapped_column(Integer)
    due_date: Mapped[Optional[date]] = mapped_column(Date)

    ledger_entry: Mapped[VoucherLedgerEntry] = relationship(back_populates="bill_allocations")


class VoucherInventoryEntry(Base):
    __tablename__ = "voucher_inventory_entries"
    __table_args__ = (
        Index("ix_vie_company_item_date", "company_id", "stock_item_id", "voucher_date"),
        Index("ix_vie_voucher_id", "voucher_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="CASCADE"), nullable=False
    )
    voucher_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("vouchers.id", ondelete="CASCADE"), nullable=False
    )
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    stock_item_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("stock_items.id", ondelete="SET NULL")
    )
    stock_item_name: Mapped[str] = mapped_column(String(255), nullable=False)
    godown_name: Mapped[Optional[str]] = mapped_column(String(128))
    batch_name: Mapped[Optional[str]] = mapped_column(String(128))
    is_inward: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 3), default=Decimal("0.000"))
    unit: Mapped[Optional[str]] = mapped_column(String(64))
    rate: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0.00"))
    discount_pct: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("0.00"))

    voucher: Mapped[Voucher] = relationship(back_populates="inventory_entries")


class SyncLog(Base):
    __tablename__ = "sync_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("companies.id", ondelete="SET NULL")
    )
    sync_type: Mapped[str] = mapped_column(String(32), nullable=False)  # masters, vouchers, reconcile
    records_processed: Mapped[int] = mapped_column(Integer, default=0)
    records_deleted: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="ok")
    source_host: Mapped[Optional[str]] = mapped_column(String(255))
    details: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class AgentHeartbeat(Base):
    __tablename__ = "agent_heartbeats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    hostname: Mapped[str] = mapped_column(String(255), nullable=False)
    tally_online: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    active_endpoints: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    loaded_companies: Mapped[Optional[str]] = mapped_column(Text)  # JSON list
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
    last_tally_online_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class AuthorizedUser(Base):
    __tablename__ = "authorized_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    full_name: Mapped[Optional[str]] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(32), default="owner", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class NotificationPreference(Base):
    """Persistent per-user Telegram notification settings (live alerts + evening PDF digest)."""

    __tablename__ = "notification_preferences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    live_alerts_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notify_time_ist: Mapped[str] = mapped_column(String(5), default="19:30", nullable=False)  # HH:MM 24h IST
    last_sent_date: Mapped[Optional[date]] = mapped_column(Date)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

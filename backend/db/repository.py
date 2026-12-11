"""Repository for idempotent multi-company Tally ingestion, hierarchy resolution & reconciliation."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from backend.db.schema import (
    AccountGroup,
    AgentHeartbeat,
    AuthorizedUser,
    BillAllocation,
    Company,
    Ledger,
    NotificationPreference,
    StockGroup,
    StockItem,
    StockSnapshot,
    SyncLog,
    Voucher,
    VoucherInventoryEntry,
    VoucherLedgerEntry,
    VoucherType,
)
from shared.models import (
    AgentHeartbeatRequest,
    CompanySyncMeta,
    CompanySyncStateResponse,
    MastersSyncRequest,
    ReconcileVouchersRequest,
    VouchersSyncRequest,
)


# Canonical TallyPrime 28 Standard Account Groups
# Format: lower_name -> (canonical_name, top_group, nature, is_revenue, affects_gross_profit)
STANDARD_TALLY_GROUPS: dict[str, tuple[str, str, str, bool, bool]] = {
    # Assets (Non-Revenue)
    "fixed assets": ("Fixed Assets", "Fixed Assets", "Assets", False, False),
    "investments": ("Investments", "Investments", "Assets", False, False),
    "current assets": ("Current Assets", "Current Assets", "Assets", False, False),
    "bank accounts": ("Bank Accounts", "Current Assets", "Assets", False, False),
    "cash-in-hand": ("Cash-in-Hand", "Current Assets", "Assets", False, False),
    "cash in hand": ("Cash-in-Hand", "Current Assets", "Assets", False, False),
    "deposits (asset)": ("Deposits (Asset)", "Current Assets", "Assets", False, False),
    "loans & advances (asset)": ("Loans & Advances (Asset)", "Current Assets", "Assets", False, False),
    "stock-in-hand": ("Stock-in-Hand", "Current Assets", "Assets", False, False),
    "sundry debtors": ("Sundry Debtors", "Current Assets", "Assets", False, False),
    "misc. expenses (asset)": ("Misc. Expenses (ASSET)", "Misc. Expenses (ASSET)", "Assets", False, False),
    # Liabilities (Non-Revenue)
    "capital account": ("Capital Account", "Capital Account", "Liabilities", False, False),
    "reserves & surplus": ("Reserves & Surplus", "Capital Account", "Liabilities", False, False),
    "retained earnings": ("Retained Earnings", "Capital Account", "Liabilities", False, False),
    "loans (liability)": ("Loans (Liability)", "Loans (Liability)", "Liabilities", False, False),
    "bank od a/c": ("Bank OD A/c", "Loans (Liability)", "Liabilities", False, False),
    "bank occ a/c": ("Bank OCC A/c", "Loans (Liability)", "Liabilities", False, False),
    "secured loans": ("Secured Loans", "Loans (Liability)", "Liabilities", False, False),
    "unsecured loans": ("Unsecured Loans", "Loans (Liability)", "Liabilities", False, False),
    "current liabilities": ("Current Liabilities", "Current Liabilities", "Liabilities", False, False),
    "duties & taxes": ("Duties & Taxes", "Current Liabilities", "Liabilities", False, False),
    "provisions": ("Provisions", "Current Liabilities", "Liabilities", False, False),
    "sundry creditors": ("Sundry Creditors", "Current Liabilities", "Liabilities", False, False),
    "branch / divisions": ("Branch / Divisions", "Branch / Divisions", "Liabilities", False, False),
    "suspense a/c": ("Suspense A/c", "Suspense A/c", "Liabilities", False, False),
    # Income (Revenue)
    "sales accounts": ("Sales Accounts", "Sales Accounts", "Income", True, True),
    "direct incomes": ("Direct Incomes", "Direct Incomes", "Income", True, True),
    "income (direct)": ("Direct Incomes", "Direct Incomes", "Income", True, True),
    "indirect incomes": ("Indirect Incomes", "Indirect Incomes", "Income", True, False),
    "income (indirect)": ("Indirect Incomes", "Indirect Incomes", "Income", True, False),
    # Expenses (Revenue)
    "purchase accounts": ("Purchase Accounts", "Purchase Accounts", "Expenses", True, True),
    "direct expenses": ("Direct Expenses", "Direct Expenses", "Expenses", True, True),
    "expenses (direct)": ("Direct Expenses", "Direct Expenses", "Expenses", True, True),
    "indirect expenses": ("Indirect Expenses", "Indirect Expenses", "Expenses", True, False),
    "expenses (indirect)": ("Indirect Expenses", "Indirect Expenses", "Expenses", True, False),
}

CASH_BANK_GROUPS = {"cash-in-hand", "cash in hand", "bank accounts", "bank od a/c", "bank occ a/c"}
DEBTOR_GROUPS = {"sundry debtors"}
CREDITOR_GROUPS = {"sundry creditors"}
GST_GROUP_NAMES = {"duties & taxes"}

STANDARD_BASE_VOUCHER_TYPES = {
    "sales",
    "purchase",
    "receipt",
    "payment",
    "contra",
    "journal",
    "credit note",
    "debit note",
    "sales order",
    "purchase order",
    "delivery note",
    "receipt note",
    "stock journal",
    "memo",
    "memorandum",
    "reversing journal",
    "rejections in",
    "rejections out",
    "material in",
    "material out",
    "physical stock",
    "job work in order",
    "job work out order",
}

NON_ACCOUNTING_VOUCHER_TYPES_LOWER = {
    "memo",
    "memorandum",
    "sales order",
    "purchase order",
    "delivery note",
    "receipt note",
    "reversing journal",
    "rejections in",
    "rejections out",
    "job work in order",
    "job work out order",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _clean_name(value: Optional[str]) -> str:
    if not value:
        return ""
    cleaned = value.replace("\x04", "").strip()
    if cleaned.lower() in ("primary", ""):
        return ""
    return cleaned


def _has_finalized_invoice(
    irn: Optional[str], irn_ack_no: Optional[str], eway_bill_no: Optional[str]
) -> bool:
    """Return True when TallyPrime has stamped a GST e-Invoice (IRN / Ack No) or e-Way Bill."""
    return bool(
        (irn or "").strip()
        or (irn_ack_no or "").strip()
        or (eway_bill_no or "").strip()
    )


class TallyRepository:
    """Encapsulates all database reads/writes for syncing and user management."""

    def __init__(self, session: Session):
        self.session = session
        self.last_voucher_events: list[dict[str, Any]] = []

    def upsert_company(self, meta: CompanySyncMeta) -> Company:
        company = self.session.execute(
            select(Company).where(Company.guid == meta.guid)
        ).scalar_one_or_none()

        if company is None:
            company = Company(
                guid=meta.guid,
                name=meta.name.strip(),
                name_lower=meta.name.strip().lower(),
                formal_name=meta.formal_name,
                company_number=meta.company_number,
                starting_from=meta.starting_from,
                books_from=meta.books_from,
                currency_symbol=meta.currency_symbol or "₹",
                gstin=meta.gstin,
                state=meta.state,
                source_host=meta.source_host,
                last_sync_at=_utcnow(),
            )
            self.session.add(company)
            self.session.flush()
        else:
            company.name = meta.name.strip()
            company.name_lower = meta.name.strip().lower()
            if meta.formal_name:
                company.formal_name = meta.formal_name
            if meta.company_number:
                company.company_number = meta.company_number
            if meta.starting_from:
                company.starting_from = meta.starting_from
            if meta.books_from:
                company.books_from = meta.books_from
            if meta.currency_symbol:
                company.currency_symbol = meta.currency_symbol
            if meta.gstin:
                company.gstin = meta.gstin
            if meta.state:
                company.state = meta.state
            if meta.source_host:
                company.source_host = meta.source_host
            company.last_sync_at = _utcnow()
            self.session.flush()

        return company

    def get_company_by_guid(self, company_guid: str) -> Optional[Company]:
        return self.session.execute(
            select(Company).where(Company.guid == company_guid)
        ).scalar_one_or_none()

    def get_company_sync_state(self, company_guid: str) -> Optional[CompanySyncStateResponse]:
        company = self.get_company_by_guid(company_guid)
        if not company:
            return None
        vch_count = self.session.execute(
            select(func.count(Voucher.id)).where(
                Voucher.company_id == company.id, Voucher.is_deleted.is_(False)
            )
        ).scalar_one()
        ldg_count = self.session.execute(
            select(func.count(Ledger.id)).where(Ledger.company_id == company.id)
        ).scalar_one()
        return CompanySyncStateResponse(
            company_guid=company.guid,
            company_name=company.name,
            last_mst_alter_id=company.last_mst_alter_id,
            last_vch_alter_id=company.last_vch_alter_id,
            last_sync_at=company.last_sync_at,
            voucher_count=int(vch_count),
            ledger_count=int(ldg_count),
        )

    def sync_masters(self, payload: MastersSyncRequest) -> tuple[Company, int]:
        """Idempotently upsert all masters for a company and resolve account hierarchy."""
        company = self.upsert_company(payload.company)
        processed = 0

        # 1. Account Groups
        existing_groups = {
            g.name_lower: g
            for g in self.session.execute(
                select(AccountGroup).where(AccountGroup.company_id == company.id)
            ).scalars()
        }
        for grp in payload.groups:
            name = _clean_name(grp.name)
            if not name:
                continue
            key = name.lower()
            parent = _clean_name(grp.parent_name) or None
            obj = existing_groups.get(key)
            if obj is None:
                obj = AccountGroup(
                    company_id=company.id,
                    guid=grp.guid,
                    name=name,
                    name_lower=key,
                    parent_name=parent,
                    primary_group=grp.primary_group,
                    nature=grp.nature,
                    is_revenue=bool(grp.is_revenue) if grp.is_revenue is not None else False,
                    affects_gross_profit=(
                        bool(grp.affects_gross_profit)
                        if grp.affects_gross_profit is not None
                        else False
                    ),
                    alter_id=grp.alter_id,
                )
                self.session.add(obj)
                existing_groups[key] = obj
            else:
                obj.name = name
                obj.guid = grp.guid or obj.guid
                obj.parent_name = parent
                if grp.primary_group:
                    obj.primary_group = grp.primary_group
                if grp.nature:
                    obj.nature = grp.nature
                if grp.is_revenue is not None:
                    obj.is_revenue = grp.is_revenue
                if grp.affects_gross_profit is not None:
                    obj.affects_gross_profit = grp.affects_gross_profit
                obj.alter_id = max(obj.alter_id, grp.alter_id)
            processed += 1

        self.session.flush()

        # 2. Ledgers (match by Tally GUID first so renamed ledgers never split balances!)
        all_existing_ledgers = list(
            self.session.execute(
                select(Ledger).where(Ledger.company_id == company.id)
            ).scalars()
        )
        existing_ledgers: dict[str, Ledger] = {l.name_lower: l for l in all_existing_ledgers}
        existing_ledgers_by_guid: dict[str, Ledger] = {
            l.guid: l for l in all_existing_ledgers if l.guid
        }
        for ldg in payload.ledgers:
            name = _clean_name(ldg.name)
            if not name:
                continue
            key = name.lower()
            parent = _clean_name(ldg.parent_name) or None
            obj = (
                existing_ledgers_by_guid.get(ldg.guid)
                if ldg.guid
                else None
            ) or existing_ledgers.get(key)

            if obj is None:
                obj = Ledger(
                    company_id=company.id,
                    guid=ldg.guid,
                    name=name,
                    name_lower=key,
                    parent_group_name=parent,
                    opening_balance=ldg.opening_balance,
                    credit_period_days=ldg.credit_period_days,
                    credit_limit=ldg.credit_limit,
                    gstin=ldg.gstin,
                    pan=ldg.pan,
                    state=ldg.state,
                    phone=ldg.phone,
                    email=ldg.email,
                    address=ldg.address,
                    is_billwise_on=ldg.is_billwise_on,
                    alter_id=ldg.alter_id,
                )
                self.session.add(obj)
                existing_ledgers[key] = obj
                if ldg.guid:
                    existing_ledgers_by_guid[ldg.guid] = obj
            else:
                # If renamed in Tally (matched via GUID), merge any auto-stub ledger occupying `key`
                if obj.name_lower != key:
                    old_key = obj.name_lower
                    clash = existing_ledgers.get(key)
                    if clash is not None and clash.id != obj.id and not clash.guid:
                        # Reassign stub entries to the canonical master ledger before removing stub
                        for vle_row in self.session.execute(
                            select(VoucherLedgerEntry).where(VoucherLedgerEntry.ledger_id == clash.id)
                        ).scalars():
                            vle_row.ledger_id = obj.id
                            vle_row.ledger_name = name
                        for ba_row in self.session.execute(
                            select(BillAllocation).where(BillAllocation.ledger_id == clash.id)
                        ).scalars():
                            ba_row.ledger_id = obj.id
                        self.session.delete(clash)
                        self.session.flush()
                    existing_ledgers.pop(old_key, None)
                    obj.name_lower = key
                    existing_ledgers[key] = obj

                obj.name = name
                obj.guid = ldg.guid or obj.guid
                if obj.guid:
                    existing_ledgers_by_guid[obj.guid] = obj
                obj.parent_group_name = parent
                obj.opening_balance = ldg.opening_balance
                obj.credit_period_days = ldg.credit_period_days
                obj.credit_limit = ldg.credit_limit
                obj.gstin = ldg.gstin
                obj.pan = ldg.pan
                obj.state = ldg.state
                obj.phone = ldg.phone
                obj.email = ldg.email
                obj.address = ldg.address
                obj.is_billwise_on = ldg.is_billwise_on
                obj.alter_id = max(obj.alter_id, ldg.alter_id)
            processed += 1

        # 3. Voucher Types
        existing_vtypes = {
            vt.name_lower: vt
            for vt in self.session.execute(
                select(VoucherType).where(VoucherType.company_id == company.id)
            ).scalars()
        }
        for vt in payload.voucher_types:
            name = _clean_name(vt.name)
            if not name:
                continue
            key = name.lower()
            parent = _clean_name(vt.parent_name) or name
            obj = existing_vtypes.get(key)
            if obj is None:
                obj = VoucherType(
                    company_id=company.id,
                    guid=vt.guid,
                    name=name,
                    name_lower=key,
                    parent_name=parent,
                    alter_id=vt.alter_id,
                )
                self.session.add(obj)
                existing_vtypes[key] = obj
            else:
                obj.name = name
                obj.parent_name = parent
                obj.alter_id = max(obj.alter_id, vt.alter_id)
            processed += 1

        # 4. Stock Groups
        existing_sg = {
            sg.name_lower: sg
            for sg in self.session.execute(
                select(StockGroup).where(StockGroup.company_id == company.id)
            ).scalars()
        }
        for sg in payload.stock_groups:
            name = _clean_name(sg.name)
            if not name:
                continue
            key = name.lower()
            parent = _clean_name(sg.parent_name) or None
            obj = existing_sg.get(key)
            if obj is None:
                obj = StockGroup(
                    company_id=company.id,
                    guid=sg.guid,
                    name=name,
                    name_lower=key,
                    parent_name=parent,
                    alter_id=sg.alter_id,
                )
                self.session.add(obj)
                existing_sg[key] = obj
            else:
                obj.name = name
                obj.parent_name = parent
                obj.alter_id = max(obj.alter_id, sg.alter_id)
            processed += 1

        # 5. Stock Items
        existing_si = {
            si.name_lower: si
            for si in self.session.execute(
                select(StockItem).where(StockItem.company_id == company.id)
            ).scalars()
        }
        for si in payload.stock_items:
            name = _clean_name(si.name)
            if not name:
                continue
            key = name.lower()
            parent = _clean_name(si.parent_name) or None
            obj = existing_si.get(key)
            if obj is None:
                obj = StockItem(
                    company_id=company.id,
                    guid=si.guid,
                    name=name,
                    name_lower=key,
                    parent_name=parent,
                    base_unit=si.base_unit,
                    opening_qty=si.opening_qty,
                    opening_rate=si.opening_rate,
                    opening_value=si.opening_value,
                    closing_qty=si.closing_qty,
                    closing_rate=si.closing_rate,
                    closing_value=si.closing_value,
                    hsn_code=si.hsn_code,
                    gst_rate=si.gst_rate,
                    alter_id=si.alter_id,
                )
                self.session.add(obj)
                existing_si[key] = obj
            else:
                obj.name = name
                obj.parent_name = parent
                obj.base_unit = si.base_unit or obj.base_unit
                obj.opening_qty = si.opening_qty
                obj.opening_rate = si.opening_rate
                obj.opening_value = si.opening_value
                obj.closing_qty = si.closing_qty
                obj.closing_rate = si.closing_rate
                obj.closing_value = si.closing_value
                obj.hsn_code = si.hsn_code or obj.hsn_code
                obj.gst_rate = si.gst_rate if si.gst_rate is not None else obj.gst_rate
                obj.alter_id = max(obj.alter_id, si.alter_id)
            processed += 1

        # 6. Stock Valuation Snapshot
        if payload.stock_snapshot is not None:
            snap = self.session.execute(
                select(StockSnapshot).where(
                    StockSnapshot.company_id == company.id,
                    StockSnapshot.as_of_date == payload.stock_snapshot.as_of_date,
                )
            ).scalar_one_or_none()
            if snap is None:
                snap = StockSnapshot(
                    company_id=company.id,
                    as_of_date=payload.stock_snapshot.as_of_date,
                    opening_stock_value=payload.stock_snapshot.opening_stock_value,
                    closing_stock_value=payload.stock_snapshot.closing_stock_value,
                )
                self.session.add(snap)
            else:
                snap.opening_stock_value = payload.stock_snapshot.opening_stock_value
                snap.closing_stock_value = payload.stock_snapshot.closing_stock_value

        self.session.flush()

        # 7. Resolve full Account Group hierarchy -> denormalize onto AccountGroups & Ledgers
        self.resolve_company_hierarchy(company.id)

        # Update checkpoint
        company.last_mst_alter_id = max(
            company.last_mst_alter_id, payload.max_mst_alter_id, payload.company.last_mst_alter_id
        )
        company.last_sync_at = _utcnow()

        self.session.add(
            SyncLog(
                company_id=company.id,
                sync_type="masters",
                records_processed=processed,
                status="ok",
                source_host=payload.company.source_host,
                details=f"full={payload.is_full_sync}, max_mst_alter_id={company.last_mst_alter_id}",
            )
        )
        self.session.flush()
        return company, processed

    def resolve_company_hierarchy(self, company_id: int) -> None:
        """Walk every AccountGroup & Ledger parent chain up to Tally's 28 standard groups."""
        groups = list(
            self.session.execute(
                select(AccountGroup).where(AccountGroup.company_id == company_id)
            ).scalars()
        )
        group_map: dict[str, AccountGroup] = {g.name_lower: g for g in groups}

        def resolve_group_info(
            group_name: Optional[str],
        ) -> tuple[Optional[str], Optional[str], Optional[str], bool, bool, list[str]]:
            """Returns (primary_group, top_group, nature, is_revenue, affects_gp, path_list)."""
            if not group_name:
                return None, None, None, False, False, []

            visited: set[str] = set()
            chain: list[str] = []
            cur_name: Optional[str] = _clean_name(group_name)
            matched_std: Optional[tuple[str, str, str, bool, bool]] = None
            explicit_nature: Optional[str] = None
            explicit_rev: Optional[bool] = None
            explicit_gp: Optional[bool] = None

            while cur_name:
                key = cur_name.lower()
                if key in visited:
                    break
                visited.add(key)
                chain.append(cur_name)

                if key in STANDARD_TALLY_GROUPS and matched_std is None:
                    matched_std = STANDARD_TALLY_GROUPS[key]

                g_obj = group_map.get(key)
                if g_obj is not None:
                    if explicit_nature is None and g_obj.nature:
                        explicit_nature = g_obj.nature
                    if explicit_rev is None and g_obj.nature in ("Income", "Expenses"):
                        explicit_rev = True
                    if explicit_gp is None and g_obj.affects_gross_profit:
                        explicit_gp = True
                    cur_name = _clean_name(g_obj.parent_name) or None
                else:
                    # Group is a built-in Tally group not explicitly stored as a row
                    break

            chain.reverse()
            if matched_std is not None:
                p_grp, top_grp, nature, is_rev, aff_gp = matched_std
                return p_grp, top_grp, nature, is_rev, aff_gp, chain

            # Fallback if completely custom primary group with Tally nature attribute
            nature = explicit_nature or "Assets"
            is_rev = explicit_rev if explicit_rev is not None else nature in ("Income", "Expenses")
            aff_gp = bool(explicit_gp)
            top_grp = chain[0] if chain else group_name
            return top_grp, top_grp, nature, is_rev, aff_gp, chain

        for grp in groups:
            p_grp, top_grp, nature, is_rev, aff_gp, chain = resolve_group_info(grp.name)
            grp.primary_group = p_grp
            grp.top_group = top_grp
            grp.nature = nature
            grp.is_revenue = is_rev
            grp.affects_gross_profit = aff_gp
            grp.hierarchy_path = " > ".join(chain)

        # Now denormalize onto every Ledger
        ledgers = list(
            self.session.execute(
                select(Ledger).where(Ledger.company_id == company_id)
            ).scalars()
        )
        for ldg in ledgers:
            parent = _clean_name(ldg.parent_group_name)
            g_obj = group_map.get(parent.lower()) if parent else None
            ldg.group_id = g_obj.id if g_obj else None

            if parent:
                p_grp, top_grp, nature, is_rev, aff_gp, chain = resolve_group_info(parent)
            else:
                # Special built-in Tally ledger: "Profit & Loss A/c"
                if ldg.name_lower in ("profit & loss a/c", "profit and loss a/c"):
                    p_grp, top_grp, nature, is_rev, aff_gp, chain = (
                        "Reserves & Surplus",
                        "Capital Account",
                        "Liabilities",
                        False,
                        False,
                        ["Capital Account", "Profit & Loss A/c"],
                    )
                else:
                    p_grp, top_grp, nature, is_rev, aff_gp, chain = (
                        None,
                        None,
                        None,
                        False,
                        False,
                        [],
                    )

            ldg.primary_group = p_grp
            ldg.top_group = top_grp
            ldg.nature = nature
            ldg.is_revenue = is_rev
            ldg.affects_gross_profit = aff_gp
            ldg.hierarchy_path = " > ".join(chain) if chain else None

            chain_lower = {c.lower() for c in chain}
            if p_grp:
                chain_lower.add(p_grp.lower())

            ldg.is_cash_or_bank = bool(chain_lower & CASH_BANK_GROUPS)
            ldg.is_debtor = bool(chain_lower & DEBTOR_GROUPS)
            ldg.is_creditor = bool(chain_lower & CREDITOR_GROUPS)
            ldg.is_gst_ledger = bool(chain_lower & GST_GROUP_NAMES) or any(
                tok in ldg.name_lower for tok in ("cgst", "sgst", "igst", "utgst", "gst cess")
            )

        self.session.flush()

    def _resolve_base_voucher_type(
        self, vch_type_name: str, vtype_parents: dict[str, str]
    ) -> str:
        visited: set[str] = set()
        cur = vch_type_name.strip()
        while cur:
            low = cur.lower()
            if low in STANDARD_BASE_VOUCHER_TYPES:
                return cur.title() if low not in ("credit note", "debit note") else (
                    "Credit Note" if low == "credit note" else "Debit Note"
                )
            if low in visited:
                break
            visited.add(low)
            nxt = vtype_parents.get(low)
            if not nxt or nxt.lower() == low:
                break
            cur = nxt
        return vch_type_name.strip()

    def sync_vouchers(self, payload: VouchersSyncRequest) -> tuple[Company, int]:
        """Idempotently upsert a batch of vouchers, their ledger entries, bills, and inventory."""
        self.last_voucher_events = []
        company = self.get_company_by_guid(payload.company_guid)
        if company is None:
            raise ValueError(f"Unknown company_guid '{payload.company_guid}'. Sync masters first.")

        # Only emit live Telegram change events on incremental delta syncs for an already-initialized company
        # (NEVER spam during initial sync, --full-resync, or reconcile-heal!)
        capture_live_events = (
            (payload.chunk_label or "").strip().lower() == "delta"
            and int(company.last_vch_alter_id or 0) > 0
        )
        live_events: list[dict[str, Any]] = []

        # Lookup maps for fast O(1) resolution
        ledgers_by_name: dict[str, Ledger] = {
            l.name_lower: l
            for l in self.session.execute(
                select(Ledger).where(Ledger.company_id == company.id)
            ).scalars()
        }
        items_by_name: dict[str, StockItem] = {
            si.name_lower: si
            for si in self.session.execute(
                select(StockItem).where(StockItem.company_id == company.id)
            ).scalars()
        }
        vtype_parents: dict[str, str] = {
            vt.name_lower: (vt.parent_name or vt.name)
            for vt in self.session.execute(
                select(VoucherType).where(VoucherType.company_id == company.id)
            ).scalars()
        }

        guids = [v.guid for v in payload.vouchers]
        existing_vouchers: dict[str, Voucher] = {}
        if guids:
            # Query in slices of 500 to stay well within SQLite/Postgres parameter limits
            for i in range(0, len(guids), 500):
                batch_guids = guids[i : i + 500]
                rows = self.session.execute(
                    select(Voucher).where(
                        Voucher.company_id == company.id,
                        Voucher.guid.in_(batch_guids),
                    )
                ).scalars()
                for v in rows:
                    existing_vouchers[v.guid] = v

        processed = 0
        max_alter_seen = payload.max_vch_alter_id

        # Pass 1: Upsert all Voucher headers in this batch & flush ONCE so v_obj.id is populated
        voucher_objs: list[tuple] = []
        existing_ids_to_clear: list[int] = []
        updated_existing_objs: list[Voucher] = []
        for vp in payload.vouchers:
            max_alter_seen = max(max_alter_seen, vp.alter_id)
            base_vtype = self._resolve_base_voucher_type(vp.voucher_type, vtype_parents)

            # Compute gross voucher value = sum of all Debit entries (or Credit entries)
            total_dr = sum(
                (abs(e.amount) for e in vp.ledger_entries if e.amount < 0),
                Decimal("0.00"),
            )
            total_cr = sum(
                (abs(e.amount) for e in vp.ledger_entries if e.amount > 0),
                Decimal("0.00"),
            )
            total_amount = max(total_dr, total_cr)

            v_obj = existing_vouchers.get(vp.guid)
            prev_snapshot: Optional[dict[str, Any]] = None
            if v_obj is None:
                v_obj = Voucher(
                    company_id=company.id,
                    guid=vp.guid,
                    master_id=vp.master_id,
                    alter_id=vp.alter_id,
                    voucher_date=vp.voucher_date,
                    voucher_type=vp.voucher_type,
                    base_voucher_type=base_vtype,
                    voucher_number=vp.voucher_number,
                    reference=vp.reference,
                    party_ledger_name=vp.party_ledger_name,
                    narration=vp.narration,
                    total_amount=total_amount,
                    is_cancelled=vp.is_cancelled,
                    is_optional=vp.is_optional,
                    is_postdated=vp.is_postdated,
                    is_deleted=False,
                    irn=vp.irn,
                    irn_ack_no=vp.irn_ack_no,
                    irn_ack_date=vp.irn_ack_date,
                    eway_bill_no=vp.eway_bill_no,
                )
                self.session.add(v_obj)
                existing_vouchers[vp.guid] = v_obj
            else:
                prev_snapshot = {
                    "alter_id": int(v_obj.alter_id or 0),
                    "voucher_date": v_obj.voucher_date,
                    "voucher_type": v_obj.voucher_type,
                    "base_voucher_type": v_obj.base_voucher_type,
                    "voucher_number": v_obj.voucher_number,
                    "party": v_obj.party_ledger_name,
                    "total_amount": Decimal(str(v_obj.total_amount or 0)),
                    "is_cancelled": bool(v_obj.is_cancelled),
                    "is_deleted": bool(v_obj.is_deleted),
                    "is_finalized": _has_finalized_invoice(
                        v_obj.irn, v_obj.irn_ack_no, v_obj.eway_bill_no
                    ),
                }
                v_obj.master_id = vp.master_id
                v_obj.alter_id = max(v_obj.alter_id, vp.alter_id)
                v_obj.voucher_date = vp.voucher_date
                v_obj.voucher_type = vp.voucher_type
                v_obj.base_voucher_type = base_vtype
                v_obj.voucher_number = vp.voucher_number
                v_obj.reference = vp.reference
                v_obj.party_ledger_name = vp.party_ledger_name
                v_obj.narration = vp.narration
                v_obj.total_amount = total_amount
                v_obj.is_cancelled = vp.is_cancelled
                v_obj.is_optional = vp.is_optional
                v_obj.is_postdated = vp.is_postdated
                v_obj.is_deleted = False
                v_obj.irn = vp.irn
                v_obj.irn_ack_no = vp.irn_ack_no
                v_obj.irn_ack_date = vp.irn_ack_date
                v_obj.eway_bill_no = vp.eway_bill_no
                v_obj.synced_at = _utcnow()
                if v_obj.id is not None:
                    existing_ids_to_clear.append(v_obj.id)
                    updated_existing_objs.append(v_obj)

            voucher_objs.append((vp, v_obj, prev_snapshot, base_vtype, total_amount))

        self.session.flush()  # 1st batched flush: assigns v_obj.id for new vouchers

        # Bulk-clear old child rows for existing vouchers in 3 single SQL DELETEs
        # (avoids ~900 lazy SELECT round-trips on --full-resync across Render <-> Supabase!)
        if existing_ids_to_clear:
            unique_clear_ids = list(dict.fromkeys(existing_ids_to_clear))
            for i in range(0, len(unique_clear_ids), 500):
                id_slice = unique_clear_ids[i : i + 500]
                self.session.execute(
                    delete(BillAllocation)
                    .where(BillAllocation.voucher_id.in_(id_slice))
                    .execution_options(synchronize_session=False)
                )
                self.session.execute(
                    delete(VoucherLedgerEntry)
                    .where(VoucherLedgerEntry.voucher_id.in_(id_slice))
                    .execution_options(synchronize_session=False)
                )
                self.session.execute(
                    delete(VoucherInventoryEntry)
                    .where(VoucherInventoryEntry.voucher_id.in_(id_slice))
                    .execution_options(synchronize_session=False)
                )
            for v_obj in updated_existing_objs:
                self.session.expire(v_obj, ["ledger_entries", "inventory_entries"])

        # Pass 2: Insert all Ledger Entries, Bill Allocations & Inventory Entries in bulk (0 lazy loads!)
        for vp, v_obj, prev_snapshot, base_vtype, total_amount in voucher_objs:
            event_accounts: list[dict[str, Any]] = []
            event_products_agg: dict[tuple[str, Optional[str]], dict[str, Any]] = {}

            for le in vp.ledger_entries:
                lname = _clean_name(le.ledger_name)
                if not lname:
                    continue
                lkey = lname.lower()
                l_obj = ledgers_by_name.get(lkey)
                if l_obj is None:
                    l_obj = Ledger(
                        company_id=company.id,
                        name=lname,
                        name_lower=lkey,
                        opening_balance=Decimal("0.00"),
                    )
                    self.session.add(l_obj)
                    self.session.flush()
                    ledgers_by_name[lkey] = l_obj

                amt = Decimal(le.amount).quantize(Decimal("0.01"))
                dr_amt = abs(amt) if amt < 0 else Decimal("0.00")
                cr_amt = abs(amt) if amt > 0 else Decimal("0.00")

                if capture_live_events and amt != Decimal("0.00"):
                    event_accounts.append(
                        {
                            "ledger_name": l_obj.name,
                            "side": "Dr" if amt < 0 else "Cr",
                            "amount": float(abs(amt)),
                            "group": l_obj.primary_group or l_obj.parent_group_name or "Ledger",
                            "statement": "Profit & Loss" if bool(l_obj.is_revenue) else "Balance Sheet",
                        }
                    )

                vle = VoucherLedgerEntry(
                    company_id=company.id,
                    voucher_id=v_obj.id,
                    voucher_date=vp.voucher_date,
                    ledger_id=l_obj.id,
                    ledger_name=l_obj.name,
                    amount=amt,
                    debit_amount=dr_amt,
                    credit_amount=cr_amt,
                    is_party_ledger=le.is_party_ledger,
                    cost_centre=le.cost_centre,
                )
                self.session.add(vle)

                for ba in le.bill_allocations:
                    credit_days = (
                        ba.credit_period_days
                        if ba.credit_period_days is not None
                        else l_obj.credit_period_days
                    )
                    due = ba.due_date
                    if due is None:
                        if credit_days and ba.bill_type.lower() == "new ref":
                            due = vp.voucher_date + timedelta(days=credit_days)
                        else:
                            due = vp.voucher_date
                    bill_row = BillAllocation(
                        company_id=company.id,
                        voucher_id=v_obj.id,
                        ledger_entry=vle,
                        ledger_id=l_obj.id,
                        voucher_date=vp.voucher_date,
                        bill_name=ba.bill_name.strip(),
                        bill_type=ba.bill_type.strip() or "New Ref",
                        amount=Decimal(ba.amount).quantize(Decimal("0.01")),
                        credit_period_days=credit_days,
                        due_date=due,
                    )
                    vle.bill_allocations.append(bill_row)

            for ie in vp.inventory_entries:
                iname = _clean_name(ie.stock_item_name)
                if not iname:
                    continue
                si_obj = items_by_name.get(iname.lower())
                unit_val = ie.unit or (si_obj.base_unit if si_obj else None)
                vie = VoucherInventoryEntry(
                    company_id=company.id,
                    voucher_id=v_obj.id,
                    voucher_date=vp.voucher_date,
                    stock_item_id=si_obj.id if si_obj else None,
                    stock_item_name=iname,
                    godown_name=ie.godown_name,
                    batch_name=ie.batch_name,
                    is_inward=ie.is_inward,
                    quantity=ie.quantity,
                    unit=unit_val,
                    rate=ie.rate,
                    amount=ie.amount,
                    discount_pct=ie.discount_pct,
                )
                self.session.add(vie)

                if capture_live_events:
                    pkey = (iname, unit_val)
                    if pkey not in event_products_agg:
                        event_products_agg[pkey] = {
                            "item_name": iname,
                            "unit": unit_val,
                            "qty": Decimal("0"),
                            "amt": Decimal("0"),
                        }
                    event_products_agg[pkey]["qty"] += abs(Decimal(str(ie.quantity or 0)))
                    event_products_agg[pkey]["amt"] += abs(Decimal(str(ie.amount or 0)))

            # Live alert rules:
            # 1) Sales Bills: alert ONLY when invoice is finalized (e-Invoice IRN / e-Way Bill generated),
            #    or when an already-finalized invoice is cancelled / materially edited (suppresses draft & price-edit spam!).
            # 2) Receipts, Payments, Purchases & other accounting entries: alert LIVE on create, edit, or cancel!
            if capture_live_events:
                is_sales = (base_vtype or "").strip().lower() == "sales"
                is_non_acct = (
                    vp.is_optional
                    or vp.is_postdated
                    or (base_vtype or "").strip().lower() in NON_ACCOUNTING_VOUCHER_TYPES_LOWER
                )
                if not is_non_acct:
                    action: Optional[str] = None
                    changes: list[str] = []
                    old_amount_val: Optional[float] = None

                    if is_sales:
                        now_finalized = _has_finalized_invoice(vp.irn, vp.irn_ack_no, vp.eway_bill_no)
                        prev_finalized = bool(
                            prev_snapshot is not None
                            and not prev_snapshot["is_deleted"]
                            and prev_snapshot.get("is_finalized")
                        )
                        if now_finalized and not prev_finalized:
                            # Exact moment cashier generated e-Invoice / e-Way Bill -> notify ONCE with final confirmed price!
                            if not vp.is_cancelled:
                                action = "finalized_invoice"
                        elif prev_finalized and prev_snapshot is not None:
                            # Already-finalized invoice: only notify if cancelled OR materially edited (amount/party/date/no)
                            if int(vp.alter_id or 0) > prev_snapshot["alter_id"]:
                                if not prev_snapshot["is_cancelled"] and vp.is_cancelled:
                                    action = "cancelled"
                                elif not vp.is_cancelled:
                                    old_amt = prev_snapshot["total_amount"]
                                    if old_amt != total_amount:
                                        old_amount_val = float(old_amt)
                                        changes.append("amount")
                                    if (prev_snapshot["party"] or "") != (vp.party_ledger_name or ""):
                                        changes.append(
                                            f"Party: {prev_snapshot['party'] or '—'} → {vp.party_ledger_name or '—'}"
                                        )
                                    if prev_snapshot["voucher_date"] != vp.voucher_date:
                                        changes.append(
                                            f"Date: {prev_snapshot['voucher_date'].isoformat()} → {vp.voucher_date.isoformat()}"
                                        )
                                    if (prev_snapshot["voucher_number"] or "") != (vp.voucher_number or ""):
                                        changes.append(
                                            f"No: {prev_snapshot['voucher_number'] or '—'} → {vp.voucher_number or '—'}"
                                        )
                                    # Suppress duplicate ping when e-Way Bill is added 30s after IRN with no amount/party change!
                                    if changes:
                                        action = "edited_billing"
                    else:
                        # Receipts, Payments, Purchases, Contra, Journal, Credit/Debit Notes -> notify live!
                        if prev_snapshot is None or prev_snapshot["is_deleted"]:
                            if not vp.is_cancelled:
                                action = "new_entry"
                        elif int(vp.alter_id or 0) > prev_snapshot["alter_id"]:
                            if not prev_snapshot["is_cancelled"] and vp.is_cancelled:
                                action = "cancelled"
                            elif not vp.is_cancelled:
                                action = "edited_entry"
                                old_amt = prev_snapshot["total_amount"]
                                old_amount_val = float(old_amt)
                                if old_amt != total_amount:
                                    changes.append("amount")
                                if (prev_snapshot["party"] or "") != (vp.party_ledger_name or ""):
                                    changes.append(
                                        f"Party: {prev_snapshot['party'] or '—'} → {vp.party_ledger_name or '—'}"
                                    )
                                if (prev_snapshot["voucher_type"] or "") != (vp.voucher_type or ""):
                                    changes.append(
                                        f"Type: {prev_snapshot['voucher_type']} → {vp.voucher_type}"
                                    )
                                if prev_snapshot["voucher_date"] != vp.voucher_date:
                                    changes.append(
                                        f"Date: {prev_snapshot['voucher_date'].isoformat()} → {vp.voucher_date.isoformat()}"
                                    )
                                if (prev_snapshot["voucher_number"] or "") != (vp.voucher_number or ""):
                                    changes.append(
                                        f"No: {prev_snapshot['voucher_number'] or '—'} → {vp.voucher_number or '—'}"
                                    )

                    if action is not None:
                        live_events.append(
                            {
                                "action": action,
                                "company_name": company.name,
                                "currency_symbol": company.currency_symbol or "₹",
                                "voucher_guid": vp.guid,
                                "alter_id": int(vp.alter_id or 0),
                                "voucher_date": vp.voucher_date.isoformat(),
                                "voucher_type": vp.voucher_type,
                                "base_voucher_type": base_vtype,
                                "voucher_number": vp.voucher_number,
                                "party": vp.party_ledger_name,
                                "amount": float(total_amount),
                                "old_amount": old_amount_val,
                                "changes": changes,
                                "irn": vp.irn,
                                "irn_ack_no": vp.irn_ack_no,
                                "eway_bill_no": vp.eway_bill_no,
                                "products": [
                                    {
                                        "item_name": p["item_name"],
                                        "quantity": float(p["qty"]),
                                        "unit": p["unit"],
                                        "amount": float(p["amt"]),
                                    }
                                    for p in event_products_agg.values()
                                ],
                                "accounts": event_accounts,
                                "narration": (vp.narration or "").strip() or None,
                            }
                        )

            processed += 1

        self.session.flush()  # 2nd batched flush: inserts all entries & bills in bulk
        self.last_voucher_events = live_events

        # Only advance last_vch_alter_id when checkpointing (prevents interrupted initial sync from skipping weeks!)
        if payload.advance_checkpoint:
            company.last_vch_alter_id = max(company.last_vch_alter_id, max_alter_seen)
        company.last_sync_at = _utcnow()
        if payload.source_host:
            company.source_host = payload.source_host

        self.session.add(
            SyncLog(
                company_id=company.id,
                sync_type="vouchers",
                records_processed=processed,
                status="ok",
                source_host=payload.source_host,
                details=f"chunk={payload.chunk_label or 'delta'}, max_vch_alter_id={company.last_vch_alter_id}",
            )
        )
        self.session.flush()
        return company, processed

    def reconcile_vouchers(self, payload: ReconcileVouchersRequest) -> tuple[Company, int, list[str]]:
        """Mark vouchers deleted in Tally as soft-deleted AND report Tally GUIDs missing from cloud DB."""
        self.last_voucher_events = []
        company = self.get_company_by_guid(payload.company_guid)
        if company is None:
            raise ValueError(f"Unknown company_guid '{payload.company_guid}'.")

        active_set = set(payload.active_guids)
        stmt = select(Voucher).where(
            Voucher.company_id == company.id,
            Voucher.is_deleted.is_(False),
        )
        if payload.from_date is not None:
            stmt = stmt.where(Voucher.voucher_date >= payload.from_date)
        if payload.to_date is not None:
            stmt = stmt.where(Voucher.voucher_date <= payload.to_date)

        db_rows = list(self.session.execute(stmt).scalars())

        # Safety guard: never bulk-wipe a populated company if Tally returned an empty GUID list
        if not active_set and len(db_rows) > 10:
            self.session.add(
                SyncLog(
                    company_id=company.id,
                    sync_type="reconcile",
                    records_processed=0,
                    records_deleted=0,
                    status="skipped_empty_guard",
                    details=f"Refused empty active_guids wipe against {len(db_rows)} active vouchers",
                )
            )
            self.session.flush()
            return company, 0, []

        db_active_guids: set[str] = set()
        deleted_count = 0
        deleted_events: list[dict[str, Any]] = []
        for v in db_rows:
            if v.guid not in active_set:
                v.is_deleted = True
                deleted_count += 1
                base_low = (v.base_voucher_type or "").strip().lower()
                is_non_acct = (
                    v.is_optional
                    or v.is_postdated
                    or v.is_cancelled
                    or base_low in NON_ACCOUNTING_VOUCHER_TYPES_LOWER
                )
                # Suppress deleted un-invoiced draft Sales bills; notify finalized Sales Invoices & all other entries!
                should_notify = (not is_non_acct) and (
                    base_low != "sales"
                    or _has_finalized_invoice(v.irn, v.irn_ack_no, v.eway_bill_no)
                )
                if should_notify:
                    deleted_events.append(
                        {
                            "action": "deleted",
                            "company_name": company.name,
                            "currency_symbol": company.currency_symbol or "₹",
                            "voucher_guid": v.guid,
                            "alter_id": int(v.alter_id or 0),
                            "voucher_date": v.voucher_date.isoformat(),
                            "voucher_type": v.voucher_type,
                            "base_voucher_type": v.base_voucher_type,
                            "voucher_number": v.voucher_number,
                            "party": v.party_ledger_name,
                            "amount": float(Decimal(str(v.total_amount or 0))),
                            "old_amount": None,
                            "changes": [],
                            "irn": v.irn,
                            "irn_ack_no": v.irn_ack_no,
                            "eway_bill_no": v.eway_bill_no,
                            "products": [],
                            "accounts": [],
                            "narration": (v.narration or "").strip() or None,
                        }
                    )
            else:
                db_active_guids.add(v.guid)

        # Only fire live deletion alerts for normal manual deletions (<=20); suppress massive cleanup wipes
        if 1 <= len(deleted_events) <= 20:
            self.last_voucher_events = deleted_events

        # Any active Tally GUID absent from our active DB rows MUST be fetched to self-heal!
        missing_guids = sorted(active_set - db_active_guids)

        company.last_reconcile_at = _utcnow()
        self.session.add(
            SyncLog(
                company_id=company.id,
                sync_type="reconcile",
                records_processed=len(active_set),
                records_deleted=deleted_count,
                status="ok",
                details=f"window={payload.from_date}..{payload.to_date}, missing={len(missing_guids)}",
            )
        )
        self.session.flush()
        return company, deleted_count, missing_guids

    def record_heartbeat(self, hb: AgentHeartbeatRequest) -> AgentHeartbeat:
        row = self.session.execute(
            select(AgentHeartbeat).where(AgentHeartbeat.agent_id == hb.agent_id)
        ).scalar_one_or_none()
        now = _utcnow()
        if row is None:
            row = AgentHeartbeat(
                agent_id=hb.agent_id,
                hostname=hb.hostname,
                tally_online=hb.tally_online,
                active_endpoints=json.dumps(hb.active_endpoints),
                loaded_companies=json.dumps(hb.loaded_companies),
                last_seen_at=now,
                last_tally_online_at=now if hb.tally_online else None,
            )
            self.session.add(row)
        else:
            row.hostname = hb.hostname
            row.tally_online = hb.tally_online
            row.active_endpoints = json.dumps(hb.active_endpoints)
            row.loaded_companies = json.dumps(hb.loaded_companies)
            row.last_seen_at = now
            if hb.tally_online:
                row.last_tally_online_at = now
        self.session.flush()
        return row

    def is_user_authorized(self, telegram_user_id: int, env_allowed_ids: set[int]) -> bool:
        if telegram_user_id in env_allowed_ids:
            return True
        row = self.session.execute(
            select(AuthorizedUser).where(
                AuthorizedUser.telegram_user_id == telegram_user_id,
                AuthorizedUser.is_active.is_(True),
            )
        ).scalar_one_or_none()
        return row is not None

    def add_authorized_user(
        self, telegram_user_id: int, full_name: Optional[str] = None, role: str = "owner"
    ) -> AuthorizedUser:
        row = self.session.execute(
            select(AuthorizedUser).where(AuthorizedUser.telegram_user_id == telegram_user_id)
        ).scalar_one_or_none()
        if row is None:
            row = AuthorizedUser(
                telegram_user_id=telegram_user_id,
                full_name=full_name,
                role=role,
                is_active=True,
            )
            self.session.add(row)
        else:
            row.is_active = True
            if full_name:
                row.full_name = full_name
            row.role = role
        self.session.flush()
        return row

    def list_all_authorized_user_ids(self, env_allowed_ids: set[int]) -> list[int]:
        """Return deduplicated sorted Telegram IDs from env whitelist + active DB authorized users."""
        db_ids = list(
            self.session.execute(
                select(AuthorizedUser.telegram_user_id).where(AuthorizedUser.is_active.is_(True))
            ).scalars()
        )
        return sorted({int(uid) for uid in env_allowed_ids} | {int(uid) for uid in db_ids})

    def get_or_create_notification_pref(
        self, telegram_user_id: int, default_time_ist: str = "19:30"
    ) -> NotificationPreference:
        pref = self.session.execute(
            select(NotificationPreference).where(
                NotificationPreference.telegram_user_id == telegram_user_id
            )
        ).scalar_one_or_none()
        if pref is None:
            pref = NotificationPreference(
                telegram_user_id=telegram_user_id,
                enabled=True,
                live_alerts_enabled=True,
                notify_time_ist=default_time_ist,
                last_sent_date=None,
            )
            self.session.add(pref)
            self.session.flush()
        return pref

    def update_notification_pref(
        self,
        telegram_user_id: int,
        *,
        enabled: Optional[bool] = None,
        live_alerts_enabled: Optional[bool] = None,
        notify_time_ist: Optional[str] = None,
        last_sent_date: Optional[date] = None,
    ) -> NotificationPreference:
        pref = self.get_or_create_notification_pref(telegram_user_id)
        if enabled is not None:
            pref.enabled = enabled
        if live_alerts_enabled is not None:
            pref.live_alerts_enabled = live_alerts_enabled
        if notify_time_ist is not None:
            pref.notify_time_ist = notify_time_ist
        if last_sent_date is not None:
            pref.last_sent_date = last_sent_date
        pref.updated_at = _utcnow()
        self.session.flush()
        return pref

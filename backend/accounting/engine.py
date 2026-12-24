"""Deterministic, audit-grade Multi-Company Tally Accounting Engine.

All calculations obey TallyPrime's exact double-entry semantics:
- Signed amounts: Negative (< 0) = Debit (Dr), Positive (> 0) = Credit (Cr).
- Cancelled, optional, soft-deleted, and post-dated vouchers beyond `as_of_date` are excluded.
- Exact Decimal arithmetic throughout; formatted in Indian ₹ numbering (Lakhs / Crores).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz, process
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.db.schema import (
    AccountGroup,
    AgentHeartbeat,
    BillAllocation,
    Company,
    Ledger,
    StockItem,
    StockSnapshot,
    Voucher,
    VoucherInventoryEntry,
    VoucherLedgerEntry,
)
from shared.formatting import format_dr_cr, format_inr, format_inr_short, fy_label, get_indian_fy


ZERO = Decimal("0.00")

# Forbidden SQL tokens for read-only ad-hoc SQL guardrail
_FORBIDDEN_SQL_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|replace|grant|revoke|"
    r"attach|detach|pragma|vacuum|reindex|copy|call|execute|exec|merge|lock|"
    r"set\s+role|pg_sleep|pg_terminate|lo_import|lo_export)\b",
    re.IGNORECASE,
)


def _d(val: Any) -> Decimal:
    if val is None:
        return ZERO
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"))
    return Decimal(str(val)).quantize(Decimal("0.01"))


def _iso_dt(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


# TallyPrime voucher types that NEVER post into financial ledgers, Cash, P&L, or Balance Sheet
NON_ACCOUNTING_VOUCHER_TYPES_LOWER: tuple[str, ...] = (
    "memo",
    "memorandum",
    "reversing journal",
    "sales order",
    "purchase order",
    "delivery note",
    "receipt note",
    "rejections in",
    "rejections out",
    "material in",
    "material out",
    "physical stock",
    "job work in order",
    "job work out order",
)


def _valid_voucher_filter(
    company_id: int,
    as_of: Optional[date] = None,
    include_non_accounting: bool = False,
):
    clauses = [
        Voucher.company_id == company_id,
        Voucher.is_deleted.is_(False),
        Voucher.is_cancelled.is_(False),
        Voucher.is_optional.is_(False),
        Voucher.is_postdated.is_(False),
    ]
    if not include_non_accounting:
        clauses.append(
            or_(
                Voucher.base_voucher_type.is_(None),
                func.lower(Voucher.base_voucher_type).notin_(NON_ACCOUNTING_VOUCHER_TYPES_LOWER),
            )
        )
    if as_of is not None:
        clauses.append(Voucher.voucher_date <= as_of)
    return and_(*clauses)


class TallyAccountingEngine:
    """High-accuracy financial reporting engine backed by the normalized Tally database."""

    def __init__(self, session: Session):
        self.session = session
        self.settings = get_settings()

    # ------------------------------------------------------------------
    # Discovery & Fuzzy Resolution
    # ------------------------------------------------------------------
    def list_companies(self) -> dict[str, Any]:
        companies = list(
            self.session.execute(
                select(Company).where(Company.is_active.is_(True)).order_by(Company.name)
            ).scalars()
        )
        heartbeats = list(self.session.execute(select(AgentHeartbeat)).scalars())
        agents = [
            {
                "agent_id": hb.agent_id,
                "hostname": hb.hostname,
                "tally_online": hb.tally_online,
                "active_endpoints": json.loads(hb.active_endpoints or "[]"),
                "loaded_companies": json.loads(hb.loaded_companies or "[]"),
                "last_seen_at": _iso_dt(hb.last_seen_at),
                "last_tally_online_at": _iso_dt(hb.last_tally_online_at),
            }
            for hb in heartbeats
        ]

        items = []
        for c in companies:
            v_count = self.session.execute(
                select(func.count(Voucher.id)).where(
                    Voucher.company_id == c.id,
                    Voucher.is_deleted.is_(False),
                )
            ).scalar_one()
            l_count = self.session.execute(
                select(func.count(Ledger.id)).where(Ledger.company_id == c.id)
            ).scalar_one()
            si_count = self.session.execute(
                select(func.count(StockItem.id)).where(StockItem.company_id == c.id)
            ).scalar_one()
            min_max = self.session.execute(
                select(func.min(Voucher.voucher_date), func.max(Voucher.voucher_date)).where(
                    Voucher.company_id == c.id,
                    Voucher.is_deleted.is_(False),
                )
            ).one()
            items.append(
                {
                    "id": c.id,
                    "guid": c.guid,
                    "name": c.name,
                    "formal_name": c.formal_name,
                    "gstin": c.gstin,
                    "state": c.state,
                    "books_from": c.books_from.isoformat() if c.books_from else None,
                    "voucher_count": int(v_count),
                    "ledger_count": int(l_count),
                    "stock_item_count": int(si_count),
                    "earliest_voucher_date": min_max[0].isoformat() if min_max[0] else None,
                    "latest_voucher_date": min_max[1].isoformat() if min_max[1] else None,
                    "last_sync_at": _iso_dt(c.last_sync_at),
                    "last_vch_alter_id": c.last_vch_alter_id,
                }
            )

        return {
            "company_count": len(items),
            "companies": items,
            "sync_agents": agents,
        }

    def resolve_company(self, company_query: Optional[str]) -> tuple[Optional[Company], Optional[str]]:
        """Resolve a company by exact, substring, or fuzzy name match."""
        companies = list(
            self.session.execute(
                select(Company).where(Company.is_active.is_(True)).order_by(Company.name)
            ).scalars()
        )
        if not companies:
            return None, "No Tally companies have been synced to the database yet."

        if not company_query or company_query.strip().lower() in ("", "all", "consolidated"):
            if len(companies) == 1:
                return companies[0], None
            names = ", ".join(c.name for c in companies)
            return None, f"Multiple companies exist ({names}). Please specify which company."

        q = company_query.strip().lower()
        # 1. Exact match
        for c in companies:
            if c.name_lower == q or (c.formal_name and c.formal_name.lower() == q):
                return c, None
        # 2. Substring match
        sub_matches = [
            c
            for c in companies
            if q in c.name_lower or (c.formal_name and q in c.formal_name.lower())
        ]
        if len(sub_matches) == 1:
            return sub_matches[0], None
        if len(sub_matches) > 1:
            # Prefer shortest / closest match if strongly distinct, else fuzzy rank
            best = process.extractOne(
                q, {c.id: c.name_lower for c in sub_matches}, scorer=fuzz.WRatio
            )
            if best:
                for c in sub_matches:
                    if c.id == best[2]:
                        return c, None

        # 3. Fuzzy match across all companies
        choices = {c.id: c.name_lower for c in companies}
        best = process.extractOne(q, choices, scorer=fuzz.WRatio)
        if best and best[1] >= 55:
            for c in companies:
                if c.id == best[2]:
                    return c, None

        names = ", ".join(c.name for c in companies)
        return None, f"Could not find a company matching '{company_query}'. Available companies: {names}"

    def resolve_ledger(
        self, company_id: int, ledger_query: str
    ) -> tuple[Optional[Ledger], list[str]]:
        """Resolve a ledger by exact, substring, or fuzzy match within a company."""
        ledgers = list(
            self.session.execute(
                select(Ledger).where(Ledger.company_id == company_id).order_by(Ledger.name)
            ).scalars()
        )
        if not ledgers:
            return None, []

        q = ledger_query.strip().lower()
        for ldg in ledgers:
            if ldg.name_lower == q:
                return ldg, []

        sub_matches = [ldg for ldg in ledgers if q in ldg.name_lower]
        if len(sub_matches) == 1:
            return sub_matches[0], []

        pool = sub_matches if sub_matches else ledgers
        choices = {ldg.id: ldg.name_lower for ldg in pool}
        ranked = process.extract(q, choices, scorer=fuzz.WRatio, limit=5)
        if not ranked:
            return None, []

        top_score = ranked[0][1]
        id_to_ledger = {ldg.id: ldg for ldg in pool}
        suggestions = [id_to_ledger[r[2]].name for r in ranked if r[1] >= 50]

        if top_score >= 60:
            return id_to_ledger[ranked[0][2]], suggestions[1:]
        return None, suggestions

    def today_local(self) -> date:
        """Return today's date in the configured business timezone (Asia/Kolkata by default)."""
        try:
            return datetime.now(ZoneInfo(self.settings.timezone or "Asia/Kolkata")).date()
        except Exception:
            return date.today()

    def _effective_as_of(self, company: Company, as_of_date: Optional[date]) -> date:
        if as_of_date is not None:
            return as_of_date
        return self.today_local()

    def _get_stock_values(
        self, company: Company, as_of_date: date
    ) -> tuple[Decimal, Decimal, bool]:
        """Return (opening_stock_value, closing_stock_value, use_stock_ledger).

        Handles both TallyPrime accounting modes cleanly:
        1. Integrated Accounts + Inventory (`use_stock_ledger=False`): uses StockSnapshot / StockItems.
        2. Ledger-based / Accounts-Only Stock (`use_stock_ledger=True`): when a company maintains its
           stock valuation in a `Stock-in-Hand` ledger whose opening balance differs from StockItems
           (e.g., manual ₹5.20 Cr Stock-in-Hand ledger vs partial spare StockItems), keep the
           `Stock-in-Hand` ledger in Balance Sheet Assets so Balance Sheet tallies to exact ₹0.00!
        """
        snap = self.session.execute(
            select(StockSnapshot)
            .where(
                StockSnapshot.company_id == company.id,
                StockSnapshot.as_of_date <= as_of_date,
            )
            .order_by(StockSnapshot.as_of_date.desc())
            .limit(1)
        ).scalar_one_or_none()
        if snap is not None:
            item_open, item_close = _d(snap.opening_stock_value), _d(snap.closing_stock_value)
        else:
            row = self.session.execute(
                select(
                    func.coalesce(func.sum(StockItem.opening_value), 0),
                    func.coalesce(func.sum(StockItem.closing_value), 0),
                ).where(StockItem.company_id == company.id)
            ).one()
            item_open, item_close = _d(row[0]), _d(row[1])

        stock_ledgers = list(
            self.session.execute(
                select(Ledger).where(
                    Ledger.company_id == company.id,
                    func.lower(Ledger.primary_group) == "stock-in-hand",
                )
            ).scalars()
        )
        # Tally convention: Asset Dr opening balance is negative, so invert sign for positive stock value
        stock_ledger_opening = sum((-_d(l.opening_balance) for l in stock_ledgers), ZERO)
        if abs(stock_ledger_opening) > ZERO and abs(stock_ledger_opening - item_open) > Decimal("1.00"):
            return stock_ledger_opening, stock_ledger_opening, True

        return item_open, item_close, False

    # ------------------------------------------------------------------
    # 1. Cash & Bank Balances (Single Company or Consolidated ALL)
    # ------------------------------------------------------------------
    def get_cash_and_bank_balances(
        self, company_query: Optional[str] = None, as_of_date: Optional[date] = None
    ) -> dict[str, Any]:
        as_of = as_of_date or self.today_local()

        if company_query and company_query.strip().lower() not in ("", "all", "consolidated"):
            comp, err = self.resolve_company(company_query)
            if err or comp is None:
                return {"error": err}
            target_companies = [comp]
        else:
            target_companies = list(
                self.session.execute(
                    select(Company).where(Company.is_active.is_(True)).order_by(Company.name)
                ).scalars()
            )
            if not target_companies:
                return {"error": "No companies synced yet."}

        results = []
        grand_cash = ZERO
        grand_bank = ZERO
        grand_od = ZERO

        for comp in target_companies:
            ledgers = list(
                self.session.execute(
                    select(Ledger).where(
                        Ledger.company_id == comp.id,
                        Ledger.is_cash_or_bank.is_(True),
                    ).order_by(Ledger.primary_group, Ledger.name)
                ).scalars()
            )
            ledger_ids = [l.id for l in ledgers]
            txn_sums: dict[int, Decimal] = {}
            if ledger_ids:
                rows = self.session.execute(
                    select(
                        VoucherLedgerEntry.ledger_id,
                        func.coalesce(func.sum(VoucherLedgerEntry.amount), 0),
                    )
                    .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
                    .where(
                        _valid_voucher_filter(comp.id, as_of),
                        VoucherLedgerEntry.ledger_id.in_(ledger_ids),
                    )
                    .group_by(VoucherLedgerEntry.ledger_id)
                ).all()
                txn_sums = {int(r[0]): _d(r[1]) for r in rows if r[0] is not None}

            cash_accounts = []
            bank_accounts = []
            od_accounts = []
            c_cash = ZERO
            c_bank = ZERO
            c_od = ZERO

            for ldg in ledgers:
                # Signed closing: negative = Dr (funds available), positive = Cr (overdraft)
                signed_closing = _d(ldg.opening_balance) + txn_sums.get(ldg.id, ZERO)
                available = -signed_closing  # positive = money in hand/bank
                entry = {
                    "ledger_name": ldg.name,
                    "group": ldg.primary_group or ldg.parent_group_name,
                    "balance": float(available),
                    "formatted": format_inr(available, comp.currency_symbol),
                    "dr_cr": format_dr_cr(signed_closing, comp.currency_symbol),
                }
                p_low = (ldg.primary_group or "").lower()
                if "cash" in p_low:
                    cash_accounts.append(entry)
                    c_cash += available
                elif "od" in p_low or "occ" in p_low:
                    od_accounts.append(entry)
                    c_od += available
                else:
                    bank_accounts.append(entry)
                    c_bank += available

            c_total = c_cash + c_bank + c_od
            grand_cash += c_cash
            grand_bank += c_bank
            grand_od += c_od

            results.append(
                {
                    "company_name": comp.name,
                    "last_sync_at": _iso_dt(comp.last_sync_at),
                    "cash_total": float(c_cash),
                    "cash_total_formatted": format_inr(c_cash, comp.currency_symbol),
                    "bank_total": float(c_bank),
                    "bank_total_formatted": format_inr(c_bank, comp.currency_symbol),
                    "bank_od_net": float(c_od),
                    "bank_od_formatted": format_inr(c_od, comp.currency_symbol),
                    "net_liquid_funds": float(c_total),
                    "net_liquid_formatted": format_inr(c_total, comp.currency_symbol),
                    "cash_accounts": cash_accounts,
                    "bank_accounts": bank_accounts,
                    "od_accounts": od_accounts,
                }
            )

        grand_net = grand_cash + grand_bank + grand_od
        return {
            "as_of_date": as_of.isoformat(),
            "consolidated": {
                "total_cash": float(grand_cash),
                "total_cash_formatted": format_inr(grand_cash),
                "total_bank": float(grand_bank),
                "total_bank_formatted": format_inr(grand_bank),
                "total_od_net": float(grand_od),
                "total_od_formatted": format_inr(grand_od),
                "net_liquid_funds": float(grand_net),
                "net_liquid_formatted": format_inr(grand_net),
                "net_liquid_short": format_inr_short(grand_net),
            },
            "companies": results,
        }

    # ------------------------------------------------------------------
    # 2. Profit & Loss Statement (Trading A/c + P&L A/c)
    # ------------------------------------------------------------------
    def get_profit_and_loss(
        self,
        company_query: Optional[str],
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        end_dt = self._effective_as_of(comp, to_date)
        fy_start, _ = get_indian_fy(end_dt, self.settings.fy_start_month, self.settings.fy_start_day)
        start_dt = from_date or fy_start

        rows = self.session.execute(
            select(
                Ledger.id,
                Ledger.name,
                Ledger.top_group,
                Ledger.primary_group,
                Ledger.nature,
                Ledger.affects_gross_profit,
                func.coalesce(func.sum(VoucherLedgerEntry.debit_amount), 0).label("dr"),
                func.coalesce(func.sum(VoucherLedgerEntry.credit_amount), 0).label("cr"),
            )
            .join(VoucherLedgerEntry, VoucherLedgerEntry.ledger_id == Ledger.id)
            .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
            .where(
                _valid_voucher_filter(comp.id, end_dt),
                Voucher.voucher_date >= start_dt,
                Ledger.is_revenue.is_(True),
            )
            .group_by(
                Ledger.id,
                Ledger.name,
                Ledger.top_group,
                Ledger.primary_group,
                Ledger.nature,
                Ledger.affects_gross_profit,
            )
        ).all()

        buckets: dict[str, Decimal] = {
            "sales": ZERO,
            "direct_incomes": ZERO,
            "purchases": ZERO,
            "direct_expenses": ZERO,
            "indirect_incomes": ZERO,
            "indirect_expenses": ZERO,
        }
        details: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for r in rows:
            top = (r.top_group or "").lower()
            nature = r.nature or ""
            dr = _d(r.dr)
            cr = _d(r.cr)

            if nature == "Income":
                net = cr - dr  # Positive = income
                if top == "sales accounts":
                    bkey = "sales"
                elif r.affects_gross_profit or top == "direct incomes":
                    bkey = "direct_incomes"
                else:
                    bkey = "indirect_incomes"
            else:
                net = dr - cr  # Positive = expense
                if top == "purchase accounts":
                    bkey = "purchases"
                elif r.affects_gross_profit or top == "direct expenses":
                    bkey = "direct_expenses"
                else:
                    bkey = "indirect_expenses"

            if net == ZERO:
                continue
            buckets[bkey] += net
            details[bkey].append(
                {
                    "ledger": r.name,
                    "group": r.primary_group or r.top_group,
                    "amount": float(net),
                    "formatted": format_inr(net, comp.currency_symbol),
                }
            )

        for k in details:
            details[k].sort(key=lambda x: abs(x["amount"]), reverse=True)

        # Stock valuation (only apply FY opening stock when starting at FY start)
        opening_stock, closing_stock, _use_stock_ledger = self._get_stock_values(comp, end_dt)
        if start_dt > fy_start:
            # For mid-year sub-period P&L without historical stock snapshot at start_dt,
            # show stock figures transparently as informational if snapshot is FY-level
            opening_stock_used = ZERO
            closing_stock_used = ZERO
            stock_note = (
                "Sub-period P&L computed on pure income/expense vouchers "
                "(opening/closing stock snapshots are tracked at FY level)."
            )
        else:
            opening_stock_used = opening_stock
            closing_stock_used = closing_stock
            stock_note = None

        total_trading_credit = buckets["sales"] + buckets["direct_incomes"] + closing_stock_used
        total_trading_debit = opening_stock_used + buckets["purchases"] + buckets["direct_expenses"]
        gross_profit = total_trading_credit - total_trading_debit

        net_profit = gross_profit + buckets["indirect_incomes"] - buckets["indirect_expenses"]
        total_revenue = buckets["sales"] + buckets["direct_incomes"] + buckets["indirect_incomes"]
        gross_margin_pct = (
            float((gross_profit / buckets["sales"]) * 100) if buckets["sales"] > ZERO else 0.0
        )
        net_margin_pct = (
            float((net_profit / total_revenue) * 100) if total_revenue > ZERO else 0.0
        )

        sym = comp.currency_symbol
        return {
            "company_name": comp.name,
            "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
            "financial_year": fy_label(end_dt),
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "trading_account": {
                "opening_stock": float(opening_stock_used),
                "opening_stock_formatted": format_inr(opening_stock_used, sym),
                "sales": float(buckets["sales"]),
                "sales_formatted": format_inr(buckets["sales"], sym),
                "direct_incomes": float(buckets["direct_incomes"]),
                "direct_incomes_formatted": format_inr(buckets["direct_incomes"], sym),
                "purchases": float(buckets["purchases"]),
                "purchases_formatted": format_inr(buckets["purchases"], sym),
                "direct_expenses": float(buckets["direct_expenses"]),
                "direct_expenses_formatted": format_inr(buckets["direct_expenses"], sym),
                "closing_stock": float(closing_stock_used),
                "closing_stock_formatted": format_inr(closing_stock_used, sym),
                "gross_profit": float(gross_profit),
                "gross_profit_formatted": format_inr(gross_profit, sym),
                "gross_margin_pct": round(gross_margin_pct, 2),
            },
            "profit_and_loss": {
                "gross_profit": float(gross_profit),
                "indirect_incomes": float(buckets["indirect_incomes"]),
                "indirect_incomes_formatted": format_inr(buckets["indirect_incomes"], sym),
                "indirect_expenses": float(buckets["indirect_expenses"]),
                "indirect_expenses_formatted": format_inr(buckets["indirect_expenses"], sym),
                "net_profit": float(net_profit),
                "net_profit_formatted": format_inr(net_profit, sym),
                "net_profit_short": format_inr_short(net_profit, sym),
                "net_margin_pct": round(net_margin_pct, 2),
                "status": "Net Profit" if net_profit >= ZERO else "Net Loss",
            },
            "breakdown": {
                "sales_ledgers": details["sales"][:15],
                "purchase_ledgers": details["purchases"][:15],
                "direct_expense_ledgers": details["direct_expenses"][:15],
                "indirect_expense_ledgers": details["indirect_expenses"][:20],
                "indirect_income_ledgers": details["indirect_incomes"][:15],
            },
            "note": stock_note,
        }

    # ------------------------------------------------------------------
    # 3. Balance Sheet (with exact Accounting Equation Verification)
    # ------------------------------------------------------------------
    def get_balance_sheet(
        self, company_query: Optional[str], as_of_date: Optional[date] = None
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        as_of = self._effective_as_of(comp, as_of_date)
        fy_start, _ = get_indian_fy(as_of, self.settings.fy_start_month, self.settings.fy_start_day)
        sym = comp.currency_symbol

        # Fetch all Non-Revenue (Balance Sheet) ledgers
        bs_ledgers = list(
            self.session.execute(
                select(Ledger).where(
                    Ledger.company_id == comp.id,
                    Ledger.is_revenue.is_(False),
                )
            ).scalars()
        )
        bs_ids = [l.id for l in bs_ledgers]
        txn_map: dict[int, Decimal] = {}
        if bs_ids:
            rows = self.session.execute(
                select(
                    VoucherLedgerEntry.ledger_id,
                    func.coalesce(func.sum(VoucherLedgerEntry.amount), 0),
                )
                .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
                .where(
                    _valid_voucher_filter(comp.id, as_of),
                    VoucherLedgerEntry.ledger_id.in_(bs_ids),
                )
                .group_by(VoucherLedgerEntry.ledger_id)
            ).all()
            txn_map = {int(r[0]): _d(r[1]) for r in rows if r[0] is not None}

        # Compute Opening Balance Difference across ALL ledgers (just like Tally's Trial Balance)
        all_opening_sum = _d(
            self.session.execute(
                select(func.coalesce(func.sum(Ledger.opening_balance), 0)).where(
                    Ledger.company_id == comp.id
                )
            ).scalar_one()
        )

        opening_stock, closing_stock, use_stock_ledger = self._get_stock_values(comp, as_of)

        # Check if an explicit Stock-in-Hand ledger already holds opening stock
        stock_ledgers = [
            l for l in bs_ledgers if (l.primary_group or "").lower() == "stock-in-hand"
        ]
        stock_ledger_opening = sum((_d(l.opening_balance) for l in stock_ledgers), ZERO)
        has_stock_ledger = abs(stock_ledger_opening) > ZERO

        assets_by_top: dict[str, Decimal] = defaultdict(lambda: ZERO)
        assets_by_sub: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
        liab_by_top: dict[str, Decimal] = defaultdict(lambda: ZERO)
        liab_by_sub: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))

        for ldg in bs_ledgers:
            # In Integrated Inventory mode only, replace Stock-in-Hand ledger with StockItems Closing Stock
            if not use_stock_ledger and (ldg.primary_group or "").lower() == "stock-in-hand" and closing_stock > ZERO:
                continue

            closing_signed = _d(ldg.opening_balance) + txn_map.get(ldg.id, ZERO)
            if closing_signed == ZERO:
                continue

            top = ldg.top_group or ldg.primary_group or "Other"
            sub = ldg.primary_group or top

            if ldg.nature == "Assets":
                val = -closing_signed  # Dr balance = positive Asset
                assets_by_top[top] += val
                assets_by_sub[top][sub] += val
            else:
                val = closing_signed  # Cr balance = positive Liability / Capital
                liab_by_top[top] += val
                liab_by_sub[top][sub] += val

        # Add Closing Stock under Current Assets (only in Integrated Inventory mode;
        # in Ledger-based Stock mode, the Stock-in-Hand ledger is already included above!)
        if not use_stock_ledger and closing_stock > ZERO:
            assets_by_top["Current Assets"] += closing_stock
            assets_by_sub["Current Assets"]["Closing Stock"] += closing_stock

        # Compute Net Profit for the FY up to as_of_date
        pnl = self.get_profit_and_loss(comp.name, from_date=fy_start, to_date=as_of)
        net_profit = _d(pnl["profit_and_loss"]["net_profit"]) if "profit_and_loss" in pnl else ZERO

        # Add Net Profit to Liabilities/Equity side (Capital & Reserves / P&L A/c)
        liab_by_top["Profit & Loss A/c (Current Period)"] += net_profit
        liab_by_sub["Profit & Loss A/c (Current Period)"]["Net Profit / (Loss)"] += net_profit

        # Check Tally Opening Balance Difference (if un-tallied opening balances exist in Tally)
        effective_opening_diff = all_opening_sum - (ZERO if has_stock_ledger else opening_stock)
        # Signed: positive means extra Cr opening -> difference sits on Assets side; negative -> Liabilities side

        total_assets = sum(assets_by_top.values(), ZERO)
        total_liabilities = sum(liab_by_top.values(), ZERO)
        diff = (total_assets - total_liabilities).quantize(Decimal("0.01"))

        def _format_sections(top_map, sub_map):
            sections = []
            for top_name, top_val in sorted(top_map.items(), key=lambda x: abs(x[1]), reverse=True):
                subs = [
                    {
                        "group": s_name,
                        "amount": float(s_val),
                        "formatted": format_inr(s_val, sym),
                    }
                    for s_name, s_val in sorted(
                        sub_map[top_name].items(), key=lambda x: abs(x[1]), reverse=True
                    )
                    if s_val != ZERO
                ]
                sections.append(
                    {
                        "head": top_name,
                        "amount": float(top_val),
                        "formatted": format_inr(top_val, sym),
                        "subgroups": subs,
                    }
                )
            return sections

        return {
            "company_name": comp.name,
            "as_of_date": as_of.isoformat(),
            "financial_year": fy_label(as_of),
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "liabilities_and_equity": {
                "total": float(total_liabilities),
                "total_formatted": format_inr(total_liabilities, sym),
                "total_short": format_inr_short(total_liabilities, sym),
                "sections": _format_sections(liab_by_top, liab_by_sub),
            },
            "assets": {
                "total": float(total_assets),
                "total_formatted": format_inr(total_assets, sym),
                "total_short": format_inr_short(total_assets, sym),
                "sections": _format_sections(assets_by_top, assets_by_sub),
            },
            "balance_check": {
                "difference": float(diff),
                "is_tallied": abs(diff) <= Decimal("0.05"),
                "opening_balance_diff": float(effective_opening_diff),
            },
        }

    # ------------------------------------------------------------------
    # 4. Trial Balance
    # ------------------------------------------------------------------
    def get_trial_balance(
        self,
        company_query: Optional[str],
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        end_dt = self._effective_as_of(comp, to_date)
        fy_start, _ = get_indian_fy(end_dt, self.settings.fy_start_month, self.settings.fy_start_day)
        start_dt = from_date or fy_start
        sym = comp.currency_symbol

        ledgers = list(
            self.session.execute(
                select(Ledger).where(Ledger.company_id == comp.id).order_by(Ledger.top_group, Ledger.name)
            ).scalars()
        )

        # Period transactions
        period_rows = self.session.execute(
            select(
                VoucherLedgerEntry.ledger_id,
                func.coalesce(func.sum(VoucherLedgerEntry.debit_amount), 0),
                func.coalesce(func.sum(VoucherLedgerEntry.credit_amount), 0),
            )
            .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
            .where(
                _valid_voucher_filter(comp.id, end_dt),
                Voucher.voucher_date >= start_dt,
            )
            .group_by(VoucherLedgerEntry.ledger_id)
        ).all()
        period_map = {int(r[0]): (_d(r[1]), _d(r[2])) for r in period_rows if r[0] is not None}

        # Prior period transactions (before start_dt)
        prior_rows = self.session.execute(
            select(
                VoucherLedgerEntry.ledger_id,
                func.coalesce(func.sum(VoucherLedgerEntry.amount), 0),
            )
            .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
            .where(
                _valid_voucher_filter(comp.id),
                Voucher.voucher_date < start_dt,
            )
            .group_by(VoucherLedgerEntry.ledger_id)
        ).all()
        prior_map = {int(r[0]): _d(r[1]) for r in prior_rows if r[0] is not None}

        group_totals: dict[str, dict[str, Decimal]] = defaultdict(
            lambda: {"closing_dr": ZERO, "closing_cr": ZERO}
        )
        total_dr = ZERO
        total_cr = ZERO

        for ldg in ledgers:
            opening = _d(ldg.opening_balance) + prior_map.get(ldg.id, ZERO)
            p_dr, p_cr = period_map.get(ldg.id, (ZERO, ZERO))
            closing = opening - p_dr + p_cr  # signed: negative=Dr, positive=Cr
            if closing == ZERO:
                continue
            grp = ldg.top_group or ldg.primary_group or "Unclassified"
            if closing < ZERO:
                group_totals[grp]["closing_dr"] += abs(closing)
                total_dr += abs(closing)
            else:
                group_totals[grp]["closing_cr"] += abs(closing)
                total_cr += abs(closing)

        # Include Opening Stock in Trial Balance if not inside a Stock-in-Hand ledger
        opening_stock, _, _use_stock_ledger = self._get_stock_values(comp, end_dt)
        has_stock_ledger = any(
            (l.primary_group or "").lower() == "stock-in-hand" and abs(_d(l.opening_balance)) > ZERO
            for l in ledgers
        )
        if opening_stock > ZERO and not has_stock_ledger:
            group_totals["Opening Stock"]["closing_dr"] += opening_stock
            total_dr += opening_stock

        rows_out = [
            {
                "group": grp,
                "debit": float(vals["closing_dr"]),
                "debit_formatted": format_inr(vals["closing_dr"], sym),
                "credit": float(vals["closing_cr"]),
                "credit_formatted": format_inr(vals["closing_cr"], sym),
            }
            for grp, vals in sorted(group_totals.items())
        ]

        return {
            "company_name": comp.name,
            "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "groups": rows_out,
            "total_debit": float(total_dr),
            "total_debit_formatted": format_inr(total_dr, sym),
            "total_credit": float(total_cr),
            "total_credit_formatted": format_inr(total_cr, sym),
            "difference": float((total_dr - total_cr).quantize(Decimal("0.01"))),
            "is_balanced": abs(total_dr - total_cr) <= Decimal("0.05"),
        }

    # ------------------------------------------------------------------
    # 5. Party / Ledger Statement (with Fuzzy Search & Running Balance)
    # ------------------------------------------------------------------
    def get_ledger_statement(
        self,
        company_query: Optional[str],
        ledger_query: str,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        ldg, suggestions = self.resolve_ledger(comp.id, ledger_query)
        if ldg is None:
            return {
                "error": f"No ledger found matching '{ledger_query}' in {comp.name}.",
                "suggestions": suggestions,
            }

        end_dt = self._effective_as_of(comp, to_date)
        fy_start, _ = get_indian_fy(end_dt, self.settings.fy_start_month, self.settings.fy_start_day)
        start_dt = from_date or fy_start
        sym = comp.currency_symbol

        # Opening balance as of start_dt
        if ldg.is_revenue:
            # P&L ledger accumulates from FY start up to start_dt - 1
            prior_sum = _d(
                self.session.execute(
                    select(func.coalesce(func.sum(VoucherLedgerEntry.amount), 0))
                    .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
                    .where(
                        _valid_voucher_filter(comp.id),
                        VoucherLedgerEntry.ledger_id == ldg.id,
                        Voucher.voucher_date >= fy_start,
                        Voucher.voucher_date < start_dt,
                    )
                ).scalar_one()
            )
            opening_signed = prior_sum
        else:
            prior_sum = _d(
                self.session.execute(
                    select(func.coalesce(func.sum(VoucherLedgerEntry.amount), 0))
                    .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
                    .where(
                        _valid_voucher_filter(comp.id),
                        VoucherLedgerEntry.ledger_id == ldg.id,
                        Voucher.voucher_date < start_dt,
                    )
                ).scalar_one()
            )
            opening_signed = _d(ldg.opening_balance) + prior_sum

        entries_rows = self.session.execute(
            select(VoucherLedgerEntry, Voucher)
            .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
            .where(
                _valid_voucher_filter(comp.id, end_dt),
                VoucherLedgerEntry.ledger_id == ldg.id,
                Voucher.voucher_date >= start_dt,
            )
            .order_by(Voucher.voucher_date.asc(), Voucher.id.asc())
        ).all()

        running = opening_signed
        total_dr = ZERO
        total_cr = ZERO
        txns = []

        for vle, vch in entries_rows:
            amt = _d(vle.amount)
            dr = _d(vle.debit_amount)
            cr = _d(vle.credit_amount)
            total_dr += dr
            total_cr += cr
            running += amt
            txns.append(
                {
                    "date": vch.voucher_date.isoformat(),
                    "voucher_type": vch.voucher_type,
                    "voucher_number": vch.voucher_number,
                    "party_or_ref": vch.party_ledger_name or vch.reference,
                    "narration": vch.narration,
                    "debit": float(dr),
                    "credit": float(cr),
                    "running_balance": format_dr_cr(running, sym),
                }
            )

        total_txns = len(txns)
        # If there are many transactions, return the most recent `limit` entries while keeping exact totals
        shown_txns = txns[-limit:] if total_txns > limit else txns

        return {
            "company_name": comp.name,
            "ledger_name": ldg.name,
            "group": ldg.hierarchy_path or ldg.primary_group or ldg.parent_group_name,
            "gstin": ldg.gstin,
            "phone": ldg.phone,
            "credit_period_days": ldg.credit_period_days,
            "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "opening_balance": format_dr_cr(opening_signed, sym),
            "period_debit": float(total_dr),
            "period_debit_formatted": format_inr(total_dr, sym),
            "period_credit": float(total_cr),
            "period_credit_formatted": format_inr(total_cr, sym),
            "closing_balance_signed": float(running),
            "closing_balance": format_dr_cr(running, sym),
            "total_transactions": total_txns,
            "showing_latest": len(shown_txns),
            "transactions": shown_txns,
            "other_matching_ledgers": suggestions[:3],
        }

    def get_all_party_statements(
        self,
        company_query: Optional[str],
        party_group: str = "debtors",  # 'debtors' or 'creditors'
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> dict[str, Any]:
        """Batch-fetch full chronological ledger statements for ALL active Debtors (or Creditors) in 3 SQL queries."""
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        is_debtors = not party_group.strip().lower().startswith("cred")
        end_dt = self._effective_as_of(comp, to_date)
        fy_start, _ = get_indian_fy(end_dt, self.settings.fy_start_month, self.settings.fy_start_day)
        start_dt = from_date or fy_start
        sym = comp.currency_symbol

        # Query 1: All Sundry Debtors (or Creditors) ledgers
        ledgers = list(
            self.session.execute(
                select(Ledger).where(
                    Ledger.company_id == comp.id,
                    Ledger.is_debtor.is_(True) if is_debtors else Ledger.is_creditor.is_(True),
                )
            ).scalars()
        )
        if not ledgers:
            return {
                "company_name": comp.name,
                "party_group": "Sundry Debtors" if is_debtors else "Sundry Creditors",
                "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
                "last_sync_at": _iso_dt(comp.last_sync_at),
                "party_count": 0,
                "total_outstanding": 0.0,
                "total_outstanding_formatted": format_inr(ZERO, sym),
                "total_outstanding_short": format_inr_short(ZERO, sym),
                "total_transactions": 0,
                "parties": [],
            }

        ledger_ids = [l.id for l in ledgers]

        # Query 2: Prior-period sums (before start_dt) grouped by ledger_id
        prior_map: dict[int, Decimal] = {}
        for i in range(0, len(ledger_ids), 500):
            id_slice = ledger_ids[i : i + 500]
            rows = self.session.execute(
                select(
                    VoucherLedgerEntry.ledger_id,
                    func.coalesce(func.sum(VoucherLedgerEntry.amount), 0),
                )
                .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
                .where(
                    _valid_voucher_filter(comp.id),
                    VoucherLedgerEntry.ledger_id.in_(id_slice),
                    Voucher.voucher_date < start_dt,
                )
                .group_by(VoucherLedgerEntry.ledger_id)
            ).all()
            for lid, s_amt in rows:
                prior_map[int(lid)] = _d(s_amt)

        # Query 3: All period transactions for all party ledgers in one batched fetch
        txns_by_ledger: dict[int, list[tuple[VoucherLedgerEntry, Voucher]]] = defaultdict(list)
        for i in range(0, len(ledger_ids), 500):
            id_slice = ledger_ids[i : i + 500]
            rows = self.session.execute(
                select(VoucherLedgerEntry, Voucher)
                .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
                .where(
                    _valid_voucher_filter(comp.id, end_dt),
                    VoucherLedgerEntry.ledger_id.in_(id_slice),
                    Voucher.voucher_date >= start_dt,
                )
                .order_by(Voucher.voucher_date.asc(), Voucher.id.asc())
            ).all()
            for vle, vch in rows:
                txns_by_ledger[int(vle.ledger_id)].append((vle, vch))

        parties_out: list[dict[str, Any]] = []
        total_net_outstanding = ZERO
        total_txns_all = 0

        for ldg in ledgers:
            opening_signed = _d(ldg.opening_balance) + prior_map.get(ldg.id, ZERO)
            entries = txns_by_ledger.get(ldg.id, [])

            # Skip completely inactive zero-balance parties with zero transactions
            if abs(opening_signed) < Decimal("0.01") and not entries:
                continue

            running = opening_signed
            total_dr = ZERO
            total_cr = ZERO
            txns: list[dict[str, Any]] = []
            for vle, vch in entries:
                amt = _d(vle.amount)
                dr = _d(vle.debit_amount)
                cr = _d(vle.credit_amount)
                total_dr += dr
                total_cr += cr
                running += amt
                txns.append(
                    {
                        "date": vch.voucher_date.isoformat(),
                        "voucher_type": vch.voucher_type,
                        "voucher_number": vch.voucher_number,
                        "party_or_ref": vch.party_ledger_name or vch.reference,
                        "narration": vch.narration,
                        "debit": float(dr),
                        "credit": float(cr),
                        "running_balance": format_dr_cr(running, sym),
                    }
                )

            # Match Tally's Sundry Debtors/Creditors list: skip settled ₹0.00 closing-balance parties
            if abs(running) < Decimal("0.01"):
                continue

            # For Debtors, Dr balance is negative in Tally -> positive receivable is (-running)
            # For Creditors, Cr balance is positive in Tally -> positive payable is (+running)
            net_due = (-running) if is_debtors else running
            if net_due > ZERO:
                total_net_outstanding += net_due
            total_txns_all += len(txns)

            parties_out.append(
                {
                    "ledger_name": ldg.name,
                    "gstin": ldg.gstin,
                    "phone": ldg.phone,
                    "opening_balance": format_dr_cr(opening_signed, sym),
                    "period_debit": float(total_dr),
                    "period_debit_formatted": format_inr(total_dr, sym),
                    "period_credit": float(total_cr),
                    "period_credit_formatted": format_inr(total_cr, sym),
                    "closing_balance_signed": float(running),
                    "closing_balance": format_dr_cr(running, sym),
                    "net_due": float(net_due),
                    "total_transactions": len(txns),
                    "transactions": txns,
                }
            )

        # Sort highest outstanding due first (largest active parties at the front of the PDF)
        parties_out.sort(key=lambda p: (p["net_due"], p["period_debit"]), reverse=True)

        return {
            "company_name": comp.name,
            "party_group": "Sundry Debtors" if is_debtors else "Sundry Creditors",
            "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "party_count": len(parties_out),
            "total_outstanding": float(total_net_outstanding),
            "total_outstanding_formatted": format_inr(total_net_outstanding, sym),
            "total_outstanding_short": format_inr_short(total_net_outstanding, sym),
            "total_transactions": total_txns_all,
            "parties": parties_out,
        }

    # ------------------------------------------------------------------
    # 6. Receivables / Payables & Bill-wise Ageing Analysis
    # ------------------------------------------------------------------
    def get_outstanding_bills(
        self,
        company_query: Optional[str],
        report_type: str = "receivables",  # 'receivables' or 'payables'
        as_of_date: Optional[date] = None,
        min_overdue_days: int = 0,
        party_query: Optional[str] = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        as_of = self._effective_as_of(comp, as_of_date)
        is_rec = report_type.lower().startswith("rec") or "debt" in report_type.lower()
        sym = comp.currency_symbol

        stmt = select(Ledger).where(
            Ledger.company_id == comp.id,
            Ledger.is_debtor.is_(True) if is_rec else Ledger.is_creditor.is_(True),
        )
        party_ledgers = list(self.session.execute(stmt).scalars())

        if party_query:
            pq = party_query.strip().lower()
            filtered = [l for l in party_ledgers if pq in l.name_lower]
            if not filtered:
                # Fuzzy filter
                choices = {l.id: l.name_lower for l in party_ledgers}
                best = process.extract(pq, choices, scorer=fuzz.WRatio, limit=5)
                ids = {b[2] for b in best if b[1] >= 60}
                filtered = [l for l in party_ledgers if l.id in ids]
            party_ledgers = filtered

        if not party_ledgers:
            return {
                "company_name": comp.name,
                "report_type": "Receivables" if is_rec else "Payables",
                "as_of_date": as_of.isoformat(),
                "last_sync_at": _iso_dt(comp.last_sync_at),
                "total_outstanding": 0.0,
                "total_outstanding_formatted": format_inr(ZERO, sym),
                "parties": [],
                "bills": [],
            }

        party_map = {l.id: l for l in party_ledgers}
        party_ids = list(party_map.keys())

        # Aggregate bill_allocations per (ledger_id, bill_name)
        bill_rows = self.session.execute(
            select(
                BillAllocation.ledger_id,
                BillAllocation.bill_name,
                func.sum(BillAllocation.amount).label("net_amt"),
                func.min(BillAllocation.voucher_date).label("bill_date"),
                func.min(BillAllocation.due_date).label("due_date"),
            )
            .join(Voucher, Voucher.id == BillAllocation.voucher_id)
            .where(
                _valid_voucher_filter(comp.id, as_of),
                BillAllocation.ledger_id.in_(party_ids),
            )
            .group_by(BillAllocation.ledger_id, BillAllocation.bill_name)
        ).all()

        # Also get full closing balances per party to catch opening/on-account balances
        txn_rows = self.session.execute(
            select(
                VoucherLedgerEntry.ledger_id,
                func.coalesce(func.sum(VoucherLedgerEntry.amount), 0),
            )
            .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
            .where(
                _valid_voucher_filter(comp.id, as_of),
                VoucherLedgerEntry.ledger_id.in_(party_ids),
            )
            .group_by(VoucherLedgerEntry.ledger_id)
        ).all()
        txn_map = {int(r[0]): _d(r[1]) for r in txn_rows if r[0] is not None}

        ageing_buckets = {
            "not_due": ZERO,
            "0_30_days": ZERO,
            "31_60_days": ZERO,
            "61_90_days": ZERO,
            "over_90_days": ZERO,
        }
        party_bill_totals: dict[int, Decimal] = defaultdict(lambda: ZERO)
        outstanding_bills: list[dict[str, Any]] = []

        for br in bill_rows:
            lid = int(br.ledger_id)
            net_signed = _d(br.net_amt)
            # Receivable pending = negative (Dr); Payable pending = positive (Cr)
            pending = (-net_signed) if is_rec else net_signed
            if pending <= Decimal("0.01"):
                continue

            due_dt: date = br.due_date or br.bill_date or as_of
            overdue_days = (as_of - due_dt).days

            if overdue_days < min_overdue_days:
                continue

            party_bill_totals[lid] += pending
            if overdue_days <= 0:
                ageing_buckets["not_due"] += pending
            elif overdue_days <= 30:
                ageing_buckets["0_30_days"] += pending
            elif overdue_days <= 60:
                ageing_buckets["31_60_days"] += pending
            elif overdue_days <= 90:
                ageing_buckets["61_90_days"] += pending
            else:
                ageing_buckets["over_90_days"] += pending

            outstanding_bills.append(
                {
                    "party_name": party_map[lid].name,
                    "bill_name": br.bill_name,
                    "bill_date": br.bill_date.isoformat() if br.bill_date else None,
                    "due_date": due_dt.isoformat(),
                    "overdue_days": max(0, overdue_days),
                    "pending_amount": float(pending),
                    "formatted": format_inr(pending, sym),
                }
            )

        # Party-level summary (including Opening / On-Account balances if any)
        party_summaries = []
        total_party_outstanding = ZERO
        for lid, ldg in party_map.items():
            closing_signed = _d(ldg.opening_balance) + txn_map.get(lid, ZERO)
            ledger_pending = (-closing_signed) if is_rec else closing_signed
            bill_pending = party_bill_totals.get(lid, ZERO)

            # When filtering by overdue days, use strictly overdue bills; otherwise use full ledger balance
            effective_pending = bill_pending if min_overdue_days > 0 else max(ledger_pending, ZERO)
            if effective_pending <= Decimal("0.01"):
                continue

            total_party_outstanding += effective_pending
            party_summaries.append(
                {
                    "party_name": ldg.name,
                    "phone": ldg.phone,
                    "gstin": ldg.gstin,
                    "credit_period_days": ldg.credit_period_days,
                    "outstanding": float(effective_pending),
                    "formatted": format_inr(effective_pending, sym),
                    "billwise_tracked": float(bill_pending),
                }
            )

        party_summaries.sort(key=lambda x: x["outstanding"], reverse=True)
        outstanding_bills.sort(key=lambda x: (x["overdue_days"], x["pending_amount"]), reverse=True)

        return {
            "company_name": comp.name,
            "report_type": "Receivables (Sundry Debtors)" if is_rec else "Payables (Sundry Creditors)",
            "as_of_date": as_of.isoformat(),
            "min_overdue_days_filter": min_overdue_days,
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "total_outstanding": float(total_party_outstanding),
            "total_outstanding_formatted": format_inr(total_party_outstanding, sym),
            "total_outstanding_short": format_inr_short(total_party_outstanding, sym),
            "billwise_ageing": {
                k: {"amount": float(v), "formatted": format_inr(v, sym)}
                for k, v in ageing_buckets.items()
            },
            "party_count": len(party_summaries),
            "top_parties": party_summaries[:limit],
            "top_overdue_bills": outstanding_bills[:limit],
        }

    # ------------------------------------------------------------------
    # 7. Sales & Purchase Register Summary (by Month / Party / Item)
    # ------------------------------------------------------------------
    def get_sales_purchase_summary(
        self,
        company_query: Optional[str],
        mode: str = "sales",  # 'sales' or 'purchase'
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        group_by: str = "month",  # 'month', 'party', 'item'
        limit: int = 20,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        end_dt = self._effective_as_of(comp, to_date)
        fy_start, _ = get_indian_fy(end_dt, self.settings.fy_start_month, self.settings.fy_start_day)
        start_dt = from_date or fy_start
        sym = comp.currency_symbol

        is_sales = mode.lower().startswith("sal")
        target_vtypes = ("Sales", "Credit Note") if is_sales else ("Purchase", "Debit Note")

        if group_by == "item":
            rows = self.session.execute(
                select(
                    VoucherInventoryEntry.stock_item_name,
                    VoucherInventoryEntry.unit,
                    Voucher.base_voucher_type,
                    VoucherInventoryEntry.quantity,
                    VoucherInventoryEntry.amount,
                    Voucher.id.label("voucher_id"),
                )
                .join(Voucher, Voucher.id == VoucherInventoryEntry.voucher_id)
                .where(
                    _valid_voucher_filter(comp.id, end_dt),
                    Voucher.voucher_date >= start_dt,
                    Voucher.base_voucher_type.in_(target_vtypes),
                )
            ).all()

            item_agg: dict[tuple[str, Optional[str]], dict[str, Any]] = defaultdict(
                lambda: {"qty": ZERO, "amt": ZERO, "vch_ids": set()}
            )
            for r in rows:
                # Credit Note reduces Sales; Debit Note reduces Purchase
                sign = (
                    Decimal("-1")
                    if r.base_voucher_type in ("Credit Note", "Debit Note")
                    else Decimal("1")
                )
                key = (r.stock_item_name, r.unit)
                item_agg[key]["qty"] += abs(_d(r.quantity)) * sign
                item_agg[key]["amt"] += abs(_d(r.amount)) * sign
                item_agg[key]["vch_ids"].add(r.voucher_id)

            items = [
                {
                    "item_name": item_name,
                    "unit": unit,
                    "quantity": float(vals["qty"]),
                    "amount": float(vals["amt"]),
                    "formatted": format_inr(vals["amt"], sym),
                    "voucher_count": len(vals["vch_ids"]),
                }
                for (item_name, unit), vals in item_agg.items()
            ]
            items.sort(key=lambda x: x["amount"], reverse=True)
            total = sum((_d(i["amount"]) for i in items), ZERO)
            return {
                "company_name": comp.name,
                "mode": "Sales" if is_sales else "Purchase",
                "group_by": "item",
                "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
                "last_sync_at": _iso_dt(comp.last_sync_at),
                "total_value": float(total),
                "total_formatted": format_inr(total, sym),
                "breakdown": items[:limit],
            }

        # Fetch matching vouchers
        vouchers = list(
            self.session.execute(
                select(Voucher).where(
                    _valid_voucher_filter(comp.id, end_dt),
                    Voucher.voucher_date >= start_dt,
                    Voucher.base_voucher_type.in_(target_vtypes),
                )
            ).scalars()
        )

        # Credit Note reduces Sales; Debit Note reduces Purchase
        agg: dict[str, dict[str, Any]] = defaultdict(lambda: {"amount": ZERO, "count": 0})
        grand_total = ZERO

        for v in vouchers:
            sign = Decimal("-1") if v.base_voucher_type in ("Credit Note", "Debit Note") else Decimal("1")
            val = _d(v.total_amount) * sign
            grand_total += val
            key = (
                v.voucher_date.strftime("%Y-%m")
                if group_by == "month"
                else (v.party_ledger_name or "Cash / Unspecified")
            )
            agg[key]["amount"] += val
            agg[key]["count"] += 1

        if group_by == "month":
            ordered = sorted(agg.items(), key=lambda x: x[0])
        else:
            ordered = sorted(agg.items(), key=lambda x: x[1]["amount"], reverse=True)[:limit]

        return {
            "company_name": comp.name,
            "mode": "Sales (Gross Incl. Tax)" if is_sales else "Purchases (Gross Incl. Tax)",
            "group_by": group_by,
            "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "voucher_count": len(vouchers),
            "total_value": float(grand_total),
            "total_formatted": format_inr(grand_total, sym),
            "total_short": format_inr_short(grand_total, sym),
            "breakdown": [
                {
                    "key": k,
                    "voucher_count": v["count"],
                    "amount": float(v["amount"]),
                    "formatted": format_inr(v["amount"], sym),
                }
                for k, v in ordered
            ],
        }

    # ------------------------------------------------------------------
    # 8. Daybook
    # ------------------------------------------------------------------
    def get_daybook(
        self,
        company_query: Optional[str],
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        voucher_type: Optional[str] = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        if from_date is None and to_date is None:
            # Default to the latest voucher date (matching voucher_type if filtered) so owners always see real entries
            latest_q = select(func.max(Voucher.voucher_date)).where(_valid_voucher_filter(comp.id))
            if voucher_type:
                vt_low = voucher_type.strip().lower()
                latest_q = latest_q.where(
                    or_(
                        func.lower(Voucher.voucher_type) == vt_low,
                        func.lower(Voucher.base_voucher_type) == vt_low,
                    )
                )
            latest = self.session.execute(latest_q).scalar_one()
            start_dt = latest or self.today_local()
            end_dt = start_dt
        else:
            start_dt = from_date or to_date or self.today_local()
            end_dt = to_date or start_dt

        sym = comp.currency_symbol
        stmt = select(Voucher).where(
            _valid_voucher_filter(comp.id, end_dt),
            Voucher.voucher_date >= start_dt,
        )
        if voucher_type:
            vt_low = voucher_type.strip().lower()
            stmt = stmt.where(
                or_(
                    func.lower(Voucher.voucher_type) == vt_low,
                    func.lower(Voucher.base_voucher_type) == vt_low,
                )
            )

        vouchers = list(
            self.session.execute(
                stmt.order_by(Voucher.voucher_date.desc(), Voucher.id.desc())
            ).scalars()
        )

        by_type: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "amount": ZERO})
        shown_vouchers = vouchers[:limit]
        shown_ids = [v.id for v in shown_vouchers]

        # Batch-fetch affected ledger accounts (with Balance Sheet vs P&L classification) & products in 2 queries
        accounts_by_vch: dict[int, list[dict[str, Any]]] = defaultdict(list)
        items_by_vch: dict[int, list[dict[str, Any]]] = defaultdict(list)
        stmt_groups: dict[str, set[str]] = defaultdict(set)
        stmt_vch_ids: dict[str, set[int]] = defaultdict(set)

        if shown_ids:
            le_rows = self.session.execute(
                select(
                    VoucherLedgerEntry.voucher_id,
                    VoucherLedgerEntry.ledger_name,
                    VoucherLedgerEntry.amount,
                    Ledger.primary_group,
                    Ledger.parent_group_name,
                    Ledger.is_revenue,
                    Ledger.nature,
                )
                .outerjoin(Ledger, Ledger.id == VoucherLedgerEntry.ledger_id)
                .where(VoucherLedgerEntry.voucher_id.in_(shown_ids))
                .order_by(VoucherLedgerEntry.id.asc())
            ).all()
            for r in le_rows:
                amt = _d(r.amount)
                if amt == ZERO:
                    continue
                side = "Dr" if amt < ZERO else "Cr"
                grp = r.primary_group or r.parent_group_name or "Ledger"
                statement = "Profit & Loss" if bool(r.is_revenue) else "Balance Sheet"
                accounts_by_vch[int(r.voucher_id)].append(
                    {
                        "ledger_name": r.ledger_name,
                        "side": side,
                        "amount": float(abs(amt)),
                        "formatted": format_inr(abs(amt), sym),
                        "group": grp,
                        "statement": statement,
                    }
                )
                stmt_groups[statement].add(grp)
                stmt_vch_ids[statement].add(int(r.voucher_id))

            inv_rows = self.session.execute(
                select(
                    VoucherInventoryEntry.voucher_id,
                    VoucherInventoryEntry.stock_item_name,
                    VoucherInventoryEntry.quantity,
                    VoucherInventoryEntry.unit,
                    VoucherInventoryEntry.amount,
                )
                .where(VoucherInventoryEntry.voucher_id.in_(shown_ids))
                .order_by(VoucherInventoryEntry.id.asc())
            ).all()
            for r in inv_rows:
                items_by_vch[int(r.voucher_id)].append(
                    {
                        "item_name": r.stock_item_name,
                        "quantity": float(abs(_d(r.quantity))),
                        "unit": r.unit,
                        "amount": float(abs(_d(r.amount))),
                        "formatted": format_inr(abs(_d(r.amount)), sym),
                    }
                )

        entries = []
        for idx_v, v in enumerate(vouchers):
            amt = _d(v.total_amount)
            by_type[v.voucher_type]["count"] += 1
            by_type[v.voucher_type]["amount"] += amt
            if idx_v < limit:
                accts = accounts_by_vch.get(v.id, [])
                prods = items_by_vch.get(v.id, [])
                stmts = sorted({a["statement"] for a in accts})
                entries.append(
                    {
                        "date": v.voucher_date.isoformat(),
                        "voucher_type": v.voucher_type,
                        "base_voucher_type": v.base_voucher_type,
                        "voucher_number": v.voucher_number,
                        "party": v.party_ledger_name,
                        "amount": float(amt),
                        "formatted": format_inr(amt, sym),
                        "narration": v.narration,
                        "accounts": accts,
                        "statements_affected": stmts,
                        "products": prods,
                    }
                )

        summary_by_statement = {
            st: {
                "voucher_count": len(stmt_vch_ids[st]),
                "groups": sorted(stmt_groups[st]),
            }
            for st in ("Profit & Loss", "Balance Sheet")
            if stmt_vch_ids.get(st)
        }

        return {
            "company_name": comp.name,
            "period": (
                start_dt.isoformat()
                if start_dt == end_dt
                else f"{start_dt.isoformat()} to {end_dt.isoformat()}"
            ),
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "total_vouchers": len(vouchers),
            "summary_by_type": {
                k: {"count": v["count"], "total": format_inr(v["amount"], sym)}
                for k, v in sorted(by_type.items())
            },
            "summary_by_statement": summary_by_statement,
            "vouchers": entries,
        }

    # ------------------------------------------------------------------
    # 8b. Daily Billing Summary (Sales Bills + Product Breakdown per Bill)
    # ------------------------------------------------------------------
    def get_daily_billing(
        self,
        company_query: Optional[str],
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return Sales billing count, total value, products billed, and product list per bill."""
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        if from_date is None and to_date is None:
            latest = self.session.execute(
                select(func.max(Voucher.voucher_date)).where(
                    _valid_voucher_filter(comp.id),
                    Voucher.base_voucher_type == "Sales",
                )
            ).scalar_one()
            start_dt = latest or self.today_local()
            end_dt = start_dt
        else:
            start_dt = from_date or to_date or self.today_local()
            end_dt = to_date or start_dt

        sym = comp.currency_symbol
        vouchers = list(
            self.session.execute(
                select(Voucher)
                .where(
                    _valid_voucher_filter(comp.id, end_dt),
                    Voucher.voucher_date >= start_dt,
                    Voucher.base_voucher_type == "Sales",
                )
                .order_by(Voucher.voucher_date.desc(), Voucher.id.desc())
            ).scalars()
        )

        vch_ids = [v.id for v in vouchers]
        items_by_vch_agg: dict[int, dict[tuple[str, Optional[str]], dict[str, Any]]] = defaultdict(dict)
        product_agg: dict[tuple[str, Optional[str]], dict[str, Any]] = defaultdict(
            lambda: {"qty": ZERO, "amt": ZERO, "vch_ids": set()}
        )

        if vch_ids:
            inv_rows = self.session.execute(
                select(
                    VoucherInventoryEntry.voucher_id,
                    VoucherInventoryEntry.stock_item_name,
                    VoucherInventoryEntry.quantity,
                    VoucherInventoryEntry.unit,
                    VoucherInventoryEntry.rate,
                    VoucherInventoryEntry.amount,
                )
                .where(VoucherInventoryEntry.voucher_id.in_(vch_ids))
                .order_by(VoucherInventoryEntry.id.asc())
            ).all()
            for r in inv_rows:
                vid = int(r.voucher_id)
                qty = abs(_d(r.quantity))
                amt = abs(_d(r.amount))
                pkey = (r.stock_item_name, r.unit)
                # Aggregate multiple line items of the same product on the same bill (e.g. Cultivators 20+16 -> 36 PCS)
                if pkey not in items_by_vch_agg[vid]:
                    items_by_vch_agg[vid][pkey] = {
                        "item_name": r.stock_item_name,
                        "unit": r.unit,
                        "qty": ZERO,
                        "amt": ZERO,
                    }
                items_by_vch_agg[vid][pkey]["qty"] += qty
                items_by_vch_agg[vid][pkey]["amt"] += amt

                product_agg[pkey]["qty"] += qty
                product_agg[pkey]["amt"] += amt
                product_agg[pkey]["vch_ids"].add(vid)

        items_by_vch: dict[int, list[dict[str, Any]]] = {}
        for vid, pmap in items_by_vch_agg.items():
            items_by_vch[vid] = [
                {
                    "item_name": entry["item_name"],
                    "quantity": float(entry["qty"]),
                    "unit": entry["unit"],
                    "rate": float(entry["amt"] / entry["qty"]) if entry["qty"] > ZERO else 0.0,
                    "amount": float(entry["amt"]),
                    "formatted": format_inr(entry["amt"], sym),
                }
                for entry in pmap.values()
            ]

        grand_total = ZERO
        total_product_qty = ZERO
        total_product_lines = 0
        bills_out = []
        for idx_v, v in enumerate(vouchers):
            amt = _d(v.total_amount)
            grand_total += amt
            prods = items_by_vch.get(v.id, [])
            total_product_lines += len(prods)
            total_product_qty += sum((_d(p["quantity"]) for p in prods), ZERO)
            if idx_v < limit:
                bills_out.append(
                    {
                        "date": v.voucher_date.isoformat(),
                        "voucher_type": v.voucher_type,
                        "voucher_number": v.voucher_number,
                        "party": v.party_ledger_name or "Cash / Unspecified",
                        "amount": float(amt),
                        "formatted": format_inr(amt, sym),
                        "short": format_inr_short(amt, sym),
                        "product_count": len(prods),
                        "products": prods,
                    }
                )

        product_summary = [
            {
                "item_name": name,
                "unit": unit,
                "total_qty": float(vals["qty"]),
                "bill_count": len(vals["vch_ids"]),
                "amount": float(vals["amt"]),
                "formatted": format_inr(vals["amt"], sym),
            }
            for (name, unit), vals in sorted(
                product_agg.items(), key=lambda x: x[1]["amt"], reverse=True
            )
        ]

        return {
            "company_name": comp.name,
            "period": (
                start_dt.isoformat()
                if start_dt == end_dt
                else f"{start_dt.isoformat()} to {end_dt.isoformat()}"
            ),
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "bill_count": len(vouchers),
            "total_billing_value": float(grand_total),
            "total_billing_formatted": format_inr(grand_total, sym),
            "total_billing_short": format_inr_short(grand_total, sym),
            "unique_product_count": len(product_summary),
            "total_product_lines": total_product_lines,
            "total_product_qty": float(total_product_qty),
            "product_summary": product_summary,
            "bills": bills_out,
        }

    # ------------------------------------------------------------------
    # 9. Stock / Inventory Summary
    # ------------------------------------------------------------------
    def get_stock_summary(
        self,
        company_query: Optional[str],
        item_query: Optional[str] = None,
        group_query: Optional[str] = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        sym = comp.currency_symbol
        items = list(
            self.session.execute(
                select(StockItem).where(StockItem.company_id == comp.id).order_by(StockItem.name)
            ).scalars()
        )
        if group_query:
            gq = group_query.strip().lower()
            items = [i for i in items if i.parent_name and gq in i.parent_name.lower()]
        if item_query:
            iq = item_query.strip().lower()
            exact_sub = [i for i in items if iq in i.name_lower]
            if exact_sub:
                items = exact_sub
            else:
                choices = {i.id: i.name_lower for i in items}
                matches = process.extract(iq, choices, scorer=fuzz.WRatio, limit=10)
                ids = {m[2] for m in matches if m[1] >= 55}
                items = [i for i in items if i.id in ids]

        total_val = sum((_d(i.closing_value) for i in items), ZERO)
        by_group: dict[str, Decimal] = defaultdict(lambda: ZERO)
        out_items = []
        for i in items:
            cv = _d(i.closing_value)
            by_group[i.parent_name or "Primary"] += cv
            out_items.append(
                {
                    "name": i.name,
                    "group": i.parent_name or "Primary",
                    "unit": i.base_unit,
                    "closing_qty": float(i.closing_qty or 0),
                    "closing_rate": float(_d(i.closing_rate)),
                    "closing_value": float(cv),
                    "formatted_value": format_inr(cv, sym),
                    "hsn_code": i.hsn_code,
                    "gst_rate": float(i.gst_rate) if i.gst_rate is not None else None,
                }
            )
        out_items.sort(key=lambda x: x["closing_value"], reverse=True)

        return {
            "company_name": comp.name,
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "item_count": len(out_items),
            "total_stock_value": float(total_val),
            "total_stock_formatted": format_inr(total_val, sym),
            "total_stock_short": format_inr_short(total_val, sym),
            "by_group": [
                {"group": g, "value": float(v), "formatted": format_inr(v, sym)}
                for g, v in sorted(by_group.items(), key=lambda x: x[1], reverse=True)
            ],
            "items": out_items[:limit],
        }

    # ------------------------------------------------------------------
    # 10. GST Summary (Output vs Input GST)
    # ------------------------------------------------------------------
    def get_gst_summary(
        self,
        company_query: Optional[str],
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> dict[str, Any]:
        comp, err = self.resolve_company(company_query)
        if err or comp is None:
            return {"error": err}

        end_dt = self._effective_as_of(comp, to_date)
        fy_start, _ = get_indian_fy(end_dt, self.settings.fy_start_month, self.settings.fy_start_day)
        start_dt = from_date or fy_start
        sym = comp.currency_symbol

        rows = self.session.execute(
            select(
                Ledger.name,
                func.coalesce(func.sum(VoucherLedgerEntry.debit_amount), 0).label("dr"),
                func.coalesce(func.sum(VoucherLedgerEntry.credit_amount), 0).label("cr"),
            )
            .join(VoucherLedgerEntry, VoucherLedgerEntry.ledger_id == Ledger.id)
            .join(Voucher, Voucher.id == VoucherLedgerEntry.voucher_id)
            .where(
                _valid_voucher_filter(comp.id, end_dt),
                Voucher.voucher_date >= start_dt,
                Ledger.is_gst_ledger.is_(True),
            )
            .group_by(Ledger.name)
            .order_by(Ledger.name)
        ).all()

        output_gst = ZERO
        input_gst = ZERO
        ledgers_out = []
        for r in rows:
            dr = _d(r.dr)
            cr = _d(r.cr)
            lname = r.name.lower()
            is_tax_like = any(t in lname for t in ("cgst", "sgst", "igst", "utgst", "gst"))
            if not is_tax_like:
                continue
            net_payable = cr - dr  # Positive = liability/output; Negative = ITC/input
            if "output" in lname or (net_payable > ZERO and "input" not in lname):
                output_gst += max(cr - dr, ZERO)
            if "input" in lname or (net_payable < ZERO and "output" not in lname):
                input_gst += max(dr - cr, ZERO)
            ledgers_out.append(
                {
                    "ledger": r.name,
                    "debit_input": float(dr),
                    "credit_output": float(cr),
                    "net_payable": float(net_payable),
                    "formatted": format_inr(net_payable, sym),
                }
            )

        net_gst_payable = output_gst - input_gst
        return {
            "company_name": comp.name,
            "period": f"{start_dt.isoformat()} to {end_dt.isoformat()}",
            "last_sync_at": _iso_dt(comp.last_sync_at),
            "output_gst": float(output_gst),
            "output_gst_formatted": format_inr(output_gst, sym),
            "input_gst_credit": float(input_gst),
            "input_gst_formatted": format_inr(input_gst, sym),
            "net_gst_payable": float(net_gst_payable),
            "net_gst_formatted": format_inr(net_gst_payable, sym),
            "status": (
                "Net GST Payable" if net_gst_payable >= ZERO else "Net Input Tax Credit (ITC) Excess"
            ),
            "ledgers": ledgers_out,
        }

    # ------------------------------------------------------------------
    # 11. Multi-Company Executive Overview
    # ------------------------------------------------------------------
    def get_multi_company_overview(self, as_of_date: Optional[date] = None) -> dict[str, Any]:
        as_of = as_of_date or self.today_local()
        fy_start, _ = get_indian_fy(as_of, self.settings.fy_start_month, self.settings.fy_start_day)
        companies = list(
            self.session.execute(
                select(Company).where(Company.is_active.is_(True)).order_by(Company.name)
            ).scalars()
        )
        if not companies:
            return {"error": "No companies synced yet."}

        cash_report = self.get_cash_and_bank_balances(None, as_of)
        cash_by_comp = {c["company_name"]: c for c in cash_report.get("companies", [])}

        summary = []
        tot_sales = ZERO
        tot_profit = ZERO
        tot_rec = ZERO
        tot_pay = ZERO
        tot_cash_bank = ZERO

        for comp in companies:
            pnl = self.get_profit_and_loss(comp.name, fy_start, as_of)
            rec = self.get_outstanding_bills(comp.name, "receivables", as_of)
            pay = self.get_outstanding_bills(comp.name, "payables", as_of)
            cb = cash_by_comp.get(comp.name, {})

            sales = _d(pnl.get("trading_account", {}).get("sales", 0))
            profit = _d(pnl.get("profit_and_loss", {}).get("net_profit", 0))
            rec_v = _d(rec.get("total_outstanding", 0))
            pay_v = _d(pay.get("total_outstanding", 0))
            cb_v = _d(cb.get("net_liquid_funds", 0))

            tot_sales += sales
            tot_profit += profit
            tot_rec += rec_v
            tot_pay += pay_v
            tot_cash_bank += cb_v

            summary.append(
                {
                    "company_name": comp.name,
                    "last_sync_at": _iso_dt(comp.last_sync_at),
                    "fy_sales": format_inr_short(sales, comp.currency_symbol),
                    "fy_net_profit": format_inr_short(profit, comp.currency_symbol),
                    "cash_and_bank": format_inr_short(cb_v, comp.currency_symbol),
                    "receivables": format_inr_short(rec_v, comp.currency_symbol),
                    "payables": format_inr_short(pay_v, comp.currency_symbol),
                }
            )

        return {
            "as_of_date": as_of.isoformat(),
            "financial_year": fy_label(as_of),
            "consolidated_totals": {
                "total_fy_sales": format_inr_short(tot_sales),
                "total_fy_net_profit": format_inr_short(tot_profit),
                "total_cash_and_bank": format_inr_short(tot_cash_bank),
                "total_receivables": format_inr_short(tot_rec),
                "total_payables": format_inr_short(tot_pay),
            },
            "companies": summary,
        }

    # ------------------------------------------------------------------
    # 12. Strictly Read-Only SQL Fallback (for custom analytical queries)
    # ------------------------------------------------------------------
    def run_safe_readonly_sql(self, sql_query: str, max_rows: int = 50) -> dict[str, Any]:
        """Execute a strictly validated read-only SELECT/CTE query with hard row cap."""
        cleaned = (sql_query or "").strip()
        if not cleaned:
            return {"error": "Empty SQL query."}

        # Strip single trailing semicolon only
        if cleaned.endswith(";"):
            cleaned = cleaned[:-1].strip()

        # Block multi-statement queries & inline comments used to smuggle DDL/DML
        if ";" in cleaned or "--" in cleaned or "/*" in cleaned:
            return {
                "error": "Blocked: Only single SELECT/WITH queries without comments or semicolons are permitted."
            }

        lower = cleaned.lower()
        if not (lower.startswith("select ") or lower.startswith("with ")):
            return {"error": "Blocked: Only read-only SELECT / WITH queries are allowed."}

        if _FORBIDDEN_SQL_RE.search(cleaned):
            return {"error": "Blocked: Query contains forbidden write or administrative SQL keywords."}

        # Enforce row limit safely
        capped_sql = f"SELECT * FROM ({cleaned}) AS _readonly_subq LIMIT {int(max_rows)}"

        try:
            dialect = self.session.bind.dialect.name if self.session.bind else "sqlite"
            if dialect == "postgresql":
                self.session.execute(text("SET LOCAL statement_timeout = '5000'"))
                self.session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
            result = self.session.execute(text(capped_sql))
            cols = list(result.keys())
            rows = []
            for row in result.fetchall():
                item = {}
                for k, v in zip(cols, row):
                    if isinstance(v, Decimal):
                        item[k] = float(v)
                    elif isinstance(v, (date, datetime)):
                        item[k] = v.isoformat()
                    else:
                        item[k] = v
                rows.append(item)
            return {
                "columns": cols,
                "row_count": len(rows),
                "rows": rows,
                "truncated_at": max_rows if len(rows) == max_rows else None,
            }
        except Exception as exc:
            self.session.rollback()
            return {"error": f"Read-only SQL execution failed: {exc}"}

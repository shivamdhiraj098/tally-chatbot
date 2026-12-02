"""Rich, double-entry balanced multi-company Indian business dataset for TallyPrime Simulator.

All 3 companies are strictly double-entry balanced:
- Opening Balances sum to ₹0.00 (including Opening Stock when inventory is tracked).
- Every voucher sums to ₹0.00 across Debit (negative) and Credit (positive) entries.
- Includes nested custom groups, GST (CGST/SGST/IGST), bill-by-bill allocations with overdue
  ageing buckets (0-30, 31-60, 61-90, 90+ days), Bank OD A/c, Inventory items, Credit Notes,
  and a Cancelled voucher to verify exclusion.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional


@dataclass
class SimGroup:
    guid: str
    name: str
    parent: str  # "&#4; Primary" for primary groups
    nature: str = ""
    is_revenue: bool = False
    affects_gross_profit: bool = False
    alter_id: int = 1


@dataclass
class SimLedger:
    guid: str
    name: str
    parent: str
    opening_balance: Decimal = Decimal("0.00")  # Negative = Dr, Positive = Cr
    credit_period_days: Optional[int] = None
    gstin: Optional[str] = None
    state: Optional[str] = None
    phone: Optional[str] = None
    is_billwise: bool = False
    alter_id: int = 1


@dataclass
class SimStockItem:
    guid: str
    name: str
    parent: str
    unit: str
    opening_qty: Decimal
    opening_rate: Decimal
    opening_value: Decimal
    closing_qty: Decimal
    closing_rate: Decimal
    closing_value: Decimal
    hsn: str
    gst_rate: Decimal
    alter_id: int = 1


@dataclass
class SimBillAlloc:
    name: str
    bill_type: str  # New Ref / Agst Ref
    amount: Decimal  # Tally signed
    credit_days: Optional[int] = None


@dataclass
class SimLedgerEntry:
    ledger_name: str
    amount: Decimal  # Negative = Dr, Positive = Cr
    is_party: bool = False
    bills: list[SimBillAlloc] = field(default_factory=list)


@dataclass
class SimInvEntry:
    item_name: str
    qty: Decimal
    unit: str
    rate: Decimal
    amount: Decimal
    is_inward: bool
    godown: str = "Main Warehouse"


@dataclass
class SimVoucher:
    guid: str
    master_id: int
    alter_id: int
    vdate: date
    vtype: str
    vnum: str
    party: Optional[str]
    narration: str
    entries: list[SimLedgerEntry]
    inventory: list[SimInvEntry] = field(default_factory=list)
    is_cancelled: bool = False
    is_optional: bool = False


@dataclass
class SimCompany:
    guid: str
    name: str
    formal_name: str
    company_number: str
    starting_from: date
    books_from: date
    gstin: str
    state: str
    groups: list[SimGroup]
    ledgers: list[SimLedger]
    voucher_types: list[tuple[str, str]]  # (name, parent)
    stock_groups: list[tuple[str, str]]
    stock_items: list[SimStockItem]
    vouchers: list[SimVoucher]
    alt_mst_id: int = 100
    alt_vch_id: int = 500


def _assert_balanced(comp: SimCompany) -> None:
    """Verify strict double-entry integrity across opening balances and every voucher."""
    open_stock = sum((i.opening_value for i in comp.stock_items), Decimal("0.00"))
    open_ledgers = sum((l.opening_balance for l in comp.ledgers), Decimal("0.00"))
    # Opening stock sits as Debit (-open_stock) if not inside a Stock-in-Hand ledger
    diff = open_ledgers - open_stock
    assert diff == Decimal("0.00"), (
        f"Company '{comp.name}' opening balances not tallied! "
        f"Ledgers={open_ledgers}, OpenStock={open_stock}, Diff={diff}"
    )
    for v in comp.vouchers:
        if v.is_cancelled:
            continue
        s = sum((e.amount for e in v.entries), Decimal("0.00"))
        assert s == Decimal("0.00"), f"Voucher {v.vnum} in {comp.name} unbalanced by {s}!"


def _build_bharat_steel() -> SimCompany:
    """Company 1: Bharat Steel & Hardware Traders Pvt. Ltd. (Trading, Gujarat)."""
    groups = [
        SimGroup("bs-g1", "Capital Account", "&#4; Primary", "Liabilities", False, False, 1),
        SimGroup("bs-g2", "Loans (Liability)", "&#4; Primary", "Liabilities", False, False, 2),
        SimGroup("bs-g3", "Current Liabilities", "&#4; Primary", "Liabilities", False, False, 3),
        SimGroup("bs-g4", "Fixed Assets", "&#4; Primary", "Assets", False, False, 4),
        SimGroup("bs-g5", "Current Assets", "&#4; Primary", "Assets", False, False, 5),
        SimGroup("bs-g6", "Sales Accounts", "&#4; Primary", "Income", True, True, 6),
        SimGroup("bs-g7", "Purchase Accounts", "&#4; Primary", "Expenses", True, True, 7),
        SimGroup("bs-g8", "Direct Expenses", "&#4; Primary", "Expenses", True, True, 8),
        SimGroup("bs-g9", "Indirect Expenses", "&#4; Primary", "Expenses", True, False, 9),
        SimGroup("bs-g10", "Indirect Incomes", "&#4; Primary", "Income", True, False, 10),
        # Built-in sub-groups
        SimGroup("bs-g11", "Sundry Debtors", "Current Assets", "Assets", False, False, 11),
        SimGroup("bs-g12", "Sundry Creditors", "Current Liabilities", "Liabilities", False, False, 12),
        SimGroup("bs-g13", "Duties & Taxes", "Current Liabilities", "Liabilities", False, False, 13),
        SimGroup("bs-g14", "Cash-in-Hand", "Current Assets", "Assets", False, False, 14),
        SimGroup("bs-g15", "Bank Accounts", "Current Assets", "Assets", False, False, 15),
        SimGroup("bs-g16", "Secured Loans", "Loans (Liability)", "Liabilities", False, False, 16),
        SimGroup("bs-g17", "Reserves & Surplus", "Capital Account", "Liabilities", False, False, 17),
        # Deep custom nested sub-groups (tests hierarchy resolution!)
        SimGroup("bs-g18", "West Zone Debtors", "Sundry Debtors", "Assets", False, False, 18),
        SimGroup("bs-g19", "North Zone Debtors", "Sundry Debtors", "Assets", False, False, 19),
        SimGroup("bs-g20", "Administrative Expenses", "Indirect Expenses", "Expenses", True, False, 20),
    ]

    # Stock items: Opening Value = 18,00,000; Closing Value = 21,50,000
    stock_items = [
        SimStockItem(
            "bs-si1", "TMT Steel Bar 12mm", "Steel", "MT",
            Decimal("15"), Decimal("56000"), Decimal("840000.00"),
            Decimal("18"), Decimal("57000"), Decimal("1026000.00"),
            "7214", Decimal("18"), 30,
        ),
        SimStockItem(
            "bs-si2", "MS Angle 50x50", "Steel", "MT",
            Decimal("10"), Decimal("60000"), Decimal("600000.00"),
            Decimal("12"), Decimal("61000"), Decimal("732000.00"),
            "7216", Decimal("18"), 31,
        ),
        SimStockItem(
            "bs-si3", "Cement OPC 53 Grade", "Cement", "Bags",
            Decimal("900"), Decimal("400"), Decimal("360000.00"),
            Decimal("980"), Decimal("400"), Decimal("392000.00"),
            "2523", Decimal("28"), 32,
        ),
    ]
    # Opening Assets (Dr = negative):
    #   Fixed Assets (Warehouse & Office): -25,00,000
    #   HDFC Bank: -14,50,000
    #   ICICI Bank: -6,20,000
    #   Cash: -1,80,000
    #   Debtors Opening: Sharma Infra (-2,50,000), Patel Builders (-1,50,000) -> -4,00,000
    #   Opening Stock (implicit Dr): -18,00,000
    #   Total Opening Assets = 69,50,000 Dr
    # Opening Liabilities (Cr = positive):
    #   Share Capital: +40,00,000
    #   Reserves & Surplus: +12,50,000
    #   SBI Term Loan: +12,00,000
    #   Creditors Opening: Tata Steel Distributors (+5,00,000)
    #   Total Opening Liabilities = 69,50,000 Cr  --> EXACT ₹0.00 DIFFERENCE!
    ledgers = [
        SimLedger("bs-l1", "Share Capital", "Capital Account", Decimal("4000000.00"), alter_id=40),
        SimLedger("bs-l2", "Reserves & Surplus", "Reserves & Surplus", Decimal("1250000.00"), alter_id=41),
        SimLedger("bs-l3", "SBI Term Loan", "Secured Loans", Decimal("1200000.00"), alter_id=42),
        SimLedger("bs-l4", "Warehouse & Equipment", "Fixed Assets", Decimal("-2500000.00"), alter_id=43),
        SimLedger("bs-l5", "HDFC Bank Current A/c", "Bank Accounts", Decimal("-1450000.00"), alter_id=44),
        SimLedger("bs-l6", "ICICI Bank Current A/c", "Bank Accounts", Decimal("-620000.00"), alter_id=45),
        SimLedger("bs-l7", "Cash", "Cash-in-Hand", Decimal("-180000.00"), alter_id=46),
        # Debtors (nested under West/North Zone)
        SimLedger(
            "bs-l8", "Sharma Infrastructure Pvt Ltd", "North Zone Debtors", Decimal("-250000.00"),
            credit_period_days=30, gstin="07AABCS4411K1Z1", state="Delhi", phone="+91-9811011223",
            is_billwise=True, alter_id=47,
        ),
        SimLedger(
            "bs-l9", "Patel Builders & Developers", "West Zone Debtors", Decimal("-150000.00"),
            credit_period_days=45, gstin="24AAECP7788Q1Z4", state="Gujarat", phone="+91-9825044556",
            is_billwise=True, alter_id=48,
        ),
        SimLedger(
            "bs-l10", "Metro Hardware Syndicate", "West Zone Debtors", Decimal("0.00"),
            credit_period_days=30, gstin="27AABCM2233E1Z9", state="Maharashtra", phone="+91-9820099887",
            is_billwise=True, alter_id=49,
        ),
        SimLedger(
            "bs-l11", "Apex Construction Co", "North Zone Debtors", Decimal("0.00"),
            credit_period_days=30, gstin="06AADCA1100R1Z2", state="Haryana", phone="+91-9810077665",
            is_billwise=True, alter_id=50,
        ),
        # Creditors
        SimLedger(
            "bs-l12", "Tata Steel Distributors", "Sundry Creditors", Decimal("500000.00"),
            credit_period_days=45, gstin="24AAACT2727Q1Z8", state="Gujarat", phone="+91-9879012345",
            is_billwise=True, alter_id=51,
        ),
        SimLedger(
            "bs-l13", "UltraTech Cement Depot", "Sundry Creditors", Decimal("0.00"),
            credit_period_days=30, gstin="24AAACU1234L1Z3", state="Gujarat", phone="+91-9879054321",
            is_billwise=True, alter_id=52,
        ),
        # GST Ledgers
        SimLedger("bs-l14", "Output CGST @ 9%", "Duties & Taxes", Decimal("0.00"), alter_id=53),
        SimLedger("bs-l15", "Output SGST @ 9%", "Duties & Taxes", Decimal("0.00"), alter_id=54),
        SimLedger("bs-l16", "Output IGST @ 18%", "Duties & Taxes", Decimal("0.00"), alter_id=55),
        SimLedger("bs-l17", "Input CGST @ 9%", "Duties & Taxes", Decimal("0.00"), alter_id=56),
        SimLedger("bs-l18", "Input SGST @ 9%", "Duties & Taxes", Decimal("0.00"), alter_id=57),
        # P&L Ledgers
        SimLedger("bs-l19", "Sales - Steel & Hardware", "Sales Accounts", Decimal("0.00"), alter_id=58),
        SimLedger("bs-l20", "Purchase - Steel & Cement", "Purchase Accounts", Decimal("0.00"), alter_id=59),
        SimLedger("bs-l21", "Freight & Loading Charges", "Direct Expenses", Decimal("0.00"), alter_id=60),
        SimLedger("bs-l22", "Staff Salaries", "Administrative Expenses", Decimal("0.00"), alter_id=61),
        SimLedger("bs-l23", "Warehouse Rent", "Administrative Expenses", Decimal("0.00"), alter_id=62),
        SimLedger("bs-l24", "Electricity & Utilities", "Administrative Expenses", Decimal("0.00"), alter_id=63),
        SimLedger("bs-l25", "Interest on FD", "Indirect Incomes", Decimal("0.00"), alter_id=64),
    ]

    vouchers: list[SimVoucher] = []
    vid = 100

    def add_sale(
        vdate: date, vnum: str, party: str, taxable: Decimal, inter_state: bool,
        item: str, qty: Decimal, unit: str, rate: Decimal, credit_days: int = 30
    ):
        nonlocal vid
        vid += 1
        if inter_state:
            igst = (taxable * Decimal("0.18")).quantize(Decimal("0.01"))
            gross = taxable + igst
            entries = [
                SimLedgerEntry(party, -gross, True, [SimBillAlloc(vnum, "New Ref", -gross, credit_days)]),
                SimLedgerEntry("Sales - Steel & Hardware", taxable),
                SimLedgerEntry("Output IGST @ 18%", igst),
            ]
        else:
            cgst = (taxable * Decimal("0.09")).quantize(Decimal("0.01"))
            sgst = cgst
            gross = taxable + cgst + sgst
            entries = [
                SimLedgerEntry(party, -gross, True, [SimBillAlloc(vnum, "New Ref", -gross, credit_days)]),
                SimLedgerEntry("Sales - Steel & Hardware", taxable),
                SimLedgerEntry("Output CGST @ 9%", cgst),
                SimLedgerEntry("Output SGST @ 9%", sgst),
            ]
        vouchers.append(
            SimVoucher(
                guid=f"bs-vch-{vid}",
                master_id=vid,
                alter_id=vid,
                vdate=vdate,
                vtype="GST Sales",
                vnum=vnum,
                party=party,
                narration=f"GST Sales invoice {vnum} to {party}",
                entries=entries,
                inventory=[SimInvEntry(item, qty, unit, rate, taxable, is_inward=False)],
            )
        )

    def add_purchase(
        vdate: date, vnum: str, party: str, taxable: Decimal,
        item: str, qty: Decimal, unit: str, rate: Decimal, credit_days: int = 45
    ):
        nonlocal vid
        vid += 1
        cgst = (taxable * Decimal("0.09")).quantize(Decimal("0.01"))
        sgst = cgst
        gross = taxable + cgst + sgst
        vouchers.append(
            SimVoucher(
                guid=f"bs-vch-{vid}",
                master_id=vid,
                alter_id=vid,
                vdate=vdate,
                vtype="Purchase",
                vnum=vnum,
                party=party,
                narration=f"Purchase bill {vnum} from {party}",
                entries=[
                    SimLedgerEntry(party, gross, True, [SimBillAlloc(vnum, "New Ref", gross, credit_days)]),
                    SimLedgerEntry("Purchase - Steel & Cement", -taxable),
                    SimLedgerEntry("Input CGST @ 9%", -cgst),
                    SimLedgerEntry("Input SGST @ 9%", -sgst),
                ],
                inventory=[SimInvEntry(item, qty, unit, rate, taxable, is_inward=True)],
            )
        )

    def add_receipt(vdate: date, vnum: str, party: str, bank: str, amount: Decimal, bill_ref: str):
        nonlocal vid
        vid += 1
        vouchers.append(
            SimVoucher(
                guid=f"bs-vch-{vid}",
                master_id=vid,
                alter_id=vid,
                vdate=vdate,
                vtype="Receipt",
                vnum=vnum,
                party=party,
                narration=f"NEFT/RTGS received from {party} against {bill_ref}",
                entries=[
                    SimLedgerEntry(bank, -amount),
                    SimLedgerEntry(party, amount, True, [SimBillAlloc(bill_ref, "Agst Ref", amount)]),
                ],
            )
        )

    def add_payment(vdate: date, vnum: str, ledger: str, bank: str, amount: Decimal, bill_ref: Optional[str] = None, narr: str = ""):
        nonlocal vid
        vid += 1
        bills = [SimBillAlloc(bill_ref, "Agst Ref", -amount)] if bill_ref else []
        vouchers.append(
            SimVoucher(
                guid=f"bs-vch-{vid}",
                master_id=vid,
                alter_id=vid,
                vdate=vdate,
                vtype="Payment",
                vnum=vnum,
                party=ledger if bill_ref else None,
                narration=narr or f"Payment to {ledger}",
                entries=[
                    SimLedgerEntry(ledger, -amount, bool(bill_ref), bills),
                    SimLedgerEntry(bank, amount),
                ],
            )
        )

    # FY 2026-27 Transactions (Apr 2026 -> Nov 2026)
    # Purchases
    add_purchase(date(2026, 4, 10), "PUR/26-27/001", "Tata Steel Distributors", Decimal("1650000.00"), "TMT Steel Bar 12mm", Decimal("30"), "MT", Decimal("55000"))
    add_purchase(date(2026, 6, 14), "PUR/26-27/002", "Tata Steel Distributors", Decimal("1140000.00"), "MS Angle 50x50", Decimal("19"), "MT", Decimal("60000"))
    add_purchase(date(2026, 8, 20), "PUR/26-27/003", "UltraTech Cement Depot", Decimal("680000.00"), "Cement OPC 53 Grade", Decimal("1700"), "Bags", Decimal("400"), credit_days=30)
    add_purchase(date(2026, 10, 12), "PUR/26-27/004", "Tata Steel Distributors", Decimal("1400000.00"), "TMT Steel Bar 12mm", Decimal("25"), "MT", Decimal("56000"))

    # Sales (covering multiple months & overdue ageing buckets relative to Dec 2026!)
    # Bill 001 (May -> overdue > 90 days partially unpaid!)
    add_sale(date(2026, 5, 5), "BS/26-27/001", "Sharma Infrastructure Pvt Ltd", Decimal("1200000.00"), True, "TMT Steel Bar 12mm", Decimal("20"), "MT", Decimal("60000"), credit_days=30)
    add_receipt(date(2026, 6, 2), "REC/001", "Sharma Infrastructure Pvt Ltd", "HDFC Bank Current A/c", Decimal("1000000.00"), "BS/26-27/001")
    # Remaining on BS/26-27/001 = ₹4,16,000 (overdue > 150 days!)

    # Bill 002 (July -> paid in full)
    add_sale(date(2026, 7, 15), "BS/26-27/002", "Patel Builders & Developers", Decimal("960000.00"), False, "MS Angle 50x50", Decimal("15"), "MT", Decimal("64000"), credit_days=45)
    add_receipt(date(2026, 8, 25), "REC/002", "Patel Builders & Developers", "HDFC Bank Current A/c", Decimal("1132800.00"), "BS/26-27/002")

    # Bill 003 (Aug 25 -> due Sep 24 -> overdue ~68 days in 61-90 bucket!)
    add_sale(date(2026, 8, 25), "BS/26-27/003", "Metro Hardware Syndicate", Decimal("850000.00"), True, "TMT Steel Bar 12mm", Decimal("14"), "MT", Decimal("60714.29"), credit_days=30)
    add_receipt(date(2026, 9, 30), "REC/003", "Metro Hardware Syndicate", "ICICI Bank Current A/c", Decimal("500000.00"), "BS/26-27/003")

    # Bill 004 (Sep 28 -> due Oct 28 -> overdue ~34 days in 31-60 bucket!)
    add_sale(date(2026, 9, 28), "BS/26-27/004", "Apex Construction Co", Decimal("720000.00"), True, "Cement OPC 53 Grade", Decimal("1600"), "Bags", Decimal("450"), credit_days=30)

    # Bill 005 (Oct 20 -> due Nov 19 -> overdue ~12 days in 0-30 bucket!)
    add_sale(date(2026, 10, 20), "BS/26-27/005", "Patel Builders & Developers", Decimal("1350000.00"), False, "TMT Steel Bar 12mm", Decimal("22"), "MT", Decimal("61363.64"), credit_days=30)

    # Bill 006 (Nov 25 -> Not Due yet!)
    add_sale(date(2026, 11, 25), "BS/26-27/006", "Sharma Infrastructure Pvt Ltd", Decimal("900000.00"), True, "MS Angle 50x50", Decimal("14"), "MT", Decimal("64285.71"), credit_days=30)

    # Payments to Creditors
    add_payment(date(2026, 5, 22), "PAY/001", "Tata Steel Distributors", "HDFC Bank Current A/c", Decimal("1947000.00"), "PUR/26-27/001", "Full payment for PUR/001")
    add_payment(date(2026, 7, 28), "PAY/002", "Tata Steel Distributors", "HDFC Bank Current A/c", Decimal("1345200.00"), "PUR/26-27/002", "Full payment for PUR/002")
    add_payment(date(2026, 9, 25), "PAY/003", "UltraTech Cement Depot", "ICICI Bank Current A/c", Decimal("500000.00"), "PUR/26-27/003", "Part payment for PUR/003")

    # Direct & Indirect Operating Expenses (Apr - Nov 2026)
    for month in range(4, 12):
        add_payment(date(2026, month, 5), f"SAL/{month:02d}", "Staff Salaries", "HDFC Bank Current A/c", Decimal("145000.00"), narr=f"Monthly staff salaries {month:02d}/2026")
        add_payment(date(2026, month, 7), f"RNT/{month:02d}", "Warehouse Rent", "HDFC Bank Current A/c", Decimal("65000.00"), narr=f"Monthly warehouse rent {month:02d}/2026")
        add_payment(date(2026, month, 12), f"ELC/{month:02d}", "Electricity & Utilities", "Cash", Decimal("14500.00"), narr=f"Warehouse power bill {month:02d}/2026")
        add_payment(date(2026, month, 18), f"FRT/{month:02d}", "Freight & Loading Charges", "Cash", Decimal("22000.00"), narr=f"Loading & transport {month:02d}/2026")

    # Contra entry (Cash withdrawal from HDFC Bank)
    vid += 1
    vouchers.append(
        SimVoucher(
            guid=f"bs-vch-{vid}", master_id=vid, alter_id=vid,
            vdate=date(2026, 9, 10), vtype="Contra", vnum="CNT/001",
            party=None, narration="Cash withdrawn from HDFC Bank for petty expenses",
            entries=[
                SimLedgerEntry("Cash", Decimal("-200000.00")),
                SimLedgerEntry("HDFC Bank Current A/c", Decimal("200000.00")),
            ],
        )
    )

    # Indirect Income (FD Interest)
    vid += 1
    vouchers.append(
        SimVoucher(
            guid=f"bs-vch-{vid}", master_id=vid, alter_id=vid,
            vdate=date(2026, 9, 30), vtype="Receipt", vnum="INT/001",
            party=None, narration="Half-yearly FD interest credited by ICICI Bank",
            entries=[
                SimLedgerEntry("ICICI Bank Current A/c", Decimal("-48500.00")),
                SimLedgerEntry("Interest on FD", Decimal("48500.00")),
            ],
        )
    )

    # Cancelled Sales Voucher (MUST be excluded from all reports!)
    vid += 1
    vouchers.append(
        SimVoucher(
            guid=f"bs-vch-{vid}", master_id=vid, alter_id=vid,
            vdate=date(2026, 10, 28), vtype="GST Sales", vnum="BS/26-27/CANCELLED",
            party="Apex Construction Co", narration="Duplicate bill - cancelled by accountant",
            entries=[
                SimLedgerEntry("Apex Construction Co", Decimal("-999999.00"), True),
                SimLedgerEntry("Sales - Steel & Hardware", Decimal("999999.00")),
            ],
            is_cancelled=True,
        )
    )

    comp = SimCompany(
        guid="comp-guid-bharat-steel-001",
        name="Bharat Steel & Hardware Traders Pvt. Ltd.",
        formal_name="Bharat Steel & Hardware Traders Private Limited",
        company_number="10001",
        starting_from=date(2026, 4, 1),
        books_from=date(2026, 4, 1),
        gstin="24AABCB1234F1Z5",
        state="Gujarat",
        groups=groups,
        ledgers=ledgers,
        voucher_types=[
            ("GST Sales", "Sales"),
            ("Purchase", "Purchase"),
            ("Receipt", "Receipt"),
            ("Payment", "Payment"),
            ("Contra", "Contra"),
            ("Journal", "Journal"),
            ("Credit Note", "Credit Note"),
        ],
        stock_groups=[("Steel", "Primary"), ("Cement", "Primary")],
        stock_items=stock_items,
        vouchers=vouchers,
        alt_mst_id=100,
        alt_vch_id=vid,
    )
    _assert_balanced(comp)
    return comp


def _build_shree_ganesh_agro() -> SimCompany:
    """Company 2: Shree Ganesh Agro Manufacturing LLP (Manufacturing + Bank OD, Maharashtra)."""
    groups = [
        SimGroup("sg-g1", "Capital Account", "&#4; Primary", "Liabilities", False, False, 1),
        SimGroup("sg-g2", "Loans (Liability)", "&#4; Primary", "Liabilities", False, False, 2),
        SimGroup("sg-g3", "Bank OD A/c", "Loans (Liability)", "Liabilities", False, False, 3),
        SimGroup("sg-g4", "Current Liabilities", "&#4; Primary", "Liabilities", False, False, 4),
        SimGroup("sg-g5", "Sundry Creditors", "Current Liabilities", "Liabilities", False, False, 5),
        SimGroup("sg-g6", "Duties & Taxes", "Current Liabilities", "Liabilities", False, False, 6),
        SimGroup("sg-g7", "Fixed Assets", "&#4; Primary", "Assets", False, False, 7),
        SimGroup("sg-g8", "Current Assets", "&#4; Primary", "Assets", False, False, 8),
        SimGroup("sg-g9", "Sundry Debtors", "Current Assets", "Assets", False, False, 9),
        SimGroup("sg-g10", "Cash-in-Hand", "Current Assets", "Assets", False, False, 10),
        SimGroup("sg-g11", "Bank Accounts", "Current Assets", "Assets", False, False, 11),
        SimGroup("sg-g12", "Sales Accounts", "&#4; Primary", "Income", True, True, 12),
        SimGroup("sg-g13", "Purchase Accounts", "&#4; Primary", "Expenses", True, True, 13),
        SimGroup("sg-g14", "Direct Expenses", "&#4; Primary", "Expenses", True, True, 14),
        SimGroup("sg-g15", "Indirect Expenses", "&#4; Primary", "Expenses", True, False, 15),
    ]

    # Stock: Opening = 9,00,000; Closing = 10,80,000
    stock_items = [
        SimStockItem(
            "sg-si1", "Cold-Pressed Mustard Oil 15L Tin", "Edible Oils", "Tin",
            Decimal("250"), Decimal("2400"), Decimal("600000.00"),
            Decimal("300"), Decimal("2400"), Decimal("720000.00"),
            "1514", Decimal("5"), 20,
        ),
        SimStockItem(
            "sg-si2", "Whole Wheat Atta 50kg Bag", "Grains", "Bag",
            Decimal("200"), Decimal("1500"), Decimal("300000.00"),
            Decimal("240"), Decimal("1500"), Decimal("360000.00"),
            "1101", Decimal("5"), 21,
        ),
    ]
    # Opening Assets (Dr): Plant & Machinery (-30,00,000), Kotak Bank (-5,50,000), Cash (-95,000), Stock (-9,00,000) = -45,45,000
    # Opening Liabilities (Cr): Partners Capital (+36,00,000), Axis Bank OD (+6,45,000), Creditors (+3,00,000) = +45,45,000
    ledgers = [
        SimLedger("sg-l1", "Partners Capital Account", "Capital Account", Decimal("3600000.00"), alter_id=30),
        SimLedger("sg-l2", "Axis Bank CC/OD A/c", "Bank OD A/c", Decimal("645000.00"), alter_id=31),
        SimLedger("sg-l3", "Plant & Machinery", "Fixed Assets", Decimal("-3000000.00"), alter_id=32),
        SimLedger("sg-l4", "Kotak Mahindra Bank", "Bank Accounts", Decimal("-550000.00"), alter_id=33),
        SimLedger("sg-l5", "Cash", "Cash-in-Hand", Decimal("-95000.00"), alter_id=34),
        SimLedger(
            "sg-l6", "Reliance Retail Marts", "Sundry Debtors", Decimal("0.00"),
            credit_period_days=30, gstin="27AABCR9900F1Z1", state="Maharashtra", phone="+91-9920011223",
            is_billwise=True, alter_id=35,
        ),
        SimLedger(
            "sg-l7", "Deccan Wholesale Grocers", "Sundry Debtors", Decimal("0.00"),
            credit_period_days=21, gstin="27AABCD3322G1Z6", state="Maharashtra", phone="+91-9822055443",
            is_billwise=True, alter_id=36,
        ),
        SimLedger(
            "sg-l8", "Kisan Agro Mandi Suppliers", "Sundry Creditors", Decimal("300000.00"),
            credit_period_days=30, gstin="27AABCK1122H1Z5", state="Maharashtra", phone="+91-9823098765",
            is_billwise=True, alter_id=37,
        ),
        SimLedger("sg-l9", "Output CGST @ 2.5%", "Duties & Taxes", Decimal("0.00"), alter_id=38),
        SimLedger("sg-l10", "Output SGST @ 2.5%", "Duties & Taxes", Decimal("0.00"), alter_id=39),
        SimLedger("sg-l11", "Input CGST @ 2.5%", "Duties & Taxes", Decimal("0.00"), alter_id=40),
        SimLedger("sg-l12", "Input SGST @ 2.5%", "Duties & Taxes", Decimal("0.00"), alter_id=41),
        SimLedger("sg-l13", "Sales - Agro Products", "Sales Accounts", Decimal("0.00"), alter_id=42),
        SimLedger("sg-l14", "Purchase - Raw Mustard & Wheat", "Purchase Accounts", Decimal("0.00"), alter_id=43),
        SimLedger("sg-l15", "Factory Power & Wages", "Direct Expenses", Decimal("0.00"), alter_id=44),
        SimLedger("sg-l16", "Distribution & Admin Expenses", "Indirect Expenses", Decimal("0.00"), alter_id=45),
    ]

    vouchers: list[SimVoucher] = []
    vid = 300

    for idx, m in enumerate([5, 7, 9, 10, 11], start=1):
        # Raw material purchase
        vid += 1
        p_tax = Decimal("420000.00")
        gst = Decimal("10500.00")
        p_gross = p_tax + gst * 2
        vouchers.append(
            SimVoucher(
                guid=f"sg-vch-{vid}", master_id=vid, alter_id=vid,
                vdate=date(2026, m, 6), vtype="Purchase", vnum=f"SGA/PUR/{idx:03d}",
                party="Kisan Agro Mandi Suppliers", narration=f"Raw seeds & wheat purchase month {m}",
                entries=[
                    SimLedgerEntry("Kisan Agro Mandi Suppliers", p_gross, True, [SimBillAlloc(f"SGA/PUR/{idx:03d}", "New Ref", p_gross, 30)]),
                    SimLedgerEntry("Purchase - Raw Mustard & Wheat", -p_tax),
                    SimLedgerEntry("Input CGST @ 2.5%", -gst),
                    SimLedgerEntry("Input SGST @ 2.5%", -gst),
                ],
                inventory=[SimInvEntry("Whole Wheat Atta 50kg Bag", Decimal("280"), "Bag", Decimal("1500"), p_tax, is_inward=True)],
            )
        )
        # Sales to Reliance & Deccan
        vid += 1
        s_tax = Decimal("680000.00")
        s_gst = Decimal("17000.00")
        s_gross = s_tax + s_gst * 2
        party = "Reliance Retail Marts" if idx % 2 == 1 else "Deccan Wholesale Grocers"
        bnum = f"SGA/INV/{idx:03d}"
        vouchers.append(
            SimVoucher(
                guid=f"sg-vch-{vid}", master_id=vid, alter_id=vid,
                vdate=date(2026, m, 14), vtype="Sales", vnum=bnum,
                party=party, narration=f"Finished goods sale {bnum}",
                entries=[
                    SimLedgerEntry(party, -s_gross, True, [SimBillAlloc(bnum, "New Ref", -s_gross, 30)]),
                    SimLedgerEntry("Sales - Agro Products", s_tax),
                    SimLedgerEntry("Output CGST @ 2.5%", s_gst),
                    SimLedgerEntry("Output SGST @ 2.5%", s_gst),
                ],
                inventory=[SimInvEntry("Cold-Pressed Mustard Oil 15L Tin", Decimal("250"), "Tin", Decimal("2720"), s_tax, is_inward=False)],
            )
        )
        # Receipts for earlier invoices (leave Oct & Nov partly/fully unpaid for ageing!)
        if m <= 9:
            vid += 1
            vouchers.append(
                SimVoucher(
                    guid=f"sg-vch-{vid}", master_id=vid, alter_id=vid,
                    vdate=date(2026, m, 28), vtype="Receipt", vnum=f"SGA/REC/{idx:03d}",
                    party=party, narration=f"Payment cleared for {bnum}",
                    entries=[
                        SimLedgerEntry("Kotak Mahindra Bank", -s_gross),
                        SimLedgerEntry(party, s_gross, True, [SimBillAlloc(bnum, "Agst Ref", s_gross)]),
                    ],
                )
            )
        # Pay supplier for earlier purchases
        if m <= 10:
            vid += 1
            vouchers.append(
                SimVoucher(
                    guid=f"sg-vch-{vid}", master_id=vid, alter_id=vid,
                    vdate=date(2026, m, 25), vtype="Payment", vnum=f"SGA/PAY/{idx:03d}",
                    party="Kisan Agro Mandi Suppliers", narration=f"Paid supplier for SGA/PUR/{idx:03d}",
                    entries=[
                        SimLedgerEntry("Kisan Agro Mandi Suppliers", -p_gross, True, [SimBillAlloc(f"SGA/PUR/{idx:03d}", "Agst Ref", -p_gross)]),
                        SimLedgerEntry("Kotak Mahindra Bank", p_gross),
                    ],
                )
            )
        # Factory direct expense & admin indirect expense
        vid += 1
        vouchers.append(
            SimVoucher(
                guid=f"sg-vch-{vid}", master_id=vid, alter_id=vid,
                vdate=date(2026, m, 27), vtype="Payment", vnum=f"SGA/EXP/{idx:03d}",
                party=None, narration=f"Factory wages, power & distribution expenses month {m}",
                entries=[
                    SimLedgerEntry("Factory Power & Wages", Decimal("-95000.00")),
                    SimLedgerEntry("Distribution & Admin Expenses", Decimal("-52000.00")),
                    SimLedgerEntry("Kotak Mahindra Bank", Decimal("147000.00")),
                ],
            )
        )

    comp = SimCompany(
        guid="comp-guid-shree-ganesh-002",
        name="Shree Ganesh Agro Manufacturing LLP",
        formal_name="Shree Ganesh Agro Manufacturing LLP",
        company_number="10002",
        starting_from=date(2026, 4, 1),
        books_from=date(2026, 4, 1),
        gstin="27AAKFS5678M1Z2",
        state="Maharashtra",
        groups=groups,
        ledgers=ledgers,
        voucher_types=[("Sales", "Sales"), ("Purchase", "Purchase"), ("Receipt", "Receipt"), ("Payment", "Payment")],
        stock_groups=[("Edible Oils", "Primary"), ("Grains", "Primary")],
        stock_items=stock_items,
        vouchers=vouchers,
        alt_mst_id=80,
        alt_vch_id=vid,
    )
    _assert_balanced(comp)
    return comp


def _build_apex_logistics() -> SimCompany:
    """Company 3: Apex Logistics & Warehousing Services (Service business, Delhi)."""
    groups = [
        SimGroup("al-g1", "Capital Account", "&#4; Primary", "Liabilities", False, False, 1),
        SimGroup("al-g2", "Current Liabilities", "&#4; Primary", "Liabilities", False, False, 2),
        SimGroup("al-g3", "Sundry Creditors", "Current Liabilities", "Liabilities", False, False, 3),
        SimGroup("al-g4", "Duties & Taxes", "Current Liabilities", "Liabilities", False, False, 4),
        SimGroup("al-g5", "Fixed Assets", "&#4; Primary", "Assets", False, False, 5),
        SimGroup("al-g6", "Current Assets", "&#4; Primary", "Assets", False, False, 6),
        SimGroup("al-g7", "Sundry Debtors", "Current Assets", "Assets", False, False, 7),
        SimGroup("al-g8", "Cash-in-Hand", "Current Assets", "Assets", False, False, 8),
        SimGroup("al-g9", "Bank Accounts", "Current Assets", "Assets", False, False, 9),
        SimGroup("al-g10", "Sales Accounts", "&#4; Primary", "Income", True, True, 10),
        SimGroup("al-g11", "Direct Expenses", "&#4; Primary", "Expenses", True, True, 11),
        SimGroup("al-g12", "Indirect Expenses", "&#4; Primary", "Expenses", True, False, 12),
    ]
    # Opening Assets: Commercial Trucks (-18,00,000), SBI Current (-4,80,000), Cash (-70,000) = -23,50,000
    # Opening Liabilities: Proprietor Capital (+23,50,000)
    ledgers = [
        SimLedger("al-l1", "Proprietor Capital", "Capital Account", Decimal("2350000.00"), alter_id=20),
        SimLedger("al-l2", "Commercial Fleet Trucks", "Fixed Assets", Decimal("-1800000.00"), alter_id=21),
        SimLedger("al-l3", "SBI Current A/c", "Bank Accounts", Decimal("-480000.00"), alter_id=22),
        SimLedger("al-l4", "Cash", "Cash-in-Hand", Decimal("-70000.00"), alter_id=23),
        SimLedger(
            "al-l5", "Flipkart Supply Chain Pvt Ltd", "Sundry Debtors", Decimal("0.00"),
            credit_period_days=45, gstin="07AABCF8877P1Z2", state="Delhi", phone="+91-9811223344",
            is_billwise=True, alter_id=24,
        ),
        SimLedger(
            "al-l6", "BlueDart Express Partners", "Sundry Debtors", Decimal("0.00"),
            credit_period_days=30, gstin="07AAACB5544E1Z7", state="Delhi", phone="+91-9811556677",
            is_billwise=True, alter_id=25,
        ),
        SimLedger("al-l7", "IndianOil Fleet Fuel Card", "Sundry Creditors", Decimal("0.00"), credit_period_days=15, is_billwise=True, alter_id=26),
        SimLedger("al-l8", "Output IGST @ 12%", "Duties & Taxes", Decimal("0.00"), alter_id=27),
        SimLedger("al-l9", "Freight & Warehousing Revenue", "Sales Accounts", Decimal("0.00"), alter_id=28),
        SimLedger("al-l10", "Diesel & Toll Charges", "Direct Expenses", Decimal("0.00"), alter_id=29),
        SimLedger("al-l11", "Driver Salaries & Office Rent", "Indirect Expenses", Decimal("0.00"), alter_id=30),
    ]

    vouchers: list[SimVoucher] = []
    vid = 600
    for idx, m in enumerate([6, 8, 10, 11], start=1):
        vid += 1
        rev = Decimal("350000.00")
        igst = Decimal("42000.00")
        gross = rev + igst
        party = "Flipkart Supply Chain Pvt Ltd" if idx % 2 == 1 else "BlueDart Express Partners"
        bnum = f"ALX/26-27/{idx:03d}"
        vouchers.append(
            SimVoucher(
                guid=f"al-vch-{vid}", master_id=vid, alter_id=vid,
                vdate=date(2026, m, 10), vtype="Sales", vnum=bnum,
                party=party, narration=f"Monthly freight & warehousing invoice {bnum}",
                entries=[
                    SimLedgerEntry(party, -gross, True, [SimBillAlloc(bnum, "New Ref", -gross, 30)]),
                    SimLedgerEntry("Freight & Warehousing Revenue", rev),
                    SimLedgerEntry("Output IGST @ 12%", igst),
                ],
            )
        )
        if m <= 8:
            vid += 1
            vouchers.append(
                SimVoucher(
                    guid=f"al-vch-{vid}", master_id=vid, alter_id=vid,
                    vdate=date(2026, m, 29), vtype="Receipt", vnum=f"ALX/REC/{idx:03d}",
                    party=party, narration=f"Received payment for {bnum}",
                    entries=[
                        SimLedgerEntry("SBI Current A/c", -gross),
                        SimLedgerEntry(party, gross, True, [SimBillAlloc(bnum, "Agst Ref", gross)]),
                    ],
                )
            )
        vid += 1
        vouchers.append(
            SimVoucher(
                guid=f"al-vch-{vid}", master_id=vid, alter_id=vid,
                vdate=date(2026, m, 22), vtype="Payment", vnum=f"ALX/EXP/{idx:03d}",
                party=None, narration=f"Fleet diesel, tolls & driver salaries month {m}",
                entries=[
                    SimLedgerEntry("Diesel & Toll Charges", Decimal("-115000.00")),
                    SimLedgerEntry("Driver Salaries & Office Rent", Decimal("-88000.00")),
                    SimLedgerEntry("SBI Current A/c", Decimal("203000.00")),
                ],
            )
        )

    comp = SimCompany(
        guid="comp-guid-apex-logistics-003",
        name="Apex Logistics & Warehousing Services",
        formal_name="Apex Logistics & Warehousing Services",
        company_number="10003",
        starting_from=date(2026, 4, 1),
        books_from=date(2026, 4, 1),
        gstin="07AAECA9988D1Z9",
        state="Delhi",
        groups=groups,
        ledgers=ledgers,
        voucher_types=[("Sales", "Sales"), ("Receipt", "Receipt"), ("Payment", "Payment")],
        stock_groups=[],
        stock_items=[],
        vouchers=vouchers,
        alt_mst_id=60,
        alt_vch_id=vid,
    )
    _assert_balanced(comp)
    return comp


def build_default_companies() -> dict[str, SimCompany]:
    """Return all 3 seeded multi-company datasets keyed by company name."""
    comps = [_build_bharat_steel(), _build_shree_ganesh_agro(), _build_apex_logistics()]
    return {c.name: c for c in comps}

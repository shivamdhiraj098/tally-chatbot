"""Real TallyPrime TDL XML Request Builders & Battle-Tested XML Parsers.

Handles real-world TallyPrime XML quirks:
1. Strips invalid XML 1.0 control character references (e.g., `&#4; Primary`, `&#x04;`, `\x04`).
2. Parses Tally Dr/Cr sign conventions (negative = Dr, positive = Cr) and `ISDEEMEDPOSITIVE`.
3. Handles BOTH Accounting Vouchers (`ALLLEDGERENTRIES.LIST`) and Invoice-mode Vouchers
   (`LEDGERENTRIES.LIST` + `ALLINVENTORYENTRIES.LIST -> ACCOUNTINGALLOCATIONS.LIST`).
4. Supports incremental sync filtering via Tally's native `$AlterId` in TDL collections.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from typing import Optional
from xml.sax.saxutils import escape

from shared.formatting import parse_tally_date, to_decimal
from shared.models import (
    BillAllocationPayload,
    CompanySyncMeta,
    GroupPayload,
    LedgerPayload,
    MastersSyncRequest,
    StockGroupPayload,
    StockItemPayload,
    StockSnapshotPayload,
    VoucherInventoryEntryPayload,
    VoucherLedgerEntryPayload,
    VoucherPayload,
    VoucherTypePayload,
)

# Strip illegal XML 1.0 numeric character references & raw control chars emitted by TallyPrime
_INVALID_XML_CHAR_REF_RE = re.compile(
    r"&#(?:[0-8]|1[12]|1[4-9]|2\d|3[01]|x0?[0-8bcBC]|x1[0-9a-fA-F]);"
)
_INVALID_RAW_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_FORBIDDEN_WRITE_TAGS = {
    "IMPORTDATA",
    "TALLYMESSAGE",
    "REQUESTDATA",
}
_FORBIDDEN_WRITE_ACTIONS = {"create", "alter", "delete", "cancel", "modify", "remove"}


class ReadOnlyViolationError(RuntimeError):
    """Raised if anything ever attempts to send a non-Export / write XML request to Tally."""


def assert_readonly_tally_xml(xml_body: str) -> None:
    """Non-bypassable firewall ensuring ONLY read-only Export requests can ever leave for Tally.

    Guarantees:
    - Outgoing payload must be valid XML with `<HEADER><TALLYREQUEST>Export</TALLYREQUEST>`.
    - Zero `<IMPORTDATA>`, `<TALLYMESSAGE>`, or Create/Alter/Delete/Cancel actions permitted.
    """
    if not xml_body or not xml_body.strip():
        raise ReadOnlyViolationError("Blocked empty payload to Tally.")

    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError as exc:
        raise ReadOnlyViolationError(f"Blocked malformed XML payload to Tally: {exc}") from exc

    tally_req = (root.findtext(".//HEADER/TALLYREQUEST") or "").strip().lower()
    if tally_req != "export":
        raise ReadOnlyViolationError(
            f"Blocked non-read-only TALLYREQUEST='{tally_req}'. Only 'Export' is allowed."
        )

    for elem in root.iter():
        tag_upper = elem.tag.upper()
        if tag_upper in _FORBIDDEN_WRITE_TAGS:
            raise ReadOnlyViolationError(f"Blocked forbidden write tag <{elem.tag}> in Tally request.")
        for attr_k, attr_v in elem.attrib.items():
            if attr_k.upper() == "ACTION" and attr_v.strip().lower() in _FORBIDDEN_WRITE_ACTIONS:
                raise ReadOnlyViolationError(
                    f"Blocked forbidden write attribute ACTION='{attr_v}' on <{elem.tag}>."
                )


def sanitize_tally_xml(raw_xml: str) -> str:
    """Clean TallyPrime XML control chars (`&#4;` etc.) so ElementTree parses reliably."""
    cleaned = _INVALID_XML_CHAR_REF_RE.sub("", raw_xml)
    cleaned = _INVALID_RAW_CTRL_RE.sub("", cleaned)
    return cleaned.strip()


def _text(elem: Optional[ET.Element], tag: str) -> Optional[str]:
    if elem is None:
        return None
    child = elem.find(tag)
    if child is not None and child.text is not None:
        val = child.text.strip()
        return val if val else None
    # Also check attribute fallback (Tally puts NAME in attribute on masters)
    attr = elem.attrib.get(tag)
    if attr is not None:
        val = attr.strip()
        return val if val else None
    return None


def _bool(elem: Optional[ET.Element], tag: str, default: bool = False) -> bool:
    val = _text(elem, tag)
    if val is None:
        return default
    return val.lower() in ("yes", "true", "1")


def _int(elem: Optional[ET.Element], tag: str, default: int = 0) -> int:
    val = _text(elem, tag)
    if not val:
        return default
    try:
        return int(float(val.replace(",", "")))
    except ValueError:
        return default


def _parse_credit_days(raw: Optional[str]) -> Optional[int]:
    if not raw:
        return None
    match = re.search(r"(\d+)", raw)
    return int(match.group(1)) if match else None


# ----------------------------------------------------------------------
# 1. TDL XML Request Builders (Read-Only Exports to TallyPrime Port 9000)
# ----------------------------------------------------------------------
def build_list_companies_xml() -> str:
    """Tiny (<1KB) read-only TDL request listing currently open companies & their ALTERIDs."""
    return """<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>LoadedCompaniesSync</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="LoadedCompaniesSync" ISMODIFY="No">
            <TYPE>Company</TYPE>
            <NATIVEMETHOD>GUID</NATIVEMETHOD>
            <NATIVEMETHOD>NAME</NATIVEMETHOD>
            <NATIVEMETHOD>FORMALNAME</NATIVEMETHOD>
            <NATIVEMETHOD>COMPANYNUMBER</NATIVEMETHOD>
            <NATIVEMETHOD>STARTINGFROM</NATIVEMETHOD>
            <NATIVEMETHOD>BOOKSFROM</NATIVEMETHOD>
            <NATIVEMETHOD>BASECURRENCYNAME</NATIVEMETHOD>
            <NATIVEMETHOD>STATENAME</NATIVEMETHOD>
            <NATIVEMETHOD>ALTMSTID</NATIVEMETHOD>
            <NATIVEMETHOD>ALTVCHID</NATIVEMETHOD>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


def build_masters_xml(company_name: str, min_alter_id: int = 0) -> str:
    """Read-only TDL request exporting Groups, Ledgers, VoucherTypes, StockGroups & StockItems."""
    cname = escape(company_name)
    filter_block = ""
    filter_ref = ""
    if min_alter_id > 0:
        filter_ref = "<FILTERS>ChangedMastersFilter</FILTERS>"
        filter_block = f"""
          <SYSTEM TYPE="Formulae" NAME="ChangedMastersFilter">$$Number:$AlterId &gt; {int(min_alter_id)}</SYSTEM>"""

    return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>AllMastersSync</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        <SVCURRENTCOMPANY>{cname}</SVCURRENTCOMPANY>
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="AllMastersSync">
            <COLLECTIONS>GroupsSync, LedgersSync, VoucherTypesSync, StockGroupsSync, StockItemsSync</COLLECTIONS>
          </COLLECTION>
          <COLLECTION NAME="GroupsSync">
            <TYPE>Group</TYPE>
            {filter_ref}
            <NATIVEMETHOD>GUID, NAME, PARENT, PRIMARYGROUP, NATURE, ISREVENUE, AFFECTSGROSSPROFIT, ALTERID</NATIVEMETHOD>
          </COLLECTION>
          <COLLECTION NAME="LedgersSync">
            <TYPE>Ledger</TYPE>
            {filter_ref}
            <NATIVEMETHOD>GUID, NAME, PARENT, OPENINGBALANCE, BILLCREDITPERIOD, CREDITLIMIT, PARTYGSTIN, INCOMETAXNUMBER, LEDSTATENAME, LEDGERMOBILE, LEDGERPHONE, EMAIL, ADDRESS, ISBILLWISEON, ALTERID</NATIVEMETHOD>
          </COLLECTION>
          <COLLECTION NAME="VoucherTypesSync">
            <TYPE>VoucherType</TYPE>
            {filter_ref}
            <NATIVEMETHOD>GUID, NAME, PARENT, ALTERID</NATIVEMETHOD>
          </COLLECTION>
          <COLLECTION NAME="StockGroupsSync">
            <TYPE>StockGroup</TYPE>
            {filter_ref}
            <NATIVEMETHOD>GUID, NAME, PARENT, ALTERID</NATIVEMETHOD>
          </COLLECTION>
          <COLLECTION NAME="StockItemsSync">
            <TYPE>StockItem</TYPE>
            {filter_ref}
            <NATIVEMETHOD>GUID, NAME, PARENT, BASEUNITS, OPENINGBALANCE, OPENINGRATE, OPENINGVALUE, CLOSINGBALANCE, CLOSINGRATE, CLOSINGVALUE, HSNCODE, ALTERID</NATIVEMETHOD>
          </COLLECTION>{filter_block}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


def _tdl_date(d: date) -> str:
    """Format date as TallyPrime's universal TDL literal (e.g. '01-Apr-2026')."""
    return d.strftime("%d-%b-%Y")


def build_vouchers_xml(
    company_name: str,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    min_alter_id: int = 0,
) -> str:
    """Read-only TDL request exporting Vouchers (by explicit $Date range or ALTERID delta)."""
    cname = escape(company_name)
    date_vars = ""
    filter_names: list[str] = []
    filter_defs: list[str] = []

    if from_date is not None:
        date_vars += f"\n        <SVFROMDATE>{from_date.strftime('%Y%m%d')}</SVFROMDATE>"
    if to_date is not None:
        date_vars += f"\n        <SVTODATE>{to_date.strftime('%Y%m%d')}</SVTODATE>"

    if min_alter_id > 0:
        # Incremental delta sync: filter strictly by AlterId (fastest & never hides backdated edits!)
        filter_names.append("ChangedVouchersFilter")
        filter_defs.append(
            f'\n          <SYSTEM TYPE="Formulae" NAME="ChangedVouchersFilter">$$Number:$AlterId &gt; {int(min_alter_id)}</SYSTEM>'
        )
    else:
        # Chunked date-range export: apply universal DD-MMM-YYYY TDL $Date formulas
        if from_date is not None:
            filter_names.append("FromDateFilter")
            filter_defs.append(
                f'\n          <SYSTEM TYPE="Formulae" NAME="FromDateFilter">$Date &gt;= $$Date:"{_tdl_date(from_date)}"</SYSTEM>'
            )
        if to_date is not None:
            filter_names.append("ToDateFilter")
            filter_defs.append(
                f'\n          <SYSTEM TYPE="Formulae" NAME="ToDateFilter">$Date &lt;= $$Date:"{_tdl_date(to_date)}"</SYSTEM>'
            )

    filter_ref = f"<FILTERS>{', '.join(filter_names)}</FILTERS>" if filter_names else ""
    filter_block = "".join(filter_defs)

    return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>VouchersSync</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        <SVCURRENTCOMPANY>{cname}</SVCURRENTCOMPANY>{date_vars}
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="VouchersSync" ISMODIFY="No">
            <TYPE>Voucher</TYPE>
            {filter_ref}
            <FETCH>GUID, MASTERID, ALTERID, DATE, VOUCHERTYPENAME, VOUCHERNUMBER, REFERENCE, PARTYLEDGERNAME, NARRATION, ISCANCELLED, ISOPTIONAL, ISPOSTDATED, IRN, IRNACKNO, IRNACKDATE, EWAYBILLNO, EWAYBILLDETAILS.*, ALLLEDGERENTRIES.*, LEDGERENTRIES.*, ALLINVENTORYENTRIES.*</FETCH>
          </COLLECTION>{filter_block}
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


def build_voucher_guids_xml(
    company_name: str,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> str:
    """Ultra-lightweight TDL request returning active Voucher GUIDs & dates for deletion sync."""
    cname = escape(company_name)
    date_vars = ""
    if from_date is not None:
        date_vars += f"\n        <SVFROMDATE>{from_date.strftime('%Y%m%d')}</SVFROMDATE>"
    if to_date is not None:
        date_vars += f"\n        <SVTODATE>{to_date.strftime('%Y%m%d')}</SVTODATE>"

    return f"""<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>VoucherGuidsSync</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        <SVCURRENTCOMPANY>{cname}</SVCURRENTCOMPANY>{date_vars}
      </STATICVARIABLES>
      <TDL>
        <TDLMESSAGE>
          <COLLECTION NAME="VoucherGuidsSync" ISMODIFY="No">
            <TYPE>Voucher</TYPE>
            <NATIVEMETHOD>GUID, DATE</NATIVEMETHOD>
          </COLLECTION>
        </TDLMESSAGE>
      </TDL>
    </DESC>
  </BODY>
</ENVELOPE>"""


# ----------------------------------------------------------------------
# 2. XML Response Parsers
# ----------------------------------------------------------------------
def parse_companies_xml(raw_xml: str, source_host: str = "") -> list[CompanySyncMeta]:
    cleaned = sanitize_tally_xml(raw_xml)
    if not cleaned:
        return []
    root = ET.fromstring(cleaned)
    companies: list[CompanySyncMeta] = []

    for elem in root.iter("COMPANY"):
        name = _text(elem, "NAME")
        guid = _text(elem, "GUID")
        if not name:
            continue
        if not guid:
            guid = f"tally-company-{name.lower().replace(' ', '-')}"
        companies.append(
            CompanySyncMeta(
                guid=guid,
                name=name,
                formal_name=_text(elem, "FORMALNAME"),
                company_number=_text(elem, "COMPANYNUMBER"),
                starting_from=parse_tally_date(_text(elem, "STARTINGFROM")),
                books_from=parse_tally_date(_text(elem, "BOOKSFROM")),
                currency_symbol=_text(elem, "BASECURRENCYNAME") or "₹",
                gstin=_text(elem, "GSTREGISTRATION") or _text(elem, "GSTIN"),
                state=_text(elem, "STATENAME"),
                last_mst_alter_id=_int(elem, "ALTMSTID", 0),
                last_vch_alter_id=_int(elem, "ALTVCHID", 0),
                source_host=source_host,
            )
        )
    return companies


def parse_masters_xml(
    raw_xml: str,
    company: CompanySyncMeta,
    is_full_sync: bool = False,
) -> MastersSyncRequest:
    cleaned = sanitize_tally_xml(raw_xml)
    root = ET.fromstring(cleaned)

    groups: list[GroupPayload] = []
    ledgers: list[LedgerPayload] = []
    voucher_types: list[VoucherTypePayload] = []
    stock_groups: list[StockGroupPayload] = []
    stock_items: list[StockItemPayload] = []
    max_alter = company.last_mst_alter_id

    for elem in root.iter("GROUP"):
        name = _text(elem, "NAME")
        if not name:
            continue
        aid = _int(elem, "ALTERID", 0)
        max_alter = max(max_alter, aid)
        is_rev_raw = _text(elem, "ISREVENUE")
        aff_gp_raw = _text(elem, "AFFECTSGROSSPROFIT")
        groups.append(
            GroupPayload(
                guid=_text(elem, "GUID"),
                name=name,
                parent_name=_text(elem, "PARENT"),
                primary_group=_text(elem, "PRIMARYGROUP"),
                nature=_text(elem, "NATURE"),
                is_revenue=(is_rev_raw.lower() == "yes") if is_rev_raw else None,
                affects_gross_profit=(aff_gp_raw.lower() == "yes") if aff_gp_raw else None,
                alter_id=aid,
            )
        )

    for elem in root.iter("LEDGER"):
        name = _text(elem, "NAME")
        if not name:
            continue
        aid = _int(elem, "ALTERID", 0)
        max_alter = max(max_alter, aid)
        addr_lines = [a.text.strip() for a in elem.findall(".//ADDRESS") if a.text and a.text.strip()]
        credit_limit_raw = _text(elem, "CREDITLIMIT")
        ledgers.append(
            LedgerPayload(
                guid=_text(elem, "GUID"),
                name=name,
                parent_name=_text(elem, "PARENT"),
                opening_balance=to_decimal(_text(elem, "OPENINGBALANCE")),
                credit_period_days=_parse_credit_days(_text(elem, "BILLCREDITPERIOD")),
                credit_limit=to_decimal(credit_limit_raw) if credit_limit_raw else None,
                gstin=_text(elem, "PARTYGSTIN") or _text(elem, "GSTIN"),
                pan=_text(elem, "INCOMETAXNUMBER"),
                state=_text(elem, "LEDSTATENAME") or _text(elem, "PRIORSTATENAME"),
                phone=_text(elem, "LEDGERMOBILE") or _text(elem, "LEDGERPHONE"),
                email=_text(elem, "EMAIL"),
                address=", ".join(addr_lines) if addr_lines else None,
                is_billwise_on=_bool(elem, "ISBILLWISEON", False),
                alter_id=aid,
            )
        )

    for elem in root.iter("VOUCHERTYPE"):
        name = _text(elem, "NAME")
        if not name:
            continue
        aid = _int(elem, "ALTERID", 0)
        max_alter = max(max_alter, aid)
        voucher_types.append(
            VoucherTypePayload(
                guid=_text(elem, "GUID"),
                name=name,
                parent_name=_text(elem, "PARENT"),
                alter_id=aid,
            )
        )

    for elem in root.iter("STOCKGROUP"):
        name = _text(elem, "NAME")
        if not name:
            continue
        aid = _int(elem, "ALTERID", 0)
        max_alter = max(max_alter, aid)
        stock_groups.append(
            StockGroupPayload(
                guid=_text(elem, "GUID"),
                name=name,
                parent_name=_text(elem, "PARENT"),
                alter_id=aid,
            )
        )

    total_open_stock = Decimal("0.00")
    total_close_stock = Decimal("0.00")
    for elem in root.iter("STOCKITEM"):
        name = _text(elem, "NAME")
        if not name:
            continue
        aid = _int(elem, "ALTERID", 0)
        max_alter = max(max_alter, aid)
        open_val = abs(to_decimal(_text(elem, "OPENINGVALUE")))
        close_val = abs(to_decimal(_text(elem, "CLOSINGVALUE")))
        total_open_stock += open_val
        total_close_stock += close_val
        gst_raw = _text(elem, "GSTRATE")
        stock_items.append(
            StockItemPayload(
                guid=_text(elem, "GUID"),
                name=name,
                parent_name=_text(elem, "PARENT"),
                base_unit=_text(elem, "BASEUNITS"),
                opening_qty=abs(to_decimal(_text(elem, "OPENINGBALANCE"))),
                opening_rate=abs(to_decimal(_text(elem, "OPENINGRATE"))),
                opening_value=open_val,
                closing_qty=abs(to_decimal(_text(elem, "CLOSINGBALANCE"))),
                closing_rate=abs(to_decimal(_text(elem, "CLOSINGRATE"))),
                closing_value=close_val,
                hsn_code=_text(elem, "HSNCODE"),
                gst_rate=to_decimal(gst_raw) if gst_raw else None,
                alter_id=aid,
            )
        )

    stock_snapshot = None
    if is_full_sync and (total_open_stock > 0 or total_close_stock > 0):
        stock_snapshot = StockSnapshotPayload(
            as_of_date=date.today(),
            opening_stock_value=total_open_stock,
            closing_stock_value=total_close_stock,
        )

    return MastersSyncRequest(
        company=company,
        groups=groups,
        ledgers=ledgers,
        voucher_types=voucher_types,
        stock_groups=stock_groups,
        stock_items=stock_items,
        stock_snapshot=stock_snapshot,
        max_mst_alter_id=max_alter,
        is_full_sync=is_full_sync,
    )


def _extract_bills(entry_elem: ET.Element) -> list[BillAllocationPayload]:
    bills: list[BillAllocationPayload] = []
    for ba in entry_elem.findall("BILLALLOCATIONS.LIST"):
        bname = _text(ba, "NAME")
        if not bname:
            continue
        btype = _text(ba, "BILLTYPE") or "New Ref"
        amt = to_decimal(_text(ba, "AMOUNT"))
        credit_days = _parse_credit_days(_text(ba, "BILLCREDITPERIOD"))
        due = parse_tally_date(_text(ba, "DUEDATE"))
        bills.append(
            BillAllocationPayload(
                bill_name=bname,
                bill_type=btype,
                amount=amt,
                credit_period_days=credit_days,
                due_date=due,
            )
        )
    return bills


def _parse_ledger_entry_elem(elem: ET.Element) -> Optional[VoucherLedgerEntryPayload]:
    lname = _text(elem, "LEDGERNAME")
    if not lname:
        return None
    amt = to_decimal(_text(elem, "AMOUNT"))
    is_party = _bool(elem, "ISPARTYLEDGER", False)
    cc_elem = elem.find("CATEGORYALLOCATIONS.LIST/COSTCENTREALLOCATIONS.LIST/NAME")
    cost_centre = cc_elem.text.strip() if cc_elem is not None and cc_elem.text else None
    bills = _extract_bills(elem)
    return VoucherLedgerEntryPayload(
        ledger_name=lname,
        amount=amt,
        is_party_ledger=is_party,
        cost_centre=cost_centre,
        bill_allocations=bills,
    )


def parse_vouchers_xml(raw_xml: str) -> list[VoucherPayload]:
    cleaned = sanitize_tally_xml(raw_xml)
    if not cleaned:
        return []
    root = ET.fromstring(cleaned)
    vouchers: list[VoucherPayload] = []

    for elem in root.iter("VOUCHER"):
        vdate = parse_tally_date(_text(elem, "DATE"))
        vtype = _text(elem, "VOUCHERTYPENAME") or elem.attrib.get("VCHTYPE")
        if not vdate or not vtype:
            continue

        guid = _text(elem, "GUID") or _text(elem, "REMOTEID")
        master_id = _int(elem, "MASTERID", 0) or None
        if not guid:
            vnum = _text(elem, "VOUCHERNUMBER") or str(master_id or "")
            guid = f"vch-{vdate.isoformat()}-{vtype}-{vnum}"

        alter_id = _int(elem, "ALTERID", 0)
        is_cancelled = _bool(elem, "ISCANCELLED", False)
        is_optional = _bool(elem, "ISOPTIONAL", False)
        is_postdated = _bool(elem, "ISPOSTDATED", False)

        # GST e-Invoice (IRN / Ack No) & e-Way Bill markers populated by TallyPrime when invoice is finalized
        irn = _text(elem, "IRN")
        irn_ack_no = _text(elem, "IRNACKNO")
        irn_ack_date = parse_tally_date(_text(elem, "IRNACKDATE"))
        eway_bill_no = _text(elem, "EWAYBILLNO") or _text(elem, "EWAYBILLNUMBER")
        if not eway_bill_no:
            for ewb_el in elem.findall("EWAYBILLDETAILS.LIST"):
                eway_bill_no = (
                    _text(ewb_el, "BILLNUMBER")
                    or _text(ewb_el, "EWAYBILLNO")
                    or _text(ewb_el, "EWAYBILLNUMBER")
                )
                if eway_bill_no:
                    break

        # Inventory elements: ALWAYS prefer ALLINVENTORYENTRIES.LIST if present so we NEVER
        # double-count when Tally exports both ALLINVENTORYENTRIES.LIST and INVENTORYENTRIES.LIST!
        all_inv_elems = elem.findall("ALLINVENTORYENTRIES.LIST")
        if all_inv_elems:
            inv_elems_with_tag = [("ALLINVENTORYENTRIES.LIST", el) for el in all_inv_elems]
        else:
            inv_elems_with_tag = []
            for inv_tag in ("INVENTORYENTRIES.LIST", "INVENTORYENTRIESIN.LIST", "INVENTORYENTRIESOUT.LIST"):
                for inv_el in elem.findall(inv_tag):
                    inv_elems_with_tag.append((inv_tag, inv_el))

        # Ledger entries: Prefer ALLLEDGERENTRIES.LIST if present; else combine
        # LEDGERENTRIES.LIST + deduplicated inventory ACCOUNTINGALLOCATIONS.LIST (Invoice Mode)
        ledger_entries: list[VoucherLedgerEntryPayload] = []
        all_le_elems = elem.findall("ALLLEDGERENTRIES.LIST")
        if all_le_elems:
            for le_el in all_le_elems:
                parsed = _parse_ledger_entry_elem(le_el)
                if parsed:
                    ledger_entries.append(parsed)
        else:
            for le_el in elem.findall("LEDGERENTRIES.LIST"):
                parsed = _parse_ledger_entry_elem(le_el)
                if parsed:
                    ledger_entries.append(parsed)
            # In Invoice-mode XML, Sales/Purchase ledgers live inside inventory accounting allocations
            for _inv_tag, inv_el in inv_elems_with_tag:
                for acc_el in inv_el.findall("ACCOUNTINGALLOCATIONS.LIST"):
                    parsed = _parse_ledger_entry_elem(acc_el)
                    if parsed:
                        ledger_entries.append(parsed)

        # Inventory entries (deduplicated — never parses both ALLINVENTORYENTRIES & INVENTORYENTRIES)
        inventory_entries: list[VoucherInventoryEntryPayload] = []
        for inv_tag, inv_el in inv_elems_with_tag:
            item_name = _text(inv_el, "STOCKITEMNAME")
            if not item_name:
                continue
            qty_text = _text(inv_el, "BILLEDQTY") or _text(inv_el, "ACTUALQTY") or "0"
            qty = abs(to_decimal(qty_text))
            # Extract unit suffix if present (e.g. "25 Nos" -> "Nos")
            unit_match = re.search(r"[A-Za-z][A-Za-z0-9./-]*$", qty_text.strip())
            unit = unit_match.group(0) if unit_match else None

            is_inward = _bool(inv_el, "ISDEEMEDPOSITIVE", False)
            if inv_tag == "INVENTORYENTRIESIN.LIST":
                is_inward = True
            elif inv_tag == "INVENTORYENTRIESOUT.LIST":
                is_inward = False

            batch_el = inv_el.find("BATCHALLOCATIONS.LIST")
            godown = _text(batch_el, "GODOWNNAME") or _text(inv_el, "GODOWNNAME")
            batch_name = _text(batch_el, "BATCHNAME")

            inventory_entries.append(
                VoucherInventoryEntryPayload(
                    stock_item_name=item_name,
                    godown_name=godown,
                    batch_name=batch_name,
                    is_inward=is_inward,
                    quantity=qty,
                    unit=unit,
                    rate=abs(to_decimal(_text(inv_el, "RATE"))),
                    amount=abs(to_decimal(_text(inv_el, "AMOUNT"))),
                    discount_pct=abs(to_decimal(_text(inv_el, "DISCOUNT"))),
                )
            )

        vouchers.append(
            VoucherPayload(
                guid=guid,
                master_id=master_id,
                alter_id=alter_id,
                voucher_date=vdate,
                voucher_type=vtype,
                voucher_number=_text(elem, "VOUCHERNUMBER"),
                reference=_text(elem, "REFERENCE"),
                party_ledger_name=_text(elem, "PARTYLEDGERNAME"),
                narration=_text(elem, "NARRATION"),
                is_cancelled=is_cancelled,
                is_optional=is_optional,
                is_postdated=is_postdated,
                irn=irn,
                irn_ack_no=irn_ack_no,
                irn_ack_date=irn_ack_date,
                eway_bill_no=eway_bill_no,
                ledger_entries=ledger_entries,
                inventory_entries=inventory_entries,
            )
        )

    return vouchers


def parse_voucher_guids_xml(raw_xml: str) -> list[str]:
    return list(parse_voucher_guids_with_dates_xml(raw_xml).keys())


def parse_voucher_guids_with_dates_xml(raw_xml: str) -> dict[str, Optional[date]]:
    """Parse active Voucher GUIDs and their voucher dates (for fast targeted self-healing)."""
    cleaned = sanitize_tally_xml(raw_xml)
    if not cleaned:
        return {}
    root = ET.fromstring(cleaned)
    result: dict[str, Optional[date]] = {}
    for elem in root.iter("VOUCHER"):
        g = _text(elem, "GUID") or _text(elem, "REMOTEID")
        if g:
            result[g] = parse_tally_date(_text(elem, "DATE"))
    return result

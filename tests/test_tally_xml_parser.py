"""Unit tests for TallyPrime XML sanitizer and parser (including real-world Tally quirks)."""

from decimal import Decimal
from datetime import date

from sync_agent.tally_xml import (
    parse_companies_xml,
    parse_masters_xml,
    parse_voucher_guids_xml,
    parse_vouchers_xml,
    sanitize_tally_xml,
)


def test_sanitize_removes_tally_primary_control_char():
    raw = "<ENVELOPE><GROUP><NAME>Assets</NAME><PARENT>&#4; Primary</PARENT></GROUP></ENVELOPE>"
    cleaned = sanitize_tally_xml(raw)
    assert "&#4;" not in cleaned
    assert "<PARENT> Primary</PARENT>" in cleaned


def test_parse_companies_xml():
    raw = """<ENVELOPE><BODY><DATA><COLLECTION>
      <COMPANY NAME="Demo Trading Co">
        <GUID>guid-123</GUID>
        <NAME>Demo Trading Co</NAME>
        <STARTINGFROM>20260401</STARTINGFROM>
        <BOOKSFROM>20260401</BOOKSFROM>
        <ALTMSTID>45</ALTMSTID>
        <ALTVCHID>999</ALTVCHID>
      </COMPANY>
    </COLLECTION></DATA></BODY></ENVELOPE>"""
    companies = parse_companies_xml(raw, source_host="http://192.168.1.10:9000")
    assert len(companies) == 1
    c = companies[0]
    assert c.guid == "guid-123"
    assert c.name == "Demo Trading Co"
    assert c.books_from == date(2026, 4, 1)
    assert c.last_mst_alter_id == 45
    assert c.last_vch_alter_id == 999


def test_parse_invoice_mode_voucher_with_accounting_allocations():
    """Real TallyPrime Invoice-mode XML splits entries into LEDGERENTRIES.LIST + INVENTORY ACCOUNTINGALLOCATIONS."""
    raw = """<ENVELOPE><BODY><DATA><COLLECTION>
      <VOUCHER VCHTYPE="Sales">
        <GUID>inv-guid-001</GUID>
        <MASTERID>101</MASTERID>
        <ALTERID>250</ALTERID>
        <DATE>20261115</DATE>
        <VOUCHERTYPENAME>Sales</VOUCHERTYPENAME>
        <VOUCHERNUMBER>INV/001</VOUCHERNUMBER>
        <PARTYLEDGERNAME>Sharma Traders</PARTYLEDGERNAME>
        <NARRATION>Invoice mode test &#4; note</NARRATION>
        <LEDGERENTRIES.LIST>
          <LEDGERNAME>Sharma Traders</LEDGERNAME>
          <ISPARTYLEDGER>Yes</ISPARTYLEDGER>
          <AMOUNT>-11800.00</AMOUNT>
          <BILLALLOCATIONS.LIST>
            <NAME>INV/001</NAME>
            <BILLTYPE>New Ref</BILLTYPE>
            <AMOUNT>-11800.00</AMOUNT>
            <BILLCREDITPERIOD>30 Days</BILLCREDITPERIOD>
          </BILLALLOCATIONS.LIST>
        </LEDGERENTRIES.LIST>
        <LEDGERENTRIES.LIST>
          <LEDGERNAME>Output IGST @ 18%</LEDGERNAME>
          <AMOUNT>1800.00</AMOUNT>
        </LEDGERENTRIES.LIST>
        <ALLINVENTORYENTRIES.LIST>
          <STOCKITEMNAME>Steel Bar</STOCKITEMNAME>
          <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
          <RATE>1000.00/Nos</RATE>
          <AMOUNT>10000.00</AMOUNT>
          <BILLEDQTY>10 Nos</BILLEDQTY>
          <ACCOUNTINGALLOCATIONS.LIST>
            <LEDGERNAME>Sales Account</LEDGERNAME>
            <AMOUNT>10000.00</AMOUNT>
          </ACCOUNTINGALLOCATIONS.LIST>
        </ALLINVENTORYENTRIES.LIST>
      </VOUCHER>
    </COLLECTION></DATA></BODY></ENVELOPE>"""
    vouchers = parse_vouchers_xml(raw)
    assert len(vouchers) == 1
    v = vouchers[0]
    assert v.guid == "inv-guid-001"
    assert v.alter_id == 250
    assert len(v.ledger_entries) == 3
    # Verify double-entry sum == 0
    assert sum(e.amount for e in v.ledger_entries) == Decimal("0.00")
    assert v.ledger_entries[0].bill_allocations[0].credit_period_days == 30
    assert len(v.inventory_entries) == 1
    assert v.inventory_entries[0].quantity == Decimal("10")
    assert v.inventory_entries[0].unit == "Nos"


def test_parse_voucher_guids():
    raw = "<ENVELOPE><VOUCHER><GUID>g1</GUID></VOUCHER><VOUCHER><GUID>g2</GUID></VOUCHER></ENVELOPE>"
    assert parse_voucher_guids_xml(raw) == ["g1", "g2"]

"""Realistic TallyPrime HTTP XML Server Simulator (runs on port 9000).

Speaks the EXACT TallyPrime XML protocol expected by `sync_agent`:
- POST /  -> Parses incoming Tally TDL XML export requests (LoadedCompaniesSync, AllMastersSync,
             VouchersSync with date range & ALTERID filter, VoucherGuidsSync) and returns genuine
             TallyPrime XML responses (including `&#4; Primary` tags!).
- POST /sim/add-evening-vouchers -> Simulates an employee entering evening transactions!
- POST /sim/delete-last-voucher  -> Simulates deleting a voucher in Tally!
- POST /sim/toggle-online        -> Simulates shutting down TallyPrime at evening / turning it on!
- GET  /sim/status               -> Inspect simulator state.
"""

from __future__ import annotations

import argparse
import re
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from typing import Optional
from xml.sax.saxutils import escape

import uvicorn
from fastapi import FastAPI, Request, Response

from shared.formatting import parse_tally_date
from tally_simulator.seed_data import (
    SimBillAlloc,
    SimCompany,
    SimInvEntry,
    SimLedgerEntry,
    SimVoucher,
    build_default_companies,
)


class TallySimulatorState:
    def __init__(self) -> None:
        self.online: bool = True
        self.companies: dict[str, SimCompany] = build_default_companies()
        self.evening_batch_count: int = 0

    def get_company(self, name: Optional[str]) -> Optional[SimCompany]:
        if not name:
            return next(iter(self.companies.values()), None)
        for k, v in self.companies.items():
            if k.lower() == name.strip().lower():
                return v
        return None

    def add_evening_vouchers(self) -> dict:
        """Simulate an employee adding evening vouchers before shutting Tally down."""
        self.evening_batch_count += 1
        b = self.evening_batch_count
        comp = self.companies["Bharat Steel & Hardware Traders Pvt. Ltd."]
        comp.alt_vch_id += 1
        vid1 = comp.alt_vch_id
        inv_num = f"BS/26-27/EVE-{b:02d}"
        v1 = SimVoucher(
            guid=f"bs-vch-eve-{vid1}",
            master_id=vid1,
            alter_id=vid1,
            vdate=date.today(),
            vtype="GST Sales",
            vnum=inv_num,
            party="Metro Hardware Syndicate",
            narration=f"Evening dispatch GST sales invoice {inv_num}",
            entries=[
                SimLedgerEntry(
                    "Metro Hardware Syndicate",
                    Decimal("-295000.00"),
                    True,
                    [SimBillAlloc(inv_num, "New Ref", Decimal("-295000.00"), 30)],
                ),
                SimLedgerEntry("Sales - Steel & Hardware", Decimal("250000.00")),
                SimLedgerEntry("Output IGST @ 18%", Decimal("45000.00")),
            ],
            inventory=[
                SimInvEntry(
                    "TMT Steel Bar 12mm",
                    Decimal("4"),
                    "MT",
                    Decimal("62500.00"),
                    Decimal("250000.00"),
                    is_inward=False,
                )
            ],
        )
        comp.vouchers.append(v1)

        comp.alt_vch_id += 1
        vid2 = comp.alt_vch_id
        v2 = SimVoucher(
            guid=f"bs-vch-eve-{vid2}",
            master_id=vid2,
            alter_id=vid2,
            vdate=date.today(),
            vtype="Receipt",
            vnum=f"REC/EVE-{b:02d}",
            party="Sharma Infrastructure Pvt Ltd",
            narration="Evening RTGS collection received before office closing",
            entries=[
                SimLedgerEntry("HDFC Bank Current A/c", Decimal("-150000.00")),
                SimLedgerEntry(
                    "Sharma Infrastructure Pvt Ltd",
                    Decimal("150000.00"),
                    True,
                    [SimBillAlloc("BS/26-27/001", "Agst Ref", Decimal("150000.00"))],
                ),
            ],
        )
        comp.vouchers.append(v2)
        return {
            "status": "added",
            "company": comp.name,
            "new_alt_vch_id": comp.alt_vch_id,
            "vouchers_added": [v1.vnum, v2.vnum],
        }

    def delete_last_voucher(self, company_name: Optional[str] = None) -> dict:
        comp = self.get_company(company_name) or self.companies["Bharat Steel & Hardware Traders Pvt. Ltd."]
        if not comp.vouchers:
            return {"status": "empty"}
        removed = comp.vouchers.pop()
        return {"status": "deleted", "company": comp.name, "deleted_guid": removed.guid, "vnum": removed.vnum}


def _render_companies_xml(state: TallySimulatorState) -> str:
    blocks = []
    for c in state.companies.values():
        blocks.append(
            f"""      <COMPANY NAME="{escape(c.name)}">
        <GUID>{escape(c.guid)}</GUID>
        <NAME>{escape(c.name)}</NAME>
        <FORMALNAME>{escape(c.formal_name)}</FORMALNAME>
        <COMPANYNUMBER>{escape(c.company_number)}</COMPANYNUMBER>
        <STARTINGFROM>{c.starting_from.strftime('%Y%m%d')}</STARTINGFROM>
        <BOOKSFROM>{c.books_from.strftime('%Y%m%d')}</BOOKSFROM>
        <BASECURRENCYNAME>₹</BASECURRENCYNAME>
        <GSTREGISTRATION>{escape(c.gstin)}</GSTREGISTRATION>
        <STATENAME>{escape(c.state)}</STATENAME>
        <ALTMSTID>{c.alt_mst_id}</ALTMSTID>
        <ALTVCHID>{c.alt_vch_id}</ALTVCHID>
      </COMPANY>"""
        )
    return (
        "<ENVELOPE><BODY><DATA><COLLECTION>\n"
        + "\n".join(blocks)
        + "\n</COLLECTION></DATA></BODY></ENVELOPE>"
    )


def _render_masters_xml(comp: SimCompany, min_alter_id: int = 0) -> str:
    parts: list[str] = []
    for g in comp.groups:
        if g.alter_id <= min_alter_id:
            continue
        # Keep `&#4; Primary` unescaped if explicitly present to test real Tally sanitizer!
        parent_xml = g.parent if g.parent.startswith("&#4;") else escape(g.parent)
        parts.append(
            f"""    <GROUP NAME="{escape(g.name)}">
      <GUID>{escape(g.guid)}</GUID>
      <NAME>{escape(g.name)}</NAME>
      <PARENT>{parent_xml}</PARENT>
      <NATURE>{escape(g.nature)}</NATURE>
      <ISREVENUE>{'Yes' if g.is_revenue else 'No'}</ISREVENUE>
      <AFFECTSGROSSPROFIT>{'Yes' if g.affects_gross_profit else 'No'}</AFFECTSGROSSPROFIT>
      <ALTERID>{g.alter_id}</ALTERID>
    </GROUP>"""
        )

    for l in comp.ledgers:
        if l.alter_id <= min_alter_id:
            continue
        parts.append(
            f"""    <LEDGER NAME="{escape(l.name)}">
      <GUID>{escape(l.guid)}</GUID>
      <NAME>{escape(l.name)}</NAME>
      <PARENT>{escape(l.parent)}</PARENT>
      <OPENINGBALANCE>{l.opening_balance:.2f}</OPENINGBALANCE>
      <BILLCREDITPERIOD>{f'{l.credit_period_days} Days' if l.credit_period_days else ''}</BILLCREDITPERIOD>
      <PARTYGSTIN>{escape(l.gstin or '')}</PARTYGSTIN>
      <LEDSTATENAME>{escape(l.state or '')}</LEDSTATENAME>
      <LEDGERMOBILE>{escape(l.phone or '')}</LEDGERMOBILE>
      <ISBILLWISEON>{'Yes' if l.is_billwise else 'No'}</ISBILLWISEON>
      <ALTERID>{l.alter_id}</ALTERID>
    </LEDGER>"""
        )

    for idx, (vt_name, vt_parent) in enumerate(comp.voucher_types, start=1):
        if idx <= min_alter_id:
            continue
        parts.append(
            f"""    <VOUCHERTYPE NAME="{escape(vt_name)}">
      <NAME>{escape(vt_name)}</NAME>
      <PARENT>{escape(vt_parent)}</PARENT>
      <ALTERID>{idx}</ALTERID>
    </VOUCHERTYPE>"""
        )

    for idx, (sg_name, sg_parent) in enumerate(comp.stock_groups, start=1):
        if idx <= min_alter_id:
            continue
        parts.append(
            f"""    <STOCKGROUP NAME="{escape(sg_name)}">
      <NAME>{escape(sg_name)}</NAME>
      <PARENT>{escape(sg_parent)}</PARENT>
      <ALTERID>{idx}</ALTERID>
    </STOCKGROUP>"""
        )

    for si in comp.stock_items:
        if si.alter_id <= min_alter_id:
            continue
        parts.append(
            f"""    <STOCKITEM NAME="{escape(si.name)}">
      <GUID>{escape(si.guid)}</GUID>
      <NAME>{escape(si.name)}</NAME>
      <PARENT>{escape(si.parent)}</PARENT>
      <BASEUNITS>{escape(si.unit)}</BASEUNITS>
      <OPENINGBALANCE>{si.opening_qty} {escape(si.unit)}</OPENINGBALANCE>
      <OPENINGRATE>{si.opening_rate:.2f}/{escape(si.unit)}</OPENINGRATE>
      <OPENINGVALUE>-{si.opening_value:.2f}</OPENINGVALUE>
      <CLOSINGBALANCE>{si.closing_qty} {escape(si.unit)}</CLOSINGBALANCE>
      <CLOSINGRATE>{si.closing_rate:.2f}/{escape(si.unit)}</CLOSINGRATE>
      <CLOSINGVALUE>-{si.closing_value:.2f}</CLOSINGVALUE>
      <HSNCODE>{escape(si.hsn)}</HSNCODE>
      <GSTRATE>{si.gst_rate}</GSTRATE>
      <ALTERID>{si.alter_id}</ALTERID>
    </STOCKITEM>"""
        )

    return "<ENVELOPE><BODY><DATA><COLLECTION>\n" + "\n".join(parts) + "\n</COLLECTION></DATA></BODY></ENVELOPE>"


def _render_vouchers_xml(
    comp: SimCompany,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    min_alter_id: int = 0,
    guids_only: bool = False,
) -> str:
    parts: list[str] = []
    for v in comp.vouchers:
        if from_date and v.vdate < from_date:
            continue
        if to_date and v.vdate > to_date:
            continue
        if min_alter_id > 0 and v.alter_id <= min_alter_id:
            continue

        if guids_only:
            parts.append(
                f"    <VOUCHER><GUID>{escape(v.guid)}</GUID><DATE>{v.vdate.strftime('%Y%m%d')}</DATE></VOUCHER>"
            )
            continue

        le_xml = []
        for e in v.entries:
            bills_xml = []
            for b in e.bills:
                cp = f"<BILLCREDITPERIOD>{b.credit_days} Days</BILLCREDITPERIOD>" if b.credit_days else ""
                bills_xml.append(
                    f"""        <BILLALLOCATIONS.LIST>
          <NAME>{escape(b.name)}</NAME>
          <BILLTYPE>{escape(b.bill_type)}</BILLTYPE>
          <AMOUNT>{b.amount:.2f}</AMOUNT>
          {cp}
        </BILLALLOCATIONS.LIST>"""
                )
            le_xml.append(
                f"""      <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>{escape(e.ledger_name)}</LEDGERNAME>
        <ISDEEMEDPOSITIVE>{'Yes' if e.amount < 0 else 'No'}</ISDEEMEDPOSITIVE>
        <ISPARTYLEDGER>{'Yes' if e.is_party else 'No'}</ISPARTYLEDGER>
        <AMOUNT>{e.amount:.2f}</AMOUNT>
        {''.join(bills_xml)}
      </ALLLEDGERENTRIES.LIST>"""
            )

        inv_xml = []
        for inv in v.inventory:
            inv_xml.append(
                f"""      <ALLINVENTORYENTRIES.LIST>
        <STOCKITEMNAME>{escape(inv.item_name)}</STOCKITEMNAME>
        <ISDEEMEDPOSITIVE>{'Yes' if inv.is_inward else 'No'}</ISDEEMEDPOSITIVE>
        <RATE>{inv.rate:.2f}/{escape(inv.unit)}</RATE>
        <AMOUNT>{(-inv.amount if inv.is_inward else inv.amount):.2f}</AMOUNT>
        <ACTUALQTY>{inv.qty} {escape(inv.unit)}</ACTUALQTY>
        <BILLEDQTY>{inv.qty} {escape(inv.unit)}</BILLEDQTY>
        <BATCHALLOCATIONS.LIST>
          <GODOWNNAME>{escape(inv.godown)}</GODOWNNAME>
        </BATCHALLOCATIONS.LIST>
      </ALLINVENTORYENTRIES.LIST>"""
            )

        parts.append(
            f"""    <VOUCHER VCHTYPE="{escape(v.vtype)}">
      <GUID>{escape(v.guid)}</GUID>
      <MASTERID>{v.master_id}</MASTERID>
      <ALTERID>{v.alter_id}</ALTERID>
      <DATE>{v.vdate.strftime('%Y%m%d')}</DATE>
      <VOUCHERTYPENAME>{escape(v.vtype)}</VOUCHERTYPENAME>
      <VOUCHERNUMBER>{escape(v.vnum)}</VOUCHERNUMBER>
      <PARTYLEDGERNAME>{escape(v.party or '')}</PARTYLEDGERNAME>
      <NARRATION>{escape(v.narration)}</NARRATION>
      <ISCANCELLED>{'Yes' if v.is_cancelled else 'No'}</ISCANCELLED>
      <ISOPTIONAL>{'Yes' if v.is_optional else 'No'}</ISOPTIONAL>
      <ISPOSTDATED>No</ISPOSTDATED>
      {''.join(le_xml)}
      {''.join(inv_xml)}
    </VOUCHER>"""
        )

    return "<ENVELOPE><BODY><DATA><COLLECTION>\n" + "\n".join(parts) + "\n</COLLECTION></DATA></BODY></ENVELOPE>"


def create_simulator_app(state: Optional[TallySimulatorState] = None) -> FastAPI:
    sim_state = state or TallySimulatorState()
    app = FastAPI(title="TallyPrime XML Simulator", version="1.0.0")
    app.state.sim = sim_state

    @app.post("/")
    async def handle_tally_xml(request: Request) -> Response:
        if not sim_state.online:
            return Response(content="TallyPrime is shut down", status_code=503)

        body = (await request.body()).decode("utf-8", errors="ignore")
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return Response(content="<ENVELOPE><ERROR>Invalid XML</ERROR></ENVELOPE>", status_code=400)

        req_id = (root.findtext(".//HEADER/ID") or "").strip()
        company_name = (root.findtext(".//STATICVARIABLES/SVCURRENTCOMPANY") or "").strip()
        from_dt = parse_tally_date(root.findtext(".//STATICVARIABLES/SVFROMDATE"))
        to_dt = parse_tally_date(root.findtext(".//STATICVARIABLES/SVTODATE"))

        # Parse ALTERID filter from TDL formula (matches both '>' and XML-escaped '&gt;')
        min_alter_id = 0
        for sys_el in root.iter("SYSTEM"):
            txt = sys_el.text or ""
            m = re.search(r"AlterId\s*>\s*(\d+)", txt, re.IGNORECASE)
            if m:
                min_alter_id = int(m.group(1))
                break

        if req_id == "LoadedCompaniesSync":
            xml_out = _render_companies_xml(sim_state)
        elif req_id == "AllMastersSync":
            comp = sim_state.get_company(company_name)
            if not comp:
                return Response(content="<ENVELOPE><ERROR>Company not loaded</ERROR></ENVELOPE>", status_code=404)
            xml_out = _render_masters_xml(comp, min_alter_id=min_alter_id)
        elif req_id == "VouchersSync":
            comp = sim_state.get_company(company_name)
            if not comp:
                return Response(content="<ENVELOPE><ERROR>Company not loaded</ERROR></ENVELOPE>", status_code=404)
            xml_out = _render_vouchers_xml(comp, from_date=from_dt, to_date=to_dt, min_alter_id=min_alter_id)
        elif req_id == "VoucherGuidsSync":
            comp = sim_state.get_company(company_name)
            if not comp:
                return Response(content="<ENVELOPE><ERROR>Company not loaded</ERROR></ENVELOPE>", status_code=404)
            xml_out = _render_vouchers_xml(comp, from_date=from_dt, to_date=to_dt, guids_only=True)
        else:
            xml_out = _render_companies_xml(sim_state)

        return Response(content=xml_out, media_type="application/xml")

    @app.get("/sim/status")
    def sim_status():
        return {
            "tally_online": sim_state.online,
            "companies": [
                {
                    "name": c.name,
                    "guid": c.guid,
                    "vouchers": len(c.vouchers),
                    "ledgers": len(c.ledgers),
                    "alt_mst_id": c.alt_mst_id,
                    "alt_vch_id": c.alt_vch_id,
                }
                for c in sim_state.companies.values()
            ],
        }

    @app.post("/sim/add-evening-vouchers")
    def sim_add_evening():
        return sim_state.add_evening_vouchers()

    @app.post("/sim/delete-last-voucher")
    def sim_delete_last(company: Optional[str] = None):
        return sim_state.delete_last_voucher(company)

    @app.post("/sim/toggle-online")
    def sim_toggle(online: Optional[bool] = None):
        sim_state.online = (not sim_state.online) if online is None else online
        return {"tally_online": sim_state.online}

    return app


app = create_simulator_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run realistic TallyPrime XML Simulator on port 9000")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()

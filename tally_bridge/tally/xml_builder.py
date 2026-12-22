"""Builds the XML that TallyPrime accepts on its HTTP port (default 9000).

Pure functions: no Frappe imports, so they can be tested on their own.
Tally sign rule: a DEBIT is a negative AMOUNT with ISDEEMEDPOSITIVE=Yes,
a CREDIT is a positive AMOUNT with ISDEEMEDPOSITIVE=No.
"""
import re
from xml.sax.saxutils import escape as _esc

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def esc(value):
    return _esc(_BAD.sub("", str(value if value is not None else "")), {'"': "&quot;"})


def tag(name, value, always=False):
    return f"<{name}>{esc(value)}</{name}>\n" if always or value not in (None, "") else ""


def tally_date(d):
    return d.strftime("%Y%m%d")


def tally_attr_date(d):
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def yes(v):
    return "Yes" if v else "No"


# ------------------------------------------------------------------ import
def import_envelope(report, company, messages):
    """report: 'All Masters' or 'Vouchers'. Each message is one TALLYMESSAGE."""
    body = "".join(f'<TALLYMESSAGE xmlns:UDF="TallyUDF">\n{m}</TALLYMESSAGE>\n' for m in messages)
    return (
        "<ENVELOPE>\n<HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>\n<BODY>\n<IMPORTDATA>\n"
        f"<REQUESTDESC><REPORTNAME>{report}</REPORTNAME>\n"
        f"<STATICVARIABLES><SVCURRENTCOMPANY>{esc(company)}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC>\n"
        f"<REQUESTDATA>\n{body}</REQUESTDATA>\n</IMPORTDATA>\n</BODY>\n</ENVELOPE>"
    )


def _names(name, alias=None):
    a = f"<NAME>{esc(alias)}</NAME>" if alias and alias != name else ""
    return f"<NAME.LIST><NAME>{esc(name)}</NAME>{a}</NAME.LIST>\n"


def master(element, name, inner="", old_name=None, alias=None):
    action = "Alter" if old_name else "Create"
    return (f'<{element} NAME="{esc(old_name or name)}" ACTION="{action}">\n{_names(name, alias)}{inner}</{element}>\n')


def ledger(name, parent=None, old_name=None, party=None, bill_wise=False, tax_head=None, applicable_from=None):
    """party: dict(gstin, state, country, pincode, address[list], phone, email, pan). parent is sent only on
    creation, so an accountant's own grouping in Tally is never overwritten."""
    p = party or {}
    x = "" if old_name else tag("PARENT", parent)
    if not old_name and party is not None:
        x += tag("ISBILLWISEON", yes(bill_wise))
    if tax_head:
        x += tag("TAXTYPE", "GST") + tag("GSTDUTYHEAD", tax_head)
    if party is not None:
        reg = "Regular" if p.get("gstin") else "Unregistered/Consumer"
        since = tally_date(applicable_from) if applicable_from else ""
        x += tag("MAILINGNAME", name) + tag("COUNTRYOFRESIDENCE", p.get("country"))
        x += tag("LEDSTATENAME", p.get("state")) + tag("PINCODE", p.get("pincode"))
        x += tag("LEDGERMOBILE", p.get("phone")) + tag("EMAIL", p.get("email")) + tag("INCOMETAXNUMBER", p.get("pan"))
        x += tag("GSTREGISTRATIONTYPE", reg) + tag("PARTYGSTIN", p.get("gstin"))
        lines = "".join(tag("ADDRESS", a) for a in (p.get("address") or []) if a)
        if lines:
            x += f"<ADDRESS.LIST>{lines}</ADDRESS.LIST>\n"
        if since:  # TallyPrime 3 and later keep these with a start date
            x += ("<LEDGSTREGDETAILS.LIST>" + tag("APPLICABLEFROM", since) + tag("GSTREGISTRATIONTYPE", reg)
                  + tag("PLACEOFSUPPLY", p.get("state")) + tag("GSTIN", p.get("gstin")) + "</LEDGSTREGDETAILS.LIST>\n")
            x += ("<LEDMAILINGDETAILS.LIST>" + (f"<ADDRESS.LIST>{lines}</ADDRESS.LIST>" if lines else "")
                  + tag("APPLICABLEFROM", since) + tag("PINCODE", p.get("pincode")) + tag("MAILINGNAME", name)
                  + tag("STATE", p.get("state")) + tag("COUNTRY", p.get("country")) + "</LEDMAILINGDETAILS.LIST>\n")
    return master("LEDGER", name, x, old_name)


def group(name, parent, old_name=None):
    return master("GROUP", name, "" if old_name else tag("PARENT", parent), old_name)


def cost_centre(name, parent=None, old_name=None):
    return master("COSTCENTRE", name, tag("CATEGORY", "Primary Cost Category") + tag("PARENT", parent), old_name)


def unit(name, decimals=0):
    return (f'<UNIT NAME="{esc(name)}" ACTION="Create">\n<NAME>{esc(name)}</NAME>\n<ISSIMPLEUNIT>Yes</ISSIMPLEUNIT>\n'
            f"<DECIMALPLACES>{decimals}</DECIMALPLACES>\n</UNIT>\n")


def stock_group(name, parent=None, old_name=None):
    return master("STOCKGROUP", name, tag("PARENT", parent), old_name)


def godown(name, parent=None, old_name=None):
    return master("GODOWN", name, tag("PARENT", parent), old_name)


def stock_item(name, unit_name, parent=None, alias=None, hsn=None, gst_rate=None, applicable_from=None, old_name=None):
    x = tag("PARENT", None if old_name else parent) + tag("BASEUNITS", None if old_name else unit_name)
    if gst_rate is not None or hsn:
        since = tally_date(applicable_from) if applicable_from else ""
        x += tag("GSTAPPLICABLE", "Applicable")
        if hsn:
            x += ("<HSNDETAILS.LIST>" + tag("APPLICABLEFROM", since) + tag("HSNCODE", hsn)
                  + tag("SRCOFHSNDETAILS", "Specify Details Here") + "</HSNDETAILS.LIST>\n")
        if gst_rate is not None:
            heads = (("CGST", gst_rate / 2), ("SGST/UTGST", gst_rate / 2), ("IGST", gst_rate))
            rates = "".join("<RATEDETAILS.LIST>" + tag("GSTRATEDUTYHEAD", h) + tag("GSTRATEVALUATIONTYPE", "Based on Value")
                            + tag("GSTRATE", f"{r:g}") + "</RATEDETAILS.LIST>" for h, r in heads)
            x += ("<GSTDETAILS.LIST>" + tag("APPLICABLEFROM", since) + tag("TAXABILITY", "Taxable")
                  + tag("SRCOFGSTDETAILS", "Specify Details Here")
                  + f"<STATEWISEDETAILS.LIST><STATENAME>&#4; Any</STATENAME>{rates}</STATEWISEDETAILS.LIST></GSTDETAILS.LIST>\n")
    return master("STOCKITEM", name, x, old_name, alias)


def _amount(amount):
    """amount > 0 = debit -> negative in Tally."""
    return f"<ISDEEMEDPOSITIVE>{yes(amount > 0)}</ISDEEMEDPOSITIVE>\n", f"{-amount:.2f}"


def _ledger_entry(element, line):
    dp, amt = _amount(line["amount"])
    x = f"<{element}>\n{tag('LEDGERNAME', line['ledger'])}{dp}"
    x += f"<ISPARTYLEDGER>{yes(line.get('party'))}</ISPARTYLEDGER>\n<AMOUNT>{amt}</AMOUNT>\n"
    if line.get("cost_centre"):
        x += ("<CATEGORYALLOCATIONS.LIST><CATEGORY>Primary Cost Category</CATEGORY><COSTCENTREALLOCATIONS.LIST>"
              + tag("NAME", line["cost_centre"]) + f"<AMOUNT>{amt}</AMOUNT></COSTCENTREALLOCATIONS.LIST></CATEGORYALLOCATIONS.LIST>\n")
    for b in line.get("bills") or []:
        x += ("<BILLALLOCATIONS.LIST>" + (tag("NAME", b["name"]) if b["type"] != "On Account" else "")
              + tag("BILLTYPE", b["type"]) + f"<AMOUNT>{-b['amount']:.2f}</AMOUNT></BILLALLOCATIONS.LIST>\n")
    if line.get("bank"):
        k = line["bank"]
        x += ("<BANKALLOCATIONS.LIST>" + tag("DATE", k["date"]) + tag("INSTRUMENTDATE", k["date"])
              + tag("TRANSACTIONTYPE", "Others") + tag("INSTRUMENTNUMBER", k.get("number"))
              + tag("PAYMENTFAVOURING", k.get("party")) + f"<AMOUNT>{amt}</AMOUNT></BANKALLOCATIONS.LIST>\n")
    return x + f"</{element}>\n"


def _item_entry(it):
    dp, amt = _amount(it["amount"])
    qty = f" {it['qty']:g} {esc(it['unit'])}"
    batch = ""
    if it.get("godown"):
        batch = (f"<BATCHALLOCATIONS.LIST>{tag('GODOWNNAME', it['godown'])}<BATCHNAME>Primary Batch</BATCHNAME>"
                 f"<AMOUNT>{amt}</AMOUNT><ACTUALQTY>{qty}</ACTUALQTY><BILLEDQTY>{qty}</BILLEDQTY></BATCHALLOCATIONS.LIST>\n")
    return (f"<ALLINVENTORYENTRIES.LIST>\n{tag('STOCKITEMNAME', it['item'])}{dp}"
            f"<RATE>{it['rate']:.2f}/{esc(it['unit'])}</RATE>\n<AMOUNT>{amt}</AMOUNT>\n"
            f"<ACTUALQTY>{qty}</ACTUALQTY>\n<BILLEDQTY>{qty}</BILLEDQTY>\n{batch}"
            f"<ACCOUNTINGALLOCATIONS.LIST>\n{tag('LEDGERNAME', it['ledger'])}{dp}<AMOUNT>{amt}</AMOUNT>\n"
            "</ACCOUNTINGALLOCATIONS.LIST>\n</ALLINVENTORYENTRIES.LIST>\n")


def voucher(v):
    """v: remote_id, type, number, date, party, narration, reference, lines[], items[], state, gstin.
    Amounts are net: > 0 debit, < 0 credit."""
    items = v.get("items") or []
    view = "Invoice Voucher View" if items else "Accounting Voucher View"
    element = "LEDGERENTRIES.LIST" if items else "ALLLEDGERENTRIES.LIST"
    d = tally_date(v["date"])
    x = (f'<VOUCHER REMOTEID="{esc(v["remote_id"])}" VCHTYPE="{esc(v["type"])}" ACTION="Create" OBJVIEW="{view}">\n'
         f"<DATE>{d}</DATE>\n<EFFECTIVEDATE>{d}</EFFECTIVEDATE>\n{tag('VOUCHERTYPENAME', v['type'])}"
         f"{tag('VOUCHERNUMBER', v['number'])}{tag('REFERENCE', v.get('reference') or v['number'])}"
         f"{tag('PARTYLEDGERNAME', v.get('party'))}<PERSISTEDVIEW>{view}</PERSISTEDVIEW>\n")
    if items:
        x += f"<ISINVOICE>Yes</ISINVOICE>\n{tag('PARTYNAME', v.get('party'))}{tag('BASICBUYERNAME', v.get('party'))}"
        x += tag("PLACEOFSUPPLY", v.get("state")) + tag("STATENAME", v.get("state")) + tag("PARTYGSTIN", v.get("gstin"))
    x += tag("NARRATION", v.get("narration"))
    x += "".join(_ledger_entry(element, line) for line in v["lines"])
    x += "".join(_item_entry(i) for i in items)
    return x + "</VOUCHER>\n"


def cancel_voucher(voucher_type, date, number=None, master_id=None):
    t, value = ("MASTER ID", master_id) if master_id else ("Voucher Number", number)
    return (f'<VOUCHER DATE="{tally_attr_date(date)}" TAGNAME="{t}" TAGVALUE="{esc(value)}" '
            f'VCHTYPE="{esc(voucher_type)}" ACTION="Cancel">\n<NARRATION>Cancelled from ERPNext</NARRATION>\n</VOUCHER>\n')


# ------------------------------------------------------------------ export
FETCH = {
    "Company": "Name, GUID, BooksFrom, StartingFrom, AltMstId, AltVchId",
    "Group": "Name, Parent, GUID, MasterId, AlterId",
    "Ledger": ("Name, Parent, GUID, MasterId, AlterId, OpeningBalance, PartyGSTIN, GSTRegistrationType, LedStateName, "
               "CountryOfResidence, PinCode, LedgerMobile, LedgerPhone, Email, IncomeTaxNumber, Address, "
               "LedGSTRegDetails, LedMailingDetails, TaxType, GSTDutyHead"),
    "Cost Centre": "Name, Parent, GUID, MasterId, AlterId",
    "Unit": "Name, OriginalName, DecimalPlaces, IsSimpleUnit, GUID, MasterId, AlterId",
    "Stock Group": "Name, Parent, GUID, MasterId, AlterId",
    "Godown": "Name, Parent, GUID, MasterId, AlterId",
    "Stock Item": "Name, Parent, BaseUnits, GUID, MasterId, AlterId, HSNDetails, GSTDetails, OpeningBalance, OpeningValue",
    "Voucher Type": "Name, Parent, GUID, MasterId, AlterId",
    "Voucher": ("Date, VoucherTypeName, VoucherNumber, Reference, PartyLedgerName, Narration, GUID, MasterId, AlterId, "
                "IsCancelled, IsOptional, IsInvoice, PlaceOfSupply, StateName, PartyGSTIN, "
                "AllLedgerEntries, LedgerEntries, AllInventoryEntries, "
                "AllLedgerEntries.*, LedgerEntries.*, AllInventoryEntries.*"),
    "Voucher Light": "Date, VoucherTypeName, VoucherNumber, Reference, Narration, GUID, MasterId, AlterId, IsCancelled",
}


def export_request(company, kind, after=None, upto=None, from_date=None, to_date=None, master_after=None):
    """One Collection request. after/upto limit the Alter ID, so large books are read in small parts
    and later reads ask only for what changed."""
    name = "TB" + kind.replace(" ", "")
    tests, sv = [], ""
    if after is not None:
        tests.append(f"$AlterId &gt; {int(after)}")
    if upto is not None:
        tests.append(f"$AlterId &lt;= {int(upto)}")
    if master_after is not None:
        tests.append(f"$MasterId &gt; {int(master_after)}")
    if from_date and to_date:
        sv = (f'<SVFROMDATE TYPE="Date">{tally_date(from_date)}</SVFROMDATE>'
              f'<SVTODATE TYPE="Date">{tally_date(to_date)}</SVTODATE>')
        tests.append(f'$Date &gt;= $$Date:"{tally_attr_date(from_date)}" AND $Date &lt;= $$Date:"{tally_attr_date(to_date)}"')
    filt = "<FILTERS>TBFilter</FILTERS>" if tests else ""
    formula = f'<SYSTEM TYPE="Formulae" NAME="TBFilter">{" AND ".join(tests)}</SYSTEM>' if tests else ""
    cur = f"<SVCURRENTCOMPANY>{esc(company)}</SVCURRENTCOMPANY>" if kind != "Company" else ""
    return (
        f"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>{name}</ID></HEADER>"
        f"<BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>{cur}{sv}</STATICVARIABLES>"
        f'<TDL><TDLMESSAGE><COLLECTION NAME="{name}" ISMODIFY="No" ISFIXED="No" ISINITIALIZE="No" ISOPTION="No" ISINTERNAL="No">'
        f"<TYPE>{kind.replace(' Light', '')}</TYPE><FETCH>{FETCH[kind]}</FETCH>{filt}</COLLECTION>{formula}"
        "</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )

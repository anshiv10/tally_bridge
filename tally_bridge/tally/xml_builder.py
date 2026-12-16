"""Builds the XML that TallyPrime accepts on its HTTP port (default 9000).

Pure functions: no Frappe imports, so they can be tested on their own.
Tally sign rule: a DEBIT is a negative AMOUNT with ISDEEMEDPOSITIVE=Yes,
a CREDIT is a positive AMOUNT with ISDEEMEDPOSITIVE=No.
"""
from xml.sax.saxutils import escape as _esc

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def esc(value):
    return _esc(str(value if value is not None else ""), {'"': "&quot;"})


def tally_date(d):
    """date -> 20261201 (used inside <DATE>)."""
    return d.strftime("%Y%m%d")


def tally_attr_date(d):
    """date -> 01-Dec-2026 (used in VOUCHER DATE="" attribute)."""
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def _envelope(report_name, company, inner):
    return (
        "<ENVELOPE>\n"
        " <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>\n"
        " <BODY>\n"
        "  <IMPORTDATA>\n"
        "   <REQUESTDESC>\n"
        f"    <REPORTNAME>{report_name}</REPORTNAME>\n"
        f"    <STATICVARIABLES><SVCURRENTCOMPANY>{esc(company)}</SVCURRENTCOMPANY></STATICVARIABLES>\n"
        "   </REQUESTDESC>\n"
        "   <REQUESTDATA>\n"
        '    <TALLYMESSAGE xmlns:UDF="TallyUDF">\n'
        f"{inner}"
        "    </TALLYMESSAGE>\n"
        "   </REQUESTDATA>\n"
        "  </IMPORTDATA>\n"
        " </BODY>\n"
        "</ENVELOPE>"
    )


def ledger_xml(company, name, parent, gstin=None, state=None):
    extra = ""
    if gstin:
        extra += f"      <PARTYGSTIN>{esc(gstin)}</PARTYGSTIN>\n"
        extra += "      <GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE>\n"
    if state:
        extra += f"      <LEDSTATENAME>{esc(state)}</LEDSTATENAME>\n"
    inner = (
        f'     <LEDGER NAME="{esc(name)}" ACTION="Create">\n'
        f"      <NAME.LIST><NAME>{esc(name)}</NAME></NAME.LIST>\n"
        f"      <PARENT>{esc(parent)}</PARENT>\n"
        f"{extra}"
        "     </LEDGER>\n"
    )
    return _envelope("All Masters", company, inner)


def voucher_xml(company, voucher_type, number, date, party, narration, lines, remote_id):
    """lines: list of (ledger_name, net_amount, is_party); net_amount > 0 = debit, < 0 = credit."""
    entries = ""
    for ledger, amount, is_party in lines:
        debit = amount > 0
        tally_amount = -abs(amount) if debit else abs(amount)
        entries += (
            "      <ALLLEDGERENTRIES.LIST>\n"
            f"       <LEDGERNAME>{esc(ledger)}</LEDGERNAME>\n"
            f"       <ISDEEMEDPOSITIVE>{'Yes' if debit else 'No'}</ISDEEMEDPOSITIVE>\n"
            f"       <ISPARTYLEDGER>{'Yes' if is_party else 'No'}</ISPARTYLEDGER>\n"
            f"       <AMOUNT>{tally_amount:.2f}</AMOUNT>\n"
            "      </ALLLEDGERENTRIES.LIST>\n"
        )
    party_tag = f"      <PARTYLEDGERNAME>{esc(party)}</PARTYLEDGERNAME>\n" if party else ""
    inner = (
        f'     <VOUCHER REMOTEID="{esc(remote_id)}" VCHTYPE="{esc(voucher_type)}" ACTION="Create" OBJVIEW="Accounting Voucher View">\n'
        f"      <DATE>{tally_date(date)}</DATE>\n"
        f"      <VOUCHERTYPENAME>{esc(voucher_type)}</VOUCHERTYPENAME>\n"
        f"      <VOUCHERNUMBER>{esc(number)}</VOUCHERNUMBER>\n"
        f"      <REFERENCE>{esc(number)}</REFERENCE>\n"
        f"{party_tag}"
        "      <PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW>\n"
        f"      <NARRATION>{esc(narration)}</NARRATION>\n"
        f"{entries}"
        "     </VOUCHER>\n"
    )
    return _envelope("Vouchers", company, inner)


def cancel_xml(company, voucher_type, date, number=None, master_id=None):
    if master_id:
        tag, value = "MASTER ID", master_id
    else:
        tag, value = "Voucher Number", number
    inner = (
        f'     <VOUCHER DATE="{tally_attr_date(date)}" TAGNAME="{tag}" TAGVALUE="{esc(value)}" '
        f'VCHTYPE="{esc(voucher_type)}" ACTION="Cancel">\n'
        "      <NARRATION>Cancelled from ERPNext</NARRATION>\n"
        "     </VOUCHER>\n"
    )
    return _envelope("Vouchers", company, inner)

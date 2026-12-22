"""Turns Tally's XML into plain dictionaries. Pure functions, no Frappe imports.

Amounts come back net: > 0 = debit, < 0 = credit (the opposite of Tally's sign).
"""
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime

TAGS = {"GROUP": "Group", "LEDGER": "Ledger", "COSTCENTRE": "Cost Centre", "UNIT": "Unit", "STOCKGROUP": "Stock Group",
        "GODOWN": "Godown", "STOCKITEM": "Stock Item", "VOUCHERTYPE": "Voucher Type", "VOUCHER": "Voucher", "COMPANY": "Company"}
_CTRL_REF = re.compile(r"&#(?:x([0-9a-fA-F]+)|(\d+));")
_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _ref(m):
    n = int(m.group(1), 16) if m.group(1) else int(m.group(2))
    ok = n in (9, 10, 13) or 32 <= n <= 0xD7FF or 0xE000 <= n <= 0xFFFD or 0x10000 <= n <= 0x10FFFF
    return m.group(0) if ok else ""


def clean(text):
    """Tally writes characters XML forbids (for example &#4; before 'Primary') and undeclared prefixes."""
    text = _CTRL.sub("", _CTRL_REF.sub(_ref, text or ""))
    text = re.sub(r"<(/?)[A-Za-z]+:([\w.]+)", r"<\1\2", text)
    text = re.sub(r"\s(?:xmlns:)?[A-Za-z]+:[\w.]+=\"[^\"]*\"", "", text)
    return re.sub(r"<\?xml[^>]*\?>", "", text).strip()


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?|\.\d+")


def number(s):
    """'-1,180.00', '-$100.00 @ Rs 83/$ = -Rs 8300.00', ' 2 Nos', '100.00/Nos' -> float"""
    s = str(s or "").rsplit("=", 1)[-1]
    m = _NUM.search(s)
    if not m:
        return 0.0
    v = float(m.group(0).replace(",", ""))
    return -v if "-" in s[:m.start()] else v


def unit_of(s):
    m = re.search(r"\d\s*/?\s*([A-Za-z][\w .%-]*)", str(s or "").split("=")[0])
    return m.group(1).strip() if m else ""


def tdate(s):
    s = (s or "").strip()
    for f in ("%Y%m%d", "%d-%b-%Y", "%d-%b-%y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def _t(el, *names):
    for n in names:
        x = el.find(n)
        if x is not None and (x.text or "").strip():
            return x.text.strip()
    return ""


def _yes(el, name):
    return _t(el, name).lower() == "yes"


def parse_objects(text):
    """-> list of (kind, element)"""
    try:
        root = ET.fromstring(clean(text))
    except ET.ParseError as e:
        raise ValueError(f"Tally's reply is not readable XML: {e}") from e
    err = root.findtext(".//LINEERROR") or (root.text or "").strip() if root.tag == "RESPONSE" else root.findtext(".//LINEERROR")
    if err:
        raise ValueError(f"Tally says: {err}")
    out, stack = [], [root]
    while stack:
        el = stack.pop()
        for c in reversed(list(el)):
            if c.tag in TAGS and (c.get("NAME") or c.tag in ("VOUCHER", "COMPANY") or c.find("GUID") is not None):
                out.append((TAGS[c.tag], c))
            else:
                stack.append(c)
    out.reverse()
    return out


def base(kind, el):
    name = el.get("NAME") or _t(el, "NAME") or el.findtext(".//NAME") or ""
    return {"kind": kind, "name": name.strip(), "parent": _t(el, "PARENT").replace("Primary", "") if
            _t(el, "PARENT") in ("Primary", "\x04 Primary") else _t(el, "PARENT"),
            "guid": _t(el, "GUID") or el.get("REMOTEID") or "",
            "master_id": int(number(_t(el, "MASTERID"))), "alter_id": int(number(_t(el, "ALTERID")))}


def _latest(el, name):
    """Tally keeps a history of dated blocks; the last one applies now."""
    rows = el.findall(name)
    return max(rows, key=lambda r: _t(r, "APPLICABLEFROM") or "0") if rows else None


def company(el):
    return {"name": (el.get("NAME") or _t(el, "NAME")).strip(), "guid": _t(el, "GUID"),
            "books_from": _t(el, "BOOKSFROM", "STARTINGFROM"),
            "max_master": int(number(_t(el, "ALTMSTID"))), "max_voucher": int(number(_t(el, "ALTVCHID")))}


def ledger(el):
    d = base("Ledger", el)
    mail, reg = _latest(el, "LEDMAILINGDETAILS.LIST"), _latest(el, "LEDGSTREGDETAILS.LIST")
    adr = (mail.findall("ADDRESS.LIST/ADDRESS") if mail is not None else None) or el.findall("ADDRESS.LIST/ADDRESS")
    pick = lambda new, new_tag, *old: (_t(new, new_tag) if new is not None else "") or _t(el, *old)
    d.update({
        "opening": -number(_t(el, "OPENINGBALANCE")) if _t(el, "OPENINGBALANCE") else 0.0,
        "gstin": pick(reg, "GSTIN", "PARTYGSTIN"),
        "gst_type": pick(reg, "GSTREGISTRATIONTYPE", "GSTREGISTRATIONTYPE"),
        "state": pick(mail, "STATE", "LEDSTATENAME", "PRIORSTATENAME"),
        "country": pick(mail, "COUNTRY", "COUNTRYOFRESIDENCE"),
        "pincode": pick(mail, "PINCODE", "PINCODE"),
        "address": [a.text.strip() for a in adr if (a.text or "").strip()],
        "phone": _t(el, "LEDGERMOBILE", "LEDGERPHONE"), "email": _t(el, "EMAIL"), "pan": _t(el, "INCOMETAXNUMBER"),
        "tax_head": _t(el, "GSTDUTYHEAD"),
    })
    return d


def stock_item(el):
    d = base("Stock Item", el)
    hsn, gst = _latest(el, "HSNDETAILS.LIST"), _latest(el, "GSTDETAILS.LIST")
    rate = 0.0
    if gst is not None:
        for r in gst.iter("RATEDETAILS.LIST"):
            if _t(r, "GSTRATEDUTYHEAD").upper() in ("IGST", "INTEGRATED TAX"):
                rate = number(_t(r, "GSTRATE"))
    d.update({"unit": _t(el, "BASEUNITS"), "hsn": _t(hsn, "HSNCODE", "HSN") if hsn is not None else "", "gst_rate": rate,
              "opening_qty": number(_t(el, "OPENINGBALANCE")), "opening_value": abs(number(_t(el, "OPENINGVALUE")))})
    return d


def _entries(el, name):
    out = []
    for e in el.findall(name):
        ledger_name = _t(e, "LEDGERNAME")
        if not ledger_name:
            continue
        bills = [{"name": _t(b, "NAME"), "type": _t(b, "BILLTYPE"), "amount": round(-number(_t(b, "AMOUNT")), 2)}
                 for b in e.findall("BILLALLOCATIONS.LIST") if _t(b, "AMOUNT")]
        bank = e.find("BANKALLOCATIONS.LIST")
        cc = e.find(".//COSTCENTREALLOCATIONS.LIST")
        line = {"ledger": ledger_name, "amount": round(-number(_t(e, "AMOUNT")), 2), "party": _yes(e, "ISPARTYLEDGER")}
        if bills:
            line["bills"] = bills
        if bank is not None:
            line["ref"] = _t(bank, "UNIQUEREFERENCENUMBER", "INSTRUMENTNUMBER", "TRANSACTIONNAME")
        if cc is not None:
            line["cost_centre"] = _t(cc, "NAME")
        out.append(line)
    return out


def voucher(el):
    d = {"kind": "Voucher", "type": _t(el, "VOUCHERTYPENAME") or el.get("VCHTYPE") or "", "number": _t(el, "VOUCHERNUMBER"),
         "reference": _t(el, "REFERENCE"), "party": _t(el, "PARTYLEDGERNAME", "PARTYNAME"), "narration": _t(el, "NARRATION"),
         "remote_id": el.get("REMOTEID") or "", "guid": _t(el, "GUID") or el.get("REMOTEID") or "",
         "master_id": int(number(_t(el, "MASTERID"))), "alter_id": int(number(_t(el, "ALTERID"))),
         "cancelled": _yes(el, "ISCANCELLED"), "optional": _yes(el, "ISOPTIONAL"),
         "state": _t(el, "PLACEOFSUPPLY", "STATENAME"), "gstin": _t(el, "PARTYGSTIN")}
    dt = tdate(_t(el, "DATE"))
    d["date"] = dt.isoformat() if isinstance(dt, date) else ""

    items, allocated = [], {}
    inv = el.findall("ALLINVENTORYENTRIES.LIST") or el.findall("INVENTORYENTRIES.LIST")
    for i in inv:
        name = _t(i, "STOCKITEMNAME")
        if not name:
            continue
        amount = round(-number(_t(i, "AMOUNT")), 2)
        sales_ledger = ""
        for a in i.findall("ACCOUNTINGALLOCATIONS.LIST"):
            sales_ledger = sales_ledger or _t(a, "LEDGERNAME")
            allocated[_t(a, "LEDGERNAME")] = round(allocated.get(_t(a, "LEDGERNAME"), 0) - number(_t(a, "AMOUNT")), 2)
        qty = _t(i, "BILLEDQTY") or _t(i, "ACTUALQTY")
        batch = i.find("BATCHALLOCATIONS.LIST")
        items.append({"item": name, "qty": abs(number(qty)), "unit": unit_of(qty), "rate": abs(number(_t(i, "RATE"))),
                      "amount": amount, "ledger": sales_ledger,
                      "godown": _t(batch, "GODOWNNAME") if batch is not None else "",
                      "batch": _t(batch, "BATCHNAME") if batch is not None else ""})

    # An item invoice lists the sales ledger both inside the items and among all ledger entries.
    in_items = round(sum(allocated.values()), 2)
    lines = []
    for source in ("LEDGERENTRIES.LIST", "ALLLEDGERENTRIES.LIST"):
        cand = _entries(el, source)
        if not cand:
            continue
        lines = cand
        if abs(sum(x["amount"] for x in cand) + in_items) < 0.011:
            break
        if allocated and abs(sum(x["amount"] for x in cand)) < 0.011:
            left, kept = dict(allocated), []
            for x in cand:
                take = left.pop(x["ledger"], 0)
                rest = round(x["amount"] - take, 2)
                if abs(rest) >= 0.005 or not take:
                    kept.append({**x, "amount": rest})
            lines = kept
            break
    d["lines"], d["items"] = lines, items
    d["difference"] = round(sum(x["amount"] for x in lines) + in_items, 2)
    party = [x for x in lines if x["ledger"] == d["party"]] or [x for x in lines if x["party"]]
    if party:
        d["party"] = d["party"] or party[0]["ledger"]
        d["amount"] = abs(round(sum(x["amount"] for x in party), 2))
    else:
        d["amount"] = round(sum(x["amount"] for x in lines if x["amount"] > 0), 2)
    return d


def parse(text):
    """-> list of dictionaries, one per Tally object"""
    out = []
    for kind, el in parse_objects(text):
        fn = {"Ledger": ledger, "Stock Item": stock_item, "Voucher": voucher}.get(kind)
        if kind == "Company":
            out.append({"kind": "Company", **company(el)})
        else:
            out.append(fn(el) if fn else base(kind, el))
    return out

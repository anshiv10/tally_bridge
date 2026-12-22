"""A small stand-in for TallyPrime's XML port, used by the tests. It is strict where Tally is strict:
unknown ledgers, unbalanced vouchers and closed companies are refused, and replies carry Tally's odd characters."""
import re
import threading
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

from tally_bridge.tally.constants import TALLY_GROUPS
from tally_bridge.tally.parser import clean, number

ELEMENT = {"Group": "GROUP", "Ledger": "LEDGER", "Cost Centre": "COSTCENTRE", "Unit": "UNIT", "Stock Group": "STOCKGROUP", "Godown": "GODOWN",
           "Stock Item": "STOCKITEM", "Voucher Type": "VOUCHERTYPE"}
KINDS = {v: k for k, v in ELEMENT.items()}


class FakeTally:
    def __init__(self, company="Test Co", port=0):
        self.company, self.guid = company, "co-guid-1"
        self.masters = {k: {} for k in ELEMENT}      # kind -> lower name -> {name,parent,id,alter,xml}
        self.vouchers = {}                            # id -> dict
        self.next_id, self.alt_m, self.alt_v, self.requests, self.offline, self.utf16 = 0, 0, 0, [], False, False
        for g, (_r, parent, _n, _t) in TALLY_GROUPS.items():
            self.add("Group", g, parent or "\x04 Primary")
        for v in ("Sales", "Purchase", "Receipt", "Payment", "Contra", "Journal", "Credit Note", "Debit Note", "Stock Journal"):
            self.add("Voucher Type", v, v)
        self.add("Ledger", "Cash", "Cash-in-Hand")
        self.add("Ledger", "Profit & Loss A/c", "\x04 Primary")
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, text):
                raw = text.encode("utf-16" if fake.utf16 else "utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.reply("<RESPONSE>TallyPrime Server is Running</RESPONSE>")

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8")
                if fake.offline:
                    self.connection.close()
                    return
                self.reply(fake.handle(body))

        self.server = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # ------------------------------------------------------------ data
    def add(self, kind, name, parent="", inner=""):
        self.next_id += 1
        self.alt_m += 1
        old = self.masters[kind].get(name.lower())
        self.masters[kind][name.lower()] = {"name": name, "parent": parent, "id": old["id"] if old else self.next_id, "alter": self.alt_m,
                                            "xml": inner or (old or {}).get("xml", "")}

    def add_voucher(self, vtype, number_, day, party, lines, items=(), narration="", cancelled=False, remote=None, vid=None, **extra):
        """lines: (ledger, net amount, bills); net > 0 = debit"""
        self.alt_v += 1
        if vid is None:
            self.next_id += 1
            vid = self.next_id
        self.vouchers[vid] = {"id": vid, "alter": self.alt_v, "type": vtype, "number": number_, "date": day, "party": party, "lines": list(lines),
                              "items": list(items), "narration": narration, "cancelled": cancelled, "remote": remote or f"tally-{vid:08x}", **extra}
        return vid

    # ------------------------------------------------------------ requests
    def handle(self, body):
        self.requests.append(body)
        root = ET.fromstring(clean(body))
        company = root.findtext(".//SVCURRENTCOMPANY")
        if company and company != self.company:
            return f"<ENVELOPE><BODY><DATA><LINEERROR>Could not set 'SVCurrentCompany' to '{escape(company)}'</LINEERROR></DATA></BODY></ENVELOPE>"
        return self.export(root) if root.findtext("HEADER/TALLYREQUEST") == "Export" else self.imports(root)

    def export(self, root):
        c = root.find(".//COLLECTION")
        kind = c.findtext("TYPE")
        test = root.findtext(".//SYSTEM") or ""
        n = lambda pat, default: int(re.search(pat, test).group(1)) if re.search(pat, test) else default
        after, upto = n(r"\$AlterId > (-?\d+)", -1), n(r"\$AlterId <= (\d+)", 10 ** 12)
        master_after = n(r"\$MasterId > (\d+)", -1)
        if kind == "Company":
            x = (f'<COMPANY NAME="{escape(self.company)}"><GUID>{self.guid}</GUID><BOOKSFROM TYPE="Date">20260401</BOOKSFROM>'
                 f'<ALTMSTID TYPE="Number"> {self.alt_m}</ALTMSTID><ALTVCHID TYPE="Number"> {self.alt_v}</ALTVCHID></COMPANY>')
        elif kind == "Voucher":
            lo, hi = root.findtext(".//SVFROMDATE") or "0", root.findtext(".//SVTODATE") or "9"
            x = "".join(self.voucher_xml(v) for v in self.vouchers.values()
                        if after < v["alter"] <= upto and v["id"] > master_after and lo <= v["date"] <= hi)
        else:
            x = "".join(self.master_xml(kind, m) for m in self.masters[kind].values() if after < m["alter"] <= upto)
        return (f"<ENVELOPE>\r\n <HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER>\r\n <BODY><DESC></DESC><DATA><COLLECTION ISMSTDEPTYPE=\"Yes\">"
                f"{x}</COLLECTION></DATA></BODY></ENVELOPE>")

    def master_xml(self, kind, m):
        e = ELEMENT[kind]
        parent = escape(m["parent"]).replace("\x04", "&#4;")
        return (f'<{e} NAME="{escape(m["name"], {chr(34): "&quot;"})}" RESERVEDNAME=""><GUID TYPE="String">m-{m["id"]}</GUID><PARENT TYPE="String">{parent}</PARENT>'
                f'<MASTERID TYPE="Number"> {m["id"]}</MASTERID><ALTERID TYPE="Number"> {m["alter"]}</ALTERID>{m["xml"]}'
                f'<LANGUAGENAME.LIST><NAME.LIST TYPE="String"><NAME>{escape(m["name"])}</NAME></NAME.LIST></LANGUAGENAME.LIST></{e}>\r\n')

    def voucher_xml(self, v):
        def entry(tag, ledger, amount, bills=()):
            b = "".join(f"<BILLALLOCATIONS.LIST><NAME>{escape(n)}</NAME><BILLTYPE>{t}</BILLTYPE><AMOUNT>{-a:.2f}</AMOUNT></BILLALLOCATIONS.LIST>" for n, t, a in bills)
            return (f"<{tag}><LEDGERNAME>{escape(ledger)}</LEDGERNAME><ISDEEMEDPOSITIVE>{'Yes' if amount > 0 else 'No'}</ISDEEMEDPOSITIVE>"
                    f"<ISPARTYLEDGER>{'Yes' if ledger == v['party'] else 'No'}</ISPARTYLEDGER><AMOUNT>{-amount:.2f}</AMOUNT>{b}</{tag}>")
        inv, totals = "", {}
        for item, qty, unit, amount, ledger in v["items"]:
            totals[ledger] = totals.get(ledger, 0) + amount
            inv += (f"<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>{escape(item)}</STOCKITEMNAME><RATE>{abs(amount) / qty:.2f}/{unit}</RATE><AMOUNT>{-amount:.2f}</AMOUNT>"
                    f"<ACTUALQTY> {qty} {unit}</ACTUALQTY><BILLEDQTY> {qty} {unit}</BILLEDQTY><ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>{escape(ledger)}</LEDGERNAME>"
                    f"<AMOUNT>{-amount:.2f}</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>")
        rows = [(line + ((),))[:3] for line in v["lines"]]
        led = "".join(entry("LEDGERENTRIES.LIST", *r) for r in rows) if v["items"] else ""
        led += "".join(entry("ALLLEDGERENTRIES.LIST", *r) for r in rows + [(k, a, ()) for k, a in totals.items()])
        return (f'<VOUCHER REMOTEID="{escape(v["remote"])}" VCHKEY="k:{v["id"]}" VCHTYPE="{escape(v["type"])}" ACTION="Create" OBJVIEW="Accounting Voucher View">'
                f'<DATE TYPE="Date">{v["date"]}</DATE><GUID TYPE="String">{escape(v["remote"])}</GUID><VOUCHERTYPENAME>{escape(v["type"])}</VOUCHERTYPENAME>'
                f'<VOUCHERNUMBER>{escape(v["number"])}</VOUCHERNUMBER><REFERENCE>{escape(v.get("reference") or "")}</REFERENCE><PARTYLEDGERNAME>{escape(v["party"] or "")}</PARTYLEDGERNAME>'
                f'<NARRATION>{escape(v["narration"])}</NARRATION><PLACEOFSUPPLY>{escape(v.get("state") or "")}</PLACEOFSUPPLY>'
                f'<ISCANCELLED>{"Yes" if v["cancelled"] else "No"}</ISCANCELLED><ISOPTIONAL>No</ISOPTIONAL><MASTERID> {v["id"]}</MASTERID><ALTERID> {v["alter"]}</ALTERID>'
                f'<UDF:EXTRA.LIST xmlns:UDF="TallyUDF"><UDF:EXTRA>&#4; x</UDF:EXTRA></UDF:EXTRA.LIST>{led}{inv}</VOUCHER>\r\n')

    # ------------------------------------------------------------ imports
    def imports(self, root):
        n = dict(created=0, altered=0, cancelled=0, errors=0)
        errors, last = [], 0
        for msg in root.iter("TALLYMESSAGE"):
            for el in msg:
                try:
                    if el.tag == "VOUCHER":
                        what, last = self.import_voucher(el, last)
                    else:
                        what = self.import_master(el)
                    n[what] += 1
                except ValueError as e:
                    n["errors"] += 1
                    errors.append(f"<LINEERROR>{escape(str(e))}</LINEERROR>")
        return (f"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DATA>{''.join(errors)}<IMPORTRESULT><CREATED>{n['created']}</CREATED>"
                f"<ALTERED>{n['altered']}</ALTERED><DELETED>0</DELETED><LASTVCHID>{last}</LASTVCHID><LASTMID>0</LASTMID><COMBINED>0</COMBINED><IGNORED>0</IGNORED>"
                f"<ERRORS>{n['errors']}</ERRORS><CANCELLED>{n['cancelled']}</CANCELLED><EXCEPTIONS>0</EXCEPTIONS></IMPORTRESULT></DATA></BODY></ENVELOPE>")

    def import_master(self, el):
        kind, old = KINDS[el.tag], el.get("NAME")
        name = (el.findtext("NAME.LIST/NAME") or el.findtext("NAME") or old).strip()
        parent = el.findtext("PARENT")
        exists = self.masters[kind].get(old.lower())
        if el.get("ACTION") == "Alter" and not exists:
            raise ValueError(f"{kind} '{old}' does not exist!")
        up = {"Ledger": "Group", "Group": "Group", "Stock Item": "Stock Group", "Stock Group": "Stock Group"}.get(kind)
        if parent and up and parent.lower() not in self.masters[up]:
            raise ValueError(f"{up} '{parent}' does not exist!")
        if el.findtext("BASEUNITS") and el.findtext("BASEUNITS").lower() not in self.masters["Unit"]:
            raise ValueError(f"Unit '{el.findtext('BASEUNITS')}' does not exist!")
        inner = "".join(ET.tostring(c, encoding="unicode") for c in el if c.tag not in ("PARENT", "NAME.LIST", "NAME"))
        self.add(kind, name, parent or (exists or {}).get("parent", ""), inner)
        return "altered" if exists else "created"

    def import_voucher(self, el, last):
        if el.get("ACTION") == "Cancel":
            by = el.get("TAGNAME").upper()
            for v in self.vouchers.values():
                if (by == "MASTER ID" and str(v["id"]) == el.get("TAGVALUE")) or (by == "VOUCHER NUMBER" and v["number"] == el.get("TAGVALUE")
                                                                                   and v["type"] == el.get("VCHTYPE")):
                    if datetime.strptime(el.get("DATE"), "%d-%b-%Y").strftime("%Y%m%d") != v["date"]:
                        raise ValueError("Voucher date does not match")
                    self.alt_v += 1
                    v.update(cancelled=True, alter=self.alt_v)
                    return "cancelled", v["id"]
            raise ValueError("Voucher not found")
        lines, items, total = [], [], 0.0
        for e in el.findall("ALLLEDGERENTRIES.LIST") + el.findall("LEDGERENTRIES.LIST"):
            name, amount = e.findtext("LEDGERNAME"), -number(e.findtext("AMOUNT"))
            if name.lower() not in self.masters["Ledger"]:
                raise ValueError(f"Ledger '{name}' does not exist!")
            if (e.findtext("ISDEEMEDPOSITIVE") == "Yes") != (amount > 0):
                raise ValueError("Sign mismatch")
            bills = [(b.findtext("NAME") or "", b.findtext("BILLTYPE"), -number(b.findtext("AMOUNT"))) for b in e.findall("BILLALLOCATIONS.LIST")]
            if bills and abs(sum(b[2] for b in bills) - amount) > 0.005:
                raise ValueError("Bill allocations do not match the ledger amount")
            total += amount
            lines.append((name, round(amount, 2), tuple(bills)))
        for i in el.findall("ALLINVENTORYENTRIES.LIST"):
            if i.findtext("STOCKITEMNAME").lower() not in self.masters["Stock Item"]:
                raise ValueError(f"Stock Item '{i.findtext('STOCKITEMNAME')}' does not exist!")
            q, amount = i.findtext("BILLEDQTY").split(), -number(i.findtext("AMOUNT"))
            total += amount
            items.append((i.findtext("STOCKITEMNAME"), float(q[0]), q[1], round(amount, 2), i.findtext("ACCOUNTINGALLOCATIONS.LIST/LEDGERNAME")))
        if abs(total) > 0.005:
            raise ValueError("Voucher totals do not match!")
        vt = el.findtext("VOUCHERTYPENAME")
        if vt.lower() not in self.masters["Voucher Type"]:
            raise ValueError(f"Voucher Type '{vt}' does not exist!")
        same = next((v for v in self.vouchers.values() if v["remote"] == el.get("REMOTEID")), None)
        vid = self.add_voucher(vt, el.findtext("VOUCHERNUMBER"), el.findtext("DATE"), el.findtext("PARTYLEDGERNAME"), lines, items,
                               el.findtext("NARRATION") or "", remote=el.get("REMOTEID"), vid=same["id"] if same else None, reference=el.findtext("REFERENCE"))
        return ("altered" if same else "created"), vid

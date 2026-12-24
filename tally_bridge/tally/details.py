"""What Tally sent, entry by entry and line by line, exactly as it was read. For people to check, before or after a run."""
import json

import frappe
from frappe.utils import flt

from tally_bridge.tally.constants import TO_ERP, VOUCHERS


def entries(connection, from_date, to_date):
    """Every voucher of the period with the data Tally sent (None when that is no longer kept)."""
    rows = frappe.get_all("Tally Link", limit_page_length=0, order_by="voucher_date asc, tally_name asc",
                          fields=["name", "tally_name", "voucher_type", "base_type", "voucher_date", "party", "amount", "status", "erp_doctype", "erp_name"],
                          filters={"connection": connection, "kind": "Voucher", "is_cancelled": 0, "status": ["!=", "Deleted in Tally"],
                                   "base_type": ["in", VOUCHERS], "voucher_date": ["between", [from_date, to_date]]})
    sent = {}
    for r in frappe.get_all("Tally Sync Log", fields=["tally_link", "payload"], order_by="creation asc", limit_page_length=0, filters={
            "connection": connection, "direction": TO_ERP, "voucher_date": ["between", [from_date, to_date]], "payload": ["is", "set"]}):
        sent[r.tally_link] = r.payload  # the newest one wins
    for r in rows:
        r.data = json.loads(sent[r.name]) if r.name in sent else None
    rows.sort(key=lambda r: (VOUCHERS.index(r.base_type), str(r.voucher_date), len(r.tally_name or ""), r.tally_name or ""))
    return rows


def _number(value):
    return f"{flt(value):g}"


def one_line_each(rows):
    out = []
    for r in rows:
        d = r.data or {}
        out.append({
            "kind": r.base_type, "date": r.voucher_date, "tally_no": r.tally_name, "party": r.party, "amount": r.amount,
            "items": ", ".join(f"{i['item']} x {_number(i['qty'])}" for i in d.get("items") or []),
            "ledgers": ", ".join(f"{line['ledger']} {abs(line['amount']):,.2f} {'Dr' if line['amount'] > 0 else 'Cr'}"
                                 for line in d.get("lines") or [] if line["ledger"] != r.party),
            "narration": d.get("narration"), "state": d.get("state"), "reference": d.get("reference"), "voucher_type": r.voucher_type,
            "erp_doctype": r.erp_doctype, "erp_name": r.erp_name, "status": "In ERPNext" if r.erp_name else "Only in Tally"})
    return out


def every_line(rows):
    out = []
    for r in rows:
        head = {"kind": r.base_type, "date": r.voucher_date, "tally_no": r.tally_name, "party": r.party, "amount": r.amount}
        d = r.data or {}
        side = lambda value: {"debit": value if value > 0 else 0, "credit": -value if value < 0 else 0}
        for i in d.get("items") or []:
            out.append({**head, "line": "Item", "name": i["item"], "ledger": i.get("ledger"), "qty": i["qty"], "unit": i.get("unit"), "rate": i.get("rate"),
                        "batch": i.get("batch"), **side(flt(i["amount"]))})
        for line in d.get("lines") or []:
            out.append({**head, "line": "Party" if line["ledger"] == r.party else "Ledger", "name": line["ledger"], "ledger": line["ledger"],
                        "bill": ", ".join(b["name"] for b in line.get("bills") or [] if b.get("name")), **side(flt(line["amount"]))})
    return out

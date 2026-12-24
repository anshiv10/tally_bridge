"""The same entry twice inside one system. The app only points it out; a person decides which copy goes."""
import frappe
from frappe.utils import flt

from tally_bridge.tally import registry
from tally_bridge.tally.constants import VOUCHERS

SHAPE = {"Sales Invoice": ("grand_total", ("customer", "is_return")), "Purchase Invoice": ("grand_total", ("supplier", "is_return")),
         "Payment Entry": ("paid_amount", ("party_type", "party", "payment_type"))}
KEEP = "Tally Bridge: checked, not a duplicate of "


def twins(doc):
    """Other live documents with the same party, date and amount, except those a person called different."""
    if doc.doctype not in SHAPE or doc.docstatus == 2:
        return []
    amount, same = SHAPE[doc.doctype]
    if not doc.get(same[0]) or (doc.doctype == "Payment Entry" and not doc.get("party")):
        return []
    rows = frappe.get_all(doc.doctype, fields=["name", f"{amount} as amount", "docstatus"], order_by="creation asc", limit_page_length=0, filters={
        "company": doc.company, "posting_date": doc.posting_date, "docstatus": ["<", 2], "name": ["!=", doc.name], **{f: doc.get(f) or 0 for f in same}})
    rows = [r for r in rows if abs(flt(r.amount) - flt(doc.get(amount))) < 0.51]
    return [r for r in rows if not confirmed(doc.doctype, doc.name, r.name)]


def confirmed(doctype, a, b):
    """Did a person say that these two are different entries?"""
    return any(frappe.db.exists("Comment", {"reference_doctype": doctype, "reference_name": x, "comment_type": "Info", "content": KEEP + y})
               for x, y in ((a, b), (b, a)))


def tally_number(connection, doctype, name):
    link = live_link(connection, doctype, name)
    return link.tally_name if link else None


def live_link(connection, doctype, name):
    rows = frappe.get_all("Tally Link", fields=["name", "tally_name"], limit=1, filters={
        "connection": connection, "kind": "Voucher", "status": "Linked", "is_cancelled": 0, "erp_doctype": doctype, "erp_name": name})
    return rows[0] if rows else None


def to_ask(connection, doc):
    """The first twin worth asking about. Two entries that are two separate vouchers in Tally are not a mistake of ERPNext."""
    mine = tally_number(connection, doc.doctype, doc.name)
    for t in twins(doc):
        t.tally_no = tally_number(connection, doc.doctype, t.name)
        if not (mine and t.tally_no):
            return frappe._dict(name=t.name, docstatus=t.docstatus, tally_no=t.tally_no, my_tally_no=mine)
    return None


def _groups(rows, key):
    box = {}
    for r in rows:
        box.setdefault(key(r), []).append(r)
    return [g for g in box.values() if len(g) > 1]


def report(connection, from_date, to_date):
    """Every group of look-alikes of a period, in ERPNext and in Tally."""
    out = []
    for dt, (amount, same) in SHAPE.items():
        party = "party" if dt == "Payment Entry" else same[0]
        rows = frappe.get_all(dt, fields=["name", "posting_date", f"{amount} as amount", "docstatus", *same], order_by="creation asc", limit_page_length=0,
                              filters={"company": connection, "docstatus": ["<", 2], "posting_date": ["between", [from_date, to_date]], party: ["is", "set"]})
        for g in _groups(rows, lambda r: (r.posting_date, round(flt(r.amount)), *[r[f] for f in same])):
            first = g[0]
            for r in g[1:]:
                if confirmed(dt, first.name, r.name):
                    continue
                a, b = tally_number(connection, dt, first.name), tally_number(connection, dt, r.name)
                out.append({"where": "ERPNext", "date": r.posting_date, "party": r[party], "amount": abs(flt(r.amount)), "erp_doctype": dt, "first": first.name,
                            "second": r.name, "tally_first": a, "tally_second": b,
                            "todo": "Both are in Tally too: delete the extra one in TallyPrime first" if a and b else "Open the second one and choose which to keep"})
    rows = frappe.get_all("Tally Link", fields=["tally_name", "base_type", "voucher_date", "party", "amount", "erp_doctype", "erp_name"], order_by="voucher_date, creation",
                          limit_page_length=0, filters={"connection": connection, "kind": "Voucher", "is_cancelled": 0, "status": ["!=", "Deleted in Tally"],
                                                        "base_type": ["in", [v for v in VOUCHERS if v not in ("Contra", "Journal")]], "party": ["is", "set"],
                                                        "voucher_date": ["between", [from_date, to_date]]})
    for g in _groups(rows, lambda r: (r.base_type, r.voucher_date, r.party, round(flt(r.amount)))):
        if registry.ledger_type(connection, frappe.db.get_value("Tally Link", {"connection": connection, "kind": "Ledger", "tally_name": g[0].party},
                                                                "tally_parent")) == "Accounts":
            continue  # cash and bank ledgers: many equal amounts a day are normal
        first = g[0]
        for r in g[1:]:
            if r.erp_name and first.erp_name and r.erp_doctype == first.erp_doctype and confirmed(r.erp_doctype, first.erp_name, r.erp_name):
                continue
            out.append({"where": "Tally", "date": r.voucher_date, "party": r.party, "amount": r.amount, "tally_first": first.tally_name, "tally_second": r.tally_name,
                        "erp_doctype": r.erp_doctype or first.erp_doctype, "first": first.erp_name, "second": r.erp_name,
                        "todo": "Check both in TallyPrime. If it is one sale typed twice, delete the extra one there"})
    return out

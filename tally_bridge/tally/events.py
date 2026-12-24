"""Document events. They only add a line to the queue; nothing here talks to Tally or can stop a save or submit."""
import functools

import frappe
from frappe.utils import flt, getdate

from tally_bridge.tally import engine, inward, outward, registry
from tally_bridge.tally.constants import DOCTYPE_MASTER, KIND, TO_TALLY


def _safe(fn):
    @functools.wraps(fn)
    def inner(doc, method=None, *args):
        if frappe.flags.in_tally_sync or frappe.flags.in_install or frappe.flags.in_migrate:
            return
        try:
            fn(doc)
        except Exception:
            frappe.log_error(title=f"Tally Bridge: {method}", reference_doctype=doc.doctype, reference_name=doc.name)

    return inner


def _automatic(conn, data_type):
    r = engine.rule(conn, data_type)
    return bool(r and r.automatic and engine.flows(conn, data_type, TO_TALLY))


def _soon(conn):
    engine.job("dispatch", f"dispatch-{conn.name}", queue="short", conn_name=conn.name)


def keep_tally_gst(doc, method=None):
    """ERPNext 16 rebuilds the item-wise GST table on every save and forgets rows whose amount is fixed. An invoice from
    Tally has such rows, so without this its draft could not be saved or submitted by a person."""
    if not doc.meta.has_field("item_wise_tax_details") or doc.get("_item_wise_tax_details"):
        return
    taxes = {t.name or id(t): t for t in doc.get("taxes") or [] if t.get("dont_recompute_tax")}
    items = {i.name: i for i in doc.get("items") or [] if i.name}
    if taxes:
        doc._item_wise_tax_details = [
            frappe._dict(item=items[r.item_row], tax=taxes[r.tax_row], rate=r.rate, amount=r.amount, taxable_amount=r.taxable_amount)
            for r in doc.get("item_wise_tax_details") or [] if r.tax_row in taxes and r.item_row in items]
        known = {id(r.tax) for r in doc._item_wise_tax_details}
        net = sum(flt(i.amount) for i in doc.items)
        for tax in doc.taxes:  # an amended copy arrives without the table: split the fixed amount again
            if tax.get("dont_recompute_tax") and tax.get("gst_tax_type") and id(tax) not in known:
                rows = inward._gst_detail([{"item_code": i.item_code, "amount": flt(i.amount)} for i in doc.items], flt(tax.tax_amount), net).get("_rows", [])
                doc._item_wise_tax_details += [frappe._dict(item=doc.items[n], tax=tax, rate=rate, amount=part, taxable_amount=value)
                                               for n, (rate, part, value) in enumerate(rows)]


@_safe
def on_submit(doc):
    conn = engine.connection(doc.company)
    if not conn:
        return
    if doc.get("amended_from"):
        # correcting an entry that came from Tally: the corrected copy takes over its Tally voucher
        old = registry.find(conn.name, "Voucher", erp=(doc.doctype, doc.amended_from))
        sent_cancel = frappe.db.exists("Tally Sync Log", {"connection": conn.name, "reference_doctype": doc.doctype,
                                                          "reference_name": doc.amended_from, "action": "Cancel"})
        if old and not old.is_cancelled and not sent_cancel and not registry.find(conn.name, "Voucher", erp=(doc.doctype, doc.name)):
            registry.attach(old.name, doc.doctype, doc.name, f"Amended copy of {doc.amended_from}")
            return
    data_type = outward.data_type_of(doc)
    if not (conn.enabled and _automatic(conn, data_type)) or getdate(doc.posting_date) < getdate(conn.sync_from_date):
        return
    if registry.find(conn.name, "Voucher", erp=(doc.doctype, doc.name)) or outward.tally_reference(doc):
        return
    if not engine.is_matched(conn, doc.posting_date):
        return  # back-dated into a period that was never compared with Tally
    engine.queue_out(conn, doc.doctype, doc.name, "Create", data_type, day=doc.posting_date)
    _soon(conn)


@_safe
def on_cancel(doc):
    conn = engine.connection(doc.company)
    if not conn or not conn.enabled:
        return
    for name in frappe.get_all("Tally Sync Log", pluck="name", filters={
            "connection": conn.name, "direction": TO_TALLY, "reference_doctype": doc.doctype, "reference_name": doc.name,
            "action": "Create", "status": ["in", ["Queued", "Failed", "Needs Review", "Ready"]]}):
        engine.set_log(name, "Skipped", "Cancelled in ERPNext before it reached Tally. Nothing sent.")
    data_type = outward.data_type_of(doc)
    sent = frappe.db.exists("Tally Sync Log", {"connection": conn.name, "direction": TO_TALLY, "reference_doctype": doc.doctype,
                                               "reference_name": doc.name, "action": "Create", "status": ["in", ["Sent", "Synced"]]})
    # Only what ERPNext itself sent is cancelled in Tally. An accountant's own voucher is never touched.
    if sent and engine.flows(conn, data_type, TO_TALLY):
        engine.queue_out(conn, doc.doctype, doc.name, "Cancel", data_type, day=doc.posting_date)
        _soon(conn)


@_safe
def on_trash(doc):
    for name in frappe.get_all("Tally Link", filters={"erp_doctype": doc.doctype, "erp_name": doc.name}, pluck="name", limit_page_length=0):
        link = frappe.db.get_value("Tally Link", name, ["guid", "status"], as_dict=True)
        if link.guid:
            frappe.db.set_value("Tally Link", name, {"status": link.status if link.status == "Deleted in Tally" else "Only in Tally", "erp_doctype": None, "erp_name": None, "matched_by": None})
        else:
            frappe.db.delete("Tally Link", {"name": name})


@_safe
def on_master_update(doc):
    data_type = DOCTYPE_MASTER[doc.doctype]
    if doc.get("is_group") or doc.get("disabled"):
        return
    if doc.doctype == "Account" and doc.account_type in ("Receivable", "Payable"):
        return
    names = [doc.company] if doc.get("company") else frappe.get_all("Tally Connection", filters={"enabled": 1}, pluck="name")
    for name in names:
        conn = engine.connection(name)
        if not conn or not conn.enabled or not _automatic(conn, data_type):
            continue
        link = registry.find(conn.name, KIND[doc.doctype], erp=(doc.doctype, doc.name))
        if link and (doc.doctype not in ("Customer", "Supplier", "Item") or
                     link.erp_hash == registry.digest(outward.master_content(conn, doc.doctype, doc.name))):
            continue
        engine.queue_out(conn, doc.doctype, doc.name, "Alter" if link else "Create", data_type)
        _soon(conn)

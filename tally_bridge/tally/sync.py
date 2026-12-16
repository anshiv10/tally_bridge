"""ERPNext -> Tally sync.

Flow: document Submit/Cancel -> Tally Sync Log (Queued) -> background job sends XML
-> log becomes Synced / Failed. If Tally is closed the log stays Queued and the
scheduler (every 2 minutes) sends it once Tally is reachable again.
"""
from collections import OrderedDict

import frappe
from frappe.utils import flt, getdate, now_datetime

from tally_bridge.tally.client import TallyError, TallyOffline, parse_import_response, ping, post_xml
from tally_bridge.tally.xml_builder import cancel_xml, ledger_xml, voucher_xml

SETTINGS = "Tally Settings"
DOCTYPE_FLAG = {
    "Sales Invoice": "sync_sales_invoice",
    "Purchase Invoice": "sync_purchase_invoice",
    "Payment Entry": "sync_payment_entry",
    "Journal Entry": "sync_journal_entry",
}


# ------------------------------------------------------------------ helpers
def get_settings():
    return frappe.get_cached_doc(SETTINGS)


def voucher_type_for(doc):
    if doc.doctype == "Sales Invoice":
        return "Credit Note" if doc.get("is_return") else "Sales"
    if doc.doctype == "Purchase Invoice":
        return "Debit Note" if doc.get("is_return") else "Purchase"
    if doc.doctype == "Payment Entry":
        return {"Receive": "Receipt", "Pay": "Payment", "Internal Transfer": "Contra"}.get(doc.payment_type, "Journal")
    return "Journal"


def tally_posting_date(doc, s):
    d = getdate(doc.posting_date)
    # Tally Education Mode accepts only the 1st, 2nd and 31st of a month
    return d.replace(day=1) if s.education_mode else d


def should_sync(doc, s):
    if not s.enabled or not s.get(DOCTYPE_FLAG.get(doc.doctype, "")):
        return False
    if s.company and doc.company != s.company:
        return False
    if s.sync_from_date and getdate(doc.posting_date) < getdate(s.sync_from_date):
        return False
    return True


def set_doc_status(doctype, name, status, voucher_no=None, log=None, synced=False):
    if not frappe.get_meta(doctype).has_field("tally_sync_status"):
        return
    values = {"tally_sync_status": status}
    if voucher_no is not None:
        values["tally_voucher_no"] = voucher_no
    if log:
        values["tally_sync_log"] = log
    if synced:
        values["tally_synced_on"] = now_datetime()
    frappe.db.set_value(doctype, name, values, update_modified=False)


def party_ledger_name(party_type, party):
    field = "customer_name" if party_type == "Customer" else "supplier_name"
    return frappe.db.get_value(party_type, party, field) or party


# ------------------------------------------------------------------ doc events
def on_submit(doc, method=None):
    s = get_settings()
    if should_sync(doc, s):
        queue(doc, "Create")


def on_cancel(doc, method=None):
    s = get_settings()
    if not s.enabled:
        return
    filters = {"reference_doctype": doc.doctype, "reference_name": doc.name, "action": "Create"}
    if frappe.db.exists("Tally Sync Log", {**filters, "status": "Synced"}):
        queue(doc, "Cancel")
        return
    # never reached Tally: nothing to cancel there
    for name in frappe.get_all("Tally Sync Log", filters={**filters, "status": ["in", ["Queued", "Failed"]]}, pluck="name"):
        frappe.db.set_value("Tally Sync Log", name, {"status": "Skipped",
                            "message": "Cancelled in ERPNext before it reached Tally. Nothing sent."})
    set_doc_status(doc.doctype, doc.name, "Skipped")


def queue(doc, action):
    log = frappe.get_doc({
        "doctype": "Tally Sync Log",
        "reference_doctype": doc.doctype,
        "reference_name": doc.name,
        "action": action,
        "voucher_type": voucher_type_for(doc),
        "status": "Queued",
        "message": "Waiting to be sent to Tally",
    }).insert(ignore_permissions=True)
    set_doc_status(doc.doctype, doc.name, "Queued", log=log.name)
    frappe.enqueue("tally_bridge.tally.sync.process_log", queue="short", log_name=log.name,
                   enqueue_after_commit=True)
    return log


# ------------------------------------------------------------------ workers
def process_pending():
    s = get_settings()
    if not s.enabled:
        return
    for name in frappe.get_all("Tally Sync Log", filters={"status": "Queued"}, order_by="creation asc",
                               pluck="name", limit=50):
        if process_log(name) == "offline":
            break  # Tally still closed; try again on the next run


def process_log(log_name):
    log = frappe.get_doc("Tally Sync Log", log_name)
    if log.status not in ("Queued", "Failed"):
        return log.status
    s = get_settings()
    log.attempts = (log.attempts or 0) + 1
    log.last_attempt = now_datetime()
    result = None
    try:
        if log.action == "Create":
            _push_create(log, s)
        else:
            _push_cancel(log, s)
    except TallyOffline as e:
        log.status = "Queued"
        log.message = f"{e}. It will be sent automatically when Tally is open."
        set_doc_status(log.reference_doctype, log.reference_name, "Queued")
        result = "offline"
    except TallyError as e:
        log.status = "Failed"
        log.message = str(e)
        set_doc_status(log.reference_doctype, log.reference_name, "Failed")
    except Exception:
        log.status = "Failed"
        log.message = frappe.get_traceback()[-1500:]
        set_doc_status(log.reference_doctype, log.reference_name, "Failed")
    log.save(ignore_permissions=True)
    frappe.db.commit()
    return result or log.status


def build_lines(doc, s):
    gles = frappe.get_all(
        "GL Entry",
        filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
        fields=["account", "party_type", "party", "debit", "credit"],
        order_by="creation asc",
    )
    if not gles:
        raise TallyError(f"No GL Entries found for {doc.doctype} {doc.name}.")
    mapping = {row.account: row.tally_ledger for row in s.ledger_mapping}
    totals, party_flags, missing, party = OrderedDict(), {}, set(), None
    for g in gles:
        if g.party_type in ("Customer", "Supplier") and g.party:
            ledger = party_ledger_name(g.party_type, g.party)
            party_flags[ledger] = True
            party = party or (g.party_type, g.party, ledger)
        else:
            ledger = mapping.get(g.account)
            if not ledger:
                missing.add(g.account)
                continue
        totals[ledger] = totals.get(ledger, 0) + flt(g.debit) - flt(g.credit)
    if missing:
        raise TallyError("Map these accounts to a Tally ledger in Tally Settings, then Retry: "
                         + ", ".join(sorted(missing)))
    lines = [(l, flt(a, 2), party_flags.get(l, False)) for l, a in totals.items() if abs(flt(a, 2)) >= 0.01]
    if abs(sum(a for _, a, _ in lines)) > 0.02:
        raise TallyError("Debit and credit do not match after mapping. Check Tally Settings mapping.")
    lines.sort(key=lambda x: (x[1] < 0,))  # debits first
    return lines, party


def ensure_party_ledger(party, s):
    party_type, party_id, ledger = party
    parent = s.customer_group if party_type == "Customer" else s.supplier_group
    gstin = None
    if frappe.get_meta(party_type).has_field("gstin"):
        gstin = frappe.db.get_value(party_type, party_id, "gstin")
    resp = post_xml(s.tally_url, ledger_xml(s.tally_company, ledger, parent, gstin=gstin), s.timeout or 15)
    r = parse_import_response(resp)
    if r["errors"] and "exist" not in r["line_error"].lower():
        raise TallyError(f"Could not create ledger '{ledger}' in Tally: {r['line_error'] or resp[:300]}")


def _push_create(log, s):
    doc = frappe.get_doc(log.reference_doctype, log.reference_name)
    lines, party = build_lines(doc, s)
    if party:
        ensure_party_ledger(party, s)
    narration = f"From ERPNext {doc.doctype} {doc.name}"
    xml = voucher_xml(s.tally_company, log.voucher_type, doc.name, tally_posting_date(doc, s),
                      party[2] if party else None, narration, lines,
                      remote_id=f"ERPNext-{doc.doctype}-{doc.name}")
    log.request_xml = xml
    resp = post_xml(s.tally_url, xml, s.timeout or 15)
    log.response_xml = resp
    r = parse_import_response(resp)
    if r["errors"] or r["exceptions"] or not (r["created"] or r["altered"] or r["combined"]):
        raise TallyError(r["line_error"] or "Tally did not accept the voucher. See Response from Tally below.")
    log.status = "Synced"
    log.tally_voucher_no = doc.name
    log.tally_master_id = str(r["last_vch_id"] or "")
    log.message = f"Created in Tally as {log.voucher_type} voucher {doc.name}"
    set_doc_status(doc.doctype, doc.name, "Synced", voucher_no=doc.name, log=log.name, synced=True)


def _push_cancel(log, s):
    doc = frappe.get_doc(log.reference_doctype, log.reference_name)
    created = frappe.db.get_value(
        "Tally Sync Log",
        {"reference_doctype": doc.doctype, "reference_name": doc.name, "action": "Create", "status": "Synced"},
        ["tally_master_id", "voucher_type"], as_dict=True,
    )
    xml = cancel_xml(s.tally_company, (created and created.voucher_type) or log.voucher_type,
                     tally_posting_date(doc, s), number=doc.name,
                     master_id=(created and created.tally_master_id) or None)
    log.request_xml = xml
    resp = post_xml(s.tally_url, xml, s.timeout or 15)
    log.response_xml = resp
    r = parse_import_response(resp)
    if r["errors"] or r["exceptions"] or not (r["cancelled"] or r["altered"] or r["deleted"] or r["combined"]):
        raise TallyError(r["line_error"] or "Tally did not cancel the voucher. See Response from Tally below.")
    log.status = "Cancelled in Tally"
    log.tally_voucher_no = doc.name
    log.message = f"Voucher {doc.name} cancelled in Tally"
    set_doc_status(doc.doctype, doc.name, "Cancelled in Tally", log=log.name, synced=True)


# ------------------------------------------------------------------ buttons
@frappe.whitelist()
def retry(log_name):
    frappe.only_for(("System Manager", "Accounts Manager"))
    frappe.db.set_value("Tally Sync Log", log_name, "status", "Queued")
    return process_log(log_name)


@frappe.whitelist()
def send_now(doctype, name):
    frappe.only_for(("System Manager", "Accounts Manager"))
    doc = frappe.get_doc(doctype, name)
    if doc.docstatus != 1:
        frappe.throw("Only submitted documents can be sent to Tally.")
    if frappe.db.exists("Tally Sync Log", {"reference_doctype": doctype, "reference_name": name,
                                           "action": "Create", "status": "Synced"}):
        frappe.throw("Already in Tally. Not sent again, so no duplicate is created.")
    pending = frappe.db.get_value("Tally Sync Log", {"reference_doctype": doctype, "reference_name": name,
                                                     "action": "Create", "status": ["in", ["Queued", "Failed"]]})
    log_name = pending or queue(doc, "Create").name
    return process_log(log_name)


@frappe.whitelist()
def process_queue_now():
    frappe.only_for(("System Manager", "Accounts Manager"))
    process_pending()
    return frappe.db.count("Tally Sync Log", {"status": "Queued"})


@frappe.whitelist()
def test_connection():
    frappe.only_for(("System Manager", "Accounts Manager"))
    s = get_settings()
    try:
        return {"ok": True, "message": ping(s.tally_url)}
    except TallyOffline as e:
        return {"ok": False, "message": str(e)}


@frappe.whitelist()
def create_mapped_ledgers():
    """Creates every mapped ledger (rows that have a Tally Group) in Tally."""
    frappe.only_for(("System Manager", "Accounts Manager"))
    s = get_settings()
    done, failed = [], []
    for row in s.ledger_mapping:
        if not row.tally_group:
            continue
        resp = post_xml(s.tally_url, ledger_xml(s.tally_company, row.tally_ledger, row.tally_group), s.timeout or 15)
        r = parse_import_response(resp)
        if r["errors"] and "exist" not in r["line_error"].lower():
            failed.append(f"{row.tally_ledger}: {r['line_error'] or 'error'}")
        else:
            done.append(row.tally_ledger)
    return {"done": done, "failed": failed}

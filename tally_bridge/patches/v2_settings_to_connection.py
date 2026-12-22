"""Version 1 kept one company in 'Tally Settings'. Version 2 has one 'Tally Connection' per company."""
import frappe

from tally_bridge.tally import registry


def execute():
    old = dict(frappe.db.sql("select field, value from tabSingles where doctype='Tally Settings'"))
    company = old.get("company")
    if not company or not old.get("tally_company") or frappe.db.exists("Tally Connection", company):
        return
    conn = frappe.get_doc({
        "doctype": "Tally Connection", "company": company, "tally_company": old["tally_company"], "enabled": 0, "mode": "Direct",
        "tally_url": old.get("tally_url"), "timeout": max(int(old.get("timeout") or 0), 60), "education_mode": int(old.get("education_mode") or 0),
        "sync_from_date": old.get("sync_from_date") or frappe.db.sql("select min(year_start_date) from `tabFiscal Year`")[0][0],
        "customer_group": old.get("customer_group") or "Sundry Debtors", "supplier_group": old.get("supplier_group") or "Sundry Creditors",
    })
    if frappe.db.table_exists("Tally Ledger Mapping"):
        for r in frappe.db.sql("select account, tally_ledger, tally_group from `tabTally Ledger Mapping` where parenttype='Tally Settings' order by idx", as_dict=True):
            conn.append("ledger_mapping", r)
    conn.insert(ignore_permissions=True)
    on = {"Sales Invoice": ("Sales", "Credit Note"), "Purchase Invoice": ("Purchase", "Debit Note"),
          "Payment Entry": ("Receipt", "Payment", "Contra"), "Journal Entry": ("Journal",)}
    for dt, types in on.items():
        if int(old.get("sync_" + frappe.scrub(dt)) or 0):
            for r in conn.rules:
                if r.data_type in types:
                    r.direction, r.automatic = "ERPNext to Tally", 1
    conn.save(ignore_permissions=True)
    # what version 1 already sent must never be sent again
    for r in frappe.db.sql("""select reference_doctype dt, reference_name name, voucher_type, tally_master_id from `tabTally Sync Log`
            where action='Create' and status='Synced' and ifnull(connection,'')=''""", as_dict=True):
        if frappe.db.exists(r.dt, r.name):
            d = frappe.db.get_value(r.dt, r.name, ["posting_date", "docstatus"], as_dict=True)
            registry.register_sent(company, "Voucher", r.name, r.dt, r.name, voucher_type=r.voucher_type, base_type=r.voucher_type,
                                   voucher_date=d.posting_date.replace(day=1) if conn.education_mode else d.posting_date,
                                   master_id=int(r.tally_master_id or 0), is_cancelled=int(d.docstatus == 2))
    frappe.db.sql("update `tabTally Sync Log` set connection=%s, direction='ERPNext to Tally' where ifnull(connection,'')=''", company)

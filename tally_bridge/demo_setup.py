"""One-time demo setup for tally_bridge. Run with:
bench --site harshiv execute tally_bridge.demo_setup.run --kwargs "{'tally_url':'http://172.31.32.1:9000','tally_company':'AnShiv Enterprises'}"
"""
import frappe
from frappe.utils import nowdate


def p(*a):
    print("[demo]", *a, flush=True)


def _company():
    c = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")
    p("ERPNext company:", c)
    return c


def run(tally_url, tally_company, make_invoice=1):
    frappe.set_user("Administrator")
    from tally_bridge.tally import sync
    from tally_bridge.tally_bridge.doctype.tally_settings.tally_settings import suggest_mapping

    company = _company()
    fy_start = frappe.db.get_value("Fiscal Year", {"year_start_date": ["<=", nowdate()],
                                                    "year_end_date": [">=", nowdate()]}, "year_start_date")

    # 1. Tally Settings
    s = frappe.get_single("Tally Settings")
    s.tally_url = tally_url
    s.tally_company = tally_company
    s.company = company
    s.sync_from_date = fy_start or "2026-04-01"
    s.education_mode = 1
    s.enabled = 0
    s.sync_sales_invoice = s.sync_purchase_invoice = s.sync_payment_entry = 1
    have = {r.account for r in s.ledger_mapping}
    for row in suggest_mapping(company):
        if row["account"] not in have:
            s.append("ledger_mapping", row)
    s.save()
    frappe.db.commit()
    p("Mapping rows:", len(s.ledger_mapping))
    for r in s.ledger_mapping:
        p(f"   {r.account}  ->  {r.tally_ledger}  ({r.tally_group})")

    # 2. Connection + ledgers in Tally
    t = sync.test_connection()
    p("Test connection:", t)
    if not t.get("ok"):
        p("STOP: Tally not reachable. Open TallyPrime with the company loaded and run again.")
        return
    res = sync.create_mapped_ledgers()
    p("Ledgers ready in Tally:", ", ".join(res["done"]) or "-")
    if res["failed"]:
        p("Ledgers FAILED:", "; ".join(res["failed"]))

    s.reload()
    s.enabled = 1
    s.save()
    frappe.db.commit()
    p("Tally Sync ENABLED")

    # 3. Activity tracking: fast values for a live demo
    a = frappe.get_single("Activity Tracking Settings")
    a.enabled, a.ping_minutes, a.idle_minutes = 1, 1, 2
    a.save()
    frappe.db.commit()
    p("Activity Tracking: ping 1 min, idle 2 min")

    # 4. Test Sales Invoice -> Tally
    if int(make_invoice):
        _test_invoice(company)


def _test_invoice(company):
    from tally_bridge.tally import sync
    cust = frappe.db.get_value("Customer", {"disabled": 0}, "name")
    if not cust:
        cust = frappe.get_doc({"doctype": "Customer", "customer_name": "Demo Customer",
                               "customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
                               "territory": frappe.db.get_value("Territory", {"is_group": 0}, "name")}).insert().name
    item = frappe.db.get_value("Item", {"disabled": 0, "is_sales_item": 1, "has_variants": 0}, "name")
    if not item:
        item = frappe.get_doc({"doctype": "Item", "item_code": "DEMO-ITEM", "item_name": "Demo Item",
                               "item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
                               "stock_uom": "Nos", "is_stock_item": 0}).insert().name
    si = frappe.new_doc("Sales Invoice")
    si.company = company
    si.customer = cust
    si.posting_date = si.due_date = nowdate()
    si.set_posting_time = 1
    si.update_stock = 0
    si.append("items", {"item_code": item, "qty": 2, "rate": 1000})
    tmpl = frappe.db.get_value("Sales Taxes and Charges Template", {"company": company, "disabled": 0}, "name")
    if tmpl:
        si.taxes_and_charges = tmpl
    si.set_missing_values()
    if tmpl:
        si.set_taxes()
    si.calculate_taxes_and_totals()
    si.insert()
    si.submit()
    frappe.db.commit()
    p(f"Submitted {si.name}: customer {cust}, item {item}, grand total {si.rounded_total or si.grand_total}, taxes {tmpl or 'none'}")

    log = frappe.db.get_value("Tally Sync Log", {"reference_name": si.name, "action": "Create"}, "name")
    if log:
        import time
        for _ in range(15):  # let the background worker send it first
            frappe.db.rollback()
            if frappe.db.get_value("Tally Sync Log", log, "status") != "Queued":
                break
            time.sleep(1)
        if frappe.db.get_value("Tally Sync Log", log, "status") == "Queued":
            sync.process_log(log)
            frappe.db.commit()
        st, msg = frappe.db.get_value("Tally Sync Log", log, ["status", "message"])
        p(f"Tally Sync Log {log}: {st} | {msg}")
        if st == "Synced":
            p("SUCCESS: open TallyPrime > Day Book > F2 date 1-Dec-2026 to see voucher", si.name)
        elif st == "Failed":
            resp = frappe.db.get_value("Tally Sync Log", log, "response_xml") or ""
            p("Tally response:", resp[:800])
    else:
        p("No Tally Sync Log created (check Tally Settings company / Sync From Date)")

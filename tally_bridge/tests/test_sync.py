"""End to end: real ERPNext documents against the stand-in Tally.
bench --site <test site> run-tests --module tally_bridge.tests.test_sync
Never run on a live site."""
import base64
import gzip
import unittest
from collections import OrderedDict
from unittest.mock import patch

import frappe
from frappe.utils import flt, getdate

from tally_bridge.api import actions, connector
from tally_bridge.tally import engine, registry
from tally_bridge.tally.client import parse_import_response
from tally_bridge.tests.fake_tally import FakeTally

CO, ABBR = "TB Pharma", "TBP"
SALES, SGST, CGST, IGST = "Sales", "Output SGST", "Output CGST", "Output IGST"
V = ["sales", "credit_note", "purchase", "debit_note", "receipt", "payment", "contra", "journal"]
M = ["accounts", "cost_centers", "customers", "suppliers", "units", "item_groups", "warehouses", "items"]


class Queue:
    """Runs background jobs one after the other, as a worker would."""

    def __init__(self):
        self.jobs = OrderedDict()

    def add(self, method, key, queue=None, **kw):
        self.jobs.setdefault(key, (method, kw))

    def drain(self):
        n = 0
        while self.jobs:
            _k, (method, kw) = self.jobs.popitem(last=False)
            getattr(engine, method)(**kw)
            n += 1
            assert n < 5000, "jobs never end"


def make(dt, submit=False, **kw):
    d = frappe.get_doc({"doctype": dt, **kw})
    d.flags.legacy_import = True  # textile_erp, when installed, must not add GST to these plain test invoices
    d.insert(ignore_permissions=True)
    if submit:
        d.submit()
    return d


def ensure(dt, name, **kw):
    return frappe.get_doc(dt, name) if frappe.db.exists(dt, name) else make(dt, **kw)


class TestSync(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        frappe.set_user("Administrator")
        if not frappe.db.exists("Company", CO):
            make("Company", company_name=CO, abbr=ABBR, default_currency="INR", country="India", chart_of_accounts="Standard",
                 gstin="27AAQCA8719H1Z6", gst_category="Registered Regular")
        if not frappe.db.exists("Fiscal Year", {"year_start_date": "2026-04-01"}):
            make("Fiscal Year", year="2026-27", year_start_date="2026-04-01", year_end_date="2027-03-31", companies=[{"company": CO}])
        if not frappe.db.exists("Address", {"address_title": CO}):
            make("Address", address_title=CO, address_type="Billing", address_line1="FC Road", city="Pune", state="Maharashtra", pincode="411004",
                 country="India", gstin="27AAQCA8719H1Z6", gst_category="Registered Regular", is_your_company_address=1,
                 links=[{"link_doctype": "Company", "link_name": CO}])
        if not frappe.db.exists("GST HSN Code", "30049099"):
            make("GST HSN Code", hsn_code="30049099", description="Medicines")
        ensure("Territory", "India", territory_name="India")
        frappe.db.set_default("currency", "INR")
        for d, f in (("Global Defaults", "default_currency"),):
            frappe.db.set_single_value(d, f, "INR")
        ensure("Item", "TB Service", item_code="TB Service", item_name="TB Service", item_group="Services", stock_uom="Nos", is_stock_item=0, gst_hsn_code="30049099")
        if not frappe.get_meta("Sales Invoice").has_field("custom_tally_voucher_ref"):
            from frappe.custom.doctype.custom_field.custom_field import create_custom_field
            create_custom_field("Sales Invoice", {"fieldname": "custom_tally_voucher_ref", "label": "Tally Voucher Ref", "fieldtype": "Data", "unique": 1, "insert_after": "remarks"})
        frappe.db.commit()

    def setUp(self):
        self.q = Queue()
        p = patch.object(engine, "job", self.q.add)
        p.start()
        self.addCleanup(p.stop)
        self.wipe()
        self.t = FakeTally("Test Co")
        self.addCleanup(self.t.stop)
        self.conn = self.connect()

    def wipe(self):
        """Leaves the company, removes its transactions and everything this app knows."""
        for dt in ("Payment Entry", "Journal Entry", "Sales Invoice", "Purchase Invoice"):
            for n in frappe.get_all(dt, filters={"company": CO}, pluck="name", limit_page_length=0):
                frappe.db.delete(dt, {"name": n})
                for f in frappe.get_meta(dt).get_table_fields():
                    frappe.db.delete(f.options, {"parent": n})
        for dt in ("GL Entry", "Payment Ledger Entry"):
            frappe.db.delete(dt, {"company": CO})
        for dt in ("Tally Link", "Tally Request", "Tally Run", "Tally Sync Log", "Tally Connection", "Tally Sync Rule", "Tally Ledger Mapping", "Tally Voucher Type"):
            frappe.db.delete(dt)
        for dt in ("Customer", "Supplier", "Item"):
            for n in frappe.get_all(dt, filters={"name": ["like", "TB %"]}, pluck="name"):
                if n != "TB Service":
                    frappe.db.delete(dt, {"name": n})
        frappe.db.delete("Address", {"address_title": ["like", "TB %"], "name": ["not like", f"{CO}%"]})
        frappe.db.delete("Dynamic Link", {"link_name": ["like", "TB %"], "link_doctype": ["!=", "Company"]})
        frappe.db.delete("Account", {"company": CO, "account_name": ["like", "TB %"]})
        frappe.clear_cache()
        frappe.db.commit()

    def connect(self, **kw):
        c = frappe.get_doc({"doctype": "Tally Connection", "company": CO, "tally_company": "Test Co", "enabled": 1, "mode": "Direct", "tally_url": self.t.url,
                            "sync_from_date": "2026-04-01", "timeout": 15, "service_item": "TB Service", **kw})
        for a, ledger, hide in ((f"Stock Received But Not Billed - {ABBR}", "Purchase", 0), (f"Cost of Goods Sold - {ABBR}", None, 1), (f"Stock In Hand - {ABBR}", None, 1),
                                (f"Round Off - {ABBR}", "Round Off", 0), (f"Output Tax SGST - {ABBR}", SGST, 0), (f"Output Tax CGST - {ABBR}", CGST, 0),
                                (f"Output Tax IGST - {ABBR}", IGST, 0), (f"Input Tax SGST - {ABBR}", "Input SGST", 0), (f"Input Tax CGST - {ABBR}", "Input CGST", 0)):
            if frappe.db.exists("Account", a):
                c.append("ledger_mapping", {"account": a, "tally_ledger": ledger, "not_in_tally": hide})
        return c.insert()

    def rules(self, automatic=1, direction="Both ways", types=None, **kw):
        c = frappe.get_doc("Tally Connection", CO)
        for r in c.rules:
            if types is None or r.data_type in types:
                r.direction, r.automatic = direction, automatic
                r.update(kw)
        c.save()
        frappe.db.commit()

    def seed(self, customers=("TB Asha", "TB Ravi")):
        """A Tally company as an accountant would keep it."""
        t = self.t
        t.add("Group", "Pune Customers", "Sundry Debtors")
        for n, g in ((SALES, "Sales Accounts"), ("Purchase", "Purchase Accounts"), (SGST, "Duties & Taxes"), (CGST, "Duties & Taxes"), (IGST, "Duties & Taxes"),
                     ("Input SGST", "Duties & Taxes"), ("Input CGST", "Duties & Taxes"), ("Round Off", "Indirect Expenses"), ("TB Courier", "Indirect Incomes"),
                     ("TB HDFC Bank", "Bank Accounts"), ("TB Office Rent", "Indirect Expenses")):
            t.add("Ledger", n, g)
        for c in customers:
            t.add("Ledger", c, "Pune Customers", "<LEDSTATENAME>Maharashtra</LEDSTATENAME><COUNTRYOFRESIDENCE>India</COUNTRYOFRESIDENCE><PINCODE>411001</PINCODE>"
                  "<ADDRESS.LIST><ADDRESS>12 MG Road</ADDRESS><ADDRESS>Pune</ADDRESS></ADDRESS.LIST>")
        t.add("Ledger", "TB Hetero", "Sundry Creditors", "<LEDSTATENAME>Maharashtra</LEDSTATENAME><COUNTRYOFRESIDENCE>India</COUNTRYOFRESIDENCE><PINCODE>411001</PINCODE>"
              "<PARTYGSTIN>27AABCH1234F1Z2</PARTYGSTIN><ADDRESS.LIST><ADDRESS>Plot 1</ADDRESS><ADDRESS>Pune</ADDRESS></ADDRESS.LIST>")
        t.add("Unit", "Nos")
        t.add("Stock Group", "TB Medicines", "\x04 Primary")
        t.add("Stock Item", "TB Lavir 150", "TB Medicines", "<BASEUNITS>Nos</BASEUNITS><HSNDETAILS.LIST><APPLICABLEFROM>20260401</APPLICABLEFROM><HSNCODE>30049099</HSNCODE></HSNDETAILS.LIST>")

    def sale(self, no="1", day="20260410", party="TB Asha", net=1000.0, qty=3, courier=0.0, **kw):
        tax = round(net * 0.025, 2)
        total = round(net + 2 * tax + courier, 2)
        lines = [(party, total, ((f"INV/{no}", "New Ref", total),)), (SGST, -tax), (CGST, -tax)]
        if courier:
            lines.append(("TB Courier", -courier))
        return self.t.add_voucher("Sales", f"INV/{no}", day, party, lines, [("TB Lavir 150", qty, "Nos", -net, SALES)], state="Maharashtra", **kw)

    def run_(self, action, direction="Tally to ERPNext", ticks=(*M, *V), a="2026-04-01", b="2027-03-31", **kw):
        r = make("Tally Run", connection=CO, direction=direction, from_date=a, to_date=b, **{k: 1 for k in ticks}, **kw)
        frappe.db.commit()
        actions.start_run(r.name, action)
        self.q.drain()
        r.reload()
        return r

    def again(self, r, action):
        actions.start_run(r.name, action)
        self.q.drain()
        r.reload()
        return r

    def logs(self, run=None, **f):
        return frappe.get_all("Tally Sync Log", filters={**({"run": run.name} if run else {}), **f}, fields=["*"], order_by="creation")

    def si(self, customer="TB Asha", rate=100, qty=2, day="2026-05-05", submit=True, **kw):
        ensure("Customer", customer, customer_name=customer, customer_group="Individual", territory="India")
        return make("Sales Invoice", submit, company=CO, customer=customer, currency="INR", conversion_rate=1, price_list_currency="INR", plc_conversion_rate=1, posting_date=day, set_posting_time=1, due_date=day, place_of_supply="27-Maharashtra",
                    items=[{"item_code": "TB Service", "qty": qty, "rate": rate, "income_account": f"Sales - {ABBR}"}], disable_rounded_total=1, **kw)

    # ============================================================== Tally -> ERPNext
    def test_01_migration_test_run_then_real_then_repeat(self):
        self.seed()
        self.sale("1", courier=120)
        self.sale("2", party="TB Ravi", net=209.53, qty=7)
        self.t.add_voucher("Receipt", "R1", "20260412", "TB Asha", [("TB Asha", -1170.0, (("INV/1", "Agst Ref", -1170.0),)), ("TB HDFC Bank", 1170.0)])
        self.t.add_voucher("Contra", "C1", "20260413", "Cash", [("Cash", 500.0), ("TB HDFC Bank", -500.0)])
        self.t.add_voucher("Journal", "J1", "20260414", "", [("TB Office Rent", 900.0), ("TB Hetero", -900.0)])
        self.t.add_voucher("Purchase", "P1", "20260415", "TB Hetero", [("TB Hetero", -525.0), ("Input SGST", 12.5), ("Input CGST", 12.5)],
                           [("TB Lavir 150", 5, "Nos", 500.0, "Purchase")], reference="H-77")
        self.t.add_voucher("Stock Journal", "SJ1", "20260415", "", [])
        r = self.run_("Test")
        bad = [(x.data_type, x.tally_voucher_no, x.message) for x in self.logs(r) if x.status == "Failed"]
        self.assertFalse(bad)
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), 0, "a test must leave nothing behind")
        self.assertFalse(frappe.db.exists("Customer", "TB Asha"))
        r = self.again(r, "Run")
        self.assertFalse([(x.data_type, x.tally_voucher_no, x.message) for x in self.logs(r) if x.status in ("Failed", "Needs Review")])
        inv = frappe.get_doc("Sales Invoice", {"company": CO, "custom_tally_voucher_ref": "INV/1"})
        self.assertEqual((inv.docstatus, inv.grand_total, str(inv.posting_date)), (0, 1170.0, "2026-04-10"))
        odd = frappe.get_doc("Sales Invoice", {"company": CO, "custom_tally_voucher_ref": "INV/2"})
        self.assertEqual(odd.grand_total, 220.01)
        self.assertEqual(frappe.db.get_value("Purchase Invoice", {"company": CO}, ["grand_total", "bill_no"]), (525.0, "H-77"))
        self.assertEqual(frappe.db.get_value("Payment Entry", {"company": CO, "payment_type": "Receive"}, "paid_amount"), 1170.0)
        self.assertEqual(frappe.db.get_value("Payment Entry", {"company": CO, "payment_type": "Internal Transfer"}, "paid_amount"), 500.0)
        self.assertEqual(frappe.db.get_value("Journal Entry", {"company": CO}, "total_debit"), 900.0)
        self.assertEqual(frappe.db.get_value("Supplier", "TB Hetero", "gstin"), "27AABCH1234F1Z2")
        n = {d: frappe.db.count(d, {"company": CO}) for d in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry")}
        self.assertIn("Stock Journal", r.message)
        r2 = self.run_("Run")
        self.assertEqual(n, {d: frappe.db.count(d, {"company": CO}) for d in n}, "a second run must create nothing")
        self.assertEqual(r2.failed_count + r2.review_count, 0)

    def test_02_submitted_import_posts_exactly_tally(self):
        self.seed()
        self.sale("1", courier=120, qty=4)
        r = self.run_("Run", import_as="Submitted")
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        n = frappe.db.get_value("Sales Invoice", {"company": CO, "docstatus": 1})
        gl = {g.account: flt(g.debit - g.credit, 2) for g in frappe.get_all("GL Entry", filters={"voucher_no": n}, fields=["account", "debit", "credit"])}
        self.assertEqual(gl[f"Sales - {ABBR}"], -1000.0)
        self.assertEqual(gl[f"Output Tax SGST - {ABBR}"], -25.0)
        self.assertEqual(sum(v for v in gl.values() if v > 0), 1170.0)
        # GST reports still see 2.5% + 2.5%
        self.assertEqual(frappe.db.get_value("Sales Invoice Item", {"parent": n}, ["cgst_rate", "cgst_amount", "taxable_value"]), (2.5, 25.0, 1000.0))

    def test_10_imported_draft_can_be_saved_and_submitted_by_a_person(self):
        self.seed()
        self.sale("1", net=1234.56, qty=4, courier=120)
        self.run_("Run")
        inv = frappe.get_doc("Sales Invoice", {"company": CO})
        total = inv.grand_total
        for step in ("save", "save", "submit"):
            inv = frappe.get_doc("Sales Invoice", inv.name)
            getattr(inv, step)()
        inv.reload()
        self.assertEqual((inv.docstatus, inv.grand_total), (1, total))
        self.assertEqual((inv.items[0].cgst_rate, inv.items[0].cgst_amount), (2.5, 30.86))

    def test_11_sale_without_gst_stays_without_gst(self):
        self.seed()
        self.t.add_voucher("Sales", "INV/N", "20260410", "TB Asha", [("TB Asha", 200.0), (SALES, -200.0)], state="Maharashtra")
        r = self.run_("Run")
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        self.assertEqual(frappe.db.get_value("Sales Invoice", {"company": CO}, ["grand_total", "total_taxes_and_charges"]), (200.0, 0.0))

    def test_12_gst_mapping_is_suggested_and_shared_ledgers_work(self):
        """Tally companies often keep one CGST and one SGST ledger for both sales and purchases."""
        self.seed()
        for n in ("CGST", "SGST"):
            self.t.add("Ledger", n, "Duties & Taxes")
        for n in (SGST, CGST, "Input SGST", "Input CGST"):
            del self.t.masters["Ledger"][n.lower()]
        c = frappe.get_doc("Tally Connection", CO)
        c.set("ledger_mapping", [r for r in c.ledger_mapping if "Tax" not in r.account])
        c.save()
        self.run_("Match")
        rows = {r["account"]: r["tally_ledger"] for r in actions.suggest_mapping(CO)}
        self.assertEqual((rows[f"Output Tax CGST - {ABBR}"], rows[f"Input Tax SGST - {ABBR}"], rows[f"Output Tax IGST - {ABBR}"]), ("CGST", "SGST", IGST))
        c = frappe.get_doc("Tally Connection", CO)
        have = {r.account for r in c.ledger_mapping}
        for a, ledger in rows.items():
            if ledger and a not in have:
                c.append("ledger_mapping", {"account": a, "tally_ledger": ledger})
        c.save()
        self.t.add_voucher("Sales", "S1", "20260410", "TB Asha", [("TB Asha", 105.0), ("CGST", -2.5), ("SGST", -2.5)], [("TB Lavir 150", 1, "Nos", -100.0, SALES)],
                           state="Maharashtra")
        self.t.add_voucher("Purchase", "P1", "20260411", "TB Hetero", [("TB Hetero", -105.0), ("CGST", 2.5), ("SGST", 2.5)],
                           [("TB Lavir 150", 1, "Nos", 100.0, "Purchase")], reference="H1")
        r = self.run_("Run")
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        self.assertIn(f"Input Tax CGST - {ABBR}", frappe.get_all("Purchase Taxes and Charges", filters={"parenttype": "Purchase Invoice", "base_tax_amount": 2.5}, pluck="account_head"))

    def test_13_expense_bill_as_journal(self):
        self.seed()
        self.t.add_voucher("Purchase", "P9", "20260411", "TB Hetero", [("TB Hetero", -118.0), ("TB Office Rent", 100.0), ("Input SGST", 9.0), ("Input CGST", 9.0)])
        frappe.db.set_value("Tally Connection", CO, "expense_bills", "Journal Entry")
        r = self.run_("Run")
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        self.assertEqual(frappe.db.get_value("Journal Entry", {"company": CO}, "total_debit"), 118.0)
        self.run_("Run")
        self.assertEqual(frappe.db.count("Journal Entry", {"company": CO}), 1)

    def test_03_existing_entries_are_linked_not_copied(self):
        self.seed()
        self.si()  # so the customer exists
        a = self.si(rate=100, qty=2, day="2026-05-05", custom_tally_voucher_ref="INV/900")
        b = self.si(customer="TB Ravi", rate=70, qty=1, day="2026-05-06")
        self.t.add_voucher("Sales", "INV/900", "20260505", "TB Asha", [("TB Asha", 200.0), (SALES, -200.0)])
        self.t.add_voucher("Sales", "INV/901", "20260506", "TB Ravi", [("TB Ravi", 70.0), (SALES, -70.0)])
        self.t.add_voucher("Sales", "INV/902", "20260508", "TB Ravi", [("TB Ravi", 70.0), (SALES, -70.0)])  # near b, not the same day
        before = frappe.db.count("Sales Invoice", {"company": CO})
        r = self.run_("Match")
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), before)
        link = lambda no: frappe.db.get_value("Tally Link", {"tally_name": no}, "erp_name")
        self.assertEqual((link("INV/900"), link("INV/901"), link("INV/902")), (a.name, b.name, None))
        self.assertTrue(frappe.db.get_value("Tally Connection", CO, "matched_on"))
        r = self.run_("Run")
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), before + 1)
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])

    def test_04_uncertain_match_asks_and_can_be_confirmed(self):
        self.seed()
        inv = self.si(day="2026-05-05")
        self.t.add_voucher("Sales", "INV/5", "20260507", "TB Asha", [("TB Asha", 200.0), (SALES, -200.0)])
        r = self.run_("Run")
        log = self.logs(r, status="Needs Review")[0]
        self.assertEqual(log.suggested_name, inv.name)
        actions.link_existing(log.name, "Sales Invoice", inv.name)
        self.assertEqual(frappe.db.get_value("Tally Link", {"tally_name": "INV/5"}, "erp_name"), inv.name)
        self.t.add_voucher("Sales", "INV/6", "20260506", "TB Asha", [("TB Asha", 200.0), (SALES, -200.0)])
        r = self.run_("Run")
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), 2, "linked invoice is no longer a candidate, so INV/6 is new")

    def test_05_changes_and_deletions_in_tally(self):
        self.seed()
        v = self.sale("1")
        self.run_("Run")
        self.assertEqual(self.t.vouchers[v]["cancelled"], False)
        self.t.vouchers[v].update(cancelled=True, alter=self.t.alt_v + 1)
        self.t.alt_v += 1
        r = self.run_("Run")
        self.assertIn("Cancelled in Tally", self.logs(r, status="Needs Review")[0].message)
        del self.t.vouchers[v]
        r = self.run_("Match")
        self.assertIn("no longer exist in Tally", r.message)

    def test_06_draft_follows_tally_when_told_to(self):
        self.seed()
        v = self.sale("1", net=1000.0)
        self.rules(automatic=0, types=["Sales"], conflict="Keep Tally")
        self.run_("Run")
        self.sale("1", net=2000.0, vid=v, remote=self.t.vouchers[v]["remote"])
        r = self.run_("Run")
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        self.assertEqual(frappe.get_all("Sales Invoice", filters={"company": CO}, pluck="grand_total"), [2100.0])

    def test_07_credit_note_and_opening(self):
        self.seed()
        self.sale("1")
        self.t.add("Ledger", "TB HDFC Bank", "Bank Accounts", "<OPENINGBALANCE>-5000.00</OPENINGBALANCE>")
        self.t.add("Ledger", "TB Hetero", "Sundry Creditors", "<OPENINGBALANCE>1200.00</OPENINGBALANCE><LEDSTATENAME>Maharashtra</LEDSTATENAME>")
        r = self.run_("Run", import_as="Submitted", opening_balances=1)
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        self.t.add_voucher("Credit Note", "CN/1", "20260420", "TB Asha", [("TB Asha", -350.0, (("INV/1", "Agst Ref", -350.0),)), (SGST, 8.33), (CGST, 8.33)],
                           [("TB Lavir 150", 1, "Nos", 333.34, SALES)], state="Maharashtra")
        r = self.run_("Run", import_as="Submitted")
        self.assertFalse([x.message for x in self.logs(r) if x.status == "Failed"])
        cn = frappe.get_doc("Sales Invoice", {"company": CO, "is_return": 1})
        self.assertEqual((cn.grand_total, cn.return_against), (-350.0, frappe.db.get_value("Sales Invoice", {"custom_tally_voucher_ref": "INV/1"})))
        op = frappe.get_doc("Journal Entry", {"company": CO, "is_opening": "Yes"})
        self.assertEqual((op.docstatus, op.total_debit, op.total_credit), (0, 5000.0, 5000.0))
        r = self.run_("Run", opening_balances=1)
        self.assertEqual(frappe.db.count("Journal Entry", {"company": CO, "is_opening": "Yes"}), 1)

    def test_08_one_bad_voucher_does_not_stop_the_rest(self):
        self.seed()
        self.sale("1")
        self.t.add_voucher("Sales", "INV/X", "20260410", "TB Asha", [("TB Asha", 100.0), (SALES, -90.0)])
        self.t.add_voucher("Journal", "J9", "20260410", "", [("TB Office Rent", 10.0), ("Profit & Loss A/c", -10.0)])
        self.sale("3", day="20260411")
        r = self.run_("Run")
        self.assertEqual(r.status, "Completed with issues")
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), 2)
        self.assertIn("do not balance", self.logs(r, tally_voucher_no="INV/X")[0].message)

    def test_09_wrong_company_and_utf16(self):
        self.seed()
        self.t.utf16 = True
        self.t.add("Ledger", "TB आशा", "Sundry Debtors")
        r = self.run_("Match")
        self.assertEqual(r.status, "Completed", r.message)
        self.assertTrue(frappe.db.exists("Tally Link", {"tally_name": "TB आशा"}))
        self.t.company = "Some Other Co"
        r = self.run_("Match")
        self.assertEqual(r.status, "Failed")
        self.assertIn("not open in Tally", r.message)

    # ============================================================== ERPNext -> Tally
    def ready_to_send(self, **kw):
        self.seed()
        self.run_("Match")
        self.rules(direction="ERPNext to Tally", **kw)

    def test_20_submit_pay_cancel(self):
        self.ready_to_send()
        inv = self.si(customer="TB New Person")
        self.q.drain()
        inv.reload()
        self.assertEqual(inv.tally_sync_status, "Synced", self.logs(reference_name=inv.name)[0].message)
        v = next(x for x in self.t.vouchers.values() if x["number"] == inv.name)
        self.assertEqual(dict((a, b) for a, b, _c in v["lines"]), {"TB New Person": 200.0, SALES: -200.0})
        self.assertIn("tb new person", self.t.masters["Ledger"])
        self.assertIn("read back", self.logs(reference_name=inv.name)[0].message)
        from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
        pe = get_payment_entry("Sales Invoice", inv.name)
        pe.update({"paid_to": f"Cash - {ABBR}", "reference_no": "UTR1", "reference_date": "2026-05-06", "posting_date": "2026-05-06"})
        pe.insert().submit()
        self.q.drain()
        rec = next(x for x in self.t.vouchers.values() if x["type"] == "Receipt")
        self.assertEqual(rec["lines"][0][2], ((inv.name, "Agst Ref", -200.0),))
        pe.reload()
        pe.cancel()
        self.q.drain()
        self.assertTrue(rec["cancelled"])
        inv.reload()
        inv.cancel()
        self.q.drain()
        self.assertTrue(v["cancelled"])
        n = len(self.t.vouchers)
        self.run_("Run")  # what we sent must not come back as new entries
        self.assertEqual((len(self.t.vouchers), frappe.db.count("Sales Invoice", {"company": CO})), (n, 1))

    def test_21_tally_closed_then_open(self):
        self.ready_to_send()
        self.t.offline = True
        inv = self.si()
        self.q.drain()
        self.assertEqual(frappe.db.get_value("Sales Invoice", inv.name, "tally_sync_status"), "Queued")
        self.t.offline = False
        engine.tick()
        self.q.drain()
        self.assertEqual(frappe.db.get_value("Sales Invoice", inv.name, "tally_sync_status"), "Synced")

    def test_22_reply_lost_does_not_duplicate(self):
        self.ready_to_send()
        inv = self.si()
        real, lost = engine.post_xml, []

        def flaky(url, xml, timeout):
            out = real(url, xml, timeout)
            if "<VOUCHER " in xml and not lost:
                lost.append(1)
                raise engine.TallyOffline("reply lost")
            return out
        with patch.object(engine, "post_xml", flaky):
            self.q.drain()
            engine.tick()
            self.q.drain()
        self.assertTrue(lost)
        self.assertEqual(len([v for v in self.t.vouchers.values() if v["number"] == inv.name]), 1)
        self.assertEqual(frappe.db.get_value("Sales Invoice", inv.name, "tally_sync_status"), "Synced")

    def test_23_backfill_in_batches_with_one_bad(self):
        self.seed()
        self.run_("Match")
        good = [self.si(rate=100 + i, day="2026-06-01").name for i in range(30)]
        self.si(rate=555, custom_tally_voucher_ref="INV/OLD")   # already in Tally through an earlier import
        make("Account", account_name="TB Mystery", company=CO, parent_account=f"Direct Income - {ABBR}")
        bad = make("Sales Invoice", True, company=CO, customer="TB Asha", currency="INR", conversion_rate=1, price_list_currency="INR", plc_conversion_rate=1, posting_date="2026-06-01", set_posting_time=1, due_date="2026-06-01", place_of_supply="27-Maharashtra",
                   items=[{"item_code": "TB Service", "qty": 1, "rate": 9, "income_account": f"TB Mystery - {ABBR}"}])
        self.t.requests.clear()
        r = self.run_("Test", "ERPNext to Tally", ["sales"])
        self.assertFalse(self.t.vouchers, "a test sends nothing")
        self.assertIn("TB Mystery", self.logs(r, status="Failed")[0].message)
        r = self.again(r, "Run")
        self.assertEqual({v["number"] for v in self.t.vouchers.values()}, set(good))
        self.assertEqual(self.logs(r, reference_name=bad.name)[0].status, "Failed")
        self.assertLess(len(self.t.requests), 12)
        self.again(r, "Run")
        self.assertEqual(len(self.t.vouchers), 30)

    def test_31_only_a_matched_period_can_be_sent(self):
        self.seed()
        self.run_("Match", a="2026-06-01", b="2026-06-30")
        self.run_("Run", "ERPNext to Tally", ["sales"], a="2026-06-01", b="2026-06-30")
        with self.assertRaises(frappe.ValidationError):
            self.run_("Run", "ERPNext to Tally", ["sales"], a="2026-05-01", b="2026-06-30")
        frappe.db.rollback()
        self.rules(direction="ERPNext to Tally")
        inv = self.si(day="2026-05-05")
        self.q.drain()
        self.assertFalse(self.logs(reference_name=inv.name))
        self.run_("Match", a="2026-04-01", b="2026-05-31")
        c = frappe.get_doc("Tally Connection", CO)
        self.assertEqual((str(c.matched_from), str(c.matched_upto)), ("2026-04-01", "2026-06-30"))

    def test_24_hand_typed_entry_is_not_doubled(self):
        self.ready_to_send(types=V and ["Sales"])
        self.t.add_voucher("Sales", "INV/77", "20260505", "TB Asha", [("TB Asha", 200.0), (SALES, -200.0)])
        self.run_("Match")
        inv = self.si()
        self.q.drain()
        self.assertEqual(self.logs(reference_name=inv.name)[0].status, "Needs Review", self.logs(reference_name=inv.name)[0].message)
        self.assertEqual(len(self.t.vouchers), 1)

    def test_25_one_refused_in_a_batch(self):
        """Tally refuses one of three: the other two must arrive, once each."""
        self.seed()
        self.run_("Match")
        names = [self.si(customer=c, day="2026-06-02").name for c in ("TB Asha", "TB Ravi", "TB Asha")]
        del self.t.masters["Ledger"]["tb ravi"]  # deleted in Tally after the last reading
        r = self.run_("Run", "ERPNext to Tally", ["sales"])
        self.assertEqual(sorted(v["number"] for v in self.t.vouchers.values()), sorted([names[0], names[2]]))
        log = self.logs(r, reference_name=names[1])[0]
        self.assertEqual(log.status, "Failed")
        self.assertIn("does not exist", log.message)

    def test_26_items_to_tally(self):
        self.seed()
        self.run_("Match")
        c = frappe.get_doc("Tally Connection", CO)
        c.invoice_format = "With items"
        c.save()
        self.rules(direction="ERPNext to Tally")
        inv = self.si()
        self.q.drain()
        self.assertEqual(frappe.db.get_value("Sales Invoice", inv.name, "tally_sync_status"), "Synced", self.logs(reference_name=inv.name)[-1].message)
        v = next(iter(self.t.vouchers.values()))
        self.assertEqual(v["items"], [("TB Service", 2.0, "Nos", -200.0, SALES)])
        self.assertIn("tb service", self.t.masters["Stock Item"])

    def test_27_internal_stock_journal_stays_home(self):
        self.ready_to_send()
        je = make("Journal Entry", True, company=CO, posting_date="2026-05-05", accounts=[
            {"account": f"Cost of Goods Sold - {ABBR}", "debit_in_account_currency": 50, "cost_center": f"Main - {ABBR}"},
            {"account": f"TB Clearing - {ABBR}" if frappe.db.exists("Account", f"TB Clearing - {ABBR}") else f"Cash - {ABBR}", "credit_in_account_currency": 50}])
        self.q.drain()
        self.assertEqual(self.logs(reference_name=je.name)[0].status, "Skipped")
        self.assertFalse(self.t.vouchers)

    def test_28_same_name_two_people(self):
        self.ready_to_send()
        a = make("Customer", customer_name="TB Twin", customer_group="Individual", territory="India")
        b = make("Customer", customer_name="TB Twin", customer_group="Individual", territory="India")
        self.assertNotEqual(a.name, b.name)
        for c in (a, b):
            self.si(customer=c.name)
        self.q.drain()
        self.assertEqual(len({v["party"] for v in self.t.vouchers.values()}), 2)

    def test_29_existing_ledger_is_never_moved(self):
        """Version 1 re-created the party ledger with every voucher and could undo the accountant's grouping."""
        self.ready_to_send()
        self.si(customer="TB Asha")
        self.q.drain()
        self.assertEqual(self.t.masters["Ledger"]["tb asha"]["parent"], "Pune Customers")

    def test_30_all_masters_out(self):
        self.seed(customers=())
        self.run_("Match")
        r = self.run_("Run", "ERPNext to Tally", M)
        bad = [(x.data_type, x.reference_name, x.message) for x in self.logs(r) if x.status not in ("Synced", "Linked")]
        self.assertFalse(bad[:5])
        n = len(self.t.requests)
        self.run_("Run", "ERPNext to Tally", M)
        self.assertEqual(len(self.t.requests), n, "nothing changed, nothing sent")

    # ============================================================== both ways, automatic
    def test_40_two_way_automatic(self):
        self.seed()
        self.run_("Match")
        self.rules()
        c = frappe.get_doc("Tally Connection", CO)
        c.db_set({"master_cursor": 0, "voucher_cursor": 0})
        self.sale("50", day="20260601")
        engine.tick()
        self.q.drain()
        self.assertTrue(frappe.db.exists("Sales Invoice", {"custom_tally_voucher_ref": "INV/50"}))
        inv = self.si(customer="TB Ravi", rate=999)
        self.q.drain()
        vouchers, invoices = len(self.t.vouchers), frappe.db.count("Sales Invoice", {"company": CO})
        for _i in range(3):
            engine.tick()
            self.q.drain()
        self.assertEqual((len(self.t.vouchers), frappe.db.count("Sales Invoice", {"company": CO})), (vouchers, invoices), "no echo")
        self.assertEqual(frappe.db.get_value("Sales Invoice", inv.name, "tally_sync_status"), "Synced")
        n = len(self.t.requests)
        engine.tick()
        self.q.drain()
        self.assertEqual(len(self.t.requests), n + 1, "with no change, one tiny question is all")
        # submitting the invoice that came from Tally must not send it back
        d = frappe.get_doc("Sales Invoice", {"custom_tally_voucher_ref": "INV/50"})
        d.submit()
        frappe.db.commit()
        self.q.drain()
        self.assertEqual(len(self.t.vouchers), vouchers)
        # correcting it in ERPNext keeps the link
        d.cancel()
        d.db_set("custom_tally_voucher_ref", None)
        e = frappe.copy_doc(d)
        e.update({"docstatus": 0, "amended_from": d.name, "custom_tally_voucher_ref": "INV/50"})
        e.insert().submit()
        self.q.drain()
        self.assertEqual(len(self.t.vouchers), vouchers)
        self.assertEqual(frappe.db.get_value("Tally Link", {"tally_name": "INV/50"}, "erp_name"), e.name)

    def test_41_automatic_needs_matching_first(self):
        with self.assertRaises(frappe.ValidationError):
            self.rules()
        frappe.db.rollback()
        self.si()
        with self.assertRaises(frappe.ValidationError):
            self.run_("Run", "ERPNext to Tally", ["sales"])

    # ============================================================== connector
    def test_50_connector(self):
        self.seed()
        self.sale("1")
        c = frappe.get_doc("Tally Connection", CO)
        c.mode = "Connector"
        c.save()
        key = actions.create_connector_user(CO)
        user = frappe.db.get_value("User", {"api_key": key["api_key"]})
        r = make("Tally Run", connection=CO, direction="Tally to ERPNext", from_date="2026-04-01", to_date="2027-03-31", **{k: 1 for k in (*M, *V)})
        frappe.db.commit()
        actions.start_run(r.name, "Run")
        for _i in range(60):
            frappe.set_user(user)
            p = connector.poll("2.0.0")
            if p.get("request"):
                self.assertFalse(connector.poll("2.0.0").get("request"), "one at a time")
                raw = self.t.handle(p["xml"]).encode()
                connector.answer(p["request"], data=base64.b64encode(gzip.compress(raw)).decode())
                connector.answer(p["request"], data="")  # repeated delivery is harmless
            self.q.drain()  # as in production: the job belongs to the powerless connector user
            self.assertEqual(frappe.session.user, user)
        frappe.set_user("Administrator")
        r.reload()
        self.assertEqual(r.status, "Completed", r.message)
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), 1)
        frappe.set_user(user)
        for dt in ("Sales Invoice", "Customer", "Tally Request", "Tally Connection"):
            self.assertFalse(frappe.has_permission(dt, "read"), dt)
        frappe.set_user("Guest")
        with self.assertRaises(frappe.PermissionError):
            connector.poll()
        frappe.set_user("Administrator")

    def test_51_report(self):
        self.seed()
        self.sale("1")
        self.run_("Run", ticks=[*M, "sales"])
        self.t.add_voucher("Sales", "INV/9", "20260410", "TB Asha", [("TB Asha", 77.0), (SALES, -77.0)])
        self.run_("Match")
        from tally_bridge.tally_bridge.report.tally_vs_erpnext.tally_vs_erpnext import execute
        f = {"connection": CO, "from_date": "2026-04-01", "to_date": "2026-04-30"}
        row = execute({**f, "view": "Summary by month"})[1][0]
        self.assertEqual((row["tally_count"], row["erp_count"], row["difference"]), (2, 1, -77.0))
        d = execute({**f, "view": "Differences"})[1]
        self.assertEqual([(x["issue"], x["tally_no"]) for x in d], [("Only in Tally", "INV/9")])

    def test_52_same_entry_twice(self):
        """One entry comes from Tally, a person types it again: ask, remove one copy, and Tally stays as it is."""
        from tally_bridge.tally_bridge.report.tally_vs_erpnext.tally_vs_erpnext import execute

        self.seed()
        self.sale("1", net=200.0, day="20260505")
        self.assertEqual(self.run_("Run").failed_count, 0)
        pulled = frappe.db.get_value("Sales Invoice", {"company": CO})
        typed = self.si(rate=105, submit=False)
        ask = actions.find_duplicate("Sales Invoice", typed.name)
        self.assertEqual((ask.name, ask.tally_no, ask.my_tally_no), (pulled, "INV/1", None))
        view = lambda: execute({"connection": CO, "from_date": "2026-04-01", "to_date": "2027-03-31", "view": "Duplicates"})[1]
        self.assertEqual([(r["where"], {r["first"], r["second"]}) for r in view()], [("ERPNext", {pulled, typed.name})])
        # remove the one from Tally: the typed one takes over its voucher
        self.assertEqual(actions.remove_duplicate("Sales Invoice", pulled, typed.name), "deleted")
        self.assertEqual(registry.find(CO, "Voucher", erp=("Sales Invoice", typed.name)).tally_name, "INV/1")
        self.assertIsNone(actions.find_duplicate("Sales Invoice", typed.name))
        self.assertEqual(self.run_("Run").failed_count, 0)
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO, "docstatus": ["<", 2]}), 1, "not pulled a second time")
        # a submitted copy is cancelled, never deleted
        again = self.si(rate=105)
        self.assertEqual(actions.remove_duplicate("Sales Invoice", again.name, typed.name), "cancelled")
        self.assertEqual(frappe.db.get_value("Sales Invoice", again.name, "docstatus"), 2)
        # really two sales
        two = self.si(rate=105)
        actions.keep_both("Sales Invoice", two.name, typed.name)
        self.assertIsNone(actions.find_duplicate("Sales Invoice", typed.name))
        self.assertRaises(frappe.ValidationError, actions.remove_duplicate, "Sales Invoice", two.name, typed.name)
        self.assertFalse(view())

    def test_53_typed_twice_in_tally(self):
        from tally_bridge.tally_bridge.report.tally_vs_erpnext.tally_vs_erpnext import execute

        self.seed()
        self.sale("1")
        self.sale("2")
        self.run_("Run")
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO}), 2, "ERPNext shows what Tally has")
        a, b = frappe.get_all("Sales Invoice", filters={"company": CO}, pluck="name", order_by="creation")
        self.assertIsNone(actions.find_duplicate("Sales Invoice", b), "two vouchers in Tally: ERPNext does not decide")
        self.assertRaises(frappe.ValidationError, actions.remove_duplicate, "Sales Invoice", b, a)
        rows = execute({"connection": CO, "from_date": "2026-04-01", "to_date": "2027-03-31", "view": "Duplicates"})[1]
        self.assertEqual(sorted(r["where"] for r in rows), ["ERPNext", "Tally"])
        frappe.db.set_value("Tally Link", {"erp_name": b}, "status", "Deleted in Tally")  # the accountant removed it there
        self.assertEqual(actions.find_duplicate("Sales Invoice", b).name, a)
        self.assertEqual(actions.remove_duplicate("Sales Invoice", b, a), "deleted")
        self.assertEqual(frappe.db.count("Tally Link", {"connection": CO, "kind": "Voucher", "status": "Deleted in Tally"}), 1)

    def test_54_copy_is_not_sent_to_tally(self):
        self.seed()
        self.sale("1", net=200.0, day="20260505")
        self.run_("Run")
        self.run_("Match")
        n = len(self.t.vouchers)
        typed = self.si(rate=105)
        r = self.run_("Run", "ERPNext to Tally", ticks=("sales",))
        self.assertEqual(len(self.t.vouchers), n)
        self.assertEqual([(x.status, x.reference_name) for x in self.logs(r)], [("Needs Review", typed.name)])
        self.assertTrue(frappe.db.exists("Notification Log", {"document_name": r.name}))

    def test_55_everything_tally_sent_can_be_seen(self):
        from tally_bridge.tally_bridge.report.tally_vs_erpnext.tally_vs_erpnext import execute

        self.seed()
        self.sale("1", courier=120)
        self.t.add_voucher("Receipt", "R1", "20260412", "TB Asha", [("TB Asha", -1170.0, (("INV/1", "Agst Ref", -1170.0),)), ("TB HDFC Bank", 1170.0)])
        view = lambda v: execute({"connection": CO, "from_date": "2026-04-01", "to_date": "2027-03-31", "view": v})
        for action in ("Match", "Run"):  # nothing in ERPNext yet, then everything
            self.run_(action)
            sale, receipt = view("All Tally entries")[1]
            self.assertEqual((sale["tally_no"], sale["amount"], sale["items"]), ("INV/1", 1170.0, "TB Lavir 150 x 3"))
            self.assertIn("TB Courier 120.00 Cr", sale["ledgers"])
            self.assertEqual((receipt["kind"], receipt["ledgers"]), ("Receipt", "TB HDFC Bank 1,170.00 Dr"))
            self.assertEqual(bool(sale["erp_name"]), action == "Run")
            lines = view("Items and ledgers")[1]
            for no in ("INV/1", "R1"):
                self.assertEqual(flt(sum(x["debit"] - x["credit"] for x in lines if x["tally_no"] == no), 2), 0, "debit equals credit")
            self.assertEqual(sum(x["line"] == "Item" for x in lines), 1)

    def test_56_one_ledger_per_rate(self):
        """As in a real pharmacy: ledgers per rate, courier taxed at 18 %, one of them also used for expenses."""
        self.seed()
        for n in (SGST, CGST, "Input SGST", "Input CGST", IGST):
            del self.t.masters["Ledger"][n.lower()]
        for n in ("CGST 2.5%", "SGST 2.5%", "CGST 9%", "SGST 9%"):
            self.t.add("Ledger", n, "Duties & Taxes")
        self.t.add("Ledger", "Sales Online", "Sales Accounts")
        c = frappe.get_doc("Tally Connection", CO)
        c.set("ledger_mapping", [])
        c.save()
        self.run_("Match")
        rows = actions.suggest_mapping(CO)
        pairs = {(r["account"], r["tally_ledger"]) for r in rows}
        self.assertIn((f"Output Tax CGST - {ABBR}", "CGST 2.5%"), pairs)
        self.assertIn((f"Input Tax CGST - {ABBR}", "CGST 9%"), pairs)
        self.assertNotIn((f"Output Tax CGST - {ABBR}", "CGST 9%"), pairs)
        self.assertTrue({(f"Sales - {ABBR}", SALES), (f"Sales - {ABBR}", "Sales Online")} <= pairs)
        c = frappe.get_doc("Tally Connection", CO)
        for r in rows:
            c.append("ledger_mapping", r)
        c.save()
        self.t.add_voucher("Sales", "77", "20260410", "TB Asha", [("TB Asha", 1600.0), ("CGST 2.5%", -35.71), ("SGST 2.5%", -35.71), ("TB Courier", -84.75),
                           ("CGST 9%", -7.63), ("SGST 9%", -7.63)], [("TB Lavir 150", 1, "Nos", -1428.57, "Sales Online")], state="Maharashtra")
        self.t.add_voucher("Payment", "P9", "20260411", "TB HDFC Bank", [("TB Office Rent", 100.0), ("CGST 9%", 9.0), ("SGST 9%", 9.0), ("TB HDFC Bank", -118.0)])
        r = self.run_("Run")
        self.assertFalse([(x.tally_voucher_no, x.message) for x in self.logs(r) if x.status == "Failed"])
        inv = frappe.get_doc("Sales Invoice", {"company": CO})
        self.assertEqual((inv.grand_total, inv.custom_tally_voucher_ref, inv.items[0].income_account), (1600.0, f"{ABBR}/2026-27/77", f"Sales - {ABBR}"))
        heads = {t.account_head: t.tax_amount for t in inv.taxes}
        self.assertEqual((heads[f"Output Tax CGST - {ABBR}"], heads[f"CGST 9% - {ABBR}"]), (35.71, 7.63))
        je = frappe.get_doc("Journal Entry", {"company": CO})
        self.assertIn(f"Input Tax CGST - {ABBR}", [a.account for a in je.accounts])

    def test_57_wrong_group_and_connector_user(self):
        self.seed()
        self.t.add("Ledger", "TB Sunanda", "Sundry Creditors")
        self.sale("1", party="TB Sunanda")
        r = self.run_("Run")
        bad = [x.message for x in self.logs(r) if x.status == "Failed"]
        self.assertEqual(len(bad), 1)
        self.assertIn("under 'Sundry Creditors', but this entry needs it under 'Sundry Debtors'", bad[0])
        frappe.db.set_value("Tally Connection", CO, "connector_user", "Administrator")
        self.assertRaises(frappe.ValidationError, actions.create_connector_user, CO)

    def test_58_similar_customer_and_missing_item(self):
        self.seed(customers=("TB Nikhil Jain PrEP", "TB Ravi"))
        ensure("Customer", "TB Nikhil  Jain Prep", customer_name="TB Nikhil Jain. Prep", customer_group="Individual", territory="India")
        old = frappe.db.get_value("Customer", {"customer_name": "TB Nikhil Jain. Prep"})
        self.rules(automatic=0, direction="Tally to ERPNext", types=["Customers"])
        self.sale("1", party="TB Nikhil Jain PrEP")
        self.sale("2", party="TB Ravi")
        run = self.run_("Test", ticks=("sales",))
        logs = {x.tally_voucher_no: x for x in self.logs(run)}
        self.assertEqual((logs["INV/1"].status, logs["INV/1"].suggested_doctype, logs["INV/1"].suggested_name), ("Needs Review", "Customer", old))
        actions.link_existing(logs["INV/1"].name, "Customer", old)
        logs = {x.tally_voucher_no: x for x in self.logs(self.again(run, "Test"))}
        self.assertEqual({x.suggested_doctype for x in logs.values()}, {"Item"}, "a new item is never made silently")
        make("Item", item_code="TB Lavir-150 Tab", item_name="TB Lavir-150 Tab", item_group="Products", stock_uom="Nos", is_stock_item=0, gst_hsn_code="30049099")
        actions.link_existing(logs["INV/1"].name, "Item", "TB Lavir-150 Tab")
        run = self.again(run, "Run")
        self.assertEqual([x.status for x in self.logs(run)], ["Synced", "Synced"], [x.message for x in self.logs(run)])
        self.assertEqual([("New customer: TB Ravi." in x.message) for x in sorted(self.logs(run), key=lambda x: x.tally_voucher_no)], [False, True])
        self.assertEqual(frappe.db.count("Sales Invoice", {"company": CO, "customer": old}), 1)
        self.assertEqual(frappe.db.count("Customer", {"name": ["like", "TB %"]}), 2, "only the customer that is really new was made")

    def test_60_import_reply(self):
        r = parse_import_response("<RESPONSE><LINEERROR>Group 'X' does not exist!</LINEERROR><CREATED>0</CREATED><ERRORS>1</ERRORS></RESPONSE>")
        self.assertTrue(r["bad"])
        self.assertEqual(registry.origin({"narration": "abc [ERPNext:Sales Invoice:SINV-26-00001-1]"}), ("Sales Invoice", "SINV-26-00001-1"))
        self.assertEqual(getdate("2026-04-01").year, 2026)

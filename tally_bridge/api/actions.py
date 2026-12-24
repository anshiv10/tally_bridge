"""Buttons."""
import json
import re

import frappe
from frappe.utils import cint

from tally_bridge.tally import duplicates, engine, outward, registry
from tally_bridge.tally import xml_builder as x
from tally_bridge.tally.client import TallyOffline, post_xml
from tally_bridge.tally.constants import TO_ERP, TO_TALLY, VOUCHER_DOCTYPES, VOUCHERS
from tally_bridge.tally.parser import parse


def _allow():
    frappe.only_for(("System Manager", "Accounts Manager"))


@frappe.whitelist(methods=["POST"])
def start_run(run, action):
    _allow()
    if action not in ("Match", "Test", "Run"):
        frappe.throw("Unknown action")
    engine.start_run(run, action)


@frappe.whitelist(methods=["POST"])
def stop_run(run):
    _allow()
    for r in frappe.get_all("Tally Request", filters={"run": run, "status": ["in", ["Queued", "Sent"]]}, pluck="name"):
        frappe.db.set_value("Tally Request", r, {"status": "Failed", "error": "Stopped by the user"})
    for r in frappe.get_all("Tally Sync Log", filters={"run": run, "status": "Queued"}, pluck="name", limit_page_length=0):
        engine.set_log(r, "Skipped", "Stopped by the user")
    engine.finish_run(run, "Stopped", "Stopped. What was already done stays; start again to continue with the rest.")


@frappe.whitelist(methods=["POST"])
def test_connection(connection):
    _allow()
    conn = frappe.get_doc("Tally Connection", connection)
    if conn.mode == "Connector":
        seen = conn.connector_seen
        fresh = seen and (frappe.utils.now_datetime() - seen).total_seconds() < 120
        if not fresh:
            return {"ok": False, "message": "The connector has not called yet." if not seen else f"The connector was last seen {frappe.utils.pretty_date(seen)}. "
                    "Is the Tally computer on and the connector running?"}
        if conn.last_error:
            return {"ok": False, "message": f"The connector is running, but: {conn.last_error}"}
        return {"ok": True, "message": f"The connector is running (version {conn.connector_version or '?'})."
                + (f" Tally last answered {frappe.utils.pretty_date(conn.last_seen)}." if conn.last_seen else " Start a 'Match only' run to read Tally.")}
    try:
        names = [c["name"] for c in parse(post_xml(conn.tally_url, x.export_request("", "Company"), 15)) if c["kind"] == "Company"]
    except (TallyOffline, ValueError) as e:
        return {"ok": False, "message": str(e)}
    ok = any(registry.norm(n) == registry.norm(conn.tally_company) for n in names)
    return {"ok": ok, "message": f"Tally answered. Open companies: {', '.join(names) or 'none'}." + ("" if ok else f" '{conn.tally_company}' is not among them.")}


@frappe.whitelist()
def suggest_mapping(company):
    """Only what cannot be found by name: stock accounts that Tally does not keep, and common differences.
    Several Tally ledgers may stand for one account, for example 'Sales Intrastate 5 %' and 'Sales InterState 5 %'."""
    _allow()
    c, rows, seen = frappe.get_cached_doc("Company", company), [], set()

    def add(account, ledger=None, group=None, hide=0):
        if account and (account, ledger) not in seen:
            seen.add((account, ledger))
            rows.append({"account": account, "tally_ledger": ledger, "tally_group": group, "not_in_tally": hide})

    for a in frappe.get_all("Account", filters={"company": company, "is_group": 0}, fields=["name", "account_name", "account_type"], limit_page_length=0):
        n = a.account_name.lower()
        if a.name == c.stock_received_but_not_billed:
            continue
        if a.account_type in ("Stock", "Cost of Goods Sold", "Stock Adjustment", "Expenses Included In Valuation") or "stock in hand" in n:
            add(a.name, hide=1)
    read = _ledgers_read(company)
    for account, group, usual in ((c.stock_received_but_not_billed, "Purchase Accounts", "Purchase"), (c.default_income_account, "Sales Accounts", "Sales")):
        for ledger in [n for n, groups in read if group in groups] or [usual]:
            add(account, ledger, group)
    courier = frappe.get_all("Account", filters={"company": company, "is_group": 0, "root_type": "Income", "account_name": ["like", "%courier%"]}, pluck="name")
    if len(courier) > 1:
        courier = [a for a in courier if "recovery" in a.lower()]
    if len(courier) == 1:
        for ledger in [n for n, groups in read if "courier" in n.lower() and {"Direct Incomes", "Indirect Incomes"} & set(groups)]:
            add(courier[0], ledger, "Direct Incomes")
    add(c.round_off_account, "Round Off", "Indirect Expenses")
    add(c.default_cash_account, "Cash", "Cash-in-Hand")
    for account, ledger in _gst_ledgers(company, read):
        add(account, ledger, "Duties & Taxes")
    return rows


def _ledgers_read(company):
    """[(ledger, its groups)] once Tally was read."""
    if not frappe.db.exists("Tally Connection", company):
        return []
    return [(r.tally_name, registry.chain(company, r.tally_parent)) for r in frappe.get_all(
        "Tally Link", filters={"connection": company, "kind": "Ledger"}, fields=["tally_name", "tally_parent"], order_by="tally_name", limit_page_length=0)]


def _gst_ledgers(company, read):
    """GST accounts of ERPNext next to the GST ledgers of Tally. Only clear cases. Tally often has one ledger per rate ('CGST 2.5%', 'CGST 9%')
    for sales and purchases together; then each is offered for both sides and the entry decides."""
    if not frappe.db.exists("DocType", "GST Account"):
        return []
    ledgers = [n for n, groups in read if "Duties & Taxes" in groups]
    side = {"Output": re.compile(r"output|o/p|sales?\b|payable", re.I), "Input": re.compile(r"input|i/p|purchases?\b|itc|receivable|credit", re.I)}
    other = re.compile(r"rcm|reverse|courier|freight|cess", re.I)
    rate = re.compile(r"(\d+(?:\.\d+)?)\s*%")
    out = []
    for kind in ("Output", "Input"):
        row = frappe.db.get_value("GST Account", {"parent": "GST Settings", "company": company, "account_type": kind},
                                  ["cgst_account", "sgst_account", "igst_account"], as_dict=True) or {}
        for head in ("cgst", "sgst", "igst"):
            account = row.get(head + "_account")
            found = [n for n in ledgers if head in n.lower() and not other.search(n)]
            exact = [n for n in found if side[kind].search(n)]
            plain = [n for n in found if not side["Output"].search(n) and not side["Input"].search(n)]
            if not account:
                continue
            if len(exact) == 1 or (not exact and len(plain) == 1):
                out.append((account, (exact or plain)[0]))
            elif not exact and plain and all(rate.search(n) for n in plain):
                # Courier is taxed at 18 % on a charge, not on an item. India Compliance refuses that inside the GST accounts of the items,
                # so it goes to the company's courier tax account, or to an account named as in Tally.
                own = frappe.get_all("Account", pluck="name", filters=[["company", "=", company], ["is_group", "=", 0], ["root_type", "=", "Liability"],
                                     ["account_name", "like", "%courier%"], ["account_name", "like", f"%{head}%"]]) if kind == "Output" else []
                for n in plain:
                    full = float(rate.search(n).group(1)) * (1 if head == "igst" else 2)
                    if kind == "Input" or full != 18:
                        out.append((account, n))
                    elif len(own) == 1:
                        out.append((own[0], n))
    return out


@frappe.whitelist(methods=["POST"])
def create_connector_user(connection):
    """A user that can do nothing except talk to the connector API. The key is shown once."""
    frappe.only_for("System Manager")
    conn = frappe.get_doc("Tally Connection", connection)
    if conn.connector_user and {r for r in frappe.get_roles(conn.connector_user)} - {"Tally Connector", "All", "Guest", "Desk User"}:
        frappe.throw(f"{conn.connector_user} is the user of a person. Its key would open everything that person may do. "
                     "Empty the field Connector User, save, and create the key again: a user that can only read and answer Tally requests is then made.")
    email = conn.connector_user or f"tally-connector-{frappe.scrub(frappe.get_cached_value('Company', conn.company, 'abbr'))}@example.com"
    if not frappe.db.exists("User", email):
        frappe.get_doc({"doctype": "User", "email": email, "first_name": "Tally Connector", "last_name": conn.company, "send_welcome_email": 0,
                        "user_type": "System User", "roles": [{"role": "Tally Connector"}]}).insert(ignore_permissions=True)
    user = frappe.get_doc("User", email)
    secret = frappe.generate_hash(length=32)
    user.api_key = user.api_key or frappe.generate_hash(length=15)
    user.api_secret = secret
    user.save(ignore_permissions=True)
    conn.db_set("connector_user", email)
    return {"erpnext_url": frappe.utils.get_url(), "api_key": user.api_key, "api_secret": secret, "tally_url": "http://127.0.0.1:9000"}


@frappe.whitelist()
def download_connector(filename):
    _allow()
    if filename not in ("tally_connector.py", "install_connector.bat"):
        raise frappe.PermissionError
    with open(frappe.get_app_path("tally_bridge", "connector", filename), "rb") as f:
        frappe.response.update(filename=filename, filecontent=f.read(), type="download")


# ------------------------------------------------------------------ one record
def _log(name):
    _allow()
    log = frappe.get_doc("Tally Sync Log", name)
    return log, frappe.get_doc("Tally Connection", log.connection)


@frappe.whitelist(methods=["POST"])
def retry(log_name, force=0):
    """force: 'it is not a duplicate, create / send it anyway'."""
    log, conn = _log(log_name)
    if log.status not in ("Failed", "Needs Review", "Queued", "Ready"):
        frappe.throw(f"This entry is already {log.status}.")
    force = cint(force)
    if log.direction == TO_TALLY:
        engine.set_log(log.name, "Queued", "Waiting; send anyway" if force else "Waiting to be sent to Tally", attempts=1)
        engine.dispatch(conn.name)
        return frappe.db.get_value("Tally Sync Log", log.name, "status")
    if log.data_type == "Opening Balances":
        frappe.throw("Start the Tally Run again for opening balances.")
    if force and log.action == "Alter":
        frappe.throw("Change the ERPNext document yourself; a submitted document is never overwritten.")
    frappe.flags.in_tally_sync = frappe.flags.in_tally_import = frappe.flags.mute_emails = True
    try:
        run = frappe.get_doc("Tally Run", log.run) if log.run else frappe.new_doc("Tally Run")
        run.action = "Run"  # in memory only: a single entry can be repeated after a test as well
        return engine.apply_log(conn, run, log.name, force=force)
    finally:
        frappe.flags.in_tally_sync = frappe.flags.in_tally_import = frappe.flags.mute_emails = False


@frappe.whitelist(methods=["POST"])
def link_existing(log_name, doctype, name):
    """A person confirms that this Tally entry and this ERPNext record are the same."""
    log, conn = _log(log_name)
    if log.direction != TO_ERP or not log.tally_link:
        frappe.throw("Only entries from Tally can be linked here.")
    if log.status in ("Synced", "Linked"):
        frappe.throw("This entry is already linked.")
    if doctype in ("Customer", "Supplier", "Item") and log.data_type in VOUCHERS:
        return _link_master_of(log, conn, doctype, name)
    voucher = doctype in VOUCHER_DOCTYPES
    if voucher != (log.data_type not in engine.MASTERS) or not frappe.db.exists(doctype, name):
        frappe.throw("Choose an existing record of the right type.")
    if voucher:
        if frappe.db.get_value(doctype, name, "company") != conn.company:
            frappe.throw("That document belongs to another company.")
        other = registry.find(conn.name, "Voucher", erp=(doctype, name))
        if other and other.name != log.tally_link:
            frappe.throw(f"{name} is already linked to Tally voucher {other.tally_name}.")
    registry.attach(log.tally_link, doctype, name, f"Confirmed by {frappe.session.user}")
    note = engine.compare((doctype, name), json.loads(log.payload)) if voucher and log.payload else ""
    engine.set_log(log.name, "Linked", f"Linked by {frappe.session.user}. {note}", reference_doctype=doctype, reference_name=name)


def _link_master_of(log, conn, doctype, name):
    """The entry waits because of its customer, supplier or item. Once that is linked, the entry itself can be created by the next run."""
    if not frappe.db.exists(doctype, name) or doctype != log.suggested_doctype:
        frappe.throw("Choose an existing record of the right type.")
    o = json.loads(log.payload or "{}")
    kind = "Stock Item" if doctype == "Item" else "Ledger"
    names = [i["item"] for i in o.get("items") or []] if doctype == "Item" else [o.get("party")]
    rows = [registry.find(conn.name, kind, tally_name=n) for n in names]
    row = next((r for r in rows if r and not r.erp_name and f"'{r.tally_name}'" in (log.message or "")), None)
    if not row:
        frappe.throw("This is linked already. Start the run again.")
    registry.attach(row.name, doctype, name, f"Confirmed by {frappe.session.user}")
    engine.set_log(log.name, "Skipped", f"{row.tally_name} is now linked to {doctype} {name}. Start the same run again to create this entry.")


@frappe.whitelist(methods=["POST"])
def ignore(log_name):
    log, _conn = _log(log_name)
    if log.status in engine.OPEN_LOG:
        engine.set_log(log.name, "Skipped", f"Ignored by {frappe.session.user}")


@frappe.whitelist(methods=["POST"])
def send_now(doctype, name):
    _allow()
    doc = frappe.get_doc(doctype, name)
    conn = engine.connection(doc.company)
    if not conn or not conn.enabled:
        frappe.throw("No enabled Tally Connection for this company.")
    if doc.docstatus != 1:
        frappe.throw("Only submitted documents can be sent to Tally.")
    link, ref = registry.find(conn.name, "Voucher", erp=(doctype, name)), outward.tally_reference(doc)
    if link or ref:
        frappe.throw(f"Already in Tally as {link.tally_name if link else ref}. Not sent again.")
    if not engine.is_matched(conn, doc.posting_date):
        frappe.throw("Match this period first (Tally Run, 'Match only').")
    engine.queue_out(conn, doctype, name, "Create", outward.data_type_of(doc), day=doc.posting_date)
    engine.dispatch(conn.name)


# ------------------------------------------------------------------ the same entry twice
@frappe.whitelist()
def find_duplicate(doctype, name):
    """For the question on the form: is this entry already there?"""
    if doctype not in duplicates.SHAPE:
        return None
    doc = frappe.get_doc(doctype, name)
    doc.check_permission("read")
    conn = engine.connection(doc.company)
    return duplicates.to_ask(conn.name, doc) if conn else None


def _pair(doctype, name, other):
    if doctype not in duplicates.SHAPE:
        frappe.throw("Not possible for this kind of document.")
    doc = frappe.get_doc(doctype, name)
    conn = engine.connection(doc.company)
    if not conn or other not in [t.name for t in duplicates.twins(doc)]:
        frappe.throw("These two entries are not the same any more. Reload the page.")
    return doc, conn


@frappe.whitelist(methods=["POST"])
def remove_duplicate(doctype, name, keep):
    """Removes one copy after a person chose it: a draft is deleted, a submitted document is cancelled. Normal permissions apply."""
    doc, conn = _pair(doctype, name, keep)
    doc.check_permission("cancel" if doc.docstatus == 1 else "delete")
    mine, theirs = duplicates.live_link(conn.name, doctype, name), duplicates.live_link(conn.name, doctype, keep)
    if mine and theirs:
        frappe.throw(f"Both are separate vouchers in Tally ({mine.tally_name} and {theirs.tally_name}). Delete the extra one in TallyPrime first.")
    if mine:  # the copy that stays takes over the Tally voucher, so Tally is not touched and nothing is pulled again
        registry.attach(mine.name, doctype, keep, f"Kept instead of duplicate {name}")
    before = frappe.flags.in_tally_sync
    frappe.flags.in_tally_sync = bool(mine) or before
    try:
        if doc.docstatus == 1:
            doc.cancel()
        else:
            frappe.delete_doc(doctype, name)
    finally:
        frappe.flags.in_tally_sync = before
    frappe.get_doc(doctype, keep).add_comment("Info", f"Tally Bridge: duplicate {name} removed by {frappe.session.user}")
    return "cancelled" if doc.docstatus == 2 else "deleted"


@frappe.whitelist(methods=["POST"])
def keep_both(doctype, name, other):
    doc, _conn = _pair(doctype, name, other)
    doc.check_permission("write")
    doc.add_comment("Info", duplicates.KEEP + other)

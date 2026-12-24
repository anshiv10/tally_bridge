"""The engine: a queue of requests to Tally, one at a time per company, and what to do with each answer.

    Tally Run / document event -> Tally Request -> Tally (Direct, or through the Connector) -> handle_answer()

Both transports use the same requests and the same handler, so they behave the same.
"""
import functools
import json
import time

import frappe
from frappe.utils import add_to_date, cint, flt, getdate, now_datetime, nowdate

from tally_bridge.tally import duplicates, inward, outward, registry
from tally_bridge.tally import xml_builder as x
from tally_bridge.tally.client import TallyError, TallyOffline, parse_import_response, post_xml
from tally_bridge.tally.constants import (BOTH, KIND, MASTERS, ORDER, TALLY_GROUPS, TO_ERP, TO_TALLY,
                                          VOUCHERS)
from tally_bridge.tally.parser import parse, tdate

PAGE = 400            # alteration ids per read
MASTER_BATCH = 40     # objects per message to Tally
VOUCHER_BATCH = 25
TIME_BOX = 480        # seconds a background job works before it hands over to the next one
MAX_ATTEMPTS = 5
READ_KINDS = {"Cost Centers": "Cost Centre", "Units": "Unit", "Item Groups": "Stock Group", "Warehouses": "Godown", "Items": "Stock Item"}
NAMES = {v: k for k, v in READ_KINDS.items()}
OPEN_LOG = ("Queued", "Ready", "Failed", "Needs Review")


def as_system(fn):
    """Background work is started by whoever happens to call: the scheduler, a person, or the connector user, who may do
    nothing at all. The work itself always runs as the system; the Tally Run records who started it."""

    @functools.wraps(fn)
    def inner(*args, **kw):
        user = frappe.session.user
        if user == "Administrator" or getattr(frappe.local, "request", None):  # never change the user of a web session
            return fn(*args, **kw)
        frappe.set_user("Administrator")
        try:
            return fn(*args, **kw)
        finally:
            frappe.set_user(user)

    return inner


def connection(company):
    return frappe.get_cached_doc("Tally Connection", company) if company and frappe.db.exists("Tally Connection", company) else None


def rule(conn, data_type):
    return next((r for r in conn.rules if r.data_type == data_type), None)


def flows(conn, data_type, direction):
    r = rule(conn, data_type)
    return bool(r and r.direction in (direction, BOTH))


def field(data_type):
    return data_type.lower().replace(" ", "_")


def job(method, key, queue="long", **kw):
    frappe.enqueue(f"tally_bridge.tally.engine.{method}", queue=queue, timeout=1500, job_id=f"tally-{key}", deduplicate=True,
                   enqueue_after_commit=True, **kw)


# ================================================================== requests
def make_request(conn, purpose, xml, run=None, **context):
    doc = frappe.get_doc({"doctype": "Tally Request", "connection": conn.name, "purpose": purpose, "status": "Queued", "run": run,
                          "request_xml": xml, "context": json.dumps(context)}).insert(ignore_permissions=True)
    kick(conn)
    return doc.name


def kick(conn):
    """Direct mode sends from here. In Connector mode the connector fetches the request by itself."""
    if conn.mode == "Direct":
        job("pump", f"pump-{conn.name}", conn_name=conn.name)


def next_request(conn):
    """The oldest waiting request, marked Sent. Nothing while another one is still open: Tally does one thing at a time,
    and the order (ledgers before vouchers) must hold."""
    frappe.db.sql("select name from `tabTally Connection` where name=%s for update", conn.name)
    limit = add_to_date(now_datetime(), seconds=-(cint(conn.timeout) + 90))
    for r in frappe.get_all("Tally Request", filters={"connection": conn.name, "status": "Sent"}, fields=["name", "sent_on", "attempts"]):
        if r.sent_on and r.sent_on > limit:
            return None
        if r.attempts >= MAX_ATTEMPTS:
            give_up(r.name, "No answer from Tally after several attempts.")
        else:
            frappe.db.set_value("Tally Request", r.name, "status", "Queued", update_modified=False)
    if frappe.db.exists("Tally Request", {"connection": conn.name, "status": "Answered"}):
        return None
    name = frappe.db.get_value("Tally Request", {"connection": conn.name, "status": "Queued"}, "name", order_by="name asc")
    if not name:
        return None
    r = frappe.get_doc("Tally Request", name)
    r.db_set({"status": "Sent", "sent_on": now_datetime(), "attempts": cint(r.attempts) + 1}, update_modified=False)
    return r


def back_to_queue(req, error):
    frappe.db.set_value("Tally Request", req.name, {"status": "Queued", "error": error[:500], "attempts": max(cint(req.attempts) - 1, 0)},
                        update_modified=False)
    frappe.db.set_value("Tally Connection", req.connection, "last_error", error[:500], update_modified=False)
    frappe.db.commit()


def store_answer(req, response):
    frappe.db.set_value("Tally Request", req.name, {"status": "Answered", "response_xml": response, "answered_on": now_datetime(),
                                                    "error": None}, update_modified=False)
    frappe.db.set_value("Tally Connection", req.connection, {"last_seen": now_datetime(), "last_error": None}, update_modified=False)
    frappe.db.commit()


@as_system
def pump(conn_name):
    """Direct mode: send and handle until the queue is empty or Tally stops answering."""
    from frappe.utils.synchronization import filelock

    start = time.time()
    try:
        with filelock(f"tally_bridge_{registry.digest(conn_name)[:12]}", timeout=1):
            while time.time() - start < TIME_BOX:
                conn = frappe.get_doc("Tally Connection", conn_name)
                req = next_request(conn)
                frappe.db.commit()
                if not req:
                    return
                try:
                    answer = post_xml(conn.tally_url, req.request_xml, cint(conn.timeout) or 60)
                except TallyOffline as e:
                    back_to_queue(req, str(e))
                    return
                store_answer(req, answer)
                handle_answer(req.name)
    except frappe.utils.synchronization.LockTimeoutError:
        return
    job("pump", f"pump-{conn_name}-next", conn_name=conn_name)


@as_system
def handle_answer(name):
    req = frappe.get_doc("Tally Request", name)
    if req.status != "Answered":
        return
    frappe.flags.in_tally_sync = frappe.flags.in_tally_import = True
    frappe.flags.tally_groups = {}
    try:
        conn = frappe.get_doc("Tally Connection", req.connection)
        ctx = frappe._dict(json.loads(req.context or "{}"))
        {"read": on_read, "check": on_check, "push": on_push, "confirm": on_confirm}[req.purpose](conn, req, ctx)
        frappe.db.set_value("Tally Request", name, "status", "Done", update_modified=False)
        frappe.db.commit()
    except Exception as e:
        frappe.db.rollback()
        if not isinstance(e, (TallyError, ValueError)):
            frappe.log_error(title="Tally Bridge: answer from Tally", reference_doctype="Tally Request", reference_name=name)
        give_up(name, str(e) or e.__class__.__name__)
        frappe.db.commit()
    finally:
        frappe.flags.in_tally_sync = frappe.flags.in_tally_import = False


def give_up(name, error):
    req = frappe.get_doc("Tally Request", name)
    req.db_set({"status": "Failed", "error": error[:500]}, update_modified=False)
    if req.purpose == "push":
        logs = [e["log"] for e in json.loads(req.context or "{}").get("entries", [])]
        for n in logs:
            set_log(n, "Failed", error)
        for n in {frappe.db.get_value("Tally Sync Log", n, "run") for n in logs}:
            finish_push(n)
    elif req.run:
        finish_run(req.run, "Failed", error)


# ================================================================== reading Tally
def start_run(run_name, action):
    run = frappe.get_doc("Tally Run", run_name)
    conn = frappe.get_doc("Tally Connection", run.connection)
    if not conn.enabled:
        frappe.throw("Tick 'Enabled' in the Tally Connection first.")
    if run.status in ("Reading Tally", "Working"):
        frappe.throw("This run is still working.")
    types = [t for t in MASTERS + VOUCHERS if run.get(field(t))]
    vouchers = [t for t in types if t in VOUCHERS]
    if not types and not run.opening_balances:
        frappe.throw("Tick at least one kind of data.")
    if vouchers and not (run.from_date and run.to_date):
        frappe.throw("Choose From Date and To Date for transactions.")
    if vouchers and getdate(run.from_date) < getdate(conn.sync_from_date):
        frappe.throw(f"From Date is before the Start Date of the connection ({frappe.format(conn.sync_from_date, 'Date')}).")
    outgoing = run.direction == TO_TALLY and action != "Match"
    if outgoing and action == "Run" and vouchers and not is_matched(conn, run.from_date, run.to_date):
        frappe.throw("Match first: run 'Match only' for this period with all transactions ticked. Otherwise entries that are already in Tally "
                     "would be sent a second time." + (f" Matched so far: {conn.matched_from} to {conn.matched_upto}." if conn.matched_from else ""))
    if outgoing and not conn.masters_read_on:
        frappe.throw("Read Tally first: run 'Match only' once, so existing ledgers are recognised.")
    for r in frappe.get_all("Tally Sync Log", filters={"run": run.name, "status": ["in", (*OPEN_LOG, "Skipped")]}, pluck="name", limit_page_length=0):
        frappe.delete_doc("Tally Sync Log", r, ignore_permissions=True, force=True, delete_permanently=True)
    run.db_set({"started_by": frappe.session.user, "action": action, "status": "Working" if outgoing else "Reading Tally", "started_on": now_datetime(), "finished_on": None,
                "message": None, "read_count": 0, "done_count": 0, "review_count": 0, "failed_count": 0, "state": "{}"})
    if outgoing:
        job("collect_outgoing", f"collect-{run.name}", run_name=run.name)
    else:
        begin_read(conn, run, types)


def is_matched(conn, from_date, to_date=None):
    """Were the Tally entries of this period read and compared? Only then is it safe to send that period."""
    if conn.tally_is_empty:
        return True
    return bool(conn.matched_from and getdate(from_date) >= getdate(conn.matched_from)
                and (not to_date or getdate(to_date) <= getdate(conn.matched_upto)))


def note_matched(run):
    """Extends the matched period when the new one touches it; otherwise the new one replaces it."""
    a, b = getdate(run.from_date), getdate(run.to_date)
    old = frappe.db.get_value("Tally Connection", run.connection, ["matched_from", "matched_upto"], as_dict=True)
    if old.matched_from and a <= getdate(add_to_date(old.matched_upto, days=1)) and b >= getdate(add_to_date(old.matched_from, days=-1)):
        a, b = min(a, getdate(old.matched_from)), max(b, getdate(old.matched_upto))
    frappe.db.set_value("Tally Connection", run.connection, {"matched_on": now_datetime(), "matched_from": a, "matched_upto": b}, update_modified=False)


def begin_read(conn, run, types):
    """Company, groups, voucher types and ledgers are always read: everything else depends on them."""
    kinds = ["Company", "Group", "Voucher Type", "Ledger"] + [READ_KINDS[t] for t in types if t in READ_KINDS]
    if any(t in VOUCHERS for t in types):  # invoices need items and units to be recognised
        kinds += [k for k in ("Unit", "Stock Item") if k not in kinds] + ["Voucher"]
    state = {"kinds": kinds, "types": types, "i": 0, "after": 0}
    run.db_set("state", json.dumps(state))
    ask(conn, run, state)


def ask(conn, run, state):
    kind = state["kinds"][state["i"]]
    kw = {}
    if kind == "Voucher":
        kw = {"from_date": getdate(run.from_date), "to_date": getdate(run.to_date)}
        if not state.get("whole"):
            kw.update(after=state["after"], upto=min(state["after"] + PAGE, state["max_voucher"]))
    elif kind != "Company" and run.is_automatic and kind != "Group":
        kw = {"after": state.get("master_from", 0)}
    make_request(conn, "read", x.export_request(conn.tally_company, kind, **kw), run=run.name, kind=kind)


def on_read(conn, req, ctx):
    run = frappe.get_doc("Tally Run", req.run)
    if run.status != "Reading Tally":
        return
    state, kind = json.loads(run.state or "{}"), ctx.kind
    objects = [o for o in parse(req.response_xml) if o["kind"] == kind]
    if kind == "Company":
        read_company(conn, run, state, objects)
    elif kind == "Voucher Type":
        read_voucher_types(conn, objects)
    elif kind == "Voucher":
        for o in objects:
            stage_voucher(conn, run, state, o)
    else:
        stage_masters(conn, run, state, kind, objects)
    if kind not in ("Company", "Voucher Type"):
        run.db_set("read_count", cint(run.read_count) + len(objects), update_modified=False)

    if kind == "Voucher" and not state.get("whole") and state["after"] + PAGE < state["max_voucher"]:
        state["after"] += PAGE
    else:
        state["i"] += 1
        if state["i"] < len(state["kinds"]) and state["kinds"][state["i"]] == "Voucher":
            state["after"] = state.get("voucher_from", 0)
            if not state.get("whole") and state["after"] >= state["max_voucher"]:
                state["i"] += 1
    run.db_set("state", json.dumps(state), update_modified=False)
    if state["i"] < len(state["kinds"]):
        ask(conn, run, state)
        return
    after_reading(conn, run, state)


def read_company(conn, run, state, objects):
    mine = next((c for c in objects if registry.norm(c["name"]) == registry.norm(conn.tally_company)), None)
    if not mine:
        opened = ", ".join(c["name"] for c in objects) or "none"
        raise TallyError(f"Company '{conn.tally_company}' is not open in Tally. Open companies: {opened}.")
    if conn.tally_guid and mine["guid"] and conn.tally_guid != mine["guid"]:
        raise TallyError("This is a different Tally company than the one linked before (its ID changed, for example after a split "
                         "or a restore under a new name). Create a new connection instead of mixing the two.")
    books = tdate(mine["books_from"])
    conn.db_set({"tally_guid": mine["guid"], "tally_books_from": books}, update_modified=False)
    state["max_master"], state["max_voucher"] = mine["max_master"], mine["max_voucher"]
    if not mine["max_voucher"] and "Voucher" in state["kinds"]:
        state["whole"] = True  # this release does not report its last change number: read the period in one piece


def read_voucher_types(conn, objects):
    """'TPC Sales' under 'Sales' works like Sales. The person can correct it in the connection."""
    parents = {registry.norm(o["name"]): o["parent"] for o in objects}
    have = {registry.norm(r.tally_voucher_type) for r in conn.voucher_types}
    added = False
    for o in objects:
        name, seen = o["name"], set()
        while name and name not in VOUCHERS and name not in seen:
            seen.add(name)
            name = parents.get(registry.norm(name))
        if registry.norm(o["name"]) not in have:
            conn.append("voucher_types", {"tally_voucher_type": o["name"], "base_type": name if name in VOUCHERS else "Not used"})
            added = True
    if added:
        save_connection(conn)


def save_connection(conn):
    conn.flags.ignore_permissions = True
    conn.flags.ignore_version = True
    conn.save()


def wanted(state, run, data_type):
    return data_type in state["types"]


def stage_masters(conn, run, state, kind, objects):
    """Remember every object; link the ones that already exist in ERPNext; queue the ones to create or update."""
    rows = {}
    for r in frappe.get_all("Tally Link", filters={"connection": conn.name, "kind": kind}, fields=["*"], limit_page_length=0):
        rows[r.guid or "name:" + registry.norm(r.tally_name)] = r
        rows.setdefault("name:" + registry.norm(r.tally_name), r)
    if kind == "Group":
        for o in objects:
            registry.remember(conn.name, o, run.name, row=rows.get(o["guid"]) or rows.get("name:" + registry.norm(o["name"])),
                              **({"status": "Linked"} if o["name"] in TALLY_GROUPS else {}))
        frappe.flags.tally_groups = {}
        return
    for o in objects:
        if not o["name"] or (kind == "Ledger" and not o["parent"]):
            continue  # Tally's own 'Profit & Loss A/c' belongs to no group and has no counterpart
        row = rows.get(o["guid"]) or rows.get("name:" + registry.norm(o["name"]))
        data_type = registry.ledger_type(conn.name, o["parent"]) if kind == "Ledger" else NAMES[kind]
        changed = bool(row and row.tally_hash and row.tally_hash != registry.content(o))
        link = registry.remember(conn.name, o, run.name, row=row)
        if row and row.erp_name:
            if changed and run.action == "Run" and wanted(state, run, data_type):
                stage(conn, run, data_type, "Alter", link, o, erp=(row.erp_doctype, row.erp_name))
            continue
        try:
            found = inward.match_master(conn, data_type, o)
        except inward.NeedsReview as e:
            if wanted(state, run, data_type):
                stage(conn, run, data_type, "Create", link, o, review=e)
            continue
        if found:
            taken = data_type in ("Customers", "Suppliers") and registry.find(conn.name, kind, erp=found)
            registry.attach(link, *found, "Same name (second ledger)" if taken else "Same name")
            run.db_set("done_count", cint(run.done_count) + 1, update_modified=False)
        elif run.action != "Match" and wanted(state, run, data_type):
            stage(conn, run, data_type, "Create", link, o)


def base_type(conn, voucher_type):
    r = next((r for r in conn.voucher_types if registry.norm(r.tally_voucher_type) == registry.norm(voucher_type)), None)
    return r.base_type if r else (voucher_type if voucher_type in VOUCHERS else "Not used")


def stage_voucher(conn, run, state, o):
    base = base_type(conn, o["type"])
    row = registry.find(conn.name, "Voucher", guid=o["guid"]) if o["guid"] else None
    if not row:
        own = registry.origin(o)
        row = registry.find(conn.name, "Voucher", erp=own) if own else None
    if o["optional"] or not o["date"]:
        return
    changed = bool(row and row.tally_hash and row.tally_hash != registry.content(o))
    link = registry.remember(conn.name, o, run.name, row=row, base_type=base)
    selected = base in state["types"]
    if row and row.erp_name:
        if changed and selected and run.action == "Run":
            stage(conn, run, base, "Alter", link, o, erp=(row.erp_doctype, row.erp_name))
        return
    if o["cancelled"] or base == "Not used" or not selected:
        if base == "Not used" and not o["cancelled"]:
            state["unused"] = {**state.get("unused", {}), o["type"]: state.get("unused", {}).get(o["type"], 0) + 1}
        return
    stage(conn, run, base, "Create", link, o)


def stage(conn, run, data_type, action, link, o, erp=None, review=None):
    voucher = o["kind"] == "Voucher"
    frappe.db.delete("Tally Sync Log", {"tally_link": link, "direction": TO_ERP, "status": ["in", OPEN_LOG]})  # newer data replaces older
    doc = frappe.get_doc({
        "doctype": "Tally Sync Log", "connection": conn.name, "run": run.name, "direction": TO_ERP, "data_type": data_type, "action": action,
        "status": "Needs Review" if review else "Queued", "tally_link": link, "sort_order": ORDER[data_type],
        "tally_voucher_no": o.get("number") if voucher else o["name"], "voucher_type": o.get("type"), "voucher_date": o.get("date") or None,
        "amount": o.get("amount"), "party": (o.get("party") or "")[:140], "payload": json.dumps(o),
        "message": str(review) if review else "Waiting",
        "suggested_doctype": review.doctype if review else None, "suggested_name": review.name if review else None,
    })
    if erp:
        doc.reference_doctype, doc.reference_name = erp
    doc.flags.ignore_links = True
    doc.insert(ignore_permissions=True)


def after_reading(conn, run, state):
    if not run.is_automatic:
        conn.db_set("masters_read_on", now_datetime(), update_modified=False)
    if run.is_automatic:  # the next automatic read continues from here
        conn.db_set({"master_cursor": max(cint(conn.master_cursor), state["max_master"]),
                     "voucher_cursor": max(cint(conn.voucher_cursor), state["max_voucher"]) if "Voucher" in state["kinds"]
                     else conn.voucher_cursor}, update_modified=False)
    elif "Voucher" in state["kinds"]:
        # everything in this period was read, so a linked voucher that did not come was deleted in Tally
        gone = frappe.get_all("Tally Link", filters={"connection": conn.name, "kind": "Voucher", "status": "Linked", "guid": ["is", "set"],
                                                     "voucher_date": ["between", [run.from_date, run.to_date]], "seen_run": ["!=", run.name]},
                              fields=["name", "erp_doctype", "erp_name", "tally_name"], limit_page_length=0)
        for g in gone:
            frappe.db.set_value("Tally Link", g.name, "status", "Deleted in Tally", update_modified=False)
        state["gone"] = [f"{g.tally_name} ({g.erp_name})" for g in gone]
    run.db_set({"status": "Working", "state": json.dumps(state)}, update_modified=False)
    job("apply_run", f"apply-{run.name}", run_name=run.name)


# ================================================================== creating in ERPNext
@as_system
def apply_run(run_name):
    """Works through what was read. One record = one database transaction, so one bad record never affects another."""
    run = frappe.get_doc("Tally Run", run_name)
    if run.status != "Working":
        return
    conn = frappe.get_doc("Tally Connection", run.connection)
    start = time.time()
    frappe.flags.in_tally_sync = frappe.flags.in_tally_import = True
    frappe.flags.mute_emails = True
    frappe.flags.tally_groups = {}
    try:
        while True:
            names = frappe.get_all("Tally Sync Log", filters={"run": run.name, "direction": TO_ERP, "status": "Queued"},
                                   order_by="sort_order asc, voucher_date asc, name asc", pluck="name", limit=100)
            if not names:
                break
            for n in names:
                apply_log(conn, run, n)
                if time.time() - start > TIME_BOX:
                    job("apply_run", f"apply-{run.name}-{int(time.time())}", run_name=run.name)
                    return
            if frappe.db.get_value("Tally Run", run.name, "status") != "Working":
                return
        if run.opening_balances and run.action != "Match":
            apply_opening(conn, run)
        finish_run(run.name)
    finally:
        frappe.flags.in_tally_sync = frappe.flags.in_tally_import = False
        frappe.flags.mute_emails = False


def allowed_types(conn, run):
    types = {t for t in MASTERS if (run and run.get(field(t))) or flows(conn, t, TO_ERP)}
    return lambda t: t in types


def submit_wanted(conn, run, data_type):
    choice = run.import_as if run and run.import_as in ("Draft", "Submitted") else None
    r = rule(conn, data_type)
    return (choice or (r and r.import_as) or "Draft") == "Submitted"


def apply_log(conn, run, name, force=False):
    log = frappe.get_doc("Tally Sync Log", name)
    action, o = (run.action if run else "Run"), json.loads(log.payload)
    test = action == "Test"
    frappe.flags.tally_notes = []
    frappe.clear_messages()
    result = {"attempts": cint(log.attempts) + 1, "last_attempt": now_datetime(), "suggested_doctype": None, "suggested_name": None}
    try:
        result.update(_apply(conn, run, log, o, action, force))
        if test:
            if result["status"] == "Synced":
                result.update(status="Ready", message="Test passed. " + result["message"].replace("Created", "Will be created"))
                result.pop("reference_doctype", None)
                result.pop("reference_name", None)
            if result["status"] != "Linked":
                frappe.db.rollback()
    except inward.NeedsReview as e:
        frappe.db.rollback()
        result.update(status="Needs Review", message=str(e), suggested_doctype=e.doctype, suggested_name=e.name)
    except Exception as e:
        frappe.db.rollback()
        known = isinstance(e, (TallyError, frappe.ValidationError))
        text = str(e) or "; ".join(json.loads(m).get("message", "") if isinstance(m, str) else m.get("message", "")
                                   for m in frappe.local.message_log) or e.__class__.__name__
        if not known:
            frappe.log_error(title="Tally Bridge: create in ERPNext", reference_doctype="Tally Sync Log", reference_name=name)
        result.update(status="Failed", message=frappe.utils.strip_html(text)[:1000])
        frappe.flags.tally_groups = {}
    if frappe.flags.tally_notes:
        result["message"] = (result["message"] + " Note: " + " ".join(dict.fromkeys(frappe.flags.tally_notes)))[:1000]
    frappe.clear_messages()
    frappe.db.set_value("Tally Sync Log", name, result, update_modified=False)
    frappe.db.commit()
    return result["status"]


def _apply(conn, run, log, o, action, force):
    done = lambda doc, message, status="Synced": {"status": status, "message": message, "reference_doctype": doc[0], "reference_name": doc[1]}
    link = frappe.get_doc("Tally Link", log.tally_link)
    frappe.flags.tally_force = force
    if log.action == "Alter":
        return _apply_change(conn, log, link, o)
    if link.erp_name:  # created meanwhile, for example together with its first invoice
        return done((link.erp_doctype, link.erp_name), "Already in ERPNext", "Linked")
    if log.data_type in MASTERS:
        found = None if force else inward.match_master(conn, log.data_type, o)
        if found:
            registry.attach(link.name, *found, "Same name")
            return done(found, "Already in ERPNext", "Linked")
        doc = inward.create_master(conn, log.data_type, o)
        registry.attach(link.name, doc.doctype, doc.name, "Created from Tally")
        return done((doc.doctype, doc.name), f"Created {doc.doctype} {doc.name}")
    found = None if force else inward.match_voucher(conn, log.data_type, o)
    if found:
        if frappe.db.exists("Tally Link", {"connection": conn.name, "kind": "Voucher", "erp_doctype": found[0], "erp_name": found[1],
                                           "status": "Linked", "name": ["!=", link.name], "guid": ["is", "set"]}):
            raise inward.NeedsReview(f"{found[1]} is already linked to another Tally voucher.", found[0], found[1])
        registry.attach(link.name, found[0], found[1], found[2])
        note = compare(found, o)
        return done(found, f"Linked: {found[2]}." + (f" {note}" if note else ""), "Linked")
    if action == "Match":
        return {"status": "Skipped", "message": "Only in Tally. Nothing created (match only)."}
    submit = submit_wanted(conn, run, log.data_type)
    doc = inward.create_voucher(conn, log.data_type, o, allowed_types(conn, run), submit)
    starter = run and run.get("started_by")
    if starter and starter != doc.owner:
        doc.db_set("owner", starter, update_modified=False)  # the document shows who brought it in
    registry.attach(link.name, doc.doctype, doc.name, "Created from Tally")
    return done((doc.doctype, doc.name), f"Created {doc.doctype} {doc.name}" + (" and submitted" if submit else " as draft"))


def compare(found, o):
    f = {"Sales Invoice": "grand_total", "Purchase Invoice": "grand_total", "Payment Entry": "paid_amount", "Journal Entry": "total_debit"}[found[0]]
    d = frappe.db.get_value(found[0], found[1], [f, "posting_date"])
    out = []
    if d and abs(abs(flt(d[0])) - flt(o["amount"])) > 0.5 and found[0] != "Journal Entry":
        out.append(f"Amount differs: ERPNext {abs(flt(d[0])):,.2f}, Tally {flt(o['amount']):,.2f}.")
    if d and getdate(d[1]) != getdate(o["date"]):
        out.append(f"Date differs: ERPNext {getdate(d[1])}, Tally {o['date']}.")
    return " ".join(out)


def _apply_change(conn, log, link, o):
    """Something that is already linked was changed in Tally."""
    ref = (link.erp_doctype, link.erp_name)
    choice = (rule(conn, log.data_type) or frappe._dict()).conflict or "Ask me"
    out = {"reference_doctype": ref[0], "reference_name": ref[1]}
    if log.data_type in MASTERS:
        ours = link.erp_hash and link.erp_hash != registry.digest(outward.master_content(conn, *ref)) if ref[0] in ("Customer", "Supplier") else False
        if ours and choice == "Ask me":
            raise inward.NeedsReview("Changed in both Tally and ERPNext. Decide which details are right.", *ref)
        if choice == "Keep ERPNext" and ours:
            return {**out, "status": "Skipped", "message": "Changed in both; ERPNext kept (rule)."}
        changed = inward.update_master(conn, log.data_type, ref[1], o)
        return {**out, "status": "Synced" if changed else "Skipped", "message": "Updated from Tally" if changed else "Changed in Tally; nothing to update in ERPNext"}
    docstatus = frappe.db.get_value(*ref, "docstatus")
    if o["cancelled"]:
        if docstatus == 2:
            return {**out, "status": "Skipped", "message": "Cancelled on both sides"}
        raise inward.NeedsReview(f"Cancelled in Tally, but {ref[1]} is still {'submitted' if docstatus else 'a draft'} in ERPNext. "
                                 "Cancel it there if that is right.", *ref)
    if docstatus == 0 and choice == "Keep Tally" and ref[0] in ("Sales Invoice", "Purchase Invoice"):
        doc = inward.create_voucher(conn, log.data_type, o, allowed_types(conn, None), False, frappe.get_doc(*ref))
        return {**out, "status": "Synced", "message": f"Draft {doc.name} updated from Tally"}
    if choice == "Keep ERPNext":
        return {**out, "status": "Skipped", "message": "Changed in Tally; ERPNext kept (rule)."}
    note = compare(ref, o)
    raise inward.NeedsReview(f"Changed in Tally after it was linked. {note or 'Amount and date are the same.'} "
                             "ERPNext was not changed: a submitted document has to be cancelled and amended by a person.", *ref)


def apply_opening(conn, run):
    base = {"doctype": "Tally Sync Log", "connection": conn.name, "run": run.name, "direction": TO_ERP, "data_type": "Opening Balances", "action": "Create"}
    try:
        _docs, note = inward.create_opening(conn, allowed_types(conn, run))
        out = {"status": "Synced", "message": "Created " + note}
        if run.action == "Test":
            frappe.db.rollback()
            out = {"status": "Ready", "message": "Test passed. Will be created: " + note}
    except Exception as e:
        frappe.db.rollback()
        out = {"status": "Needs Review" if isinstance(e, inward.NeedsReview) else "Failed", "message": frappe.utils.strip_html(str(e))[:1000]}
    frappe.clear_messages()
    frappe.get_doc({**base, **out, "sort_order": 99}).insert(ignore_permissions=True)
    frappe.db.commit()


def finish_run(run_name, status=None, message=None):
    run = frappe.get_doc("Tally Run", run_name)
    counts = {r.status: r.n for r in frappe.db.sql(
        "select status, count(*) n from `tabTally Sync Log` where run=%s group by status", run.name, as_dict=True)}
    state = json.loads(run.state or "{}")
    failed, review = counts.get("Failed", 0), counts.get("Needs Review", 0)
    finals = sum(counts.get(s, 0) for s in ("Synced", "Linked", "Ready", "Cancelled in Tally"))
    direct = frappe.db.count("Tally Link", {"connection": run.connection, "seen_run": run.name, "kind": ["not in", ["Voucher", "Group"]], "status": "Linked"})
    direct -= frappe.db.count("Tally Sync Log", {"run": run.name, "status": "Synced", "data_type": ["in", MASTERS]})
    if not message:
        words = {"Skipped": "only in Tally (nothing created)"} if run.action == "Match" else {}
        bits = [f"{n} {words.get(s, s.lower())}" for s, n in counts.items()]
        if direct > 0:
            bits.append(f"{direct} masters already linked")
        if state.get("unused"):
            bits.append("voucher types not used: " + ", ".join(f"{k} ({v})" for k, v in state["unused"].items()))
        if state.get("gone"):
            bits.append(f"{len(state['gone'])} linked vouchers no longer exist in Tally: " + ", ".join(state["gone"][:10]))
        message = "; ".join(bits) or "Nothing to do"
    status = status or ("Completed with issues" if failed or review or state.get("gone") else "Completed")
    run.db_set({"status": status, "message": message[:1000], "finished_on": now_datetime(), "failed_count": failed, "review_count": review,
                "done_count": finals})
    if run.action == "Match" and status.startswith("Completed") and all(t in state.get("types", []) for t in VOUCHERS):
        note_matched(run)
    if review:
        tell(run, f"{review} entries may already exist. Nothing was created for them; choose which to keep.")
    frappe.db.commit()


def tell(run, text):
    """The bell in ERPNext, for the person who started the run (or who set up the connection, when it was automatic)."""
    user = run.started_by or frappe.db.get_value("Tally Connection", run.connection, "owner")
    if user and frappe.db.exists("User", {"name": user, "enabled": 1}):
        frappe.get_doc({"doctype": "Notification Log", "for_user": user, "type": "Alert", "subject": f"Tally: {text}",
                        "document_type": "Tally Run", "document_name": run.name}).insert(ignore_permissions=True)


# ================================================================== sending to Tally
def set_log(name, status, message, **more):
    frappe.db.set_value("Tally Sync Log", name, {"status": status, "message": (message or "")[:1000], "last_attempt": now_datetime(), **more},
                        update_modified=False)
    r = frappe.db.get_value("Tally Sync Log", name, ["reference_doctype", "reference_name", "direction"], as_dict=True)
    if r and r.direction == TO_TALLY and r.reference_name and frappe.get_meta(r.reference_doctype).has_field("tally_sync_status"):
        shown = {"Sent": "Queued", "Linked": "Synced", "Needs Review": "Failed", "Ready": None}.get(status, status)
        if shown:
            frappe.db.set_value(r.reference_doctype, r.reference_name, {
                "tally_sync_status": shown, "tally_sync_log": name,
                **({"tally_voucher_no": more.get("tally_voucher_no") or r.reference_name, "tally_synced_on": now_datetime()} if shown == "Synced" else {}),
            }, update_modified=False)


def queue_out(conn, doctype, name, action, data_type, run=None, day=None, status="Queued"):
    open_ = frappe.db.get_value("Tally Sync Log", {"connection": conn.name, "direction": TO_TALLY, "reference_doctype": doctype,
                                                   "reference_name": name, "action": action, "status": "Queued"})
    if open_:
        return open_
    log = frappe.get_doc({"doctype": "Tally Sync Log", "connection": conn.name, "direction": TO_TALLY, "data_type": data_type, "action": action,
                          "status": status, "reference_doctype": doctype, "reference_name": name, "run": run, "voucher_date": day,
                          "sort_order": ORDER[data_type], "message": "Waiting to be sent to Tally"}).insert(ignore_permissions=True)
    if status == "Queued":
        set_log(log.name, "Queued", "Waiting to be sent to Tally")
    return log.name


@as_system
def collect_outgoing(run_name):
    """ERPNext to Tally for a chosen period: list everything that is not in Tally yet."""
    run = frappe.get_doc("Tally Run", run_name)
    conn = frappe.get_doc("Tally Connection", run.connection)
    n = 0
    linked = {(r.erp_doctype, r.erp_name) for r in frappe.get_all("Tally Link", filters={"connection": conn.name, "status": "Linked"},
                                                                  fields=["erp_doctype", "erp_name"], limit_page_length=0)}
    for t in MASTERS + VOUCHERS:
        if not run.get(field(t)):
            continue
        rows = [(d, r, None) for d, r in outward.master_records(conn, t)] if t in MASTERS else outward.documents(conn, t, run.from_date, run.to_date)
        for doctype, name, day in rows:
            n += 1
            if (doctype, name) not in linked:
                queue_out(conn, doctype, name, "Create", t, run.name, day)
            if n % 200 == 0:
                frappe.db.commit()
    run.db_set("read_count", n, update_modified=False)
    frappe.db.commit()
    if run.action == "Test":
        test_outgoing(run.name)
    else:
        dispatch(conn.name)
        finish_push(run.name)


@as_system
def test_outgoing(run_name):
    """Builds every message without sending any."""
    run, start = frappe.get_doc("Tally Run", run_name), time.time()
    conn = frappe.get_doc("Tally Connection", run.connection)
    while True:
        logs = frappe.get_all("Tally Sync Log", filters={"run": run.name, "status": "Queued"}, fields=["*"], limit=200, order_by="sort_order, name")
        if not logs:
            break
        for log in logs:
            try:
                entry = build_entry(conn, log)
                status, message = entry.get("final") or ("Ready", "Test passed. Will be sent.")
                more = {"request_xml": "\n".join(entry.get("messages") or [])}
            except outward.MissingMaster as e:
                status, message, more = "Ready", "Will be sent after its new masters: " + ", ".join(n for _d, n in e.masters), {}
            except (TallyError, frappe.ValidationError) as e:
                status, message, more = "Failed", str(e), {}
            frappe.db.set_value("Tally Sync Log", log.name, {"status": status, "message": message[:1000], **more}, update_modified=False)
        frappe.db.commit()
        if time.time() - start > TIME_BOX:
            return job("test_outgoing", f"test-{run.name}-{int(time.time())}", run_name=run.name)
    finish_run(run.name)


def build_entry(conn, log):
    """-> {log, messages, register[]} or {final: (status, message)} when there is nothing to send."""
    dt, name = log.reference_doctype, log.reference_name
    if not frappe.db.exists(dt, name):
        return {"final": ("Skipped", "No longer exists in ERPNext")}
    if log.data_type in MASTERS:
        messages, data, extras = outward.build_master(conn, dt, name)
        if messages is None:  # already in Tally under the same name
            registry.attach(extras.name, dt, name, "Same name", erp_hash=registry.digest(data))
            return {"final": ("Linked", f"Already in Tally as '{extras.tally_name}'")}
        if not messages:
            return {"final": ("Skipped", "Nothing to change in Tally")}
        reg = [{"kind": k, "tally_name": t, "doctype": d, "name": n} for k, t, d, n in extras]
        link = registry.find(conn.name, KIND[dt], erp=(dt, name))
        reg.append({"kind": KIND[dt], "tally_name": link.tally_name if link else data["name"], "doctype": dt, "name": name, "erp_hash": registry.digest(data),
                    **({} if link else {"tally_parent": data.get("group") or {"Customer": conn.customer_group, "Supplier": conn.supplier_group}.get(dt)})})
        return {"messages": messages, "register": reg}

    doc = frappe.get_doc(dt, name)
    link = registry.find(conn.name, "Voucher", erp=(dt, name))
    if log.action == "Cancel":
        if not link or link.is_cancelled:
            return {"final": ("Skipped", "Not in Tally; nothing to cancel")}
        return {"messages": [x.cancel_voucher(link.voucher_type, getdate(link.voucher_date), link.tally_name, link.master_id)],
                "register": [{"kind": "Voucher", "tally_name": link.tally_name, "doctype": dt, "name": name, "is_cancelled": 1}]}
    if doc.docstatus != 1:
        return {"final": ("Skipped", "Not submitted in ERPNext any more")}
    if link:
        return {"final": ("Linked", f"Already in Tally as {link.tally_name}")}
    ref = outward.tally_reference(doc)
    if ref:
        return {"final": ("Linked", f"Already in Tally as {ref} (Tally number on the document). Not sent again.")}
    copy = next((t for t in duplicates.twins(doc) if duplicates.tally_number(conn.name, dt, t.name)), None)
    if copy and "send anyway" not in (log.message or ""):
        return {"final": ("Needs Review", f"{copy.name} has the same party, date and amount and is already in Tally as "
                                          f"{duplicates.tally_number(conn.name, dt, copy.name)}. Not sent, to avoid a duplicate. Open {name} to remove one copy.")}
    v = outward.build_voucher(conn, doc)
    if v is None:
        return {"final": ("Skipped", "Internal stock entry; not kept in Tally")}
    twin = outward.possible_duplicate(conn, v, log.data_type)
    if twin and "send anyway" not in (log.message or ""):
        return {"final": ("Needs Review", f"Tally already has {twin} with the same party, date and amount. Not sent, to avoid a duplicate.")}
    return {"messages": [x.voucher(v)], "voucher": True,
            "register": [{"kind": "Voucher", "tally_name": v["number"], "doctype": dt, "name": name, "voucher_type": v["type"], "base_type": log.data_type,
                          "voucher_date": str(v["date"]), "party": (v["party"] or "")[:140], "amount": v["amount"], "is_cancelled": 0}]}


@as_system
def dispatch(conn_name):
    """Builds the next message for Tally from the waiting records. Masters first, then vouchers by date."""
    conn = frappe.get_doc("Tally Connection", conn_name)
    if not conn.enabled:
        return
    frappe.db.sql("select name from `tabTally Connection` where name=%s for update", conn.name)
    if frappe.db.exists("Tally Request", {"connection": conn.name, "purpose": "push", "status": ["in", ["Queued", "Sent", "Answered"]]}):
        return
    waiting = {"connection": conn.name, "direction": TO_TALLY, "status": "Queued"}
    if not frappe.db.exists("Tally Sync Log", waiting):
        return
    if not conn.masters_read_on:
        return read_masters_first(conn)
    frappe.flags.tally_groups = {}
    while True:
        logs = frappe.get_all("Tally Sync Log", filters=waiting, fields=["*"], order_by="sort_order asc, voucher_date asc, name asc", limit=MASTER_BATCH)
        if not logs:
            break
        masters = logs[0].data_type in MASTERS
        entries, messages, new_masters = [], [], False
        for log in logs:
            if (log.data_type in MASTERS) != masters or (not masters and len(entries) >= VOUCHER_BATCH):
                break
            if entries and (log.action == "Cancel" or entries[-1]["action"] == "Cancel" or cint(log.attempts)):
                break  # cancellations and repeats travel alone, so an error is never blamed on another record
            try:
                entry = build_entry(conn, log)
            except outward.MissingMaster as e:
                try:
                    new_masters = queue_missing(conn, log, e.masters) or new_masters
                except TallyError as e2:
                    set_log(log.name, "Failed", str(e2))
                continue
            except (TallyError, frappe.ValidationError) as e:
                set_log(log.name, "Failed", str(e))
                continue
            except Exception:
                frappe.log_error(title="Tally Bridge: build message", reference_doctype="Tally Sync Log", reference_name=log.name)
                set_log(log.name, "Failed", "Unexpected error. See Error Log.")
                continue
            if entry.get("final"):
                set_log(log.name, *entry["final"])
                continue
            # two records in one message may need the same new unit or group: send it once
            seen = {(r["kind"], registry.norm(r["tally_name"])) for en in entries for r in en["register"]}
            keep = [i for i, r in enumerate(entry["register"]) if (r["kind"], registry.norm(r["tally_name"])) not in seen]
            if len(keep) < len(entry["register"]) and (len(entry["register"]) - 1) not in keep:
                set_log(log.name, "Failed", f"Another record with the name '{entry['register'][-1]['tally_name']}' is being sent. Rename one of them.")
                continue
            sent = [entry["messages"][i] for i in keep] if len(entry["messages"]) == len(entry["register"]) else entry["messages"]
            messages += sent
            entries.append({"log": log.name, "action": log.action, "register": [entry["register"][i] for i in keep], "count": len(sent)})
            frappe.db.set_value("Tally Sync Log", log.name, "request_xml", "\n".join(sent), update_modified=False)
            if cint(log.attempts):
                break
        if entries:
            for e in entries:
                set_log(e["log"], "Sent", "Sent; waiting for Tally's answer")
            make_request(conn, "push", x.import_envelope("All Masters" if masters else "Vouchers", conn.tally_company, messages),
                         run=None, entries=entries, vouchers=not masters)
            break
        if not new_masters and frappe.db.count("Tally Sync Log", waiting) >= len(logs) and all(
                frappe.db.get_value("Tally Sync Log", r.name, "status") == "Queued" for r in logs):
            break  # nothing moved; never loop
    frappe.db.commit()


def queue_missing(conn, log, masters):
    """A customer, supplier or item that Tally does not have yet is sent before the voucher that needs it."""
    new = False
    for dt, name in masters:
        data_type = {"Customer": "Customers", "Supplier": "Suppliers", "Item": "Items"}[dt]
        if not (conn.create_missing_parties if dt != "Item" else flows(conn, "Items", TO_TALLY)):
            raise TallyError(f"{dt} {name} is not in Tally. " + ("Send Items to Tally first, or choose 'Accounts only' for invoices."
                                                                 if dt == "Item" else "Creating missing ledgers is switched off."))
        failed = frappe.get_all("Tally Sync Log", filters={"connection": conn.name, "direction": TO_TALLY, "reference_doctype": dt, "reference_name": name,
                                                           "status": ["in", ["Failed", "Needs Review"]], "creation": [">", log.creation]},
                                fields=["message"], limit=1)
        if failed:
            raise TallyError(f"{dt} {name} could not be created in Tally: {failed[0].message}")
        if not frappe.db.exists("Tally Sync Log", {"connection": conn.name, "direction": TO_TALLY, "reference_doctype": dt, "reference_name": name,
                                                   "status": ["in", ["Queued", "Sent"]]}):
            queue_out(conn, dt, name, "Create", data_type, log.run)
            new = True
    return new


def on_push(conn, req, ctx):
    req.db_set("status", "Done", update_modified=False)  # so that the next message can be built below
    r = parse_import_response(req.response_xml)
    entries, total = ctx.entries, sum(e["count"] for e in ctx.entries)
    if not r["bad"] and r["ok"] >= total:
        for e in entries:
            for g in e["register"]:
                g = dict(g)
                kind, tally_name, dt, name = g.pop("kind"), g.pop("tally_name"), g.pop("doctype"), g.pop("name")
                if len(entries) == 1 and kind == "Voucher" and r["last_vch_id"] and e["action"] == "Create":
                    g["master_id"] = r["last_vch_id"]
                registry.register_sent(conn.name, kind, tally_name, dt, name, **g)
            last = e["register"][-1]
            cancelled = e["action"] == "Cancel"
            set_log(e["log"], "Cancelled in Tally" if cancelled else "Synced", "Cancelled in Tally" if cancelled else f"In Tally as {last['tally_name']}",
                    tally_voucher_no=last["tally_name"], response_xml=req.response_xml if len(entries) == 1 else None)
        if ctx.vouchers and r["created"] and r["last_vch_id"]:
            make_request(conn, "confirm", x.export_request(conn.tally_company, "Voucher Light", master_after=max(r["last_vch_id"] - total - 5, 0)),
                         logs=[e["log"] for e in entries], created=r["created"], total=total)
    elif len(entries) > 1:
        # Tally does not say which record it refused. Send each one alone: the REMOTEID stops a second copy.
        for e in entries:
            set_log(e["log"], "Queued", "Sent again separately", attempts=1)
    else:
        message = r["line_error"] or ("Tally ignored it: the same voucher number may already exist." if r["ignored"] else
                                      "Tally did not accept it. See the reply below.")
        set_log(entries[0]["log"], "Failed", message, response_xml=req.response_xml, attempts=1)
    frappe.db.commit()
    dispatch(conn.name)
    for name in {frappe.db.get_value("Tally Sync Log", e["log"], "run") for e in entries}:
        finish_push(name)


def on_confirm(conn, req, ctx):
    """Reads back what was just created: proves it is there and stores Tally's own ids for later changes."""
    found = {registry.origin(o): o for o in parse(req.response_xml) if o["kind"] == "Voucher" and registry.origin(o)}
    for name in ctx.logs:
        log = frappe.db.get_value("Tally Sync Log", name, ["reference_doctype", "reference_name", "action", "status"], as_dict=True)
        o = found.get((log.reference_doctype, log.reference_name)) if log else None
        if o:
            link = registry.find(conn.name, "Voucher", erp=(log.reference_doctype, log.reference_name))
            frappe.db.set_value("Tally Link", link.name, {"master_id": o["master_id"], "tally_name": o["number"] or link.tally_name,
                                "guid": o["guid"], "link_key": registry.key_for(conn.name, "Voucher", guid=o["guid"]) if o["guid"] else link.link_key},
                                update_modified=False)
            set_log(name, "Synced", f"In Tally as {o['number']} (read back and confirmed)", tally_voucher_no=o["number"], tally_master_id=str(o["master_id"]))
        elif log and log.action == "Create" and ctx.created == ctx.total:
            set_log(name, "Synced", "Tally accepted it, but it was not found when read back. Check the Day Book.")


def finish_push(run_name):
    if run_name and frappe.db.get_value("Tally Run", run_name, "status") == "Working" and not frappe.db.exists(
            "Tally Sync Log", {"run": run_name, "status": ["in", ["Queued", "Sent"]]}):
        finish_run(run_name)


# ================================================================== automatic
def read_masters_first(conn):
    """The very first sending needs to know which ledgers Tally already has."""
    if not frappe.db.exists("Tally Run", {"connection": conn.name, "status": "Reading Tally"}):
        run = frappe.get_doc({"doctype": "Tally Run", "connection": conn.name, "direction": TO_ERP, "customers": 1, "suppliers": 1, "accounts": 1,
                              "items": 1, "units": 1, "item_groups": 1, "cost_centers": 1, "warehouses": 1}).insert(ignore_permissions=True)
        start_run(run.name, "Match")


def on_check(conn, req, ctx):
    """Tally tells the number of its last change. Only when it moved is anything read."""
    c = next((c for c in parse(req.response_xml) if c["kind"] == "Company" and registry.norm(c["name"]) == registry.norm(conn.tally_company)), None)
    if not c:
        raise TallyError(f"Company '{conn.tally_company}' is not open in Tally.")
    types = [r.data_type for r in conn.rules if r.automatic and r.direction in (TO_ERP, BOTH)]
    masters = c["max_master"] > cint(conn.master_cursor)
    vouchers = c["max_voucher"] > cint(conn.voucher_cursor) and any(t in VOUCHERS for t in types)
    if not types or not (masters or vouchers):
        return
    run = frappe.get_doc({"doctype": "Tally Run", "connection": conn.name, "direction": TO_ERP, "is_automatic": 1, "from_date": conn.sync_from_date,
                          "to_date": add_to_date(nowdate(), days=366), **{field(t): 1 for t in types}}).insert(ignore_permissions=True)
    kinds = ["Company", "Group", "Voucher Type", "Ledger"] + [READ_KINDS[t] for t in types if t in READ_KINDS]
    if vouchers:
        kinds += [k for k in ("Unit", "Stock Item") if k not in kinds] + ["Voucher"]
    state = {"kinds": kinds, "types": types, "i": 0, "after": 0, "master_from": cint(conn.master_cursor), "voucher_from": cint(conn.voucher_cursor)}
    run.db_set({"action": "Run", "status": "Reading Tally", "started_on": now_datetime(), "state": json.dumps(state)}, update_modified=False)
    ask(conn, run, state)


def tick():
    """Every two minutes: send what waits, and ask Tally whether anything changed."""
    for name in frappe.get_all("Tally Connection", filters={"enabled": 1}, pluck="name"):
        try:
            conn = frappe.get_doc("Tally Connection", name)
            for r in frappe.get_all("Tally Request", filters={"connection": name, "status": "Answered",
                                                              "answered_on": ["<", add_to_date(now_datetime(), minutes=-3)]}, pluck="name"):
                job("handle_answer", f"answer-{r}", name=r)  # a worker was restarted in the middle
            dispatch(name)
            busy = frappe.db.exists("Tally Request", {"connection": name, "status": ["in", ["Queued", "Sent", "Answered"]]}) or frappe.db.exists(
                "Tally Run", {"connection": name, "status": ["in", ["Reading Tally", "Working"]]})
            if not busy and any(r.automatic and r.direction in (TO_ERP, BOTH) for r in conn.rules):
                make_request(conn, "check", x.export_request(conn.tally_company, "Company"))
            kick(conn)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title="Tally Bridge: scheduler", reference_doctype="Tally Connection", reference_name=name)
            frappe.db.commit()


def cleanup():
    """Requests hold full copies of accounting data; they are kept only as long as they help."""
    frappe.db.delete("Tally Request", {"status": "Done", "creation": ["<", add_to_date(now_datetime(), days=-7)]})
    frappe.db.sql("""update `tabTally Sync Log` set payload=null, request_xml=null, response_xml=null
        where status in ('Synced','Linked','Skipped','Cancelled in Tally') and creation < %s and (payload is not null or request_xml is not null)""",
                  add_to_date(now_datetime(), days=-30))
    frappe.db.delete("Tally Run", {"is_automatic": 1, "status": "Completed", "read_count": 0, "creation": ["<", add_to_date(now_datetime(), days=-7)]})

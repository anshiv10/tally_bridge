"""The two calls the connector on the Tally computer makes. It connects outwards over HTTPS, so no port is opened
in the office and Tally is never reachable from the internet."""
import base64
import gzip
import io

import frappe
from frappe.utils import cint, now_datetime

from tally_bridge.tally import engine
from tally_bridge.tally.client import decode

MAX_BYTES = 60 * 1024 * 1024


def _connection():
    frappe.only_for("Tally Connector")
    name = frappe.db.get_value("Tally Connection", {"connector_user": frappe.session.user, "mode": "Connector"})
    if not name:
        frappe.throw("No Tally Connection uses this connector user.", frappe.PermissionError)
    return frappe.get_doc("Tally Connection", name)


@frappe.whitelist(methods=["POST"])
def poll(version=None):
    """-> {request, xml, timeout} or {wait: seconds}"""
    conn = _connection()
    frappe.db.set_value("Tally Connection", conn.name, {"connector_seen": now_datetime(), "connector_version": (version or "")[:20]},
                        update_modified=False)
    if not conn.enabled:
        return {"wait": 60, "company": conn.tally_company, "note": "Switched off in ERPNext"}
    req = engine.next_request(conn)
    if req:
        return {"request": req.name, "xml": req.request_xml, "timeout": cint(conn.timeout) or 60, "company": conn.tally_company}
    busy = frappe.db.exists("Tally Request", {"connection": conn.name, "status": ["in", ["Queued", "Sent", "Answered"]]})
    return {"wait": 2 if busy else 15, "company": conn.tally_company}


@frappe.whitelist(methods=["POST"])
def answer(request, data=None, error=None):
    """data: gzip + base64 of Tally's reply, byte for byte."""
    conn = _connection()
    req = frappe.get_doc("Tally Request", request)
    if req.connection != conn.name:
        raise frappe.PermissionError
    if req.status != "Sent":
        return {"ok": True, "note": "Already answered"}
    if error:
        engine.back_to_queue(req, str(error))
        return {"ok": True}
    raw = gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(data or ""))).read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        engine.give_up(req.name, "Tally's reply is larger than 60 MB. Choose a shorter period.")
        return {"ok": True}
    engine.store_answer(req, decode(raw))
    engine.job("handle_answer", f"answer-{req.name}", name=req.name)
    return {"ok": True}

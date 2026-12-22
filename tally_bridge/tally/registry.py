"""Tally Link: the memory of which Tally object belongs to which ERPNext record.

Everything that prevents duplicates and echoes goes through here.
"""
import hashlib
import json
import re

import frappe
from frappe.utils import now_datetime

from tally_bridge.tally.constants import TALLY_GROUPS

MARK = re.compile(r"\[ERPNext:([^:\]]+):([^\]]+)\]|From ERPNext (Sales Invoice|Purchase Invoice|Payment Entry|Journal Entry) (\S+)")
REMOTE = re.compile(r"^ERPNext-(Sales Invoice|Purchase Invoice|Payment Entry|Journal Entry)-(.+)$")


def digest(data):
    return hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def norm(name):
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def content(obj):
    """What counts as 'changed in Tally': everything except its ids."""
    skip = ("guid", "alter_id", "master_id", "remote_id", "difference")
    return digest({k: v for k, v in obj.items() if k not in skip})


def key_for(connection, kind, guid=None, name=None, erp=None):
    if guid:
        return digest([connection, kind, "guid", guid])
    if erp:
        return digest([connection, "erp", *erp])
    return digest([connection, kind, "name", norm(name)])


def find(connection, kind=None, guid=None, tally_name=None, erp=None):
    f = {"connection": connection}
    if kind:
        f["kind"] = kind
    if guid:
        f["guid"] = guid
    if tally_name is not None:
        f["tally_name"] = tally_name
        f["status"] = ["!=", "Deleted in Tally"]
    if erp:
        f["erp_doctype"], f["erp_name"] = erp
    rows = frappe.get_all("Tally Link", filters=f, fields=["*"], order_by="status asc, creation asc", limit=1)
    return rows[0] if rows else None


def marker(doctype, name):
    return f"[ERPNext:{doctype}:{name}]"


def origin(obj):
    """If the voucher was sent by this app: (doctype, name)."""
    m = REMOTE.match(obj.get("remote_id") or "")
    if m:
        return m.group(1), m.group(2)
    m = MARK.search(obj.get("narration") or "")
    if m:
        return (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
    return None


def remember(connection, obj, run=None, erp=None, matched_by=None, row=None, **more):
    """Insert or update the link row for one object read from Tally. Returns the row name."""
    kind = obj["kind"]
    row = row or (find(connection, kind, guid=obj["guid"]) if obj.get("guid") else None)
    if not row and kind != "Voucher":
        row = find(connection, kind, tally_name=obj["name"])
    values = {
        "tally_name": (obj.get("number") if kind == "Voucher" else obj["name"]) or "",
        "tally_parent": obj.get("parent"), "guid": obj.get("guid"), "master_id": obj.get("master_id"),
        "alter_id": obj.get("alter_id"), "seen_run": run,
    }
    if obj.get("guid"):
        values["link_key"] = key_for(connection, kind, guid=obj["guid"])
    if kind == "Voucher":
        values.update(voucher_type=obj["type"], voucher_date=obj["date"] or None, party=(obj.get("party") or "")[:140],
                      amount=obj.get("amount"), is_cancelled=int(bool(obj.get("cancelled"))))
    elif kind in ("Ledger", "Stock Item", "Unit", "Group"):
        values["payload"] = json.dumps(obj)
    values["tally_hash"] = content(obj)
    if erp:
        values.update(erp_doctype=erp[0], erp_name=erp[1], status="Linked", matched_by=matched_by, linked_on=now_datetime())
    values.update(more)
    if row:
        if row.status == "Deleted in Tally" and "status" not in values:
            values["status"] = "Linked" if row.erp_name else "Only in Tally"
        frappe.db.set_value("Tally Link", row.name, values, update_modified=False)
        return row.name
    doc = frappe.get_doc({"doctype": "Tally Link", "connection": connection, "kind": kind, "status": "Only in Tally",
                          "link_key": key_for(connection, kind, name=obj.get("name")), **values})
    doc.flags.ignore_links = True
    return doc.insert(ignore_permissions=True).name


def attach(link_name, doctype, name, matched_by, **more):
    frappe.db.set_value("Tally Link", link_name, {
        "erp_doctype": doctype, "erp_name": name, "status": "Linked", "matched_by": matched_by,
        "linked_on": now_datetime(), **more}, update_modified=False)


def register_sent(connection, kind, tally_name, doctype, name, **more):
    """After ERPNext created something in Tally. Its GUID follows when Tally is read."""
    row = find(connection, erp=(doctype, name), kind=kind)
    values = {"tally_name": tally_name, "status": "Linked", "matched_by": "Sent from ERPNext", "linked_on": now_datetime(), **more}
    if row:
        frappe.db.set_value("Tally Link", row.name, values, update_modified=False)
        return row.name
    doc = frappe.get_doc({"doctype": "Tally Link", "connection": connection, "kind": kind, "erp_doctype": doctype,
                          "erp_name": name, "link_key": key_for(connection, kind, erp=(doctype, name)), **values})
    return doc.insert(ignore_permissions=True).name


# ------------------------------------------------------------------ groups
def groups(connection):
    """{group: parent}, lower case keys, including Tally's own 28."""
    cache = frappe.flags.setdefault("tally_groups", {})
    if connection not in cache:
        tree = {norm(k): (k, v[1]) for k, v in TALLY_GROUPS.items()}
        for r in frappe.get_all("Tally Link", filters={"connection": connection, "kind": "Group"},
                                fields=["tally_name", "tally_parent"], limit_page_length=0):
            if norm(r.tally_name) not in tree:
                tree[norm(r.tally_name)] = (r.tally_name, r.tally_parent or "")
        cache[connection] = tree
    return cache[connection]


def chain(connection, group):
    """'Pune Customers' -> ['Pune Customers', 'Sundry Debtors', 'Current Assets']"""
    tree, out, g = groups(connection), [], group
    while g and norm(g) in tree and tree[norm(g)][0] not in out:
        out.append(tree[norm(g)][0])
        g = tree[norm(g)][1]
    return out or ([group] if group else [])


def ledger_type(connection, parent):
    c = chain(connection, parent)
    if "Sundry Debtors" in c:
        return "Customers"
    if "Sundry Creditors" in c:
        return "Suppliers"
    return "Accounts"

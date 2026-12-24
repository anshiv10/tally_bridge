"""Tally -> ERPNext: finds the matching ERPNext record, or builds a new one from what Tally sent."""
import difflib
import json
import re

import frappe
from frappe.utils import add_days, cint, flt, getdate

from tally_bridge.tally import registry
from tally_bridge.tally.client import TallyError
from tally_bridge.tally.constants import TALLY_GROUPS
from tally_bridge.tally.outward import REF_FIELDS

VOUCHER_DOCTYPE = {"Sales": "Sales Invoice", "Credit Note": "Sales Invoice", "Purchase": "Purchase Invoice",
                   "Debit Note": "Purchase Invoice"}
GST_RATES = (0.05, 0.125, 0.75, 1.5, 2.5, 3, 6, 9, 14, 20, 0.1, 0.25, 5, 12, 18, 28, 40)


class NeedsReview(TallyError):
    """Safe to continue only after a person looks. Carries the ERPNext record it may be."""

    def __init__(self, message, doctype=None, name=None):
        self.doctype, self.name = doctype, name
        super().__init__(message)


def _save(doc, submit=False):
    doc.flags.ignore_permissions = True
    if doc.doctype == "Account":  # only for this company: ERPNext would copy it into every child company, or refuse when one lacks the group
        doc.flags.ignore_root_company_validation = True
    doc.flags.skip_pharmacy_stock = True  # taal_inventory: a draft from Tally does not need stock today; submitting does
    doc.flags.tally_import = True  # other apps' scripts can test this flag
    doc.flags.legacy_import = True  # textile_erp then leaves the taxes exactly as Tally has them
    doc.insert() if doc.is_new() else doc.save()
    if submit:
        doc.submit()
    return doc


# ================================================================== matching
def match_master(conn, data_type, obj):
    """An existing ERPNext record with the same identity, or None. More than one candidate -> NeedsReview."""
    name = obj["name"]
    if data_type in ("Customers", "Suppliers"):
        dt, field = ("Customer", "customer_name") if data_type == "Customers" else ("Supplier", "supplier_name")
        if frappe.db.exists(dt, name):
            return dt, frappe.db.get_value(dt, name, "name")
        rows = frappe.get_all(dt, filters={field: name}, pluck="name", limit=2)
        if len(rows) > 1:
            raise NeedsReview(f"Several {data_type.lower()} are named '{name}'. Choose one.", dt, rows[0])
        return (dt, rows[0]) if rows else None
    if data_type == "Accounts":
        m = next((r for r in conn.ledger_mapping if registry.norm(r.tally_ledger) == registry.norm(name)
                  and not r.not_in_tally), None)
        if m:
            return "Account", m.account
        rows = frappe.get_all("Account", filters={"company": conn.company, "account_name": name, "is_group": 0}, pluck="name", limit=1)
        return ("Account", rows[0]) if rows else None
    if data_type == "Items":
        if frappe.db.exists("Item", name):
            return "Item", frappe.db.get_value("Item", name, "name")
        rows = frappe.get_all("Item", filters={"item_name": name}, pluck="name", limit=2)
        if len(rows) > 1:
            raise NeedsReview(f"Several items are named '{name}'. Choose one.", "Item", rows[0])
        return ("Item", rows[0]) if rows else None
    if data_type == "Units":
        guess = {"nos": "Nos", "pcs": "Nos", "no": "Nos", "kgs": "Kg", "kg": "Kg", "ltr": "Litre", "box": "Box", "strip": "Strip"}
        for n in (name, guess.get(name.lower().rstrip("."), "")):
            if n and frappe.db.exists("UOM", n):
                return "UOM", frappe.db.get_value("UOM", n, "name")
        return None
    if data_type == "Item Groups":
        return ("Item Group", frappe.db.get_value("Item Group", name, "name")) if frappe.db.exists("Item Group", name) else None
    dt, field = {"Cost Centers": ("Cost Center", "cost_center_name"), "Warehouses": ("Warehouse", "warehouse_name")}[data_type]
    rows = frappe.get_all(dt, filters={field: name, "company": conn.company}, pluck="name", limit=1)
    return (dt, rows[0]) if rows else None


def _plain(name):
    """'Nikhil  Jain PrEP - 1' -> 'nikhil jain prep'"""
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\s-\s\d+$", "", (name or "").lower())).strip()


def similar(doctype, name):
    """An existing record whose name is nearly the same: probably the same one, typed differently. A person decides."""
    field = {"Customer": "customer_name", "Supplier": "supplier_name", "Item": "item_name"}[doctype]
    box, want = {}, _plain(name)
    for r in frappe.get_all(doctype, filters={"disabled": 0}, fields=["name", field], order_by="creation desc", limit_page_length=0):
        box[_plain(r[field] or r.name)] = r.name  # the oldest one wins
    if doctype == "Item":
        squeezed = {k.replace(" ", ""): v for k, v in box.items()}
        if want.replace(" ", "") in squeezed:
            return squeezed[want.replace(" ", "")]
    hit = difflib.get_close_matches(want, list(box), 1, 0.88)
    return box[hit[0]] if want and hit else None


def linked_party(conn, ledger):
    row = registry.find(conn.name, "Ledger", tally_name=ledger)
    return (row.erp_doctype, row.erp_name) if row and row.erp_name else None


def match_voucher(conn, base_type, obj):
    """-> (doctype, name, how) or None. Raises NeedsReview when it looks like an existing entry but is not certain."""
    own = registry.origin(obj)
    if own and frappe.db.exists(*own):
        return (*own, "Sent from ERPNext")
    dt = VOUCHER_DOCTYPE.get(base_type)
    number = obj.get("number")
    if dt and number:
        meta = frappe.get_meta(dt)
        for f in REF_FIELDS[dt]:
            if meta.has_field(f):
                name = frappe.db.get_value(dt, {f: ["in", [number, reference(conn, obj)]], "company": conn.company, "docstatus": ["<", 2]})
                if name:
                    return dt, name, "Tally number on the ERPNext document"
        if frappe.db.exists(dt, {"name": number, "company": conn.company, "docstatus": ["<", 2]}):
            return dt, number, "Same number"
    return _match_by_content(conn, base_type, dt, obj)


def reference(conn, obj):
    """'2121' -> 'TPC/2026-27/2121'. Tally starts at 1 again every year, and the field on the invoice is unique."""
    number = str(obj.get("number") or "")
    if not number.isdigit():
        return number
    day = getdate(obj["date"])
    start = day.year if day.month > 3 else day.year - 1
    return f"{frappe.get_cached_value('Company', conn.company, 'abbr')}/{start}-{str(start + 1)[2:]}/{number}"


def _match_by_content(conn, base_type, dt, obj):
    party = linked_party(conn, obj.get("party"))
    amount, day = flt(obj.get("amount"), 2), getdate(obj["date"])
    if dt:
        if not party:
            return None
        field = "customer" if dt == "Sales Invoice" else "supplier"
        flt_ = {"company": conn.company, "docstatus": ["<", 2], field: party[1],
                "is_return": int(base_type in ("Credit Note", "Debit Note")),
                "posting_date": ["between", [add_days(day, -3), add_days(day, 3)]]}
        rows = frappe.get_all(dt, filters=flt_, fields=["name", "posting_date as day", "grand_total as amount"], limit_page_length=0)
    elif base_type in ("Receipt", "Payment", "Contra"):
        dt = "Payment Entry"
        flt_ = {"company": conn.company, "docstatus": ["<", 2],
                "payment_type": {"Receipt": "Receive", "Payment": "Pay", "Contra": "Internal Transfer"}[base_type],
                "posting_date": ["between", [add_days(day, -3), add_days(day, 3)]]}
        if party:
            flt_["party"] = party[1]
        rows = frappe.get_all(dt, filters=flt_, fields=["name", "posting_date as day", "paid_amount as amount"], limit_page_length=0)
    else:
        dt = "Journal Entry"
        rows = frappe.get_all(dt, filters={"company": conn.company, "docstatus": ["<", 2], "posting_date": day, "total_debit": amount},
                              fields=["name", "posting_date as day", "total_debit as amount"], limit_page_length=0)
        rows = [r for r in rows if _same_accounts(conn, r.name, obj)]
    rows = [r for r in rows if abs(abs(flt(r.amount)) - amount) < 0.51]
    rows = [r for r in rows if not registry.find(conn.name, "Voucher", erp=(dt, r.name))]
    if not rows:
        return None
    exact = [r for r in rows if getdate(r.day) == day]
    twins = [t for t in frappe.get_all("Tally Link", fields=["amount", "guid"], limit_page_length=0, filters={
        "connection": conn.name, "kind": "Voucher", "status": "Only in Tally", "base_type": base_type, "voucher_date": day,
        "party": (obj.get("party") or "")[:140], "is_cancelled": 0}) if t.guid != obj.get("guid") and abs(flt(t.amount) - amount) < 0.51]
    if len(exact) == 1 and not twins and (party or base_type in ("Contra", "Journal")):
        return dt, exact[0].name, "Same party, date and amount"
    pick = (exact or rows)[0]
    raise NeedsReview(f"Looks like {dt} {pick.name} ({pick.day}, {flt(pick.amount):,.2f}). Not created, to avoid a duplicate. "
                      "Link it, or create it anyway.", dt, pick.name)


def _same_accounts(conn, je, obj):
    have = {r.account for r in frappe.get_all("Journal Entry Account", filters={"parent": je}, fields=["account"], limit_page_length=0)}
    want = {resolve_account(conn, line["ledger"], soft=True) for line in obj["lines"]
            if registry.ledger_type(conn.name, _parent(conn, line["ledger"])) == "Accounts"}
    return want - {None} <= have


# ================================================================== masters
def resolve_account(conn, ledger, soft=False, incoming=None):
    """incoming: True for input tax (a purchase, or a debit), False for output tax. One Tally ledger can serve both."""
    mapped = [r.account for r in conn.ledger_mapping if registry.norm(r.tally_ledger) == registry.norm(ledger) and not r.not_in_tally]
    inputs = _gst_accounts(conn, False) if incoming is not None else set()
    if mapped and incoming is not None:
        fit = [a for a in mapped if (a in inputs) == incoming]
        mapped = fit or (mapped if incoming else [])  # tax of a sale never lands in an input account
    if mapped:
        return mapped[0]
    row = registry.find(conn.name, "Ledger", tally_name=ledger)
    if row and row.erp_doctype == "Account" and (incoming is not False or row.erp_name not in inputs):
        return row.erp_name
    name = frappe.db.get_value("Account", {"company": conn.company, "account_name": ledger, "is_group": 0})
    if name or soft:
        return name
    if row and row.payload and row.tally_parent and (frappe.flags.tally_allowed or (lambda t: False))("Accounts"):
        doc = _account(conn, json.loads(row.payload))
        if not row.erp_name:
            registry.attach(row.name, "Account", doc.name, "Created with its first entry")
        return doc.name
    raise TallyError(f"Tally ledger '{ledger}' has no account in ERPNext. Tick Accounts as well, or map it in the Tally Connection.")


def _parent(conn, ledger):
    return frappe.db.get_value("Tally Link", {"connection": conn.name, "kind": "Ledger", "tally_name": ledger}, "tally_parent") or ""


def group_account(conn, group):
    """The ERPNext parent account for a Tally group; missing groups are created along the way."""
    if group in TALLY_GROUPS:
        root, up, names, _type = TALLY_GROUPS[group]
        for n in [group, *names]:
            found = frappe.db.get_value("Account", {"company": conn.company, "account_name": n, "is_group": 1, "root_type": root})
            if found:
                return found
        parent = group_account(conn, up) if up else frappe.db.get_value(
            "Account", {"company": conn.company, "root_type": root, "is_group": 1, "parent_account": ["in", ["", None]]}, order_by="lft asc") \
            or frappe.db.sql("select name from tabAccount where company=%s and root_type=%s and is_group=1 order by lft limit 1",
                             (conn.company, root))[0][0]
        return _new_group(conn, group, parent)
    found = frappe.db.get_value("Account", {"company": conn.company, "account_name": group, "is_group": 1})
    if found:
        return found
    c = registry.chain(conn.name, group)
    if len(c) < 2:
        raise TallyError(f"Tally group '{group}' is not known. Read the masters again.")
    return _new_group(conn, group, group_account(conn, c[1]))


def _new_group(conn, name, parent):
    return _save(frappe.get_doc({"doctype": "Account", "account_name": name, "company": conn.company, "parent_account": parent,
                                 "is_group": 1})).name


def _leaf(dt, *choices):
    """The first choice that exists and is not a group; otherwise any non-group record."""
    for c in choices:
        if c and not cint(frappe.db.get_value(dt, c, "is_group")):
            return c
    return frappe.db.get_value(dt, {"is_group": 0}, order_by="creation asc")


def create_master(conn, data_type, obj):
    fn = {"Accounts": _account, "Customers": _customer, "Suppliers": _supplier, "Items": _item, "Units": _uom,
          "Item Groups": _item_group, "Cost Centers": _cost_center, "Warehouses": _warehouse}[data_type]
    return fn(conn, obj)


def _account(conn, o):
    parent = o["parent"]
    if not parent:
        raise NeedsReview(f"'{o['name']}' is a Tally system ledger without a group. Map it to an account in the Tally Connection.")
    types = [TALLY_GROUPS[g][3] for g in registry.chain(conn.name, parent) if g in TALLY_GROUPS and TALLY_GROUPS[g][3]]
    kind = types[0] if types and types[0] in ("Bank", "Cash", "Tax", "Income Account", "Expense Account") else ""
    return _save(frappe.get_doc({"doctype": "Account", "account_name": o["name"], "company": conn.company,
                                 "parent_account": group_account(conn, parent), "account_type": kind, "is_group": 0}))


def _gst_fields(dt, o):
    if not frappe.get_meta(dt).has_field("gst_category"):
        return {}
    if o.get("gstin"):
        return {"gstin": o["gstin"], "gst_category": "Registered Regular"}
    abroad = o.get("country") and o["country"] != "India"
    return {"gst_category": "Overseas" if abroad else "Unregistered"}


def _customer(conn, o):
    group = _leaf("Customer Group", conn.erp_customer_group, frappe.db.get_single_value("Selling Settings", "customer_group"))
    area = conn.erp_territory or frappe.db.get_single_value("Selling Settings", "territory") or _leaf("Territory")
    doc = _save(frappe.get_doc({"doctype": "Customer", "customer_name": o["name"], "customer_group": group, "territory": area,
                                "customer_type": "Company" if o.get("gstin") else "Individual", **_gst_fields("Customer", o)}))
    _make_address(doc, o)
    return doc


def _supplier(conn, o):
    group = _leaf("Supplier Group", conn.erp_supplier_group, frappe.db.get_single_value("Buying Settings", "supplier_group"))
    doc = _save(frappe.get_doc({"doctype": "Supplier", "supplier_name": o["name"], "supplier_group": group,
                                "supplier_type": "Company" if o.get("gstin") else "Individual", **_gst_fields("Supplier", o)}))
    _make_address(doc, o)
    return doc


def _make_address(party, o):
    """Only when Tally has a real address. A wrong address never blocks the party itself."""
    lines, state = o.get("address") or [], o.get("state")
    if not (state or lines):
        return
    if not frappe.db.exists("Country", o.get("country") or "India"):
        return
    name = party.get("customer_name") or party.get("supplier_name")
    frappe.db.savepoint("tb_address")
    try:
        _save(frappe.get_doc({
            "doctype": "Address", "address_title": name, "address_type": "Billing", "is_primary_address": 1,
            "address_line1": (lines or [state])[0][:140], "address_line2": ", ".join(lines[1:])[:140],
            "city": (lines[-1] if len(lines) > 1 else state or lines[0])[:140], "state": state, "country": o.get("country") or "India",
            "pincode": o.get("pincode"), "phone": o.get("phone"), "email_id": o.get("email"), **_gst_fields("Address", o),
            "links": [{"link_doctype": party.doctype, "link_name": party.name}]}))
    except Exception as e:
        frappe.db.rollback(save_point="tb_address")
        frappe.clear_messages()
        frappe.flags.setdefault("tally_notes", []).append(f"Address not saved: {str(e)[:200]}")


def _uom(conn, o):
    return _save(frappe.get_doc({"doctype": "UOM", "uom_name": o["name"], "enabled": 1}))


def _item_group(conn, o):
    parent = registry.find(conn.name, "Stock Group", tally_name=o["parent"]) if o["parent"] else None
    up = parent.erp_name if parent and parent.erp_name else None
    if up and not frappe.db.get_value("Item Group", up, "is_group"):
        up = None
    return _save(frappe.get_doc({"doctype": "Item Group", "item_group_name": o["name"], "is_group": 0,
                                 "parent_item_group": up or frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["in", ["", None]]})}))


def _root(dt, conn, field):
    return frappe.db.get_value(dt, {"company": conn.company, "is_group": 1, field: ["in", ["", None]]})


def _cost_center(conn, o):
    return _save(frappe.get_doc({"doctype": "Cost Center", "cost_center_name": o["name"], "company": conn.company, "is_group": 0,
                                 "parent_cost_center": _root("Cost Center", conn, "parent_cost_center")}))


def _warehouse(conn, o):
    return _save(frappe.get_doc({"doctype": "Warehouse", "warehouse_name": o["name"], "company": conn.company, "is_group": 0,
                                 "parent_warehouse": _root("Warehouse", conn, "parent_warehouse")}))


def _item(conn, o):
    group = registry.find(conn.name, "Stock Group", tally_name=o["parent"]) if o["parent"] else None
    unit = registry.find(conn.name, "Unit", tally_name=o["unit"]) if o["unit"] else None
    uom = (unit and unit.erp_name) or (match_master(conn, "Units", {"name": o["unit"]}) or (None, None))[1] or "Nos"
    values = {"doctype": "Item", "item_code": o["name"][:140], "item_name": o["name"][:140], "stock_uom": uom,
              "item_group": _leaf("Item Group", group and group.erp_name, conn.erp_item_group),
              "is_stock_item": cint(conn.new_items_are_stock)}
    if o.get("hsn") and frappe.get_meta("Item").has_field("gst_hsn_code"):
        if not frappe.db.exists("GST HSN Code", o["hsn"]):
            raise TallyError(f"HSN code {o['hsn']} is not in ERPNext's GST HSN Code list.")
        values["gst_hsn_code"] = o["hsn"]
    elif frappe.get_meta("Item").has_field("gst_hsn_code") and cint(frappe.db.get_single_value("GST Settings", "validate_hsn_code")):
        raise TallyError("Tally has no HSN code for this item, and ERPNext requires one.")
    return _save(frappe.get_doc(values))


def update_master(conn, data_type, name, o):
    """Contact and tax details changed in Tally. Names and grouping stay as they are in ERPNext."""
    if data_type not in ("Customers", "Suppliers"):
        return False
    doc = frappe.get_doc("Customer" if data_type == "Customers" else "Supplier", name)
    new = {k: v for k, v in {**({"gstin": o.get("gstin"), "gst_category": "Registered Regular"}
                                if o.get("gstin") and doc.meta.has_field("gstin") else {}),
                             "pan": o.get("pan") if doc.meta.has_field("pan") else None}.items() if v and doc.get(k) != v}
    if not new:
        return False
    doc.update(new)
    _save(doc)
    return True


# ================================================================== vouchers
def ensure_party(conn, ledger, wanted, allowed):
    """The ERPNext customer / supplier behind a Tally ledger. Creates it when the rules allow."""
    row = registry.find(conn.name, "Ledger", tally_name=ledger)
    dt = "Customer" if wanted == "Customers" else "Supplier"
    if row and row.erp_doctype == dt:
        return row.erp_name
    kind = registry.ledger_type(conn.name, row.tally_parent) if row else None
    if kind != wanted:
        if wanted == "Customers" and conn.cash_customer:
            return conn.cash_customer
        if kind in ("Customers", "Suppliers"):
            right = "Sundry Debtors" if wanted == "Customers" else "Sundry Creditors"
            raise TallyError(f"In Tally, '{ledger}' is under '{row.tally_parent}', but this entry needs it under '{right}'. "
                             "Correct the group of this ledger in Tally, then start the run again.")
        raise TallyError(f"'{ledger}' is not a {dt.lower()} in Tally." + (" Set 'Customer for cash sales' in the Tally Connection."
                                                                        if wanted == "Customers" else ""))
    obj = json.loads(row.payload or "{}") or {"kind": "Ledger", "name": ledger, "parent": row.tally_parent}
    found = match_master(conn, wanted, obj)
    if not found:
        near = None if frappe.flags.tally_force else similar(dt, ledger)
        if near:
            raise NeedsReview(f"{dt} '{ledger}' is not in ERPNext, but '{near}' has almost the same name. Same one, or a new {dt.lower()}?", dt, near)
        if not allowed(wanted):
            raise TallyError(f"{dt} '{ledger}' is not in ERPNext yet. Tick {wanted} as well.")
        found = (dt, create_master(conn, wanted, obj).name)
        frappe.flags.setdefault("tally_notes", []).append(f"New {dt.lower()}: {found[1]}.")
    registry.attach(row.name, *found, "Created with its first entry")
    return found[1]


def _state(conn, value):
    """'Maharashtra' -> '27-Maharashtra' (India Compliance)"""
    if not value:
        return None
    try:
        from india_compliance.gst_india.constants import STATE_NUMBERS
    except ImportError:
        return None
    alias = {"orissa": "Odisha", "pondicherry": "Puducherry", "jammu & kashmir": "Jammu and Kashmir",
             "dadra & nagar haveli and daman & diu": "Dadra and Nagar Haveli and Daman and Diu",
             "andaman & nicobar islands": "Andaman and Nicobar Islands"}
    value = alias.get(value.lower(), value)
    n = next((k for k in STATE_NUMBERS if k.lower() == value.lower()), None)
    return f"{STATE_NUMBERS[n]}-{n}" if n else None


def _precision(doctype, field):
    p = frappe.get_precision(doctype, field)
    return cint(p) if p else 2


def build_invoice(conn, base_type, o, allowed, doc=None):
    selling = base_type in ("Sales", "Credit Note")
    is_return = base_type in ("Credit Note", "Debit Note")
    dt = "Sales Invoice" if selling else "Purchase Invoice"
    party = ensure_party(conn, o["party"], "Customers" if selling else "Suppliers", allowed)
    # sign: the party side of a sale is a debit; value lines are credits. Turn everything positive for the document.
    s = -1 if selling else 1
    items, taxes, net = [], [], 0.0
    rate_precision = _precision(f"{dt} Item", "rate")
    value_lines = [line for line in o["lines"] if line["ledger"] != o["party"]]
    for i in o["items"]:
        link = registry.find(conn.name, "Stock Item", tally_name=i["item"])
        if link and link.erp_name:
            code = link.erp_name
        else:
            found = match_master(conn, "Items", {"name": i["item"]})
            if not found:
                if not (allowed("Items") and link and link.payload):
                    raise NeedsReview(f"Item '{i['item']}' has no item of that name in ERPNext. Link it to the right item.", "Item", similar("Item", i["item"]))
                found = ("Item", create_master(conn, "Items", json.loads(link.payload)).name)
            code = found[1]
            if link:
                registry.attach(link.name, "Item", code, "Same name")
        qty = i["qty"] or 1
        amount = flt(s * i["amount"], 2)
        items.append({"item_code": code, "qty": qty if amount >= 0 else -qty, "amount": amount, "account": resolve_account(conn, i["ledger"])})
    if not items:
        heads = [line for line in value_lines
                 if any(g in ("Sales Accounts", "Purchase Accounts", "Direct Incomes", "Direct Expenses", "Indirect Expenses", "Fixed Assets")
                        for g in registry.chain(conn.name, _parent(conn, line["ledger"]))) and not _is_round_off(conn, line["ledger"])]
        if not heads:
            raise TallyError("No sales or purchase ledger found in this voucher.")
        if not conn.service_item:
            raise TallyError("This Tally invoice has no items. Set 'Item for bills without items' in the Tally Connection.")
        for line in heads:
            value_lines.remove(line)
            amount = flt(s * line["amount"], 2)
            items.append({"item_code": conn.service_item, "qty": 1 if amount >= 0 else -1, "amount": amount,
                          "account": resolve_account(conn, line["ledger"]), "description": line["ledger"]})
    rows, drift = [], 0.0
    for i in items:
        rate = flt(i["amount"] / i["qty"], rate_precision)
        got = flt(rate * i["qty"], 2)
        drift += i["amount"] - got
        net += got
        row = {"item_code": i["item_code"], "qty": i["qty"], "rate": rate, "price_list_rate": rate, "amount": got,
               "income_account" if selling else "expense_account": i["account"]}
        if i.get("description"):
            row["description"] = i["description"]
        if conn.cost_center:
            row["cost_center"] = conn.cost_center
        rows.append(row)
    gst_accounts = _gst_accounts(conn, selling)
    for line in value_lines:
        amount = flt(s * line["amount"], 2)
        if not amount:
            continue
        account = resolve_account(conn, line["ledger"], incoming=not selling)
        tax = {"charge_type": "Actual", "account_head": account, "description": line["ledger"], "tax_amount": amount}
        if not selling:
            tax.update(category="Total", add_deduct_tax="Add")
        if account in gst_accounts:
            tax.update(_gst_detail(rows, amount, net))
        if conn.cost_center:
            tax["cost_center"] = conn.cost_center
        taxes.append(tax)
    drift = flt(drift, 2)
    if drift:
        account = frappe.get_cached_value("Company", conn.company, "round_off_account")
        taxes.append({"charge_type": "Actual", "account_head": account, "description": "Rate rounding", "tax_amount": drift,
                      **({} if selling else {"category": "Total", "add_deduct_tax": "Add"})})

    gst_rows = [t.pop("_rows", []) for t in taxes]
    day = o["date"]
    doc = doc or frappe.new_doc(dt)
    doc.update({
        "company": conn.company, "customer" if selling else "supplier": party, "set_posting_time": 1, "posting_date": day, "due_date": day,
        "is_return": int(is_return), "update_stock": 0, "ignore_pricing_rule": 1, "disable_rounded_total": 1, "taxes_and_charges": None,
        "ignore_default_payment_terms_template": 1, "payment_terms_template": None, "remarks": _remarks(o), "items": rows, "taxes": taxes,
    })
    doc.currency = doc.price_list_currency = frappe.get_cached_value("Company", conn.company, "default_currency")
    doc.conversion_rate = doc.plc_conversion_rate = 1
    if doc.meta.has_field("item_wise_tax_details"):  # ERPNext 16 keeps this in a table instead of a JSON field
        doc._item_wise_tax_details = [
            frappe._dict(item=doc.items[n], tax=doc.taxes[t], rate=rate, amount=part, taxable_amount=value)
            for t, detail in enumerate(gst_rows) for n, (rate, part, value) in enumerate(detail)]
    if doc.meta.has_field("posting_time"):
        doc.posting_time = "12:00:00"
    if conn.cost_center:
        doc.cost_center = conn.cost_center
    if not selling:
        doc.bill_no, doc.bill_date = o.get("reference") or o.get("number"), day
    if is_return:
        doc.return_against = _return_against(conn, dt, party, o)
        doc.update_outstanding_for_self = 0 if doc.return_against else 1
    pos = _state(conn, o.get("state")) if doc.meta.has_field("place_of_supply") else None
    if pos:
        doc.place_of_supply = pos
    if base_type == "Sales" and doc.meta.has_field("custom_tally_voucher_ref"):
        doc.custom_tally_voucher_ref = reference(conn, o)
    _address_for_state(doc, selling, party, pos)
    if base_type == "Sales":
        _own_fields(doc, o)
    if abs(o["amount"] - round(o["amount"])) < 0.005:
        doc.disable_rounded_total = 0  # a whole amount: 'Rounded Total' is the same number, and reports that read it stay right
    return doc


def _own_fields(doc, o):
    """Fields of the TAAL sites that their billing screens fill and their GST reports read. Elsewhere they do not exist."""
    def put(field, value):
        if doc.meta.has_field(field):
            doc.set(field, value)

    line = lambda *words: flt(-sum(x["amount"] for x in o["lines"] if x["ledger"] != o["party"] and all(w in x["ledger"].lower() for w in words)), 2)
    inside = not line("igst")
    courier = line("courier")
    tax = {h: flt(sum(-x["amount"] for x in o["lines"] if h in x["ledger"].lower() and re.search(r"\b(9|18)\s*%", x["ledger"])), 2) for h in ("sgst", "cgst", "igst")}
    put("custom_state_type", "Intra-State" if inside else "Inter-State")
    put("custom_online__offline", "Online" if any("online" in (i.get("ledger") or "").lower() for i in o["items"]) else "Offline")
    if inside:
        put("custom_location", "Pune")
    put("custom_purchased_by", "Self")
    put("custom_courier_charges_required", "Yes" if courier else "No")
    put("custom_courier_manually_edited", 1)
    if courier and doc.meta.has_field("custom_courier_charges"):
        doc.set("custom_courier_charges", [])
        doc.append("custom_courier_charges", {"courier_charges": flt(courier + sum(tax.values()), 2), "location": "", **tax})


def _address_for_state(doc, selling, party, pos):
    """India Compliance replaces place of supply and taxes from the address when none is set, so set it first."""
    field = "customer_address" if selling else "supplier_address"
    names = frappe.get_all("Dynamic Link", filters={"link_doctype": "Customer" if selling else "Supplier", "link_name": party,
                                                    "parenttype": "Address"}, pluck="parent", limit_page_length=0)
    if not names:
        return
    rows = frappe.get_all("Address", filters={"name": ["in", names], "disabled": 0}, fields=["name", "state"], limit_page_length=0)
    want = registry.norm((pos or "").split("-", 1)[-1])
    rows.sort(key=lambda r: registry.norm(r.state) != want)
    if rows:
        doc.set(field, rows[0].name)


def _gst_accounts(conn, selling):
    try:
        from india_compliance.gst_india.utils import get_gst_accounts_by_type
        a = get_gst_accounts_by_type(conn.company, "Output" if selling else "Input", throw=False) or {}
        return {v for k, v in a.items() if k in ("cgst_account", "sgst_account", "igst_account") and v}
    except Exception:
        return set()


def _gst_detail(rows, amount, net):
    """Keeps Tally's exact tax amount and still tells GST reports the rate of each item."""
    if not net:
        return {}
    exact = amount / net * 100
    near = min(GST_RATES, key=lambda r: abs(r - exact))
    rate = near if abs(net * near / 100 - amount) <= 1 else flt(exact, 3)
    if rate != near:
        frappe.flags.setdefault("tally_notes", []).append("Items have different GST rates; an average rate was stored. Check HSN-wise reports.")
    per_item, per_row, left = {}, [], amount
    for n, r in enumerate(rows):
        part = left if n == len(rows) - 1 else flt(amount * r["amount"] / net, 2)
        left = flt(left - part, 2)
        per_row.append((rate, part, r["amount"]))
        old = per_item.get(r["item_code"], [rate, 0])
        per_item[r["item_code"]] = [rate, flt(old[1] + part, 2)]
    return {"dont_recompute_tax": 1, "item_wise_tax_detail": json.dumps(per_item), "_rows": per_row}


def _is_round_off(conn, ledger):
    return "round" in ledger.lower() and "off" in ledger.lower()


def _remarks(o):
    first = f"Tally {o['type']} No. {o['number']} dated {getdate(o['date']).strftime('%d-%m-%Y')}"
    text = registry.MARK.sub("", o.get("narration") or "").strip()
    return first + (f"\n{text}" if text else "")


def _invoice_by_bill(conn, dt, party, bill):
    """The ERPNext invoice behind a Tally bill reference."""
    row = frappe.get_all("Tally Link", filters={"connection": conn.name, "kind": "Voucher", "erp_doctype": dt, "tally_name": bill},
                         pluck="erp_name", limit=1)
    name = row[0] if row else (bill if frappe.db.exists(dt, bill) else None)
    field = "customer" if dt == "Sales Invoice" else "supplier"
    if not name and dt == "Purchase Invoice":
        name = frappe.db.get_value(dt, {"bill_no": bill, "supplier": party, "docstatus": 1, "company": conn.company})
    if name and frappe.db.get_value(dt, name, field) == party:
        return name
    return None


def _return_against(conn, dt, party, o):
    for line in o["lines"]:
        for b in line.get("bills") or []:
            if b["type"] == "Agst Ref":
                name = _invoice_by_bill(conn, dt, party, b["name"])
                if name and frappe.db.get_value(dt, name, "docstatus") == 1:
                    return name
    return None


def _is_money(account):
    return frappe.get_cached_value("Account", account, "account_type") in ("Bank", "Cash")


def build_payment(conn, base_type, o, allowed):
    """A Payment Entry when the voucher is one party against one bank or cash ledger (or a transfer); otherwise None."""
    if len(o["lines"]) != 2:
        return None
    sides = []
    for line in o["lines"]:
        kind = registry.ledger_type(conn.name, _parent(conn, line["ledger"]))
        sides.append((line, kind, None if kind != "Accounts" else resolve_account(conn, line["ledger"])))
    ref = next((line.get("ref") for line in o["lines"] if line.get("ref")), None) or o["number"] or "Tally"
    common = {"doctype": "Payment Entry", "company": conn.company, "posting_date": o["date"], "reference_no": ref,
              "reference_date": o["date"], "remarks": _remarks(o), "custom_remarks": 1}
    if conn.cost_center:
        common["cost_center"] = conn.cost_center
    if base_type == "Contra":
        if not all(a and _is_money(a) for _l, _k, a in sides):
            return None
        to = next(s for s in sides if s[0]["amount"] > 0)
        frm = next(s for s in sides if s[0]["amount"] < 0)
        amount = to[0]["amount"]
        return frappe.get_doc({**common, "payment_type": "Internal Transfer", "paid_from": frm[2], "paid_to": to[2],
                               "paid_amount": amount, "received_amount": amount, "source_exchange_rate": 1, "target_exchange_rate": 1})
    party = [s for s in sides if s[1] != "Accounts"]
    money = [s for s in sides if s[2] and _is_money(s[2])]
    if len(party) != 1 or len(money) != 1:
        return None
    line, kind, _a = party[0]
    receive = line["amount"] < 0
    ptype = "Customer" if kind == "Customers" else "Supplier"
    name = ensure_party(conn, line["ledger"], kind, allowed)
    from erpnext.accounts.party import get_party_account

    control = get_party_account(ptype, name, conn.company)
    amount = abs(line["amount"])
    doc = frappe.get_doc({**common, "payment_type": "Receive" if receive else "Pay", "party_type": ptype, "party": name,
                          "paid_from": control if receive else money[0][2], "paid_to": money[0][2] if receive else control,
                          "paid_amount": amount, "received_amount": amount, "source_exchange_rate": 1, "target_exchange_rate": 1})
    dt = "Sales Invoice" if ptype == "Customer" else "Purchase Invoice"
    left = amount
    if receive == (ptype == "Customer"):
        for b in line.get("bills") or []:
            inv = _invoice_by_bill(conn, dt, name, b["name"]) if b["type"] == "Agst Ref" else None
            d = frappe.db.get_value(dt, inv, ["docstatus", "outstanding_amount", "grand_total"], as_dict=True) if inv else None
            if d and d.docstatus == 1 and d.outstanding_amount > 0:
                take = min(abs(b["amount"]), flt(d.outstanding_amount), left)
                if take > 0:
                    doc.append("references", {"reference_doctype": dt, "reference_name": inv, "allocated_amount": take,
                                              "outstanding_amount": d.outstanding_amount, "total_amount": d.grand_total})
                    left = flt(left - take, 2)
            elif b["type"] == "Agst Ref":
                frappe.flags.setdefault("tally_notes", []).append(f"Bill {b['name']} is not an open submitted invoice; that part is an advance.")
    return doc


def build_journal(conn, base_type, o, allowed):
    from erpnext.accounts.party import get_party_account

    rows = []
    for line in o["lines"]:
        if not line["amount"]:
            continue
        kind = registry.ledger_type(conn.name, _parent(conn, line["ledger"]))
        row = {"debit_in_account_currency": max(line["amount"], 0), "credit_in_account_currency": max(-line["amount"], 0)}
        if kind == "Accounts":
            row["account"] = resolve_account(conn, line["ledger"], incoming=line["amount"] > 0)
        else:
            pt = "Customer" if kind == "Customers" else "Supplier"
            p = ensure_party(conn, line["ledger"], kind, allowed)
            row.update(party_type=pt, party=p, account=get_party_account(pt, p, conn.company))
        cc = registry.find(conn.name, "Cost Centre", tally_name=line["cost_centre"]) if line.get("cost_centre") else None
        row["cost_center"] = (cc and cc.erp_name) or conn.cost_center or frappe.get_cached_value("Company", conn.company, "cost_center")
        rows.append(row)
    ref = next((line.get("ref") for line in o["lines"] if line.get("ref")), None) or o["number"] or "Tally"
    return frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Contra Entry" if base_type == "Contra" else "Journal Entry",
                           "company": conn.company, "posting_date": o["date"], "cheque_no": ref[:140], "cheque_date": o["date"],
                           "user_remark": _remarks(o), "accounts": rows})


def create_voucher(conn, base_type, o, allowed, submit=False, existing=None):
    frappe.flags.tally_allowed = allowed
    if abs(o.get("difference") or 0) > 0.01:
        raise TallyError(f"The lines read from Tally do not balance (difference {o['difference']}). Please report this voucher.")
    if not o["lines"]:
        raise TallyError("Tally sent no ledger lines for this voucher.")
    doc = None
    if base_type in ("Purchase", "Debit Note") and not o["items"] and conn.expense_bills == "Journal Entry":
        doc = build_journal(conn, base_type, o, allowed)
    elif base_type in VOUCHER_DOCTYPE:
        doc = build_invoice(conn, base_type, o, allowed, existing)
    elif base_type in ("Receipt", "Payment", "Contra"):
        doc = build_payment(conn, base_type, o, allowed)
    doc = doc or build_journal(conn, base_type, o, allowed)
    _save(doc)
    _verify(doc, o)
    if submit:
        doc.flags.ignore_permissions = True
        doc.flags.skip_pharmacy_stock = False  # stock moves exactly as for any other submitted invoice
        doc.submit()
    return doc


def _verify(doc, o):
    """The saved document must equal Tally to the paisa; otherwise it is not kept."""
    total = {"Sales Invoice": "grand_total", "Purchase Invoice": "grand_total", "Payment Entry": "paid_amount",
             "Journal Entry": "total_debit"}[doc.doctype]
    want = o["amount"] if doc.doctype != "Journal Entry" else sum(x["amount"] for x in o["lines"] if x["amount"] > 0)
    got = abs(flt(doc.get(total), 2))
    if abs(got - want) > 0.011:
        raise TallyError(f"ERPNext calculated {got:,.2f} but Tally has {want:,.2f}. Not saved. Usual cause: the state (GST type) "
                         "or a tax template of this party differs from Tally.")
    if getdate(doc.posting_date) != getdate(o["date"]):
        raise TallyError("ERPNext changed the posting date. Not saved.")


# ================================================================== opening balances
def create_opening(conn, allowed):
    """Draft opening Journal Entries from the ledgers' opening balances. Runs once per company."""
    if frappe.db.exists("Tally Link", {"connection": conn.name, "kind": "Opening", "status": "Linked"}):
        raise NeedsReview("Opening balances were already created for this company.")
    from erpnext.accounts.party import get_party_account

    frappe.flags.tally_allowed = allowed
    temp = frappe.db.get_value("Account", {"company": conn.company, "account_type": "Temporary", "is_group": 0})
    if not temp:
        raise TallyError("ERPNext has no 'Temporary Opening' account for this company.")
    rows, notes = [], []
    for r in frappe.get_all("Tally Link", filters={"connection": conn.name, "kind": "Ledger", "status": ["!=", "Deleted in Tally"]},
                            fields=["tally_name", "tally_parent", "payload"], limit_page_length=0):
        amount = flt((json.loads(r.payload or "{}")).get("opening"), 2)
        if not amount:
            continue
        kind = registry.ledger_type(conn.name, r.tally_parent)
        row = {"debit_in_account_currency": max(amount, 0), "credit_in_account_currency": max(-amount, 0), "is_advance": "No"}
        if kind == "Accounts":
            row["account"] = resolve_account(conn, r.tally_name)
            if frappe.get_cached_value("Account", row["account"], "root_type") in ("Income", "Expense"):
                notes.append(r.tally_name)
                continue
        else:
            pt = "Customer" if kind == "Customers" else "Supplier"
            p = ensure_party(conn, r.tally_name, kind, allowed)
            row.update(party_type=pt, party=p, account=get_party_account(pt, p, conn.company))
        row["cost_center"] = conn.cost_center or frappe.get_cached_value("Company", conn.company, "cost_center")
        rows.append(row)
    if not rows:
        raise TallyError("Tally has no opening balances.")
    day, docs = add_days(getdate(conn.tally_books_from or conn.sync_from_date), -1), []
    for n in range(0, len(rows), 200):
        part = rows[n:n + 200]
        gap = flt(sum(r["debit_in_account_currency"] - r["credit_in_account_currency"] for r in part), 2)
        if gap:
            part.append({"account": temp, "debit_in_account_currency": max(-gap, 0), "credit_in_account_currency": max(gap, 0),
                         "cost_center": part[0]["cost_center"]})
        docs.append(_save(frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Opening Entry", "is_opening": "Yes",
                                          "company": conn.company, "posting_date": day, "accounts": part,
                                          "user_remark": f"Tally opening balances, part {n // 200 + 1}"})))
    for d in docs:
        registry.register_sent(conn.name, "Opening", f"Opening {d.name}", d.doctype, d.name, amount=d.total_debit, voucher_date=day)
    note = f"{len(docs)} draft Journal Entries, {len(rows)} ledgers."
    if notes:
        note += " Left out (income or expense ledgers have no opening in ERPNext): " + ", ".join(notes[:10])
    return docs, note

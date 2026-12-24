"""ERPNext -> Tally: turns ERPNext records into Tally XML messages. Reads only; sending is done by engine.py."""
from collections import OrderedDict

import frappe
from frappe.utils import flt, getdate

from tally_bridge.tally import registry
from tally_bridge.tally import xml_builder as x
from tally_bridge.tally.client import TallyError
from tally_bridge.tally.constants import KIND, TALLY_GROUPS

ROOT_GROUP = {"Asset": "Current Assets", "Liability": "Current Liabilities", "Income": "Indirect Incomes",
              "Expense": "Indirect Expenses", "Equity": "Capital Account"}
# fields that may hold the Tally number of an invoice entered in both systems by an earlier import
REF_FIELDS = {"Sales Invoice": ["custom_tally_voucher_ref"], "Purchase Invoice": ["custom_tally_voucher_ref"]}


class MissingMaster(TallyError):
    def __init__(self, masters):
        self.masters = masters
        super().__init__("Needs in Tally first: " + ", ".join(f"{d} {n}" for d, n in masters))


def data_type_of(doc):
    if doc.doctype == "Sales Invoice":
        return "Credit Note" if doc.get("is_return") else "Sales"
    if doc.doctype == "Purchase Invoice":
        return "Debit Note" if doc.get("is_return") else "Purchase"
    if doc.doctype == "Payment Entry":
        return {"Receive": "Receipt", "Pay": "Payment"}.get(doc.payment_type, "Contra")
    if doc.doctype == "Journal Entry":
        return "Contra" if doc.get("voucher_type") == "Contra Entry" else "Journal"
    return None


def tally_voucher_type(conn, base_type):
    rows = [r for r in conn.voucher_types if r.base_type == base_type]
    chosen = [r for r in rows if r.use_for_sending]
    return chosen[0].tally_voucher_type if chosen else base_type


def voucher_date(conn, doc):
    d = getdate(doc.posting_date)
    return d.replace(day=1) if conn.education_mode else d  # Education Mode accepts only the 1st, 2nd and 31st


def tally_reference(doc):
    """The Tally number, when this document is already in Tally from an earlier import."""
    for f in REF_FIELDS.get(doc.doctype, []):
        if doc.meta.has_field(f) and doc.get(f):
            return doc.get(f)
    return None


# ------------------------------------------------------------------ masters
def party_ledger_name(party_type, party):
    """customer_name, unless several customers share it: two people must never land in one ledger."""
    field = "customer_name" if party_type == "Customer" else "supplier_name"
    name = (frappe.db.get_value(party_type, party, field) or party).strip()
    same = frappe.db.count(party_type, {field: name})
    clash = frappe.db.exists("Customer" if party_type == "Supplier" else "Supplier",
                             {"supplier_name" if party_type == "Customer" else "customer_name": name})
    if same > 1 and name != party:
        return f"{name} ({party})"
    return f"{name} ({party_type})" if clash and party_type == "Supplier" else name


def _address(doctype, name):
    names = frappe.get_all("Dynamic Link", filters={"link_doctype": doctype, "link_name": name, "parenttype": "Address"},
                           pluck="parent", limit_page_length=0)
    if not names:
        return {}
    rows = frappe.get_all("Address", filters={"name": ["in", names], "disabled": 0}, limit=1,
                          fields=["address_line1", "address_line2", "city", "state", "country", "pincode", "phone", "email_id"],
                          order_by="is_primary_address desc, creation asc")
    return rows[0] if rows else {}


def party_details(doctype, name):
    d = frappe.db.get_value(doctype, name, "*", as_dict=True)
    a = _address(doctype, name)
    return {"gstin": d.get("gstin"), "pan": d.get("pan") or d.get("tax_id"), "state": a.get("state"),
            "country": a.get("country") or ("India" if a else ""), "pincode": a.get("pincode"),
            "address": [v for v in (a.get("address_line1"), a.get("address_line2"), a.get("city")) if v],
            "phone": d.get("mobile_no") or a.get("phone"), "email": d.get("email_id") or a.get("email_id")}


def tally_group_for(conn, account):
    row = frappe.db.get_value("Account", account, ["parent_account", "root_type", "account_type"], as_dict=True)
    known = {registry.norm(c): g for g, (root, _p, names, _t) in reversed(list(TALLY_GROUPS.items()))
             for c in names if root == row.root_type}
    tree = registry.groups(conn.name)
    parent = row.parent_account
    while parent:
        name, up = frappe.db.get_value("Account", parent, ["account_name", "parent_account"])
        if registry.norm(name) in tree:
            return tree[registry.norm(name)][0]
        if registry.norm(name) in known:
            return known[registry.norm(name)]
        parent = up
    return ROOT_GROUP.get(row.root_type, "Suspense A/c")


def master_content(conn, doctype, name):
    """Plain data describing the record; its hash tells whether it changed since the last sync."""
    if doctype in ("Customer", "Supplier"):
        return {"name": party_ledger_name(doctype, name), **party_details(doctype, name)}
    if doctype == "Account":
        a = frappe.db.get_value("Account", name, ["account_name", "account_type"], as_dict=True)
        m = next((r for r in conn.ledger_mapping if r.account == name), None)
        return {"name": (m and m.tally_ledger) or a.account_name,
                "group": (m and m.tally_group) or tally_group_for(conn, name)}
    if doctype == "Item":
        i = frappe.db.get_value("Item", name, "*", as_dict=True)
        return {"name": (i.item_name or name).strip() if frappe.db.count("Item", {"item_name": i.item_name}) == 1 else name,
                "alias": name, "unit": i.stock_uom, "group": i.item_group, "hsn": i.get("gst_hsn_code"), "rate": gst_rate(name)}
    field = {"Cost Center": "cost_center_name", "Warehouse": "warehouse_name"}.get(doctype)
    return {"name": frappe.db.get_value(doctype, name, field) if field else name}


def gst_rate(item):
    template = frappe.db.get_value("Item Tax", {"parent": item, "parenttype": "Item"}, "item_tax_template")
    if not template:
        return None
    if frappe.get_meta("Item Tax Template").has_field("gst_rate"):
        rate = frappe.db.get_value("Item Tax Template", template, "gst_rate")
        return flt(rate) if rate is not None else None
    return None


def build_master(conn, doctype, name):
    """-> (messages, content, extras). messages[0..] are TALLYMESSAGE bodies; extras are small helpers
    (unit, stock group) created along the way so that they can be remembered too."""
    kind = KIND[doctype]
    data = master_content(conn, doctype, name)
    link = registry.find(conn.name, kind, erp=(doctype, name))
    since = getdate(conn.tally_books_from or conn.sync_from_date)
    old = link.tally_name if link else None
    messages, extras = [], []
    if not link:  # an object of that name already in Tally is linked by the caller, never overwritten
        other = registry.find(conn.name, kind, tally_name=data["name"])
        if other:
            if other.erp_name:
                raise TallyError(f"'{data['name']}' in Tally already belongs to {other.erp_doctype} {other.erp_name}.")
            return None, data, other
    new = old or data["name"]  # names in Tally are not changed by ERPNext
    if doctype in ("Customer", "Supplier"):
        parent = conn.customer_group if doctype == "Customer" else conn.supplier_group
        messages.append(x.ledger(new, parent, old, party=data, bill_wise=True, applicable_from=since))
    elif doctype == "Account":
        if frappe.db.get_value("Account", name, "account_type") in ("Receivable", "Payable"):
            raise TallyError("Customer and supplier control accounts are not ledgers in Tally.")
        messages.append(x.ledger(new, data["group"], old))
    elif doctype == "Item":
        for k, erp_dt, value, fn in (("Unit", "UOM", data["unit"], x.unit), ("Stock Group", "Item Group", data["group"], x.stock_group)):
            row = registry.find(conn.name, k, erp=(erp_dt, value)) or registry.find(conn.name, k, tally_name=value)
            if row:
                data["unit" if k == "Unit" else "group"] = row.tally_name
            else:
                messages.append(fn(value))
                extras.append((k, value, erp_dt, value))
        messages.append(x.stock_item(new, data["unit"], data["group"], alias=data["alias"], hsn=data["hsn"],
                                     gst_rate=data["rate"], applicable_from=since, old_name=old))
    elif doctype == "UOM":
        if old:
            return [], data, []
        messages.append(x.unit(new, 0 if frappe.db.get_value("UOM", name, "must_be_whole_number") else 2))
    else:
        messages.append({"Cost Center": x.cost_centre, "Item Group": x.stock_group, "Warehouse": x.godown}[doctype](new, None, old))
    return messages, data, extras


# ------------------------------------------------------------------ vouchers
def resolve_ledger(conn, account):
    """-> (tally ledger, skip). None when unknown."""
    rows = [r for r in conn.ledger_mapping if r.account == account]
    if len(rows) > 1:
        raise TallyError(f"{account} stands for several Tally ledgers ({', '.join(r.tally_ledger for r in rows)}), so the right one is not known. "
                         "Keep one of them in the Account mapping of the Tally Connection before sending.")
    m = rows[0] if rows else None
    if m and m.not_in_tally:
        return None, True
    if m and m.tally_ledger:
        return m.tally_ledger, False
    link = registry.find(conn.name, "Ledger", erp=("Account", account))
    if link:
        return link.tally_name, False
    # same name in Tally and not taken by a customer or supplier
    other = registry.find(conn.name, "Ledger", tally_name=frappe.db.get_value("Account", account, "account_name"))
    if other and (not other.erp_name or other.erp_doctype == "Account"):
        return other.tally_name, False
    return None, False


def bill_name(conn, doctype, name):
    link = registry.find(conn.name, "Voucher", erp=(doctype, name))
    return (link and link.tally_name) or name


def _bills(conn, doc, amount):
    """Bill-wise references so that outstanding in Tally agrees invoice by invoice."""
    if doc.doctype in ("Sales Invoice", "Purchase Invoice"):
        if doc.get("is_return") and doc.get("return_against"):
            return [{"type": "Agst Ref", "name": bill_name(conn, doc.doctype, doc.return_against), "amount": amount}]
        return [{"type": "New Ref", "name": doc.name, "amount": amount}]
    if doc.doctype == "Payment Entry" and doc.payment_type != "Internal Transfer":
        out, sign, left = [], 1 if amount > 0 else -1, abs(amount)
        for r in doc.references:
            take = min(flt(r.allocated_amount, 2), left)
            if r.reference_doctype in ("Sales Invoice", "Purchase Invoice") and take > 0:
                out.append({"type": "Agst Ref", "name": bill_name(conn, r.reference_doctype, r.reference_name), "amount": sign * take})
                left = flt(left - take, 2)
        if left > 0.004:
            out.append({"type": "On Account", "amount": sign * left})
        return out
    return [{"type": "On Account", "amount": amount}]


def build_voucher(conn, doc):
    """Reads the GL entries, so Tally receives exactly what ERPNext posted. -> dict for xml_builder.voucher"""
    gles = frappe.get_all("GL Entry", filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
                          fields=["account", "party_type", "party", "debit", "credit", "cost_center"],
                          order_by="creation asc", limit_page_length=0)
    if not gles:
        raise TallyError("Nothing was posted to accounts for this document.")
    lines, missing, unmapped, skipped, party = OrderedDict(), [], set(), 0, None
    for g in gles:
        amount = flt(g.debit) - flt(g.credit)
        if g.party_type in ("Customer", "Supplier") and g.party:
            link = registry.find(conn.name, "Ledger", erp=(g.party_type, g.party))
            if not link:
                if (g.party_type, g.party) not in missing:
                    missing.append((g.party_type, g.party))
                continue
            ledger, is_party = link.tally_name, True
            party = party or (g.party_type, g.party, ledger)
        else:
            ledger, skip = resolve_ledger(conn, g.account)
            if skip:
                skipped += 1
                continue
            if not ledger:
                unmapped.add(g.account)
                continue
            is_party = False
        row = lines.setdefault(ledger, {"ledger": ledger, "amount": 0.0, "party": is_party, "accounts": set(), "cc": set()})
        row["amount"] += amount
        row["accounts"].add(g.account)
        row["cc"].add(g.cost_center)
    if skipped and doc.doctype == "Journal Entry":
        return None  # internal stock entry
    if unmapped:
        raise TallyError("These accounts have no ledger in Tally. Map them in the Tally Connection (or send Accounts first), "
                         "then retry: " + ", ".join(sorted(unmapped)))
    if missing:
        raise MissingMaster(missing)

    base = data_type_of(doc)
    items = []
    if conn.invoice_format == "With items" and doc.doctype in ("Sales Invoice", "Purchase Invoice"):
        items = _items(conn, doc, lines)
    use_cc = any(r.data_type == "Cost Centers" and r.direction in ("ERPNext to Tally", "Both ways") for r in conn.rules)
    out = []
    for row in lines.values():
        amount = flt(row["amount"], 2)
        if abs(amount) < 0.005:
            continue
        line = {"ledger": row["ledger"], "amount": amount, "party": row["party"]}
        if row["party"]:
            line["bills"] = _bills(conn, doc, amount)
        elif use_cc and len(row["cc"]) == 1:
            cc = registry.find(conn.name, "Cost Centre", erp=("Cost Center", next(iter(row["cc"])))) if any(row["cc"]) else None
            if cc:
                line["cost_centre"] = cc.tally_name
        if doc.doctype == "Payment Entry" and frappe.db.get_value(
                "Account", next(iter(row["accounts"])), "account_type") == "Bank":
            line["bank"] = {"date": x.tally_date(voucher_date(conn, doc)), "number": doc.get("reference_no"),
                            "party": doc.get("party_name")}
        out.append(line)
    difference = flt(sum(r["amount"] for r in out) + sum(i["amount"] for i in items), 2)
    if difference:
        if abs(difference) > 0.05:
            raise TallyError(f"Debit and credit differ by {difference} after mapping. An account that belongs to this entry is "
                             "marked 'Not kept in Tally' while its partner is not.")
        target = next((r for r in out if not r["party"]), None)
        if not target:
            raise TallyError(f"Debit and credit differ by {difference}.")
        target["amount"] = flt(target["amount"] - difference, 2)
    if not out:
        raise TallyError("Nothing left to send after mapping.")
    out.sort(key=lambda r: (not r["party"], r["amount"] < 0))
    state = (doc.get("place_of_supply") or "").split("-", 1)[-1].strip()
    return {
        "remote_id": f"ERPNext-{doc.doctype}-{doc.name}", "type": tally_voucher_type(conn, base), "number": doc.name,
        "reference": (doc.get("bill_no") if doc.doctype == "Purchase Invoice" else None) or doc.name,
        "date": voucher_date(conn, doc), "party": party[2] if party else None, "lines": out, "items": items,
        "state": state, "gstin": doc.get("billing_address_gstin") or doc.get("supplier_gstin"),
        "narration": " ".join(filter(None, [(doc.get("user_remark") or doc.get("remarks") or "").strip()[:400],
                                            registry.marker(doc.doctype, doc.name)])),
        "amount": abs(sum(r["amount"] for r in out if r["party"])) or sum(r["amount"] for r in out if r["amount"] > 0),
    }


def _items(conn, doc, lines):
    """Moves the item values out of the sales / purchase ledger into inventory lines."""
    field = "income_account" if doc.doctype == "Sales Invoice" else "expense_account"
    sign = -1 if doc.doctype == "Sales Invoice" else 1
    out, missing = [], []
    for i in doc.items:
        link = registry.find(conn.name, "Stock Item", erp=("Item", i.item_code)) if i.item_code else None
        if not link:
            if ("Item", i.item_code) not in missing:
                missing.append(("Item", i.item_code))
            continue
        ledger, _skip = resolve_ledger(conn, i.get(field))
        if not ledger or ledger not in lines:
            raise TallyError(f"Row {i.idx}: the value of {i.item_code} is not posted to {i.get(field)}. "
                             "Choose 'Accounts only' for invoices in the Tally Connection.")
        amount = flt(sign * flt(i.base_net_amount), 2)
        lines[ledger]["amount"] -= amount
        unit = registry.find(conn.name, "Unit", erp=("UOM", i.stock_uom or i.uom))
        qty = abs(flt(i.stock_qty or i.qty))
        out.append({"item": link.tally_name, "qty": qty, "unit": (unit and unit.tally_name) or i.stock_uom or i.uom,
                    "rate": abs(amount) / qty if qty else 0, "amount": amount, "ledger": ledger,
                    "godown": _godown(conn, i.get("warehouse"))})
    if missing:
        raise MissingMaster(missing)
    return out


def _godown(conn, warehouse):
    row = registry.find(conn.name, "Godown", erp=("Warehouse", warehouse)) if warehouse else None
    return row.tally_name if row else None


def possible_duplicate(conn, data, base_type):
    """An entry already typed into Tally by hand: same kind, date, party and amount, not linked to anything."""
    rows = frappe.get_all("Tally Link", fields=["tally_name", "amount"], limit_page_length=0, filters={
        "connection": conn.name, "kind": "Voucher", "status": "Only in Tally", "is_cancelled": 0, "base_type": base_type,
        "voucher_date": data["date"], "party": (data["party"] or "")[:140]})
    return next((r.tally_name for r in rows if abs(flt(r.amount) - flt(data["amount"])) < 0.51), None)


def documents(conn, base_type, from_date, to_date):
    """Submitted ERPNext documents of one kind in a period."""
    doctype, f = {
        "Sales": ("Sales Invoice", {"is_return": 0}), "Credit Note": ("Sales Invoice", {"is_return": 1}),
        "Purchase": ("Purchase Invoice", {"is_return": 0}), "Debit Note": ("Purchase Invoice", {"is_return": 1}),
        "Receipt": ("Payment Entry", {"payment_type": "Receive"}), "Payment": ("Payment Entry", {"payment_type": "Pay"}),
        "Contra": ("Payment Entry", {"payment_type": "Internal Transfer"}),
        "Journal": ("Journal Entry", {"voucher_type": ["!=", "Contra Entry"]}),
    }[base_type]
    f = {**f, "company": conn.company, "docstatus": 1, "posting_date": ["between", [from_date, to_date]]}
    out = [(doctype, r.name, r.posting_date) for r in frappe.get_all(doctype, filters=f, fields=["name", "posting_date"],
                                                                      order_by="posting_date asc, creation asc", limit_page_length=0)]
    if base_type == "Contra":
        f = {"company": conn.company, "docstatus": 1, "posting_date": f["posting_date"], "voucher_type": "Contra Entry"}
        out += [("Journal Entry", r.name, r.posting_date) for r in
                frappe.get_all("Journal Entry", filters=f, fields=["name", "posting_date"], limit_page_length=0)]
    return out


def master_records(conn, data_type):
    if data_type == "Accounts":
        hidden = {r.account for r in conn.ledger_mapping if r.not_in_tally}
        rows = frappe.get_all("Account", filters={"company": conn.company, "is_group": 0, "disabled": 0,
                              "account_type": ["not in", ["Receivable", "Payable"]]}, pluck="name", limit_page_length=0)
        return [("Account", n) for n in rows if n not in hidden]
    f = {
        "Customers": ("Customer", {"disabled": 0}), "Suppliers": ("Supplier", {"disabled": 0}),
        "Cost Centers": ("Cost Center", {"company": conn.company, "is_group": 0}),
        "Warehouses": ("Warehouse", {"company": conn.company, "is_group": 0, "disabled": 0}),
        "Item Groups": ("Item Group", {"is_group": 0}), "Items": ("Item", {"disabled": 0, "has_variants": 0}), "Units": ("UOM", {"enabled": 1}),
    }[data_type]
    if data_type == "Units":  # ERPNext ships 200+ units; send only the ones in use
        used = set(frappe.get_all("Item", pluck="stock_uom", distinct=True, limit_page_length=0))
        return [("UOM", u) for u in sorted(filter(None, used))]
    return [(f[0], n) for n in frappe.get_all(f[0], filters=f[1], pluck="name", limit_page_length=0)]

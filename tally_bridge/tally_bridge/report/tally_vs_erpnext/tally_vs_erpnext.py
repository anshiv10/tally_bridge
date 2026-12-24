"""Compares what Tally held when it was last read with what ERPNext holds now."""
import frappe
from frappe import _
from frappe.utils import flt, getdate

from tally_bridge.tally import details, duplicates
from tally_bridge.tally.constants import VOUCHERS

ERP = {
	"Sales Invoice": ("grand_total", "case when is_return=1 then 'Credit Note' else 'Sales' end", "customer"),
	"Purchase Invoice": ("grand_total", "case when is_return=1 then 'Debit Note' else 'Purchase' end", "supplier"),
	"Payment Entry": ("paid_amount", "case payment_type when 'Receive' then 'Receipt' when 'Pay' then 'Payment' else 'Contra' end", "party"),
	"Journal Entry": ("total_debit", "case voucher_type when 'Contra Entry' then 'Contra' else 'Journal' end", "pay_to_recd_from"),
}


def execute(filters=None):
	f = frappe._dict(filters or {})
	if f.view == "Duplicates":
		return same_twice(f)
	if f.view in ("All Tally entries", "Items and ledgers"):
		return what_tally_sent(f)
	tally = frappe.get_all("Tally Link", filters={"connection": f.connection, "kind": "Voucher", "voucher_date": ["between", [f.from_date, f.to_date]],
		"is_cancelled": 0, "status": ["!=", "Deleted in Tally"], "base_type": ["in", VOUCHERS]},
		fields=["tally_name", "base_type", "voucher_date", "party", "amount", "erp_doctype", "erp_name"], limit_page_length=0)
	hidden = internal_journals(f)
	erp = {}
	for dt, (amount, kind, party) in ERP.items():
		for r in frappe.db.sql(f"""select name, posting_date, docstatus, abs({amount}) amount, {kind} base_type, {party} party from `tab{dt}`
				where company=%s and docstatus<2 and posting_date between %s and %s""", (f.connection, f.from_date, f.to_date), as_dict=True):
			if r.name not in hidden:
				erp[(dt, r.name)] = r
	return differences(tally, erp) if f.view == "Differences" else summary(tally, erp, f)


def what_tally_sent(f):
	rows = details.entries(f.connection, f.from_date, f.to_date)
	text = _("{0} entries from Tally, exactly as they were read.").format(len(rows))
	missing = sum(1 for r in rows if r.data is None)
	if missing:
		text += " " + _("For {0} of them the items and ledgers are not kept any more; open the ERPNext document instead.").format(missing)
	head = [
		{"fieldname": "kind", "label": _("Type"), "width": 95}, {"fieldname": "date", "label": _("Date"), "fieldtype": "Date", "width": 100},
		{"fieldname": "tally_no", "label": _("Tally No"), "width": 150}, {"fieldname": "party", "label": _("Party"), "width": 190}]
	total = {"fieldname": "amount", "label": _("Entry Amount"), "fieldtype": "Currency", "width": 120}
	if f.view == "All Tally entries":
		return [*head, total, {"fieldname": "items", "label": _("Items"), "width": 280}, {"fieldname": "ledgers", "label": _("Other ledgers"), "width": 320},
			{"fieldname": "narration", "label": _("Narration"), "width": 220}, {"fieldname": "reference", "label": _("Reference"), "width": 120},
			{"fieldname": "state", "label": _("State"), "width": 110}, {"fieldname": "voucher_type", "label": _("Tally Voucher Type"), "width": 140},
			{"fieldname": "status", "label": _("Status"), "width": 110}, {"fieldname": "erp_doctype", "label": _("ERPNext Type"), "width": 115},
			{"fieldname": "erp_name", "label": _("ERPNext No"), "fieldtype": "Dynamic Link", "options": "erp_doctype", "width": 150}], details.one_line_each(rows), text
	return [*head, {"fieldname": "line", "label": _("Line"), "width": 75}, {"fieldname": "name", "label": _("Item / Ledger"), "width": 220},
		{"fieldname": "qty", "label": _("Qty"), "fieldtype": "Float", "width": 75}, {"fieldname": "unit", "label": _("Unit"), "width": 65},
		{"fieldname": "rate", "label": _("Rate"), "fieldtype": "Currency", "width": 100}, {"fieldname": "debit", "label": _("Debit"), "fieldtype": "Currency", "width": 115},
		{"fieldname": "credit", "label": _("Credit"), "fieldtype": "Currency", "width": 115}, {"fieldname": "ledger", "label": _("Ledger"), "width": 160},
		{"fieldname": "bill", "label": _("Bill"), "width": 140}, {"fieldname": "batch", "label": _("Batch"), "width": 110}], details.every_line(rows), text


def same_twice(f):
	rows = duplicates.report(f.connection, f.from_date, f.to_date)
	return [
		{"fieldname": "where", "label": _("Twice in"), "width": 90}, {"fieldname": "date", "label": _("Date"), "fieldtype": "Date", "width": 100},
		{"fieldname": "party", "label": _("Party"), "width": 170}, {"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "erp_doctype", "label": _("ERPNext Type"), "width": 115},
		{"fieldname": "first", "label": _("First in ERPNext"), "fieldtype": "Dynamic Link", "options": "erp_doctype", "width": 150},
		{"fieldname": "second", "label": _("Second in ERPNext"), "fieldtype": "Dynamic Link", "options": "erp_doctype", "width": 150},
		{"fieldname": "tally_first", "label": _("First in Tally"), "width": 125}, {"fieldname": "tally_second", "label": _("Second in Tally"), "width": 125},
		{"fieldname": "todo", "label": _("What to do"), "width": 420}], rows, None if rows else _("No entry was found twice in this period.")


def internal_journals(f):
	"""Journal Entries on accounts that are not kept in Tally (cost of goods, stock) have no counterpart by design."""
	accounts = frappe.get_all("Tally Ledger Mapping", filters={"parent": f.connection, "not_in_tally": 1}, pluck="account", limit_page_length=0)
	return set(frappe.get_all("Journal Entry Account", filters={"account": ["in", accounts]}, pluck="parent", limit_page_length=0)) if accounts else set()


def summary(tally, erp, f):
	box = {}
	key = lambda day, kind: (getdate(day).strftime("%Y-%m"), VOUCHERS.index(kind))
	for t in tally:
		b = box.setdefault(key(t.voucher_date, t.base_type), [0, 0.0, 0, 0.0, 0])
		b[0] += 1
		b[1] += flt(t.amount)
	for r in erp.values():
		b = box.setdefault(key(r.posting_date, r.base_type), [0, 0.0, 0, 0.0, 0])
		b[2] += 1
		b[3] += flt(r.amount)
		b[4] += r.docstatus == 0
	rows = [{"month": getdate(m + "-01").strftime("%b %Y"), "kind": VOUCHERS[k], "tally_count": b[0], "tally_amount": b[1], "erp_count": b[2],
		"erp_amount": b[3], "drafts": b[4], "count_diff": b[2] - b[0], "difference": flt(b[3] - b[1], 2)} for (m, k), b in sorted(box.items())]
	columns = [
		{"fieldname": "month", "label": _("Month"), "width": 95}, {"fieldname": "kind", "label": _("Type"), "width": 105},
		{"fieldname": "tally_count", "label": _("Tally Count"), "fieldtype": "Int", "width": 95},
		{"fieldname": "erp_count", "label": _("ERPNext Count"), "fieldtype": "Int", "width": 115},
		{"fieldname": "drafts", "label": _("of which Draft"), "fieldtype": "Int", "width": 105},
		{"fieldname": "count_diff", "label": _("Count Diff"), "fieldtype": "Int", "width": 90},
		{"fieldname": "tally_amount", "label": _("Tally Amount"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "erp_amount", "label": _("ERPNext Amount"), "fieldtype": "Currency", "width": 130},
		{"fieldname": "difference", "label": _("Difference"), "fieldtype": "Currency", "width": 120}]
	read = frappe.db.get_value("Tally Connection", f.connection, "last_seen")
	return columns, rows, _("Tally figures are as of its last reading: {0}").format(frappe.format(read, "Datetime") if read else _("never"))


def differences(tally, erp):
	rows, used = [], set()
	for t in tally:
		k = (t.erp_doctype, t.erp_name)
		r = erp.get(k)
		used.add(k)
		if r and abs(flt(r.amount) - flt(t.amount)) <= 0.5 and getdate(r.posting_date) == getdate(t.voucher_date):
			continue
		if not t.erp_name:
			issue = _("Only in Tally")
		elif not r:
			status = frappe.db.get_value(*k, "docstatus") if frappe.db.exists(*k) else None
			issue = _("Cancelled in ERPNext") if status == 2 else _("Outside this period in ERPNext") if status is not None else _("Deleted in ERPNext")
		elif abs(flt(r.amount) - flt(t.amount)) > 0.5:
			issue = _("Amount differs")
		else:
			issue = _("Date differs")
		rows.append({"issue": issue, "kind": t.base_type, "tally_no": t.tally_name, "tally_date": t.voucher_date, "party": t.party, "erp_doctype": t.erp_doctype,
			"erp_name": t.erp_name, "erp_date": r and r.posting_date, "tally_amount": t.amount, "erp_amount": r and r.amount,
			"difference": flt((flt(r.amount) if r else 0) - flt(t.amount), 2)})
	for k, r in erp.items():
		if k not in used:
			rows.append({"issue": _("Only in ERPNext"), "kind": r.base_type, "party": r.party, "erp_doctype": k[0], "erp_name": k[1], "erp_date": r.posting_date,
				"erp_amount": r.amount, "difference": flt(r.amount)})
	rows.sort(key=lambda r: (r["issue"], str(r.get("tally_date") or r.get("erp_date"))))
	return [
		{"fieldname": "issue", "label": _("Issue"), "width": 140}, {"fieldname": "kind", "label": _("Type"), "width": 95},
		{"fieldname": "tally_no", "label": _("Tally No"), "width": 130}, {"fieldname": "tally_date", "label": _("Tally Date"), "fieldtype": "Date", "width": 100},
		{"fieldname": "party", "label": _("Party"), "width": 170}, {"fieldname": "erp_doctype", "label": _("ERPNext Type"), "width": 115},
		{"fieldname": "erp_name", "label": _("ERPNext No"), "fieldtype": "Dynamic Link", "options": "erp_doctype", "width": 140},
		{"fieldname": "erp_date", "label": _("ERPNext Date"), "fieldtype": "Date", "width": 105},
		{"fieldname": "tally_amount", "label": _("Tally Amount"), "fieldtype": "Currency", "width": 120},
		{"fieldname": "erp_amount", "label": _("ERPNext Amount"), "fieldtype": "Currency", "width": 125},
		{"fieldname": "difference", "label": _("Difference"), "fieldtype": "Currency", "width": 110}], rows

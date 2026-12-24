import frappe
from frappe.model.document import Document
from frappe.utils import cint

from tally_bridge.tally.constants import ALL_TYPES, TO_ERP, BOTH, VOUCHERS


class TallyConnection(Document):
	def validate(self):
		self.tally_company = (self.tally_company or "").strip()
		self.tally_url = (self.tally_url or "http://127.0.0.1:9000").strip().rstrip("/")
		self.timeout = max(cint(self.timeout), 15)
		self.fill_rules()
		self.check_rules()
		self.check_mapping()
		self.check_voucher_types()
		other = self.connector_user and frappe.db.get_value(
			"Tally Connection", {"connector_user": self.connector_user, "name": ["!=", self.name]})
		if other:
			frappe.throw(f"Connector User is already used by {other}. Every connection needs its own.")
		if self.service_item and cint(frappe.db.get_value("Item", self.service_item, "is_stock_item")):
			frappe.throw("'Item for bills without items' must be a non-stock item.")

	def fill_rules(self):
		have = {r.data_type: r for r in self.rules}
		rows = [have.get(t) or {"data_type": t, "direction": "Off", "import_as": "Draft", "conflict": "Ask me"} for t in ALL_TYPES]
		self.set("rules", [])
		for r in rows:
			self.append("rules", r)

	def check_rules(self):
		if not self.enabled:
			return
		automatic = [r for r in self.rules if r.automatic and r.direction in (TO_ERP, BOTH) and r.data_type in VOUCHERS]
		if automatic and not (self.matched_on or self.tally_is_empty):
			frappe.throw("Before transactions can come from Tally automatically, run 'Match only' once for the whole period, "
				"so that entries that exist on both sides are recognised.")
		automatic_out = [r for r in self.rules if r.automatic and r.direction in ("ERPNext to Tally", BOTH) and r.data_type in VOUCHERS]
		if automatic_out and not (self.matched_on or self.tally_is_empty):
			frappe.throw("Before transactions can go to Tally automatically, run 'Match only' once for the whole period "
				"(or tick 'This Tally company is new and has no vouchers').")

	def check_mapping(self):
		seen = set()
		for r in self.ledger_mapping:
			ledger = (r.tally_ledger or "").strip().lower()
			if (r.account, ledger) in seen or (r.not_in_tally and any(a == r.account for a, _l in seen)):
				frappe.throw(f"Row {r.idx}: {r.account} is mapped twice.")
			seen.add((r.account, ledger))
			if frappe.db.get_value("Account", r.account, "company") != self.company:
				frappe.throw(f"Row {r.idx}: {r.account} belongs to another company.")
			if not r.tally_ledger and not r.not_in_tally:
				frappe.throw(f"Row {r.idx}: enter the Tally ledger for {r.account}, or tick 'Not kept in Tally'.")

	def check_voucher_types(self):
		used = {}
		for r in self.voucher_types:
			if r.use_for_sending and r.base_type != "Not used":
				if r.base_type in used:
					frappe.throw(f"Voucher types: only one type can be used for sending {r.base_type}.")
				used[r.base_type] = 1

	def on_update(self):
		if self.enabled:
			from tally_bridge.tally import engine

			engine.job("dispatch", f"dispatch-{self.name}", queue="short", conn_name=self.name)

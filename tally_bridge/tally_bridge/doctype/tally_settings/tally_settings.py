import frappe
from frappe.model.document import Document


class TallySettings(Document):
	def validate(self):
		if self.tally_url:
			self.tally_url = self.tally_url.strip().rstrip("/")
		if self.enabled and not self.tally_company:
			frappe.throw("Enter the Company Name exactly as it appears in TallyPrime.")


@frappe.whitelist()
def suggest_mapping(company):
	"""Proposes a mapping for the accounts a typical invoice or payment uses."""
	frappe.only_for(("System Manager", "Accounts Manager"))
	c = frappe.get_cached_doc("Company", company)
	rows, seen = [], set()

	def add(account, ledger, group):
		if account and account not in seen:
			seen.add(account)
			rows.append({"account": account, "tally_ledger": ledger, "tally_group": group})

	name = lambda a: frappe.db.get_value("Account", a, "account_name")
	if c.default_income_account:
		add(c.default_income_account, "Sales Account", "Sales Accounts")
	if c.default_expense_account:
		add(c.default_expense_account, "Purchase Account", "Purchase Accounts")
	if c.get("stock_received_but_not_billed"):
		add(c.stock_received_but_not_billed, "Purchase Account", "Purchase Accounts")
	if c.round_off_account:
		add(c.round_off_account, "Round Off", "Indirect Expenses")
	if c.get("write_off_account"):
		add(c.write_off_account, name(c.write_off_account), "Indirect Expenses")
	for a in frappe.get_all("Account", filters={"company": company, "is_group": 0,
	                        "account_type": ["in", ["Tax", "Bank", "Cash"]]},
	                        fields=["name", "account_name", "account_type"], order_by="account_type, account_name"):
		group = {"Tax": "Duties & Taxes", "Bank": "Bank Accounts", "Cash": "Cash-in-Hand"}[a.account_type]
		ledger = "Cash" if a.account_type == "Cash" else a.account_name
		add(a.name, ledger, group)
	return rows

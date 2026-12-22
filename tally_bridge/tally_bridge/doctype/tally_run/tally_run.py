import frappe
from frappe.model.document import Document
from frappe.utils import getdate


class TallyRun(Document):
	def validate(self):
		if self.from_date and self.to_date and getdate(self.from_date) > getdate(self.to_date):
			frappe.throw("From Date is after To Date.")

	def on_trash(self):
		if self.status in ("Reading Tally", "Working"):
			frappe.throw("Stop the run first.")
		frappe.db.set_value("Tally Sync Log", {"run": self.name}, "run", None, update_modified=False)
		frappe.db.delete("Tally Request", {"run": self.name})

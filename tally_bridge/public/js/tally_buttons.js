// "Tally" status and buttons on Sales Invoice, Purchase Invoice, Payment Entry, Journal Entry
(function () {
	const colors = { Synced: "green", Queued: "orange", Failed: "red", "Cancelled in Tally": "grey", Skipped: "grey" };
	const refresh = (frm) => {
		if (frm.is_new() || frm.doc.docstatus === 0) return;
		const status = frm.doc.tally_sync_status;
		if (colors[status]) frm.dashboard.add_indicator(__("Tally: {0}", [__(status)]), colors[status]);
		if (frm.doc.tally_sync_log) {
			frm.add_custom_button(__("Open Tally Sync Log"), () => frappe.set_route("Form", "Tally Sync Log", frm.doc.tally_sync_log), __("Tally"));
		}
		if (frm.doc.docstatus === 1 && !["Synced", "Queued"].includes(status) && frappe.user.has_role(["Accounts Manager", "System Manager"])) {
			frm.add_custom_button(__("Send to Tally now"), () =>
				frappe.call({ method: "tally_bridge.api.actions.send_now", args: { doctype: frm.doctype, name: frm.doc.name }, freeze: true })
					.then(() => frm.reload_doc()), __("Tally"));
		}
	};
	["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"].forEach((dt) => frappe.ui.form.on(dt, { refresh }));
})();

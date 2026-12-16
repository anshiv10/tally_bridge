// Adds a "Tally" button group on Sales Invoice, Purchase Invoice, Payment Entry, Journal Entry
(function () {
	const handlers = {
		refresh(frm) {
			if (frm.doc.docstatus === 0 || frm.is_new()) return;
			if (frm.doc.tally_sync_log) {
				frm.add_custom_button(__("Open Tally Sync Log"), () =>
					frappe.set_route("Form", "Tally Sync Log", frm.doc.tally_sync_log), __("Tally"));
			}
			if (frm.doc.docstatus === 1 && !["Synced", "Queued"].includes(frm.doc.tally_sync_status)) {
				frm.add_custom_button(__("Send to Tally now"), () =>
					frappe.call({
						method: "tally_bridge.tally.sync.send_now",
						args: { doctype: frm.doctype, name: frm.doc.name },
						freeze: true,
						freeze_message: __("Sending to Tally..."),
					}).then(() => frm.reload_doc()), __("Tally"));
			}
			const colors = { Synced: "green", Queued: "orange", Failed: "red", "Cancelled in Tally": "grey", Skipped: "grey" };
			if (frm.doc.tally_sync_status && colors[frm.doc.tally_sync_status]) {
				frm.dashboard.add_indicator(__("Tally: {0}", [frm.doc.tally_sync_status]), colors[frm.doc.tally_sync_status]);
			}
			// refresh the form once the background job finishes
			frm.__tb_count = frm.__tb_count || 0;
			if (frm.doc.tally_sync_status === "Queued" && !frm.__tb_poll && frm.__tb_count < 8) {
				frm.__tb_count++;
				frm.__tb_poll = setTimeout(() => { frm.__tb_poll = null; frm.reload_doc(); }, 4000);
			}
		},
	};
	["Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry"].forEach((dt) =>
		frappe.ui.form.on(dt, handlers));
})();

frappe.ui.form.on("Tally Settings", {
	refresh(frm) {
		frm.add_custom_button(__("Test Connection"), () =>
			frappe.call({ method: "tally_bridge.tally.sync.test_connection", freeze: true }).then((r) => {
				const m = r.message || {};
				frappe.msgprint({
					title: m.ok ? __("Tally is reachable") : __("Could not reach Tally"),
					indicator: m.ok ? "green" : "red",
					message: frappe.utils.escape_html(m.message || ""),
				});
			})
		);
		frm.add_custom_button(__("Suggest Mapping"), () => {
			if (!frm.doc.company) return frappe.msgprint(__("Select the ERPNext Company first."));
			frappe.call({ method: "tally_bridge.tally_bridge.doctype.tally_settings.tally_settings.suggest_mapping",
				args: { company: frm.doc.company } }).then((r) => {
				const have = new Set((frm.doc.ledger_mapping || []).map((d) => d.account));
				(r.message || []).forEach((row) => { if (!have.has(row.account)) frm.add_child("ledger_mapping", row); });
				frm.refresh_field("ledger_mapping");
				frappe.show_alert({ message: __("Mapping added. Check the names, then Save."), indicator: "green" });
			});
		}, __("Setup"));
		frm.add_custom_button(__("Create Mapped Ledgers in Tally"), () =>
			frappe.call({ method: "tally_bridge.tally.sync.create_mapped_ledgers", freeze: true,
				freeze_message: __("Creating ledgers in Tally...") }).then((r) => {
				const m = r.message || {};
				frappe.msgprint({ title: __("Ledgers in Tally"), indicator: (m.failed || []).length ? "orange" : "green",
					message: __("Ready: {0}", [(m.done || []).join(", ") || "-"]) +
						((m.failed || []).length ? "<br><br>" + __("Failed: {0}", [frappe.utils.escape_html(m.failed.join("; "))]) : "") });
			}), __("Setup"));
		frm.add_custom_button(__("Send Waiting Entries Now"), () =>
			frappe.call({ method: "tally_bridge.tally.sync.process_queue_now", freeze: true }).then((r) =>
				frappe.show_alert({ message: __("Still waiting: {0}", [r.message || 0]), indicator: r.message ? "orange" : "green" })
			), __("Setup"));
	},
});

frappe.ui.form.on("Tally Sync Log", {
	refresh(frm) {
		if (["Failed", "Queued"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Retry"), () =>
				frappe.call({ method: "tally_bridge.tally.sync.retry", args: { log_name: frm.doc.name }, freeze: true })
					.then(() => frm.reload_doc())).addClass("btn-primary");
		}
		if (frm.doc.reference_doctype && frm.doc.reference_name) {
			frm.add_custom_button(__("Open {0}", [__(frm.doc.reference_doctype)]), () =>
				frappe.set_route("Form", frm.doc.reference_doctype, frm.doc.reference_name));
		}
	},
});

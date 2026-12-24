// "Tally" status and buttons on Sales Invoice, Purchase Invoice, Payment Entry, Journal Entry
(function () {
	const colors = { Synced: "green", Queued: "orange", Failed: "red", "Cancelled in Tally": "grey", Skipped: "grey" };
	const asked = new Set(); // the question opens by itself once per document; the red line stays
	const call = (method, args) => frappe.call({ method: "tally_bridge.api.actions." + method, args, freeze: true });
	const ask = (frm, d) => {
		const esc = frappe.utils.escape_html, me = frm.doc.name, gone = frm.doc.docstatus === 1 ? __("cancelled") : __("deleted");
		const box = new frappe.ui.Dialog({ title: __("This entry already exists"), size: "small", fields: [{ fieldtype: "HTML", fieldname: "text" }],
			primary_action_label: __("Remove this copy"),
			primary_action: () => { box.hide(); frappe.confirm(__("{0} will be {1}. {2} stays. Continue?", [esc(me).bold(), gone, esc(d.name).bold()]), () =>
				call("remove_duplicate", { doctype: frm.doctype, name: me, keep: d.name }).then((r) => { if (r.message) {
					frappe.show_alert({ message: __("{0} removed. This is the one that stays.", [me]), indicator: "green" });
					frappe.set_route("Form", frm.doctype, d.name); } })); },
			secondary_action_label: __("Different entries: keep both"),
			secondary_action: () => { box.hide(); call("keep_both", { doctype: frm.doctype, name: me, other: d.name }).then(() => frm.reload_doc()); } });
		const where = (name, no) => `<b>${esc(name)}</b>` + (no ? ` (${__("in Tally: {0}", [esc(no)])})` : ` (${__("not in Tally")})`);
		box.fields_dict.text.$wrapper.html(`<p>${__("Same party, date and amount:")}</p><p>${where(me, d.my_tally_no)}: ${__("this one")}<br>`
			+ `<a href="${frappe.utils.get_form_link(frm.doctype, d.name)}" target="_blank">${where(d.name, d.tally_no)}</a></p><p>${__("Can this copy be removed?")}</p>`);
		box.show();
	};
	const check = (frm) => {
		if (!["Sales Invoice", "Purchase Invoice", "Payment Entry"].includes(frm.doctype) || frm.doc.docstatus === 2) return; // checks the saved version; ERPNext marks many drafts as changed on opening
		const me = frm.doc.name;
		frappe.xcall("tally_bridge.api.actions.find_duplicate", { doctype: frm.doctype, name: me }).then((d) => {
			if (!d || cur_frm !== frm || frm.doc.name !== me) return;
			frm.dashboard.add_comment(__("This entry already exists as {0} (same party, date and amount).", [frappe.utils.escape_html(d.name).bold()]), "red", true);
			frm.add_custom_button(__("Already exists: remove?"), () => ask(frm, d)).addClass("btn-danger");
			if (!asked.has(me)) { asked.add(me); ask(frm, d); }
		});
	};
	const refresh = (frm) => {
		if (frm.is_new()) return;
		check(frm);
		if (frm.doc.docstatus === 0) return;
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

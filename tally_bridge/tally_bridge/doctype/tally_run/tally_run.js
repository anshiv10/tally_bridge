const TBR = "tally_bridge.api.actions.";
const MASTERS = ["accounts", "cost_centers", "customers", "suppliers", "units", "item_groups", "warehouses", "items"];
const VOUCHERS = ["sales", "credit_note", "purchase", "debit_note", "receipt", "payment", "contra", "journal"];

frappe.ui.form.on("Tally Run", {
	refresh(frm) {
		const busy = ["Reading Tally", "Working"].includes(frm.doc.status);
		["connection", "direction", "from_date", "to_date", "import_as", "opening_balances", ...MASTERS, ...VOUCHERS].forEach((f) =>
			frm.set_df_property(f, "read_only", busy ? 1 : 0));
		if (busy) {
			frm.disable_save();
			frm.add_custom_button(__("Stop"), () => frappe.call({ method: TBR + "stop_run", args: { run: frm.doc.name } }).then(() => frm.reload_doc()));
		} else {
			frm.enable_save();
		}
		if (!frm.is_new()) {
			const c = { New: "gray", "Reading Tally": "blue", Working: "blue", Completed: "green", "Completed with issues": "orange", Stopped: "gray", Failed: "red" };
			frm.page.set_indicator(__(frm.doc.status === "Completed with issues" ? "Issues" : frm.doc.status), c[frm.doc.status]); // short: must fit a 320 px screen
			if (frm.doc.message) frm.set_intro(frappe.utils.escape_html(frm.doc.message), { Failed: "red", "Completed with issues": "orange" }[frm.doc.status] || "blue");
			else if (busy) frm.set_intro(__("Working in the background. You can leave this page."), "blue");
			frm.events.lists(frm);
		}
		if (!busy && !frm.is_new()) {
			frm.add_custom_button(__("Match only"), () => frm.events.go(frm, "Match", __("Reads Tally and links the entries that exist on both sides. Creates nothing.")), __("Start"));
			frm.add_custom_button(__("Test"), () => frm.events.go(frm, "Test", __("Does everything as in a real run, then undoes it. Shows what would work and what would fail.")), __("Start"));
			frm.add_custom_button(__("Run for real"), () => frm.events.go(frm, "Run", frm.doc.direction === "Tally to ERPNext"
				? __("Creates the records in ERPNext.") : __("Creates the records in Tally.")), __("Start"));
		}
		frm.add_custom_button(__("All masters"), () => frm.events.tick(frm, MASTERS), __("Tick"));
		frm.add_custom_button(__("All transactions"), () => frm.events.tick(frm, VOUCHERS), __("Tick"));
		frm.add_custom_button(__("Nothing"), () => frm.events.tick(frm, [...MASTERS, ...VOUCHERS], 0), __("Tick"));
		clearTimeout(frm.__tb);
		if (busy) frm.__tb = setTimeout(() => { if (cur_frm === frm) frm.reload_doc(); }, 4000);
	},
	tick(frm, fields, on = 1) {
		if (!["Reading Tally", "Working"].includes(frm.doc.status)) fields.forEach((f) => frm.set_value(f, on));
	},
	lists(frm) {
		[["Failed", frm.doc.failed_count], ["Needs Review", frm.doc.review_count]].forEach(([status, n]) => {
			if (n) frm.add_custom_button(__("{0} {1}", [n, __(status)]), () => frappe.set_route("List", "Tally Sync Log", { run: frm.doc.name, status }));
		});
		frm.add_custom_button(__("All entries"), () => frappe.set_route("List", "Tally Sync Log", { run: frm.doc.name }));
	},
	async go(frm, action, text) {
		if (frm.is_dirty()) await frm.save();
		frappe.confirm(`<b>${__(action === "Run" ? "Run for real" : action === "Match" ? "Match only" : "Test")}</b><br>${text}`, () =>
			frappe.call({ method: TBR + "start_run", args: { run: frm.doc.name, action }, freeze: true }).then(() => frm.reload_doc()));
	},
});

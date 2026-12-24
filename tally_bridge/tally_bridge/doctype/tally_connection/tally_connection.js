const TB = "tally_bridge.api.actions.";

frappe.ui.form.on("Tally Connection", {
	setup(frm) {
		const company = () => ({ filters: { company: frm.doc.company, is_group: 0 } });
		frm.set_query("account", "ledger_mapping", company);
		frm.set_query("cost_center", company);
		frm.set_query("service_item", () => ({ filters: { is_stock_item: 0, disabled: 0 } }));
	},
	refresh(frm) {
		frm.get_field("rules").grid.cannot_add_rows = true;
		frm.get_field("rules").grid.cannot_delete_rows = true;
		if (frm.is_new()) {
			frm.set_intro(__("Save once. The list of data types to sync then appears, and nothing moves until you choose."));
			return;
		}
		frm.add_custom_button(__("Test Connection"), () =>
			frappe.call({ method: TB + "test_connection", args: { connection: frm.doc.name }, freeze: true }).then(({ message: m }) =>
				frappe.msgprint({ title: m.ok ? __("Connected") : __("Not connected"), indicator: m.ok ? "green" : "red",
					message: frappe.utils.escape_html(m.message) })));
		frm.add_custom_button(__("New Tally Run"), () => frappe.new_doc("Tally Run", { connection: frm.doc.name })).addClass("btn-primary");
		frm.add_custom_button(__("Suggest Mapping"), () => frm.events.suggest(frm), __("Setup"));
		if (frm.doc.mode === "Connector") {
			frm.add_custom_button(__("1. Download Connector"), () => frm.events.download(), __("Connector"));
			frm.add_custom_button(__("2. Create Connector Key"), () => frm.events.key(frm), __("Connector"));
		}
		frm.events.next_step(frm);
	},
	next_step(frm) {
		const d = frm.doc;
		let text;
		if (!d.enabled) text = __("Next: tick Enabled and save.");
		else if (!d.last_seen) text = d.mode === "Connector" ? __("Next: install the connector on the Tally computer, then start a Tally Run with 'Match only'.")
			: __("Next: Test Connection, then start a Tally Run with 'Match only'.");
		else if (!d.matched_on && !d.tally_is_empty) text = __("Next: one Tally Run with 'Match only', all transactions ticked, for the whole period. It creates nothing.");
		if (d.last_error) frm.set_intro(frappe.utils.escape_html(d.last_error), "red");
		else if (text) frm.set_intro(text, "blue");
	},
	suggest(frm) {
		frappe.call({ method: TB + "suggest_mapping", args: { company: frm.doc.company } }).then(({ message }) => {
			const key = (r) => `${r.account}|${(r.tally_ledger || "").trim().toLowerCase()}`;
			const have = new Set((frm.doc.ledger_mapping || []).map(key));
			const rows = (message || []).filter((r) => !have.has(key(r)));
			rows.forEach((r) => frm.add_child("ledger_mapping", r));
			frm.refresh_field("ledger_mapping");
			if (rows.length) frm.dirty();
			frappe.show_alert({ message: rows.length ? __("{0} rows added. Check the Tally names, then save.", [rows.length]) : __("Nothing new to suggest."), indicator: "green" });
		});
	},
	download() {
		["tally_connector.py", "install_connector.bat"].forEach((f, i) => setTimeout(() =>
			window.open(`/api/method/${TB}download_connector?filename=${f}`), i * 800));
	},
	key(frm) {
		frappe.confirm(__("This creates a new key for the connector. A connector that is already running stops until it gets the new key. Continue?"), () =>
			frappe.call({ method: TB + "create_connector_user", args: { connection: frm.doc.name }, freeze: true }).then(({ message: m }) => {
				const row = (label, value) => `<p class="mb-2"><span class="text-muted">${label}</span><br><code style="word-break:break-all;user-select:all">${frappe.utils.escape_html(value)}</code></p>`;
				frappe.msgprint({ title: __("Connector key"), message: row(__("ERPNext address"), m.erpnext_url) + row(__("API key"), m.api_key) +
					row(__("API secret"), m.api_secret) + `<p>${__("Type these into the connector on the Tally computer. The secret is shown only this once.")}</p>` });
				frm.reload_doc();
			}));
	},
});

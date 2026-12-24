const TBL = "tally_bridge.api.actions.";

frappe.ui.form.on("Tally Sync Log", {
	refresh(frm) {
		const d = frm.doc;
		const call = (method, args = {}) => frappe.call({ method: TBL + method, args: { log_name: d.name, ...args }, freeze: true }).then(() => frm.reload_doc());
		if (["Failed", "Needs Review", "Queued", "Ready"].includes(d.status)) {
			const incoming = d.direction === "Tally to ERPNext";
			const pair = incoming && d.tally_link && d.action === "Create";
			const part = ["Customer", "Supplier", "Item"].includes(d.suggested_doctype) && !["Customers", "Suppliers", "Items"].includes(d.data_type); // only its party or item is in question
			if (pair && d.suggested_name) {
				frm.add_custom_button(part ? __("Yes, same: use {0}", [d.suggested_name]) : __("Already exists: keep that one"), () => call("link_existing", { doctype: d.suggested_doctype, name: d.suggested_name })).addClass("btn-primary");
			}
			if (pair) frm.add_custom_button(__("Link to another record"), () => frm.events.pick(frm, call));
			if (d.status === "Needs Review" && d.action === "Create" && d.suggested_doctype !== "Item") {
				frm.add_custom_button(incoming ? (part ? __("No, it is a new one") : __("Not the same: create it")) : __("Not the same: send it"), () =>
					frappe.confirm(__("This makes a new entry even though a similar one exists. Continue?"), () => call("retry", { force: 1 })));
			} else {
				frm.add_custom_button(__("Retry"), () => call("retry")).addClass("btn-primary");
			}
			frm.add_custom_button(__("Ignore"), () => call("ignore"));
		}
		if (d.status === "Needs Review" && d.suggested_name && d.message.startsWith("Looks like")) frm.set_intro(__("This entry may already exist in ERPNext as {0}. No second copy was made.", [frappe.utils.escape_html(d.suggested_name).bold()]), "orange");
		if (d.reference_name) frm.add_custom_button(__("Open {0}", [d.reference_name]), () => frappe.set_route("Form", d.reference_doctype, d.reference_name));
	},
	pick(frm, call) {
		const types = { Customers: "Customer", Suppliers: "Supplier", Accounts: "Account", Items: "Item", Units: "UOM", "Item Groups": "Item Group", Warehouses: "Warehouse",
			"Cost Centers": "Cost Center", Sales: "Sales Invoice", "Credit Note": "Sales Invoice", Purchase: "Purchase Invoice", "Debit Note": "Purchase Invoice",
			Receipt: "Payment Entry", Payment: "Payment Entry", Contra: "Payment Entry", Journal: "Journal Entry" };
		const only = ["Customer", "Supplier", "Item"].includes(frm.doc.suggested_doctype) && frm.doc.suggested_doctype;
		if (only) Object.keys(types).forEach((k) => { types[k] = only; });
		const voucher = !only && ["Receipt", "Payment", "Contra", "Journal"].includes(frm.doc.data_type);
		const fields = voucher ? [{ fieldname: "dt", label: __("Type"), fieldtype: "Select", options: ["Payment Entry", "Journal Entry"], default: types[frm.doc.data_type], reqd: 1 }] : [];
		const d = new frappe.ui.Dialog({ title: __("Link to an ERPNext record"),
			fields: [...fields, voucher ? { fieldname: "name", label: __("Record"), fieldtype: "Dynamic Link", options: "dt", get_options: () => d.get_value("dt"), reqd: 1 }
				: { fieldname: "name", label: __(types[frm.doc.data_type]), fieldtype: "Link", options: types[frm.doc.data_type], reqd: 1 }],
			primary_action_label: __("Link"),
			primary_action: (v) => { d.hide(); call("link_existing", { doctype: v.dt || types[frm.doc.data_type], name: v.name }); } });
		d.show();
	},
});

frappe.listview_settings["Tally Sync Log"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const c = { Synced: "green", Linked: "green", Ready: "blue", Sent: "blue", Queued: "orange", "Needs Review": "orange", Failed: "red" };
		return [__(doc.status), c[doc.status] || "gray", "status,=," + doc.status];
	},
};

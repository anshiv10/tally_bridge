frappe.listview_settings["Tally Sync Log"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const c = { Synced: "green", Queued: "orange", Failed: "red", "Cancelled in Tally": "gray", Skipped: "gray" };
		return [__(doc.status), c[doc.status] || "gray", "status,=," + doc.status];
	},
	refresh(listview) {
		if (!listview.__tb_auto) {
			listview.__tb_auto = setInterval(() => { if (frappe.get_route_str() === "List/Tally Sync Log/List") listview.refresh(); }, 5000);
		}
	},
};

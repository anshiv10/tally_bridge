frappe.listview_settings["Tally Run"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const c = { New: "gray", "Reading Tally": "blue", Working: "blue", Completed: "green", "Completed with issues": "orange", Stopped: "gray", Failed: "red" };
		return [__(doc.status), c[doc.status], "status,=," + doc.status];
	},
};

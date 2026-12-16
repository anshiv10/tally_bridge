frappe.listview_settings["Work Session"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		return doc.status === "Open" ? [__("Open"), "green", "status,=,Open"] : [__("Closed"), "gray", "status,=,Closed"];
	},
};

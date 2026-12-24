frappe.query_reports["Tally vs ERPNext"] = {
	filters: [
		{ fieldname: "connection", label: __("Company"), fieldtype: "Link", options: "Tally Connection", reqd: 1 },
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date", default: frappe.datetime.month_start(), reqd: 1 },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date", default: frappe.datetime.get_today(), reqd: 1 },
		{ fieldname: "view", label: __("Show"), fieldtype: "Select", options: ["Summary by month", "All Tally entries", "Items and ledgers", "Differences", "Duplicates"], default: "Summary by month", reqd: 1 },
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		const off = data && ((column.fieldname === "difference" && Math.abs(data.difference || 0) > 0.5) || (column.fieldname === "count_diff" && data.count_diff));
		return off ? `<span style="color:var(--red-500);font-weight:600">${value}</span>` : value;
	},
};

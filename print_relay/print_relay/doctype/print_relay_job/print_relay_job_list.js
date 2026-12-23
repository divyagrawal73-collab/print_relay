frappe.listview_settings["Print Relay Job"] = {
	hide_name_column: true,
	get_indicator(doc) {
		const colour = {
			Preparing: "gray",
			Waiting: "blue",
			Sent: "blue",
			Printed: "green",
			Failed: "red",
			Unclear: "orange",
			Expired: "red",
			Cancelled: "gray",
		}[doc.status];
		return [__(doc.status), colour, `status,=,${doc.status}`];
	},
};

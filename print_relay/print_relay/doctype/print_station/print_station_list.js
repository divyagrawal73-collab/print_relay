frappe.listview_settings["Print Station"] = {
	add_fields: ["last_contact", "enabled"],
	get_indicator(doc) {
		if (!doc.enabled) return [__("Turned off"), "gray", "enabled,=,0"];
		const seconds = doc.last_contact
			? moment(frappe.datetime.now_datetime()).diff(moment(doc.last_contact), "seconds")
			: Infinity;
		return seconds < 150 ? [__("Online"), "green", ""] : [__("Offline"), "red", ""];
	},
};

frappe.ui.form.on("Station Printer", {
	paper(frm) {
		// What fits on an 80 mm roll, which is by far the most common one.
		if (frm.doc.paper === "Receipt roll" && !frm.doc.paper_width) {
			frm.set_value("paper_width", 72);
		}
	},

	after_save(frm) {
		// The desk was loaded before there was a printer to offer.
		if (frm.doc.enabled) frappe.boot.print_relay = { ready: true };
	},

	refresh(frm) {
		if (frm.is_new()) return;
		const network = frm.doc.connection === "Network address";
		const test = (label, kind) =>
			frm.add_custom_button(
				label,
				async () => {
					await frappe.call({
						method: "print_relay.api.printing.send_test_page",
						type: "POST",
						args: { printer: frm.doc.name, kind },
					});
					frappe.show_alert({
						message: __("Test page sent to {0}", [frappe.utils.escape_html(frm.doc.name)]),
						indicator: "blue",
					});
				},
				__("Test page")
			);
		if (!network) test(__("Document (PDF)"), "PDF");
		test(__("Receipt printer (ESC/POS)"), "Receipt");
		test(__("Label printer (ZPL)"), "Label");
	},
});

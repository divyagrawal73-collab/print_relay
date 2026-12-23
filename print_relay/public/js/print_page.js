// "Print to Printer" on the page with the print preview, for the print format, letter head
// and language that are chosen there.

(function () {
	const page = frappe.ui.form.PrintView?.prototype;
	if (!page?.setup_toolbar) return;
	const original = page.setup_toolbar;
	page.setup_toolbar = function (...args) {
		original.apply(this, args);
		if (!frappe.boot.print_relay?.ready) return;
		this.page.add_button(
			__("Print to Printer"),
			() =>
				print_relay.print(this.frm.doctype, [this.frm.docname], {
					print_format: this.selected_format(),
					letter_head: this.with_letterhead() ? this.get_letterhead() : null,
					no_letterhead: this.with_letterhead() ? 0 : 1,
					language: this.lang_code,
				}),
			{ icon: "printer" }
		);
	};
})();

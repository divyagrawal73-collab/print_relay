frappe.ui.form.on("Auto Print Rule", {
	setup(frm) {
		frm.set_query("print_format", () => ({
			filters: { doc_type: frm.doc.document_type, disabled: 0 },
		}));
		frm.set_query("document_type", () => ({ filters: { istable: 0, issingle: 0 } }));
		frm.set_query("printer", () => ({ filters: { enabled: 1 } }));
	},
	refresh(frm) {
		frm.trigger("offer_number_fields");
	},

	document_type(frm) {
		frm.set_value("print_format", null);
		frm.set_value("copies_field", null);
		frm.trigger("offer_number_fields");
	},

	offer_number_fields(frm) {
		const doctype = frm.doc.document_type;
		if (!doctype) return;
		frappe.model.with_doctype(doctype, () => {
			const fields = frappe
				.get_meta(doctype)
				.fields.filter((df) => ["Int", "Float"].includes(df.fieldtype))
				.map((df) => ({ value: df.fieldname, label: __(df.label, null, doctype) }));
			frm.fields_dict.copies_field.set_data(fields);
		});
	},
});

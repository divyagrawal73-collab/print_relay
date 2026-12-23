frappe.ui.form.on("Print Relay Job", {
	refresh(frm) {
		const call = async (method, args) =>
			(await frappe.call({ method: `print_relay.api.printing.${method}`, type: "POST", args })).message;
		if (["Preparing", "Waiting"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Cancel"), () =>
				call("cancel", { job: frm.doc.name }).then(() => frm.reload_doc())
			);
		} else if (frm.doc.status !== "Sent") {
			const again = () =>
				call("print_again", { job: frm.doc.name }).then((name) =>
					frappe.set_route("Form", "Print Relay Job", name)
				);
			frm.add_custom_button(__("Print again"), () =>
				frm.doc.status === "Unclear"
					? frappe.confirm(
							__("This may already have printed. Did you check the printer?"),
							again
					  )
					: again()
			);
		}
	},
});

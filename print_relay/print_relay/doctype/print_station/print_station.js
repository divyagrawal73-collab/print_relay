const is_open = (frm) => {
	const [view, doctype, name] = frappe.get_route();
	return view === "Form" && doctype === frm.doctype && name === frm.docname;
};

frappe.ui.form.on("Print Station", {
	refresh(frm) {
		clearInterval(frm.print_relay_timer);
		if (frm.is_new()) return;
		frm.trigger("show_setup");
		frm.trigger("update_status");
		// Show the computer as soon as its agent signs in.
		frm.print_relay_timer = setInterval(() => {
			if (is_open(frm) && !document.hidden) frm.trigger("update_status");
		}, 5000);
	},

	show_setup(frm) {
		const field = frm.fields_dict.setup_html.$wrapper.empty().addClass("mb-4");
		$("<p>")
			.text(
				__(
					"Download the agent on the computer that has the printers, unpack it and follow README.txt. The download contains a new key, so an agent that is already running for this station has to be replaced by the new one."
				)
			)
			.appendTo(field);
		$('<button class="btn btn-primary btn-sm">')
			.text(__("Download the agent"))
			.appendTo(field)
			.on("click", () => {
				const download = () => frm.events.download(frm);
				if (frm.print_relay_status?.online) {
					frappe.confirm(
						__("This station is online now. Its agent stops working when you download a new one. Go on?"),
						download
					);
				} else {
					download();
				}
			});
	},

	async download(frm) {
		const { message } = await frappe.call({
			method: "print_relay.api.station.make_package",
			type: "POST",
			args: { station: frm.doc.name },
			freeze: true,
		});
		const bytes = Uint8Array.from(atob(message.content), (c) => c.charCodeAt(0));
		const link = document.createElement("a");
		link.href = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
		link.download = message.filename;
		link.click();
		setTimeout(() => URL.revokeObjectURL(link.href), 10000);
		frm.reload_doc();
	},

	async update_status(frm) {
		const { message } = await frappe.call({
			method: "print_relay.api.station.get_status",
			args: { station: frm.doc.name },
		});
		if (!is_open(frm)) return;
		frm.print_relay_status = message;
		frm.page.set_indicator(
			message.message || (message.online ? __("Online") : __("Offline")),
			message.message ? "gray" : message.online ? "green" : "red"
		);
		frm.events.show_printers(frm, message);
	},

	show_printers(frm, status) {
		const field = frm.fields_dict.printers_html.$wrapper.empty().addClass("mb-4");
		const used = new Set(status.printers.map((p) => p.system_name).filter(Boolean));
		const table = $('<table class="table table-bordered"><tbody></tbody></table>');
		const row = (name, note, button) => {
			const cells = $("<tr>").appendTo(table.find("tbody"));
			$("<td>").text(name).appendTo(cells);
			$('<td class="text-muted">').text(note).appendTo(cells);
			$('<td class="text-right">').append(button).appendTo(cells);
		};
		const button = (label, action) =>
			$('<button class="btn btn-default btn-xs">').text(label).on("click", action);

		for (const p of status.printers) {
			row(
				p.name,
				(p.network_address || p.system_name) + (p.enabled ? "" : ` (${__("turned off")})`),
				button(__("Open"), () => frappe.set_route("Form", "Station Printer", p.name))
			);
		}
		for (const name of status.detected.filter((n) => !used.has(n))) {
			row(
				name,
				__("Found on this computer"),
				button(__("Add"), () =>
					frappe.new_doc("Station Printer", {
						station: frm.doc.name,
						printer_name: name,
						system_name: name,
					})
				)
			);
		}
		if (table.find("tr").length) {
			table.appendTo(field);
		} else {
			$('<p class="text-muted">')
				.text(__("The printers of the computer appear here once the agent is running."))
				.appendTo(field);
		}
		button(__("Add a network printer"), () =>
			frappe.new_doc("Station Printer", { station: frm.doc.name, connection: "Network address" })
		).appendTo(field);
	},
});

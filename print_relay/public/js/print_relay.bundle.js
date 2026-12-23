// Print Relay on the desk: "Print to Printer" on forms and lists, and a short
// message when a document has printed or has not.

frappe.provide("print_relay");

print_relay.API = "print_relay.api.printing.";

print_relay.can_print = function (doctype) {
	return Boolean(
		frappe.boot.print_relay?.ready &&
			frappe.model.can_print(doctype) &&
			!frappe.get_meta(doctype)?.issingle
	);
};

print_relay.last_choice = {
	key: (doctype) => `print_relay:${frappe.session.user}:${doctype}`,
	get(doctype) {
		try {
			return JSON.parse(localStorage.getItem(this.key(doctype))) || {};
		} catch {
			return {};
		}
	},
	set(doctype, choice) {
		try {
			localStorage.setItem(this.key(doctype), JSON.stringify(choice));
		} catch {
			// Private windows may refuse to store anything. Nothing is lost but comfort.
		}
	},
};

// What was already chosen on the page with the preview, such as the print format, is not
// asked again.
print_relay.print = async function (doctype, names, chosen = null) {
	const printers = (await frappe.call({ method: print_relay.API + "get_printers" })).message || [];
	if (!printers.length) {
		frappe.msgprint({
			title: __("No printer yet"),
			message: __("Add a print station and a printer first."),
			primary_action: {
				label: __("Print Stations"),
				action: () => {
					frappe.hide_msgprint();
					frappe.set_route("List", "Print Station");
				},
			},
		});
		return;
	}
	const last = print_relay.last_choice.get(doctype);
	const known = printers.some((p) => p.name === last.printer);
	const title =
		names.length === 1 ? __("Print {0}", [names[0]]) : __("Print {0} documents", [names.length]);

	// The fields already call back while the dialog is being made.
	let dialog = null;
	const printer_details = () => printers.find((p) => p.name === dialog?.get_value("printer"));
	dialog = new frappe.ui.Dialog({
		title,
		fields: [
			{
				fieldname: "printer",
				fieldtype: "Select",
				label: __("Printer"),
				reqd: 1,
				options: printers.map((p) => ({
					value: p.name,
					label: p.online ? p.name : __("{0} (not connected)", [p.name]),
				})),
				default: known ? last.printer : (printers.find((p) => p.online) || printers[0]).name,
				onchange() {
					const printer = printer_details();
					dialog?.set_df_property(
						"printer",
						"description",
						printer && !printer.online
							? __("{0} is not connected. The document waits until it is.", [
									frappe.utils.escape_html(printer.station),
							  ])
							: ""
					);
				},
			},
			{
				fieldname: "print_format",
				fieldtype: "Link",
				options: "Print Format",
				label: __("Print Format"),
				description: __("Leave empty for the default format"),
				default: last.print_format,
				hidden: chosen ? 1 : 0,
				get_query: () => ({
					filters: {
						doc_type: doctype,
						disabled: 0,
						// A printer on the network takes printer commands only.
						...(printer_details()?.raw_only ? { raw_printing: 1 } : {}),
					},
				}),
			},
			{ fieldtype: "Column Break" },
			{ fieldname: "copies", fieldtype: "Int", label: __("Copies"), default: 1, reqd: 1 },
			{
				fieldname: "no_letterhead",
				fieldtype: "Check",
				label: __("Without letter head"),
				default: last.no_letterhead || 0,
				hidden: chosen ? 1 : 0,
			},
		],
		primary_action_label: __("Print"),
		async primary_action(values) {
			dialog.disable_primary_action();
			try {
				await frappe.call({
					method: print_relay.API + "print_documents",
					type: "POST",
					args: { doctype, names, ...values, ...chosen },
				});
				print_relay.last_choice.set(doctype, {
					printer: values.printer,
					print_format: chosen ? last.print_format : values.print_format,
					no_letterhead: chosen ? last.no_letterhead : values.no_letterhead,
				});
				dialog.hide();
				frappe.show_alert({
					message: __("Sent to {0}", [frappe.utils.escape_html(values.printer)]),
					indicator: "blue",
				});
			} finally {
				dialog.enable_primary_action();
			}
		},
	});
	dialog.show();
	dialog.fields_dict.printer.df.onchange();
	return dialog;
};

$(document).on("form-refresh", (event, frm) => {
	if (!frm || frm.is_new() || !print_relay.can_print(frm.doctype)) return;
	if (frm.meta.istable || !frm.perm[0]?.print) return;
	// Firefox opens a private window with these keys, and no page can change that.
	const shortcut = navigator.userAgent.includes("Firefox")
		? null
		: { shortcut: "Shift+Ctrl+P", description: __("Print to Printer") };
	frm.page.add_menu_item(
		__("Print to Printer"),
		() => print_relay.print(frm.doctype, [frm.doc.name]),
		true,
		shortcut
	);
});

const ListView = frappe.views.ListView;
if (ListView?.prototype.get_actions_menu_items) {
	const original = ListView.prototype.get_actions_menu_items;
	ListView.prototype.get_actions_menu_items = function (...args) {
		const items = original.apply(this, args);
		if (Array.isArray(items) && print_relay.can_print(this.doctype)) {
			items.push({
				label: __("Print to Printer"),
				action: () => print_relay.print(this.doctype, this.get_checked_items(true)),
				standard: true,
			});
		}
		return items;
	};
}

// Fifty labels finish one after the other. Collect for a moment and say it once.
print_relay.heard = new Map();

print_relay.hear = function (job) {
	// A rule prints quietly. People only hear about it when something goes wrong.
	if (job.status === "Printed" && job.rule) return;
	const key = `${job.status} ${job.printer}`;
	if (print_relay.heard.has(key)) {
		print_relay.heard.get(key).push(job);
		return;
	}
	print_relay.heard.set(key, [job]);
	setTimeout(() => {
		const jobs = print_relay.heard.get(key);
		print_relay.heard.delete(key);
		print_relay.tell(jobs);
	}, 1000);
};

// Not before the desk has started: until then there is no connection, and Frappe ignores
// whoever wants to listen to it.
$(document).on("app_ready", () => frappe.realtime.on("print_relay_job", print_relay.hear));

print_relay.tell = function (jobs) {
	const [job] = jobs;
	const escape = (text) => frappe.utils.escape_html(text || "");
	const printer = escape(job.printer);
	const reason = escape(job.message);
	const what = jobs.length === 1 ? escape(job.title) : __("{0} documents", [jobs.length]);
	if (job.status === "Printed") {
		frappe.show_alert({ message: __("Printed on {0}: {1}", [printer, what]), indicator: "green" });
	} else if (job.status === "Waiting") {
		frappe.show_alert({ message: `${reason}<br>${__("Trying again.")}`, indicator: "orange" }, 10);
	} else if (["Failed", "Unclear", "Expired"].includes(job.status)) {
		const url =
			jobs.length === 1
				? frappe.utils.get_form_link("Print Relay Job", job.name)
				: "/app/print-relay-job?status=" + job.status;
		frappe.show_alert(
			{
				message: `${__("Not printed on {0}: {1}", [printer, what])}<br>${reason}
					<a href="${url}">${__("Details")}</a>`,
				indicator: job.status === "Unclear" ? "orange" : "red",
			},
			20
		);
	}
};

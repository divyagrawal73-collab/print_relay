"""What people can do from the desk."""

import frappe
from frappe import _
from frappe.utils import cint

from print_relay.jobs import create_job
from print_relay.print_relay.doctype.print_relay_job.print_relay_job import OPEN, is_online
from print_relay.render import check_docstatus, get_print_format, is_raw

MAX_BULK = 200


@frappe.whitelist()
def get_printers() -> list[dict]:
	"""The printers to choose from. Needs no special permission: any desk user
	may print what they are allowed to print."""
	frappe.only_for("Desk User")
	stations = {
		s.name: is_online(s.last_contact)
		for s in frappe.get_all("Print Station", filters={"enabled": 1}, fields=["name", "last_contact"])
	}
	return [
		{
			"name": p.name,
			"station": p.station,
			"online": stations[p.station],
			"raw_only": p.connection == "Network address",
		}
		for p in frappe.get_all(
			"Station Printer",
			filters={"enabled": 1},
			fields=["name", "station", "connection"],
			order_by="name asc",
		)
		if p.station in stations
	]


@frappe.whitelist(methods=["POST"])
def print_documents(
	doctype: str,
	names: list | str,
	printer: str,
	print_format: str | None = None,
	copies: int = 1,
	letter_head: str | None = None,
	no_letterhead: bool | int = 0,
	language: str | None = None,
) -> list[str]:
	"""Send documents to a printer. Returns the names of the jobs."""
	names = frappe.parse_json(names) if isinstance(names, str) and names.startswith("[") else names
	names = [names] if isinstance(names, str) else names
	if not 1 <= len(names) <= MAX_BULK:
		frappe.throw(_("Choose between 1 and {0} documents").format(MAX_BULK))
	check_printing_is_on(printer)
	network = frappe.get_cached_value("Station Printer", printer, "connection") == "Network address"
	if network and not is_raw(get_print_format(doctype, print_format)):
		frappe.throw(_("{0} can only print raw print formats").format(printer))

	documents = []
	for name in names:
		doc = frappe.get_doc(doctype, str(name))
		doc.check_permission("print")
		check_docstatus(doc)
		documents.append(doc)
	return [
		create_job(
			doc,
			printer,
			print_format=print_format,
			copies=copies,
			letter_head=letter_head,
			no_letterhead=no_letterhead,
			language=language,
		).name
		for doc in documents
	]


@frappe.whitelist(methods=["POST"])
def send_test_page(printer: str, kind: str) -> str:
	frappe.only_for("System Manager")
	if kind not in ("PDF", "Receipt", "Label"):
		frappe.throw(_("Choose PDF, Receipt or Label"))
	check_printing_is_on(printer)
	if (
		kind == "PDF"
		and frappe.get_cached_value("Station Printer", printer, "connection") == "Network address"
	):
		frappe.throw(_("{0} can only print raw print formats").format(printer))
	return create_job(None, printer, test=kind).name


@frappe.whitelist(methods=["POST"])
def print_again(job: str) -> str:
	"""Queue the same document again, as it is now."""
	old = get_own_job(job)
	if old.status in OPEN:
		frappe.throw(_("This job is still open"))
	check_printing_is_on(old.printer)
	doc = None
	if not old.test:
		doc = frappe.get_doc(old.reference_doctype, old.reference_name)
		doc.check_permission("print")
	return create_job(
		doc,
		old.printer,
		print_format=old.print_format,
		copies=old.copies,
		letter_head=old.letter_head,
		no_letterhead=old.no_letterhead,
		language=old.language,
		test=old.test,
	).name


@frappe.whitelist(methods=["POST"])
def cancel(job: str) -> None:
	get_own_job(job)
	doc = frappe.get_doc("Print Relay Job", job, for_update=True)
	if doc.status not in ("Preparing", "Waiting"):
		frappe.throw(_("This job has already gone to the printer"))
	doc.close("Cancelled")


def get_own_job(name: str):
	doc = frappe.get_doc("Print Relay Job", name)
	doc.check_permission("read")
	return doc


def check_printing_is_on(printer: str) -> None:
	if not cint(frappe.db.get_single_value("Print Relay Settings", "enabled")):
		frappe.throw(_("Printing is turned off in Print Relay Settings"))
	target = frappe.get_cached_doc("Station Printer", printer)
	if not target.enabled or not frappe.db.get_value("Print Station", target.station, "enabled"):
		frappe.throw(_("The printer {0} is turned off in Print Relay").format(printer))

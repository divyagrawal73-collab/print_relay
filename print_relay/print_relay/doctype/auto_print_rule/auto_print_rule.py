import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from print_relay.render import get_print_format, is_raw
from print_relay.rules import check_condition, clear_cache

NUMBERS = ("Int", "Float", "Currency", "Percent", "Check")


class AutoPrintRule(Document):
	def validate(self) -> None:
		meta = frappe.get_meta(self.document_type)
		if meta.istable or meta.issingle:
			frappe.throw(_("{0} cannot be printed by itself").format(_(self.document_type)))
		if self.event in ("Submitted", "Changed after submitting", "Cancelled") and not meta.is_submittable:
			frappe.throw(_("{0} is never submitted. Choose Created or Saved.").format(_(self.document_type)))
		self.check_print_settings(meta)
		check_condition(self.condition)
		if self.copies_field:
			field = meta.get_field(self.copies_field)
			if not field or field.fieldtype not in NUMBERS:
				frappe.throw(
					_("{0} has no number field called {1}").format(_(self.document_type), self.copies_field)
				)
		elif not 1 <= cint(self.copies) <= 100:
			frappe.throw(_("Copies must be between 1 and 100"))
		raw = is_raw(get_print_format(self.document_type, self.print_format))
		connection = frappe.db.get_value("Station Printer", self.printer, "connection")
		if connection == "Network address" and not raw:
			frappe.throw(
				_("{0} is reached by its network address, so choose a raw print format").format(self.printer)
			)

	def check_print_settings(self, meta) -> None:
		"""Say it now rather than let every print fail later."""
		settings = frappe.get_cached_doc("Print Settings")
		if self.event == "Cancelled" and not settings.allow_print_for_cancelled:
			frappe.throw(_("First turn on 'Allow Print for Cancelled' in Print Settings"))
		if meta.is_submittable and self.event == "Created" and not settings.allow_print_for_draft:
			frappe.throw(_("First turn on 'Allow Print for Draft' in Print Settings"))

	def on_update(self) -> None:
		clear_cache()

	def on_trash(self) -> None:
		clear_cache()

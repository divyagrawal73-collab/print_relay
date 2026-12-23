import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from print_relay import bell

ADDRESS = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?(:910[0-9])?")


class StationPrinter(Document):
	def validate(self) -> None:
		if self.connection == "Network address":
			self.system_name = None
			self.network_address = (self.network_address or "").strip()
			if not ADDRESS.fullmatch(self.network_address):
				frappe.throw(
					_(
						"Enter an address such as 192.168.1.50 or 192.168.1.50:9100. Ports 9100 to 9109 are allowed."
					)
				)
		else:
			self.network_address = None
			self.system_name = (self.system_name or "").strip()
			if not self.system_name:
				frappe.throw(_("Enter the name of the printer on the computer"))
		if self.paper != "As in Print Settings" and not 20 <= flt(self.paper_width) <= 2000:
			frappe.throw(_("The paper width must be between 20 and 2000 mm"))
		if self.paper == "Custom size" and not 10 <= flt(self.paper_height) <= 3000:
			frappe.throw(_("The paper height must be between 10 and 3000 mm"))
		if self.paper != "As in Print Settings" and flt(self.margin) * 2 >= flt(self.paper_width):
			frappe.throw(_("The margins leave no room on the paper"))
		for option in (self.options or "").splitlines():
			option = option.strip()
			if option.startswith("-") or len(option) > 120 or not option.isprintable():
				frappe.throw(_("{0} is not a valid printer option").format(frappe.bold(option)))

	def on_update(self) -> None:
		before = self.get_doc_before_save()
		if before and before.station != self.station:
			# Whatever has not been printed yet moves along with the printer.
			frappe.db.set_value(
				"Print Relay Job",
				{"printer": self.name, "status": ["in", ["Preparing", "Waiting"]]},
				"station",
				self.station,
			)
		bell.ring(self.station)

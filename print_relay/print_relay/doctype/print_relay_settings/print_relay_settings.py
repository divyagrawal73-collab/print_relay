import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from print_relay import bell
from print_relay.rules import clear_cache


class PrintRelaySettings(Document):
	def validate(self) -> None:
		if not 1 <= cint(self.poll_every) <= 60:
			frappe.throw(_("Look for new jobs every 1 to 60 seconds"))
		if not 1 <= cint(self.expire_after) <= 7 * 24 * 60:
			frappe.throw(_("Give up after 1 minute to 7 days (10080 minutes)"))

	def on_update(self) -> None:
		clear_cache()
		for station in frappe.get_all("Print Station", filters={"enabled": 1}, pluck="name"):
			bell.ring(station)

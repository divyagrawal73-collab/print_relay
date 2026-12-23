import frappe
from frappe.model.document import Document

from print_relay import bell
from print_relay.install import create_station_user
from print_relay.print_relay.doctype.print_relay_job.print_relay_job import is_online


class PrintStation(Document):
	def before_insert(self) -> None:
		self.user = create_station_user()
		self.set_new_key()

	def onload(self) -> None:
		self.set_onload("online", is_online(self.last_contact))

	def set_new_key(self) -> tuple[str, str]:
		"""Replace the key. An agent that still has the old one is shut out."""
		self.api_key = frappe.generate_hash(length=24)
		self.api_secret = frappe.generate_hash(length=40)
		bell.remove(self.bell)
		self.bell = frappe.generate_hash(length=32)
		return self.api_key, self.api_secret

	def on_trash(self) -> None:
		bell.remove(self.bell)

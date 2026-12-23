import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now
from frappe.utils import add_to_date, cint, now_datetime

from print_relay import spool

OPEN = ("Preparing", "Waiting", "Sent")
NOT_PRINTED = ("Failed", "Unclear", "Expired")


class PrintRelayJob(Document):
	def close(self, status: str, message: str | None = None) -> None:
		self.db_set({"status": status, "message": message, "finished_on": now_datetime(), "next_try": None})
		if not cint(frappe.db.get_single_value("Print Relay Settings", "keep_files_for")):
			spool.delete(self.name)
		self.tell_user()

	def try_again(self, message: str) -> None:
		"""The printer certainly got nothing, so wait a little and offer the job again."""
		from print_relay.jobs import RETRY_AFTER

		seconds = RETRY_AFTER[min(self.attempt, len(RETRY_AFTER)) - 1]
		self.db_set(
			{
				"status": "Waiting",
				"attempt": self.attempt + 1,
				"next_try": add_to_date(now_datetime(), seconds=seconds),
				"instance": None,
				"message": message,
			}
		)
		if not self.told_before("waiting", 60):
			self.publish()

	def why_expired(self) -> str:
		if self.message:
			return self.message
		if self.status == "Preparing":
			return _("The site was too busy to prepare this document in time.")
		if not frappe.db.get_value("Station Printer", self.printer, "enabled"):
			return _("{0} is turned off in Print Relay.").format(self.printer)
		if not is_online(frappe.db.get_value("Print Station", self.station, "last_contact")):
			return _("{0} was not connected. Check that the computer is on.").format(self.station)
		return _("{0} did not print this in time.").format(self.printer)

	def who_to_tell(self) -> str | None:
		"""Whoever printed it. A customer who ordered on the website should hear nothing
		about the printers in the office, so then it is the person who made the rule."""
		if frappe.db.exists("User", {"name": self.owner, "user_type": "System User", "enabled": 1}):
			return self.owner
		return frappe.db.get_value("Auto Print Rule", self.rule, "owner") if self.rule else None

	def tell_user(self) -> None:
		self.publish()
		user = self.who_to_tell()
		if (
			user
			and self.status in NOT_PRINTED
			and cint(frappe.db.get_single_value("Print Relay Settings", "notify_user"))
		):
			if self.told_before(f"bell::{user}", 600):
				return
			notification = frappe.new_doc("Notification Log")
			notification.update(
				{
					"for_user": user,
					"type": "Alert",
					"subject": _("{0} did not print on {1}").format(self.title, self.printer),
					"email_content": self.message,
					"document_type": self.doctype,
					"document_name": self.name,
				}
			)
			notification.insert(ignore_permissions=True)

	def told_before(self, what: str, seconds: int) -> bool:
		"""One message about a printer that is off, not one for each of fifty labels."""
		key = f"print_relay_told::{what}::{self.printer}"
		if frappe.cache.get_value(key, expires=True):
			return True
		frappe.cache.set_value(key, 1, expires_in_sec=seconds)
		return False

	def publish(self) -> None:
		user = self.who_to_tell()
		if not user:
			return
		frappe.publish_realtime(
			"print_relay_job",
			{
				"name": self.name,
				"title": self.title,
				"printer": self.printer,
				"status": self.status,
				"message": self.message,
				"rule": self.rule,
			},
			user=user,
			after_commit=True,
		)

	def on_trash(self) -> None:
		spool.delete(self.name)

	@staticmethod
	def clear_old_logs(days: int = 30) -> None:
		table = frappe.qb.DocType("Print Relay Job")
		frappe.db.delete(table, (table.creation < (Now() - Interval(days=days))) & table.status.notin(OPEN))


def is_online(last_contact) -> bool:
	return bool(last_contact) and last_contact > add_to_date(now_datetime(), seconds=-150)

"""Shared by the tests. They need Frappe only, not ERPNext."""

import json

import frappe

try:
	from frappe.tests import IntegrationTestCase as TestCase
except ImportError:  # version 15
	from frappe.tests.utils import FrappeTestCase as TestCase  # noqa: F401

ORDER = "Relay Test Order"
RAW_FORMAT = "Relay Test Raw"
HTML_FORMAT = "Relay Test HTML"
CLERK = "relay-clerk@example.com"
OUTSIDER = "relay-outsider@example.com"
CUSTOMER = "relay-customer@example.com"
MANAGER = "relay-manager@example.com"


def make_records() -> None:
	if not frappe.db.exists("DocType", ORDER):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": ORDER,
				"module": "Print Relay",
				"custom": 1,
				"is_submittable": 1,
				"autoname": "hash",
				"fields": [
					{"fieldname": "customer", "fieldtype": "Data", "label": "Customer", "allow_on_submit": 1},
					{"fieldname": "total", "fieldtype": "Currency", "label": "Total"},
					{"fieldname": "labels", "fieldtype": "Int", "label": "Labels"},
				],
				"permissions": [
					{"role": "System Manager", "read": 1, "write": 1, "create": 1, "submit": 1, "cancel": 1}
					| {"print": 1, "delete": 1},
				],
			}
		).insert(ignore_permissions=True)
	formats = {
		RAW_FORMAT: {"custom_format": 1, "raw_printing": 1, "raw_commands": "^XA^FD{{ doc.customer }}^FS^XZ"},
		HTML_FORMAT: {
			"raw_printing": 0,
			"custom_format": 1,
			"print_format_type": "Jinja",
			"html": "<p>Order for {{ doc.customer }}</p>",
		},
	}
	for name, values in formats.items():
		if frappe.db.exists("Print Format", name):
			doc = frappe.get_doc("Print Format", name)
		else:
			doc = frappe.new_doc("Print Format")
			doc.update({"name": name, "doc_type": ORDER})
		doc.update({"standard": "No", **values})
		doc.save(ignore_permissions=True)
	for email, kind in (
		(CLERK, "System User"),
		(OUTSIDER, "System User"),
		(CUSTOMER, "Website User"),
		(MANAGER, "System User"),
	):
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Relay", "send_welcome_email": 0}
				| {"user_type": kind}
			)
			user.flags.no_welcome_mail = True
			user.insert(ignore_permissions=True)
	if not frappe.db.exists("Role", "Relay Clerk"):
		frappe.get_doc({"doctype": "Role", "role_name": "Relay Clerk", "desk_access": 1}).insert(
			ignore_permissions=True
		)
	frappe.get_doc("User", CLERK).add_roles("Relay Clerk")
	frappe.get_doc("User", OUTSIDER).add_roles("Desk User")
	frappe.get_doc("User", MANAGER).add_roles("System Manager")
	if not frappe.db.exists("Custom DocPerm", {"parent": ORDER, "role": "Relay Clerk"}):
		from frappe.permissions import add_permission, update_permission_property

		add_permission(ORDER, "Relay Clerk")
		for right in ("read", "write", "create", "submit", "print"):
			update_permission_property(ORDER, "Relay Clerk", 0, right, 1)


def make_station(name: str = "Test Counter"):
	if frappe.db.exists("Print Station", name):
		return frappe.get_doc("Print Station", name)
	return frappe.get_doc({"doctype": "Print Station", "station_name": name}).insert()


def make_printer(name: str = "Test Label Printer", station: str = "Test Counter", **values):
	make_station(station)
	if frappe.db.exists("Station Printer", name):
		doc = frappe.get_doc("Station Printer", name)
	else:
		doc = frappe.new_doc("Station Printer")
		doc.update({"printer_name": name, "system_name": name.replace(" ", "_")})
	doc.update({"station": station, "enabled": 1, **values})
	return doc.save()


def make_rule(**values):
	return frappe.get_doc(
		{
			"doctype": "Auto Print Rule",
			"title": "Test rule",
			"document_type": ORDER,
			"event": "Submitted",
			"print_format": RAW_FORMAT,
			"printer": "Test Label Printer",
			**values,
		}
	).insert()


def make_order(submit: bool = True, **values):
	doc = frappe.get_doc({"doctype": ORDER, "customer": "Ada", "total": 100, "labels": 3, **values}).insert()
	if submit:
		doc.submit()
	return doc


def jobs_for(doc) -> list:
	return [
		frappe.get_doc("Print Relay Job", name)
		for name in frappe.get_all(
			"Print Relay Job", filters={"reference_name": doc.name}, pluck="name", order_by="creation asc"
		)
	]


class Http:
	"""Talks to the site the way an agent does, through the whole web stack."""

	def __init__(self):
		from frappe.app import application
		from werkzeug.test import Client

		self.client = Client(application)

	def post(self, method: str, data: dict | str | None = None, headers: dict | None = None):
		"""Send a dict as JSON and a string as an ordinary web form."""
		frappe.db.commit()  # nosemgrep
		form = isinstance(data, str)
		try:
			return self.client.post(
				method if method.startswith("/") else f"/api/method/{method}",
				data=data if form else json.dumps(data or {}),
				headers={
					"Host": frappe.local.site,
					"X-Frappe-Site-Name": frappe.local.site,
					"Content-Type": "application/x-www-form-urlencoded" if form else "application/json",
					"Accept": "application/json",
					**(headers or {}),
				},
			)
		finally:
			frappe.set_user("Administrator")


def station_headers(station) -> dict:
	secret = station.get_password("api_secret")
	return {
		"Authorization": f"token {station.api_key}:{secret}",
		"Frappe-Authorization-Source": "Print Station",
	}

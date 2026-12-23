"""Setting up the computer next to the printers."""

import base64
import io
import json
import zipfile

import frappe
from frappe import _
from frappe.utils import get_url

README = """PRINT RELAY - {station}

This folder connects the printers of this computer to
{site}

Keep config.json to yourself. It holds the key of this print station.

1. Unpack this zip file into a folder of its own.
2. Install Python 3.8 or newer if it is missing (python.org).
3. Windows only, to print PDF files: get the free SumatraPDF from
   sumatrapdfreader.org. Install it, or put the portable version into this folder.
4. Start the agent in that folder:
      Windows          python agent.py
      Linux and macOS  python3 agent.py
5. Open the Print Station page in {site}
   It shows the station as online within a minute, with the printers it found.

The agent writes what it does to agent.log in the same folder.
"""


@frappe.whitelist(methods=["POST"])
def make_package(station: str) -> dict:
	"""Give the station a new key and return the agent together with that key.

	The key exists in readable form only in this file. Making another package
	replaces the key, which also shuts out an agent on a lost computer."""
	frappe.only_for("System Manager")
	doc = frappe.get_doc("Print Station", station)
	doc.check_permission("write")
	api_key, api_secret = doc.set_new_key()
	doc.save()

	site = get_url()
	# A fixed file of this app.
	path = frappe.get_app_path("print_relay", "public", "agent", "agent.py")
	with open(path, encoding="utf-8") as f:  # nosemgrep
		agent = f.read()
	config = {"site": site, "api_key": api_key, "api_secret": api_secret, "station": doc.name}
	files = {
		"agent.py": agent,
		"config.json": json.dumps(config, indent=1),
		"README.txt": README.format(station=doc.name, site=site).replace("\n", "\r\n"),
	}
	package = io.BytesIO()
	with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as z:
		for name, content in files.items():
			z.writestr(f"print-relay/{name}", content)
	return {
		"filename": f"print-relay-{frappe.scrub(doc.name).replace('_', '-')}.zip",
		"content": base64.b64encode(package.getvalue()).decode(),
	}


@frappe.whitelist()
def get_status(station: str) -> dict:
	"""For the Print Station page, which refreshes itself while you set up a computer."""
	from print_relay.print_relay.doctype.print_relay_job.print_relay_job import is_online

	doc = frappe.get_doc("Print Station", station)
	doc.check_permission("read")
	return {
		"online": is_online(doc.last_contact),
		"last_contact": doc.last_contact,
		"platform": doc.platform,
		"agent_version": doc.agent_version,
		"detected": [name for name in (doc.detected_printers or "").split("\n") if name],
		"printers": frappe.get_all(
			"Station Printer",
			filters={"station": doc.name},
			fields=["name", "system_name", "network_address", "connection", "enabled"],
			order_by="name asc",
		),
		"message": None if doc.enabled else _("This station is turned off"),
	}

"""What the agent on a station may ask for. See public/agent/agent.py.

Agents sign in with the key of their Print Station through Frappe's own
"Frappe-Authorization-Source" mechanism. They run as a user without any role.
"""

import hmac

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime
from frappe.utils.password import get_decrypted_password

from print_relay import bell, jobs, spool
from print_relay.install import STATION_USER

JOBS_PER_PRINTER = 20  # in one answer; the rest follows
HEARTBEAT = 60  # seconds between two polls when nothing happens
SAVE_CONTACT_EVERY = 45  # seconds; less than the heartbeat, so that none is left out
ASK_EVERY = 3  # seconds, for an agent that cannot see its bell
DOORS = tuple(f"/api/method/print_relay.api.agent.{name}" for name in ("poll", "download"))


class JobClosed(frappe.ValidationError):
	http_status_code = 409


def guard() -> None:
	"""Runs after every sign-in. A station key opens the two doors below and no other.

	A user without any role is not harmless by itself: everybody who has signed in
	may upload files, for example. Frappe looks at "cmd" before it looks at the path."""
	if frappe.session.user == STATION_USER and (
		frappe.request.path not in DOORS or frappe.form_dict.get("cmd")
	):
		raise frappe.PermissionError


@frappe.whitelist(methods=["POST"])
def poll(
	instance: str,
	results: list | None = None,
	printers: list | None = None,
	version: str | None = None,
	platform: str | None = None,
) -> dict:
	"""Hand in results and get the list of open jobs.

	The list is repeated until each job has a result, so an answer that gets
	lost on the way does no harm. The agent knows which jobs it has seen.

	"look_every" is how often to look at the bell, and "ask_in" when to ask again even
	if it does not ring. An agent that cannot see the bell asks "every" so many seconds."""
	station = get_station()
	for result in (results or [])[:500]:
		if isinstance(result, dict):
			jobs.apply_result(station.name, instance, result)
	remember_station(station, printers, version, platform)

	settings = frappe.get_cached_doc("Print Relay Settings")
	open_jobs, pause = get_open_jobs(station.name, instance) if settings.enabled else ([], HEARTBEAT)
	look_every = min(max(cint(settings.poll_every), 1), HEARTBEAT)
	return {
		"jobs": open_jobs,
		"bell": bell.look(station.bell),
		"look_every": look_every,
		"ask_in": min(pause, HEARTBEAT),
		"every": max(1, min(pause, max(look_every, ASK_EVERY))),
	}


@frappe.whitelist(methods=["POST"])
def download(job: str, instance: str) -> None:
	"""Send the print file. From here on the job belongs to this agent."""
	station = get_station()
	name, _sep, attempt = job.partition(":")
	row = frappe.db.get_value(
		"Print Relay Job",
		{"name": name, "station": station.name},
		["name", "status", "attempt", "instance"],
		as_dict=True,
		for_update=True,
	)
	mine = row and row.status == "Sent" and row.instance == instance
	if not row or cint(attempt) != row.attempt or not (row.status == "Waiting" or mine):
		frappe.throw(_("This job is no longer open"), JobClosed)
	content = spool.read(row.name)
	if content is None:
		frappe.throw(_("The print file is gone"), JobClosed)
	if not mine:
		frappe.db.set_value(
			"Print Relay Job",
			row.name,
			{"status": "Sent", "instance": instance[:64], "sent_on": now_datetime()},
			update_modified=False,
		)
	frappe.local.response.filename = row.name
	frappe.local.response.filecontent = content
	frappe.local.response.type = "binary"


def get_station() -> dict:
	"""The station whose key signed this request.

	Frappe has checked the key already, but it accepts other ways to sign in too,
	so check here that it really was this station's key and secret."""
	kind, _sep, token = (frappe.get_request_header("Authorization") or "").partition(" ")
	api_key, _sep, api_secret = token.partition(":")
	if (
		kind.lower() == "token"
		and api_key
		and api_secret
		and frappe.get_request_header("Frappe-Authorization-Source") == "Print Station"
	):
		fields = ["name", "bell", "last_contact", "detected_printers", "agent_version", "platform"]
		station = frappe.db.get_value(
			"Print Station", {"api_key": api_key, "enabled": 1}, fields, as_dict=True
		)
		if station:
			secret = get_decrypted_password(
				"Print Station", station.name, "api_secret", raise_exception=False
			)
			if secret and hmac.compare_digest(secret.encode(), api_secret.encode()):
				return station
	frappe.throw(_("This is not the key of a print station"), frappe.PermissionError)


def remember_station(station: dict, printers: list | None, version: str | None, platform: str | None) -> None:
	"""Note that the station is alive, but write to the database at most once a
	minute unless something changed."""
	values = {}
	if printers is not None:
		values["detected_printers"] = "\n".join(str(p)[:140] for p in printers[:200])
	if version is not None:
		values["agent_version"] = version[:20]
	if platform is not None:
		values["platform"] = platform[:100]
	now = now_datetime()
	recent = station.last_contact and get_datetime(station.last_contact) > add_to_date(
		now, seconds=-SAVE_CONTACT_EVERY
	)
	if recent and all((station[k] or "") == v for k, v in values.items()):
		return
	frappe.db.set_value("Print Station", station.name, {**values, "last_contact": now}, update_modified=False)


def get_open_jobs(station: str, instance: str) -> tuple[list[dict], float]:
	"""The jobs that can be printed now, and in how many seconds there may be more.

	Each printer has its own queue, so one that is off does not hold up the others."""
	open_jobs, pause = [], HEARTBEAT
	for printer in frappe.get_all(
		"Station Printer",
		filters={"station": station, "enabled": 1},
		fields=["name", "connection", "network_address", "system_name", "options"],
		order_by="name asc",
	):
		queue, wait = get_queue(printer, instance)
		open_jobs += queue
		pause = min(pause, wait)
	return open_jobs, pause


def get_queue(printer: dict, instance: str) -> tuple[list[dict], float]:
	"""First come, first printed: where the line stops, whatever is behind has to wait."""
	now = now_datetime()
	network = printer.connection == "Network address"
	queue = []
	for job in frappe.get_all(
		"Print Relay Job",
		filters={"printer": printer.name, "status": ["in", ["Preparing", "Waiting", "Sent"]]},
		fields=[
			"name",
			"title",
			"status",
			"attempt",
			"instance",
			"creation",
			"sent_on",
			"next_try",
			"expires_on",
			"copies",
			"kind",
			"sha256",
		],
		order_by="creation asc",
		limit=JOBS_PER_PRINTER,
	):
		if job.status == "Preparing":
			if job.creation > add_to_date(now, seconds=-jobs.STUCK_AFTER):
				return queue, 1  # ready in a moment, and then the bell rings
			continue
		if job.status == "Sent" and job.instance != instance:
			# The agent that took it is gone, for example after a new installation.
			# Give it a minute, in case it is only a second computer with the same key.
			if job.sent_on < add_to_date(now, seconds=-60):
				doc = frappe.get_doc("Print Relay Job", job.name, for_update=True)
				if doc.status == "Sent" and doc.instance == job.instance:
					doc.close("Unclear", _("The agent was set up again while this job was open."))
			continue
		if job.status == "Waiting" and job.next_try and job.next_try > now:
			return queue, (job.next_try - now).total_seconds()  # the printer did not answer
		if job.status == "Waiting" and job.expires_on < now:
			continue
		if not spool.exists(job.name):
			jobs.prepare_again(job.name)  # for example after a site was moved
			continue
		queue.append(
			{
				"id": f"{job.name}:{job.attempt}",
				"title": job.title,
				"kind": job.kind.lower(),
				"printer": printer.network_address if network else printer.system_name,
				"network": int(network),
				"copies": job.copies,
				"options": [o.strip() for o in (printer.options or "").splitlines() if o.strip()],
				"sha256": job.sha256,
			}
		)
	return queue, HEARTBEAT

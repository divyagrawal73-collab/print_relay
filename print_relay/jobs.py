"""The life of a print job.

    Preparing --> Waiting --> Sent --> Printed
                     ^          |
                     +----------+   the printer certainly got nothing: try again

A job can also end as
    Failed     it certainly did not print
    Unclear    it may have printed, so only a person may print it again
    Expired    nobody could print it in time
    Cancelled  somebody stopped it
"""

import hashlib
import time
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.translate import get_user_lang
from frappe.utils import add_to_date, cint, now_datetime, strip_html

from print_relay import bell, spool
from print_relay.render import render

MAX_COPIES = 100
MAX_BYTES = 40 * 1024 * 1024
RETRY_AFTER = (5, 10, 20, 30)  # seconds; the last one repeats until the job expires
NO_ANSWER_AFTER = 10  # minutes
PREPARE_WITHIN = 180  # seconds for one document
TURN = 30  # seconds; then a long batch lets other background jobs go first
STUCK_AFTER = 120  # seconds
CLAIM = "print_relay_claim::"


def create_job(
	reference,
	printer: str,
	*,
	print_format: str | None = None,
	copies: int = 1,
	letter_head: str | None = None,
	no_letterhead: bool | int = 0,
	language: str | None = None,
	rule: str | None = None,
	test: str | None = None,
):
	"""Queue a document for a printer. It is rendered in the background."""
	target = frappe.get_cached_doc("Station Printer", printer)
	settings = frappe.get_cached_doc("Print Relay Settings")
	job = frappe.new_doc("Print Relay Job")
	job.update(
		{
			"title": str(reference.name) if reference else _("Test page"),
			"status": "Preparing",
			"printer": target.name,
			"station": target.station,
			"reference_doctype": reference.doctype if reference else None,
			"reference_name": reference.name if reference else None,
			"print_format": print_format,
			"copies": min(max(cint(copies), 1), MAX_COPIES),
			"letter_head": letter_head,
			"no_letterhead": cint(no_letterhead),
			"language": language,
			"rule": rule,
			"test": test,
			"attempt": 1,
			"expires_on": add_to_date(now_datetime(), minutes=cint(settings.expire_after) or 30),
		}
	)
	job.insert(ignore_permissions=True)
	enqueue_prepare()
	return job


def enqueue_prepare() -> None:
	"""Have a worker prepare what is waiting, as soon as this transaction is saved."""
	frappe.db.after_commit.add(start_preparing)


def start_preparing() -> None:
	"""One background job is enough for many print jobs: if there is one that has not
	begun yet, it will find these as well."""
	try:
		if claim("next", seconds=60):
			start_worker(at_front=True)  # somebody is standing at the printer
	except Exception:
		# The invoice has been saved, and that is what counts. tidy() will try again.
		frappe.logger("print_relay").error("Could not start a background job", exc_info=True)


def start_worker(at_front: bool) -> None:
	timeout = TURN + PREPARE_WITHIN
	frappe.enqueue("print_relay.jobs.prepare_waiting", queue="short", timeout=timeout, at_front=at_front)


def prepare_waiting() -> None:
	"""Background job. Prepares the oldest print job of each printer in turn until none is
	left. So everything comes out in order, and a long batch holds up nobody else's receipt."""
	release("next")  # before looking, so that later print jobs start another one
	end = time.monotonic() + TURN
	broken = set()
	while found := find_oldest(broken):
		for job in found:
			if time.monotonic() > end:
				return start_worker(at_front=False)
			if not claim(job, seconds=TURN + PREPARE_WITHIN):
				continue  # another worker was faster
			try:
				prepare(job)
			except Exception:
				frappe.db.rollback()
				frappe.log_error(f"Print Relay could not prepare {job}")
				broken.add(job)  # tidy() will start it again
			finally:
				# One document must not wait for the next one, nor be lost with it.
				frappe.db.commit()  # nosemgrep
				release(job)


def find_oldest(broken: set[str]) -> list[str]:
	"""One print job for each printer, leaving out those that another worker is at."""
	waiting = {"status": "Preparing", "name": ["not in", list(broken)]}
	oldest = []
	for printer in frappe.get_all("Print Relay Job", filters=waiting, pluck="printer", distinct=True):
		line = frappe.get_all(
			"Print Relay Job",
			filters={"printer": printer, **waiting},
			fields=["creation", "name"],
			order_by="creation asc",
			limit=20,
		)
		oldest += [(job.creation, job.name) for job in line if not is_claimed(job.name)][:1]
	return [name for _creation, name in sorted(oldest)]


def claim(name: str, seconds: int) -> bool:
	"""True for the first to ask. A claim ends by itself, in case a worker dies."""
	# set_value() cannot do "only if nobody has it yet". make_key() keeps the sites apart.
	return bool(frappe.cache.set(frappe.cache.make_key(CLAIM + name), 1, nx=True, ex=seconds))  # nosemgrep


def is_claimed(name: str) -> bool:
	return bool(frappe.cache.exists(CLAIM + name))


def release(name: str) -> None:
	frappe.cache.delete_value(CLAIM + name)


def prepare(job: str) -> None:
	"""Turn the document into what the printer needs, on behalf of whoever printed it."""
	doc = get_job_to_prepare(job)
	if doc:
		with signed_in_as(doc.owner):
			_prepare(doc)


def _prepare(doc) -> None:
	kind = content = problem = None
	# A rule prints on behalf of the manager who wrote it, so the person who
	# happened to save the document does not need the print permission.
	previous = frappe.flags.ignore_print_permissions
	frappe.flags.ignore_print_permissions = bool(doc.rule) or previous
	try:
		kind, content = render(doc)
		if len(content) > MAX_BYTES:
			frappe.throw(_("The print file is larger than {0} MB").format(MAX_BYTES // 1024 // 1024))
	except Exception as e:
		problem = as_message(e)
		expected = isinstance(e, frappe.ValidationError | frappe.PermissionError)
		traceback = None if expected else frappe.get_traceback()
		frappe.clear_messages()
	finally:
		frappe.flags.ignore_print_permissions = previous

	# Like the print dialog, leave no trace in the document. And look at the job
	# afresh, because somebody may have cancelled it in the meantime.
	frappe.db.rollback()
	doc = get_job_to_prepare(doc.name, for_update=True)
	if not doc:
		return
	if problem:
		if traceback:
			doc.log_error(f"Print Relay could not prepare {doc.title}"[:140], traceback)
		doc.close("Failed", problem)
		return
	spool.write(doc.name, content)
	doc.db_set({"status": "Waiting", "kind": kind, "sha256": hashlib.sha256(content).hexdigest()})
	bell.ring(doc.station)


def get_job_to_prepare(job: str, for_update: bool = False):
	status = frappe.db.get_value("Print Relay Job", job, "status", for_update=for_update)
	return frappe.get_doc("Print Relay Job", job) if status == "Preparing" else None


def prepare_again(job: str) -> None:
	frappe.db.set_value("Print Relay Job", job, "status", "Preparing")
	enqueue_prepare()


@contextmanager
def signed_in_as(user: str):
	"""One worker prepares the jobs of many people. What they may print, and in which
	language, must not depend on whose job happened to start it."""
	previous, language = frappe.session.user, frappe.local.lang
	background_job = getattr(frappe.local, "job", None)
	if background_job:
		background_job.lang_resolved = True  # or version 16 changes the language later on
	# The user is always the owner of the job, and gets that person's rights and no more.
	frappe.set_user(user)  # nosemgrep
	frappe.local.lang = get_user_lang(user)
	try:
		yield
	finally:
		frappe.set_user(previous)  # nosemgrep
		frappe.local.lang = language


def as_message(error: Exception) -> str:
	text = strip_html(str(error)).strip()
	return (text or type(error).__name__)[:500]


def apply_result(station: str, instance: str, result: dict) -> None:
	"""Take in what an agent says about one job."""
	name, _sep, attempt = str(result.get("job") or "").partition(":")
	job = frappe.db.get_value(
		"Print Relay Job",
		{"name": name, "station": station},
		["name", "status", "attempt", "instance"],
		as_dict=True,
		for_update=True,
	)
	if (
		not job
		or cint(attempt) != job.attempt
		or job.status not in ("Waiting", "Sent", "Unclear")
		or (job.instance and job.instance != instance)
	):
		return  # old news, or another computer has this job

	doc = frappe.get_doc("Print Relay Job", name)
	message = str(result.get("message") or "")[:500]
	status = result.get("status")
	if status == "done":
		doc.close("Printed")
	elif status == "failed" and result.get("retry") and doc.expires_on > now_datetime():
		doc.try_again(message)
	elif status == "failed":
		doc.close("Failed", message)
	elif status == "unknown":
		doc.close("Unclear", message)


def tidy() -> None:
	"""Every minute: settle the jobs nobody is working on any more."""
	now = now_datetime()

	def names(**filters):
		return frappe.get_all("Print Relay Job", filters=filters, pluck="name", limit=500)

	for name in names(status=["in", ["Preparing", "Waiting"]], expires_on=["<", now]):
		job = frappe.get_doc("Print Relay Job", name, for_update=True)
		if job.status in ("Preparing", "Waiting"):
			job.close("Expired", job.why_expired())

	for name in names(status="Sent", sent_on=["<", add_to_date(now, minutes=-NO_ANSWER_AFTER)]):
		job = frappe.get_doc("Print Relay Job", name, for_update=True)
		if job.status == "Sent":
			job.close(
				"Unclear",
				_("{0} took this job but has not said whether it printed. Check the printer.").format(
					job.station
				),
			)

	# A worker that was restarted forgets what it was doing.
	if names(status="Preparing", creation=["<", add_to_date(now, seconds=-STUCK_AFTER)]):
		start_preparing()

	if now.minute == 0:
		spool.clean(
			older_than_days=cint(frappe.db.get_single_value("Print Relay Settings", "keep_files_for")) + 1
		)

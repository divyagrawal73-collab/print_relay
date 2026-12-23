"""Printing by itself when a document is submitted, created, saved or cancelled."""

import frappe
from frappe import _
from frappe.utils import cint
from frappe.utils.safe_exec import get_safe_globals

from print_relay.jobs import create_job

EVENTS = {
	"Created": "after_insert",
	"Saved": "on_update",
	"Submitted": "on_submit",
	"Changed after submitting": "on_update_after_submit",
	"Cancelled": "on_cancel",
}
CACHE_KEY = "print_relay_rules"
FIELDS = (
	"name",
	"event",
	"condition",
	"only_once",
	"print_format",
	"copies",
	"copies_field",
	"printer",
	"letter_head",
	"no_letterhead",
	"language",
)


def on_event(doc, method: str | None = None) -> None:
	"""Runs on every save of every document, so it has to get out of the way fast."""
	flags = frappe.flags
	if flags.in_install or flags.in_migrate or flags.in_patch or flags.in_uninstall or flags.in_import:
		return
	for rule in get_rules().get(doc.doctype, ()):
		if EVENTS[rule["event"]] == method:
			apply_rule(rule, doc)


def get_rules() -> dict:
	"""The enabled rules by document type."""
	return frappe.cache.get_value(CACHE_KEY, load_rules)


def load_rules() -> dict:
	if not cint(frappe.db.get_single_value("Print Relay Settings", "enabled")):
		return {}
	rules = {}
	for rule in frappe.get_all(
		"Auto Print Rule", filters={"enabled": 1}, fields=["document_type", *FIELDS], order_by="creation asc"
	):
		rules.setdefault(rule.document_type, []).append(dict(rule))
	return rules


def clear_cache() -> None:
	frappe.cache.delete_value(CACHE_KEY)
	# Another request may fill the cache again from before this change is saved.
	frappe.db.after_commit.add(lambda: frappe.cache.delete_value(CACHE_KEY))


def apply_rule(rule: dict, doc) -> None:
	"""Whatever is wrong with a print rule, it must never stop somebody from saving an invoice."""
	messages = len(frappe.local.message_log)
	frappe.db.savepoint("print_relay_rule")
	try:
		create_job_for(rule, doc)
	except Exception as e:
		if frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e):
			raise  # the database has given up on the document as well
		frappe.db.rollback(save_point="print_relay_rule")
		del frappe.local.message_log[messages:]
		frappe.log_error(
			title=f"Print rule {rule['name']} does not work",
			reference_doctype="Auto Print Rule",
			reference_name=rule["name"],
			defer_insert=True,
		)


def create_job_for(rule: dict, doc) -> None:
	if not matches(rule["condition"], doc):
		return
	if not frappe.db.get_value("Station Printer", rule["printer"], "enabled"):
		return
	if rule["only_once"] and frappe.db.exists(
		"Print Relay Job",
		{
			"reference_name": doc.name,
			"reference_doctype": doc.doctype,
			"rule": rule["name"],
			"status": ["!=", "Cancelled"],
		},
	):
		return
	copies = cint(doc.get(rule["copies_field"])) if rule["copies_field"] else cint(rule["copies"])
	if copies < 1:
		return
	create_job(
		doc,
		rule["printer"],
		print_format=rule["print_format"],
		copies=copies,
		letter_head=rule["letter_head"],
		no_letterhead=rule["no_letterhead"],
		language=rule["language"],
		rule=rule["name"],
	)


def matches(condition: str | None, doc) -> bool:
	if not (condition or "").strip():
		return True
	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-codeinjection-eval
	return bool(frappe.safe_eval(condition, None, {"doc": doc, "frappe": get_safe_globals().get("frappe")}))


def check_condition(condition: str | None) -> None:
	if (condition or "").strip():
		try:
			compile(condition.strip(), "<condition>", "eval")
		except SyntaxError as e:
			frappe.throw(_("The condition is not valid: {0}").format(e.msg))

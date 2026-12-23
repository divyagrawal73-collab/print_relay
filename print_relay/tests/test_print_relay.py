import hashlib
import os
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime

from print_relay import bell, jobs, rules, spool
from print_relay.api import printing
from print_relay.tests.utils import (
	CLERK,
	CUSTOMER,
	HTML_FORMAT,
	MANAGER,
	ORDER,
	OUTSIDER,
	RAW_FORMAT,
	Http,
	TestCase,
	jobs_for,
	make_order,
	make_printer,
	make_records,
	make_rule,
	make_station,
	station_headers,
)


class PrintRelayCase(TestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_records()
		frappe.db.commit()  # nosemgrep

	def setUp(self):
		frappe.set_user("Administrator")
		# A worker may be running next to the tests. It must not do their work.
		self.enqueued = self.enterContext(patch("print_relay.jobs.enqueue_prepare"))
		make_printer(system_name="Test_Label_Printer")
		frappe.db.delete("Auto Print Rule")
		frappe.db.delete("Print Relay Job")
		rules.clear_cache()
		settings = frappe.get_doc("Print Relay Settings")
		settings.update(
			{"enabled": 1, "expire_after": 30, "keep_files_for": 0, "poll_every": 2, "notify_user": 1}
		)
		settings.save()
		self.allow_printing(drafts=0, cancelled=0)

	def tearDown(self):
		frappe.set_user("Administrator")

	def allow_printing(self, drafts, cancelled):
		# Saving the document would clear every cache of the site, which takes long.
		for field, value in (("allow_print_for_draft", drafts), ("allow_print_for_cancelled", cancelled)):
			frappe.db.set_single_value("Print Settings", field, value)
		frappe.clear_document_cache("Print Settings", "Print Settings")

	def prepare(self, job):
		"""What the worker does, which begins after the job was saved."""
		frappe.db.commit()  # nosemgrep
		jobs.prepare(job.name)
		job.reload()

	def job(self, printer="Test Label Printer", **values):
		"""A job that is ready to be fetched."""
		job = jobs.create_job(make_order(), printer, print_format=RAW_FORMAT, **values)
		self.prepare(job)
		return job


class TestRules(PrintRelayCase):
	def test_submitting_creates_a_job(self):
		rule = make_rule(copies=2)
		draft = make_order(submit=False)
		self.assertEqual(jobs_for(draft), [])
		draft.submit()
		(job,) = jobs_for(draft)
		self.assertEqual(
			(job.status, job.printer, job.station, job.copies, job.rule),
			("Preparing", "Test Label Printer", "Test Counter", 2, rule.name),
		)

	def test_condition(self):
		make_rule(condition="doc.total > 1000")
		self.assertEqual(jobs_for(make_order(total=1000)), [])
		self.assertEqual(len(jobs_for(make_order(total=1001))), 1)

	def test_a_broken_condition_never_stops_a_submit(self):
		make_rule(condition="doc.no_such_field.x > 1")
		make_rule(title="Second rule")
		order = make_order()
		self.assertEqual(order.docstatus, 1)
		self.assertEqual(len(jobs_for(order)), 1)

	def test_only_once(self):
		make_rule(event="Saved", only_once=1)
		order = make_order(submit=False)
		order.customer = "Grace"
		order.save()
		self.assertEqual(len(jobs_for(order)), 1)

	def test_every_time(self):
		make_rule(event="Saved", only_once=0)
		order = make_order(submit=False)
		order.customer = "Grace"
		order.save()
		self.assertEqual(len(jobs_for(order)), 2)

	def test_other_events(self):
		self.allow_printing(drafts=1, cancelled=1)
		make_rule(event="Created", title="Created")
		make_rule(event="Changed after submitting", title="Changed")
		make_rule(event="Cancelled", title="Cancelled")
		order = make_order()
		self.assertEqual(len(jobs_for(order)), 1)
		order.customer = "Grace"
		order.save()
		self.assertEqual(len(jobs_for(order)), 2)
		order.cancel()
		self.assertEqual(len(jobs_for(order)), 3)

	def test_a_job_that_cannot_be_made_never_stops_a_submit(self):
		rule = make_rule()
		rule.db_set("language", "no-such-language")
		rules.clear_cache()
		frappe.clear_messages()
		frappe.msgprint("Stock updated")
		order = make_order()
		self.assertEqual(frappe.db.get_value(ORDER, order.name, "docstatus"), 1)
		self.assertEqual(jobs_for(order), [])
		self.assertEqual([m["message"] for m in frappe.get_message_log()], ["Stock updated"])

	def test_copies_from_a_field(self):
		make_rule(copies_field="labels")
		self.assertEqual(jobs_for(make_order(labels=7))[0].copies, 7)
		self.assertEqual(jobs_for(make_order(labels=0)), [])
		self.assertEqual(jobs_for(make_order(labels=5000))[0].copies, 100)

	def test_changes_to_a_rule_count_at_once(self):
		rule = make_rule()
		self.assertEqual(len(jobs_for(make_order())), 1)
		rule.enabled = 0
		rule.save()
		self.assertEqual(jobs_for(make_order()), [])
		rule.enabled = 1
		rule.save()
		self.assertEqual(len(jobs_for(make_order())), 1)
		rule.delete()
		self.assertEqual(jobs_for(make_order()), [])

	def test_switching_everything_off(self):
		make_rule()
		frappe.get_doc("Print Relay Settings").update({"enabled": 0}).save()
		self.assertEqual(jobs_for(make_order()), [])

	def test_imports_and_updates_print_nothing(self):
		make_rule()
		for flag in ("in_import", "in_migrate", "in_patch", "in_install"):
			with self.subTest(flag), patch.dict(frappe.flags, {flag: True}):
				self.assertEqual(jobs_for(make_order()), [])

	def test_a_printer_that_is_off_is_skipped(self):
		make_printer(enabled=0)
		make_rule()
		self.assertEqual(jobs_for(make_order()), [])

	def test_mistakes_are_caught_when_saving_a_rule(self):
		make_printer("Test Net", connection="Network address", network_address="192.168.1.50")
		for values in (
			{"condition": "doc.total >"},
			{"copies_field": "customer"},
			{"copies_field": "nothing"},
			{"copies": 0},
			{"copies": 101},
			{"document_type": "Print Settings", "print_format": None},
			{"document_type": "ToDo", "print_format": None},
			{"document_type": "ToDo", "event": "Created"},  # the format belongs to another type
			{"printer": "Test Net", "print_format": HTML_FORMAT},
			{"event": "Created"},  # drafts may not be printed
			{"event": "Cancelled"},
		):
			with self.subTest(values), self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				make_rule(**values)


class TestJobs(PrintRelayCase):
	def test_raw_job(self):
		job = self.job()
		self.assertEqual((job.status, job.kind), ("Waiting", "Raw"))
		self.assertEqual(spool.read(job.name), b"^XA^FDAda^FS^XZ")
		self.assertEqual(job.sha256, hashlib.sha256(b"^XA^FDAda^FS^XZ").hexdigest())

	def test_text_encoding(self):
		make_printer(encoding="CP858")
		self.addCleanup(make_printer, encoding="UTF-8")
		order = make_order(customer="Café € 你")
		job = jobs.create_job(order, "Test Label Printer", print_format=RAW_FORMAT)
		self.prepare(job)
		self.assertEqual(spool.read(job.name), b"^XA^FDCaf\x82 \xd5 ?^FS^XZ")

	def test_nothing_is_escaped(self):
		order = make_order(customer="A & B \"C\" 'D'")
		job = jobs.create_job(order, "Test Label Printer", print_format=RAW_FORMAT)
		self.prepare(job)
		self.assertEqual(spool.read(job.name), b"^XA^FDA & B \"C\" 'D'^FS^XZ")

	def test_a_raw_format_that_is_no_longer_a_custom_format(self):
		"""Frappe renders the Standard page for it, which must not go to a label printer as text."""
		frappe.db.set_value("Print Format", RAW_FORMAT, "custom_format", 0)
		frappe.clear_document_cache("Print Format", RAW_FORMAT)
		self.addCleanup(frappe.clear_document_cache, "Print Format", RAW_FORMAT)
		self.addCleanup(frappe.db.set_value, "Print Format", RAW_FORMAT, "custom_format", 1)
		with patch("print_relay.render.render_pdf", return_value=b"%PDF-"):
			job = self.job()
		self.assertEqual(job.kind, "PDF")

	def test_a_document_that_cannot_be_rendered(self):
		order = make_order()
		job = jobs.create_job(order, "Test Label Printer", print_format=RAW_FORMAT)
		with patch("print_relay.jobs.render", side_effect=ZeroDivisionError("division by zero")):
			self.prepare(job)
		self.assertEqual((job.status, job.message), ("Failed", "division by zero"))
		self.assertIn(
			"ZeroDivisionError",
			frappe.db.get_value("Error Log", {"reference_name": job.name}, "error") or "",
		)

	def test_cancelled_while_it_was_being_prepared(self):
		job = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)

		def render_slowly(doc):
			printing.cancel(doc.name)
			frappe.db.commit()  # nosemgrep
			return "Raw", b"too late"

		with patch("print_relay.jobs.render", side_effect=render_slowly):
			self.prepare(job)
		self.assertEqual(job.status, "Cancelled")
		self.assertFalse(spool.exists(job.name))

	def test_a_job_that_was_deleted_before_it_was_prepared(self):
		jobs.prepare("nosuchjob")

	def states(self, *some_jobs):
		for job in some_jobs:
			job.reload()
		return [job.status for job in some_jobs]

	def test_one_worker_prepares_everything_in_order(self):
		make_printer("Test Other")
		first, second, third = (
			jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT) for _i in range(3)
		)
		other = jobs.create_job(make_order(), "Test Other", print_format=RAW_FORMAT)
		frappe.db.commit()  # nosemgrep
		done = []

		def prepare(job):
			done.append(job)
			if job == second.name:
				raise RuntimeError("Disk full")
			real_prepare(job)

		real_prepare = jobs.prepare
		with patch("print_relay.jobs.prepare", side_effect=prepare):
			jobs.prepare_waiting()
			# Each printer in turn, and one that goes wrong is left for later.
			self.assertEqual(done, [j.name for j in (first, other, second, third)])
			self.assertEqual(
				self.states(first, second, third, other), ["Waiting", "Preparing", "Waiting", "Waiting"]
			)
			self.assertTrue(
				frappe.db.exists("Error Log", {"method": ["like", f"%could not prepare {second.name}"]})
			)
		jobs.prepare_waiting()
		self.assertEqual(self.states(second), ["Waiting"])
		self.assertFalse(jobs.is_claimed(second.name))

	def test_two_workers_never_prepare_the_same_job(self):
		first, second = (
			jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT) for _i in range(2)
		)
		frappe.db.commit()  # nosemgrep
		self.assertTrue(jobs.claim(first.name, 60))
		self.addCleanup(jobs.release, first.name)
		self.assertTrue(jobs.is_claimed(first.name))
		self.assertFalse(jobs.claim(first.name, 60))
		jobs.prepare_waiting()  # comes to an end although one is left
		self.assertEqual(self.states(first, second), ["Preparing", "Waiting"])
		jobs.release(first.name)
		jobs.prepare_waiting()
		self.assertEqual(self.states(first), ["Waiting"])

	def test_a_long_batch_lets_others_go_first(self):
		job = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)
		frappe.db.commit()  # nosemgrep
		with patch("print_relay.jobs.TURN", -1), patch("frappe.enqueue") as enqueue:
			jobs.prepare_waiting()
		self.assertEqual(self.states(job), ["Preparing"])
		self.assertEqual(
			(enqueue.call_args.args, enqueue.call_args.kwargs["at_front"]),
			(("print_relay.jobs.prepare_waiting",), False),
		)
		self.assertFalse(jobs.is_claimed("next"))

	def test_one_background_job_is_enough(self):
		jobs.release("next")
		self.addCleanup(jobs.release, "next")
		with patch("frappe.enqueue") as enqueue:
			jobs.start_preparing()
			jobs.start_preparing()
			self.assertEqual(enqueue.call_count, 1)
			jobs.prepare_waiting()  # it has begun, so whatever comes now needs another one
			jobs.start_preparing()
			self.assertEqual(enqueue.call_count, 2)

	def test_saving_goes_on_without_a_queue(self):
		jobs.release("next")
		self.addCleanup(jobs.release, "next")
		with patch("frappe.enqueue", side_effect=ConnectionError("Redis is gone")):
			jobs.start_preparing()

	def test_jobs_a_worker_has_forgotten_are_started_again(self):
		job = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)
		with patch("print_relay.jobs.start_preparing") as start:
			jobs.tidy()
			self.assertFalse(start.called)
			job.db_set("creation", add_to_date(now_datetime(), minutes=-3), update_modified=False)
			jobs.tidy()
			self.assertEqual(start.call_count, 1)

	def test_drafts_follow_print_settings(self):
		order = make_order(submit=False)
		job = jobs.create_job(order, "Test Label Printer", print_format=RAW_FORMAT)
		self.prepare(job)
		self.assertEqual(job.status, "Failed")
		self.assertIn("draft", job.message)

	def test_a_rule_prints_for_people_without_print_permission(self):
		make_rule()
		(job,) = jobs_for(make_order())
		job.db_set("owner", OUTSIDER)
		self.prepare(job)
		self.assertEqual(job.status, "Waiting")
		self.assertFalse(frappe.flags.ignore_print_permissions)

	def test_what_counts_is_who_printed(self):
		"""And not whose print job happened to start the worker."""
		for owner, somebody_else, status in (
			(OUTSIDER, "Administrator", "Failed"),
			("Administrator", OUTSIDER, "Waiting"),
		):
			job = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)
			job.db_set("owner", owner)
			frappe.set_user(somebody_else)
			self.prepare(job)
			self.assertEqual((job.status, frappe.session.user), (status, somebody_else))
			frappe.set_user("Administrator")

	def test_in_the_language_of_who_printed(self):
		job = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)
		job.db_set("owner", CLERK)
		frappe.db.set_value("User", CLERK, "language", "de")
		self.addCleanup(frappe.db.set_value, "User", CLERK, "language", None)
		frappe.clear_document_cache("User", CLERK)
		seen = []

		def render(doc):
			seen.append((frappe.session.user, frappe.local.lang))
			return "Raw", b"x"

		before = frappe.local.lang
		with patch("print_relay.jobs.render", side_effect=render):
			self.prepare(job)
		self.assertEqual(seen, [(CLERK, "de")])
		self.assertEqual((frappe.session.user, frappe.local.lang), ("Administrator", before))

	def report(self, job, status, instance="agent-1", station="Test Counter", attempt=None, **extra):
		jobs.apply_result(
			station, instance, {"job": f"{job.name}:{attempt or job.attempt}", "status": status, **extra}
		)
		job.reload()

	def sent(self, **values):
		job = self.job(**values)
		job.db_set({"status": "Sent", "instance": "agent-1", "sent_on": now_datetime()})
		return job

	def test_printed(self):
		job = self.sent()
		self.report(job, "done")
		self.assertEqual(job.status, "Printed")
		self.assertTrue(job.finished_on)
		self.assertFalse(spool.exists(job.name))

	def test_files_can_be_kept(self):
		frappe.get_doc("Print Relay Settings").update({"keep_files_for": 2}).save()
		job = self.sent()
		self.report(job, "done")
		self.assertTrue(spool.exists(job.name))
		job.delete()
		self.assertFalse(spool.exists(job.name))

	def test_a_printer_that_is_off_is_tried_again(self):
		job = self.sent()
		self.report(job, "failed", retry=True, message="did not answer")
		self.assertEqual((job.status, job.attempt, job.instance), ("Waiting", 2, None))
		self.assertGreater(job.next_try, now_datetime())
		self.assertTrue(spool.exists(job.name))
		# The answer to the first attempt arrives once more: it is old news now.
		self.report(job, "done", attempt=1)
		self.assertEqual(job.status, "Waiting")

	def test_no_more_tries_after_it_expired(self):
		job = self.sent()
		job.db_set("expires_on", add_to_date(now_datetime(), minutes=-1))
		self.report(job, "failed", retry=True, message="did not answer")
		self.assertEqual((job.status, job.message), ("Failed", "did not answer"))

	def test_final_failure_and_unclear(self):
		job = self.sent()
		self.report(job, "failed", message="no such printer")
		self.assertEqual((job.status, job.message), ("Failed", "no such printer"))
		job = self.sent()
		self.report(job, "unknown", message="cable")
		self.assertEqual(job.status, "Unclear")

	def test_results_from_others_do_not_count(self):
		job = self.sent()
		make_station("Test Warehouse")
		self.report(job, "done", station="Test Warehouse")
		self.assertEqual(job.status, "Sent")
		self.report(job, "done", instance="agent-2")
		self.assertEqual(job.status, "Sent")
		for nonsense in ({}, {"job": None}, {"job": ":"}, {"job": job.name}, {"job": f"{job.name}:x"}):
			jobs.apply_result("Test Counter", "agent-1", {"status": "done", **nonsense})
		job.reload()
		self.assertEqual(job.status, "Sent")
		self.report(job, "burnt")
		self.assertEqual(job.status, "Sent")

	def test_tidy(self):
		waiting, sent = self.job(), self.sent()
		jobs.tidy()
		waiting.reload(), sent.reload()
		self.assertEqual((waiting.status, sent.status), ("Waiting", "Sent"))

		frappe.db.set_value("Print Station", "Test Counter", "last_contact", None)
		waiting.db_set("expires_on", add_to_date(now_datetime(), minutes=-1))
		sent.db_set("sent_on", add_to_date(now_datetime(), minutes=-11))
		jobs.tidy()
		waiting.reload(), sent.reload()
		self.assertEqual(waiting.status, "Expired")
		self.assertIn("not connected", waiting.message)
		self.assertEqual(sent.status, "Unclear")
		# The computer comes back and knows better.
		self.report(sent, "done")
		self.assertEqual(sent.status, "Printed")

	def bells(self, owner, times=1, **values) -> dict:
		"""Who hears about failed jobs of this person."""
		frappe.cache.delete_keys("print_relay_told")
		frappe.db.delete("Notification Log")
		for _i in range(times):
			job = self.sent()
			job.db_set({"owner": owner, **values})
			self.report(job, "failed", message="no such printer")
		people = frappe.get_all("Notification Log", pluck="for_user")
		return {user: people.count(user) for user in people}

	def test_the_owner_is_told_once(self):
		self.assertEqual(self.bells(CLERK, times=3), {CLERK: 1})
		self.assertEqual(self.bells("Administrator"), {"Administrator": 1})

	def test_customers_are_not_told_about_printers(self):
		rule = make_rule()
		rule.db_set("owner", CLERK)
		for customer in (CUSTOMER, "Guest"):
			with self.subTest(customer):
				self.assertEqual(self.bells(customer), {})
				self.assertEqual(self.bells(customer, rule=rule.name), {CLERK: 1})

	def test_what_has_been_printed_can_be_deleted(self):
		make_rule()
		order = make_order()
		self.assertEqual(len(jobs_for(order)), 1)
		order.cancel()
		order.delete()
		self.assertFalse(frappe.db.exists(ORDER, order.name))

	def test_jobs_move_along_with_their_printer(self):
		make_printer("Test Moving")
		job, sent = self.job("Test Moving"), self.job("Test Moving")
		sent.db_set("status", "Sent")
		make_station("Test Warehouse")
		make_printer("Test Moving", station="Test Warehouse")
		job.reload(), sent.reload()
		self.assertEqual((job.station, sent.station), ("Test Warehouse", "Test Counter"))

	def test_old_jobs_are_cleared(self):
		old, still_open = self.sent(), self.sent()
		self.report(old, "done")
		for job in (old, still_open):
			job.db_set("creation", add_to_date(now_datetime(), days=-40), update_modified=False)
		type(old).clear_old_logs(30)
		self.assertFalse(frappe.db.exists("Print Relay Job", old.name))
		self.assertTrue(frappe.db.exists("Print Relay Job", still_open.name))

	def test_spool_names_cannot_leave_the_folder(self):
		for name in ("../x", "a/b", "", ".", "x y"):
			with self.subTest(name), self.assertRaises(ValueError):
				spool.read(name)


class TestDesk(PrintRelayCase):
	def test_print_one_and_many(self):
		orders = [make_order() for _i in range(3)]
		frappe.set_user(CLERK)
		one = printing.print_documents(ORDER, orders[0].name, "Test Label Printer", RAW_FORMAT)
		many = printing.print_documents(
			ORDER, frappe.as_json([o.name for o in orders]), "Test Label Printer", RAW_FORMAT, copies=2
		)
		self.assertEqual((len(one), len(many)), (1, 3))
		self.assertEqual(frappe.db.get_value("Print Relay Job", many[0], "copies"), 2)

	def test_permissions(self):
		order = make_order()
		# Version 15 skips every role check while this flag is set.
		self.addCleanup(frappe.local.flags.update, {"in_test": frappe.local.flags.in_test})
		frappe.local.flags.in_test = False
		frappe.set_user(OUTSIDER)
		with self.assertRaises(frappe.PermissionError):
			printing.print_documents(ORDER, order.name, "Test Label Printer", RAW_FORMAT)
		with self.assertRaises(frappe.PermissionError):
			printing.send_test_page("Test Label Printer", "Label")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			printing.get_printers()

	def test_people_see_which_printers_are_connected(self):
		def online():
			frappe.set_user(CLERK)
			try:
				return next(p["online"] for p in printing.get_printers() if p["name"] == "Test Label Printer")
			finally:
				frappe.set_user("Administrator")

		for ago, expected in ((0, True), (3600, False)):
			seen = add_to_date(now_datetime(), seconds=-ago)
			frappe.db.set_value("Print Station", "Test Counter", "last_contact", seen)
			self.assertEqual(online(), expected)

	def test_people_see_only_their_own_jobs(self):
		job = self.job()
		frappe.set_user(CLERK)
		with self.assertRaises(frappe.PermissionError):
			printing.cancel(job.name)
		with self.assertRaises(frappe.PermissionError):
			printing.print_again(job.name)
		(own,) = printing.print_documents(ORDER, job.reference_name, "Test Label Printer", RAW_FORMAT)
		self.assertEqual(frappe.get_list("Print Relay Job", pluck="name"), [own])
		printing.cancel(own)
		again = printing.print_again(own)
		self.assertNotEqual(again, own)

	def test_all_or_nothing(self):
		good, draft = make_order(), make_order(submit=False)
		with self.assertRaises(frappe.PermissionError):
			printing.print_documents(ORDER, [good.name, draft.name], "Test Label Printer", RAW_FORMAT)
		self.assertEqual(jobs_for(good), [])

	def test_limits(self):
		for names in ([], ["x"] * 201):
			with self.subTest(len(names)), self.assertRaises(frappe.ValidationError):
				printing.print_documents(ORDER, names, "Test Label Printer", RAW_FORMAT)

	def test_network_printer_needs_a_raw_format(self):
		make_printer("Test Net", connection="Network address", network_address="192.168.1.50")
		order = make_order()
		with self.assertRaises(frappe.ValidationError):
			printing.print_documents(ORDER, order.name, "Test Net", HTML_FORMAT)
		with self.assertRaises(frappe.ValidationError):
			printing.send_test_page("Test Net", "PDF")
		printing.print_documents(ORDER, order.name, "Test Net", RAW_FORMAT)

	def test_a_job_at_the_printer_cannot_be_cancelled(self):
		job = self.job()
		job.db_set("status", "Sent")
		with self.assertRaises(frappe.ValidationError):
			printing.cancel(job.name)
		with self.assertRaises(frappe.ValidationError):
			printing.print_again(job.name)

	def test_test_pages(self):
		for kind, start in (("PDF", b"%PDF-1.4"), ("Receipt", b"\x1b@"), ("Label", b"^XA")):
			with self.subTest(kind):
				job = frappe.get_doc("Print Relay Job", printing.send_test_page("Test Label Printer", kind))
				self.prepare(job)
				self.assertTrue(spool.read(job.name).startswith(start))

	def test_printer_settings_are_checked(self):
		for values in (
			{"connection": "Network address", "network_address": "192.168.1.50:22"},
			{"connection": "Network address", "network_address": "http://192.168.1.50"},
			{"connection": "Network address", "network_address": ""},
			{"system_name": ""},
			{"options": "fit\n-print-to"},
			{"paper": "Receipt roll", "paper_width": 0},
			{"paper": "Receipt roll", "paper_width": 80, "margin": 40},
			{"paper": "Custom size", "paper_width": 100, "paper_height": 0},
		):
			with self.subTest(values), self.assertRaises(frappe.ValidationError):
				make_printer("Test Wrong", **values)


class TestAgentApi(PrintRelayCase):
	"""Through the real web stack, because that is where sign-in happens."""

	POLL = "print_relay.api.agent.poll"
	DOWNLOAD = "print_relay.api.agent.download"

	def setUp(self):
		super().setUp()
		self.http = Http()
		self.station = make_station()
		self.headers = station_headers(self.station)

	def poll(self, headers=None, instance="agent-1", **data):
		return self.http.post(self.POLL, {"instance": instance, **data}, headers or self.headers)

	def test_the_whole_way(self):
		job = self.job()
		answer = self.poll(printers=["Test_Label_Printer"], version="1.0.0", platform="Linux 7")
		self.assertEqual(answer.status_code, 200)
		(listed,) = answer.json["message"]["jobs"]
		self.assertEqual(listed["id"], f"{job.name}:1")
		self.assertEqual(listed["printer"], "Test_Label_Printer")

		file = self.http.post(self.DOWNLOAD, {"job": listed["id"], "instance": "agent-1"}, self.headers)
		self.assertEqual((file.status_code, file.data), (200, b"^XA^FDAda^FS^XZ"))
		# Listed until the result is in, and the same agent may fetch it again.
		self.assertEqual(len(self.poll().json["message"]["jobs"]), 1)
		file = self.http.post(self.DOWNLOAD, {"job": listed["id"], "instance": "agent-1"}, self.headers)
		self.assertEqual(file.status_code, 200)

		answer = self.poll(results=[{"job": listed["id"], "status": "done"}])
		self.assertEqual(answer.json["message"]["jobs"], [])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Print Relay Job", job.name, "status"), "Printed")
		station = frappe.db.get_value(
			"Print Station", "Test Counter", ["agent_version", "platform", "last_contact"], as_dict=True
		)
		self.assertEqual((station.agent_version, station.platform), ("1.0.0", "Linux 7"))
		self.assertTrue(station.last_contact)

	def test_a_second_computer_with_the_same_key_gets_nothing(self):
		job = self.job()
		body = {"job": f"{job.name}:1", "instance": "agent-1"}
		self.assertEqual(self.http.post(self.DOWNLOAD, body, self.headers).status_code, 200)
		body["instance"] = "agent-2"
		self.assertEqual(self.http.post(self.DOWNLOAD, body, self.headers).status_code, 409)
		self.assertEqual(self.poll(instance="agent-2").json["message"]["jobs"], [])

	def test_another_station_cannot_see_or_fetch_the_job(self):
		job = self.job()
		other = station_headers(make_station("Test Warehouse"))
		self.assertEqual(self.poll(other).json["message"]["jobs"], [])
		answer = self.http.post(self.DOWNLOAD, {"job": f"{job.name}:1", "instance": "x"}, other)
		self.assertEqual(answer.status_code, 409)

	def test_only_a_station_key_opens_the_door(self):
		manager = frappe.get_doc("User", MANAGER)
		user_key, user_secret = frappe.generate_hash(length=15), frappe.generate_hash(length=15)
		manager.api_key, manager.api_secret = user_key, user_secret
		manager.save()
		token = self.headers["Authorization"]
		source = {"Frappe-Authorization-Source": "Print Station"}
		for name, headers in {
			"nothing": {"Accept": "application/json"},
			"wrong secret": {"Authorization": token[:-1] + "!", **source},
			"wrong key": {"Authorization": "token x:y", **source},
			"no source": {"Authorization": token},
			"a user's key": {"Authorization": f"token {user_key}:{user_secret}"},
			"a user's key with the source": {"Authorization": f"token {user_key}:{user_secret}", **source},
			"only the key, as bearer": {"Authorization": f"Bearer {self.station.api_key}:x", **source},
			"another record type": {"Authorization": token, "Frappe-Authorization-Source": "User"},
		}.items():
			with self.subTest(name):
				self.assertIn(self.poll(headers).status_code, (401, 403))

	def test_a_station_that_is_turned_off(self):
		self.station.db_set("enabled", 0)
		self.addCleanup(self.station.db_set, "enabled", 1)
		self.assertIn(self.poll().status_code, (401, 403))

	def listed(self, **data):
		return [j["id"].partition(":")[0] for j in self.poll(**data).json["message"]["jobs"]]

	def test_a_printer_that_is_off_holds_up_only_itself(self):
		make_printer("Test Off")
		make_printer("Test On")
		first, second = self.job("Test Off"), self.job("Test Off")
		other = self.job("Test On")
		self.assertEqual(self.listed(), [first.name, second.name, other.name])

		first.db_set("next_try", add_to_date(now_datetime(), minutes=1))
		self.assertEqual(self.listed(), [other.name])
		first.db_set("next_try", add_to_date(now_datetime(), seconds=-1))
		self.assertEqual(self.listed(), [first.name, second.name, other.name])

		with patch("print_relay.api.agent.JOBS_PER_PRINTER", 1):
			self.assertEqual(self.listed(), [first.name, other.name])

	def test_a_printer_that_was_deleted_or_turned_off(self):
		make_printer("Test Gone")
		make_printer("Test On")
		self.job("Test Gone"), self.job("Test Label Printer")
		here = self.job("Test On")
		frappe.delete_doc("Station Printer", "Test Gone")
		make_printer(enabled=0)
		self.assertEqual(self.listed(), [here.name])

	def test_a_job_that_is_almost_ready_keeps_its_place(self):
		first = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)
		second = self.job()
		self.assertEqual(self.listed(), [])
		first.db_set("creation", add_to_date(now_datetime(), minutes=-3), update_modified=False)
		self.assertEqual(self.listed(), [second.name])  # but it cannot stop the line forever
		self.prepare(first)
		self.assertEqual(self.listed(), [first.name, second.name])

	def test_when_to_ask_again(self):
		def pauses():
			answer = self.poll().json["message"]
			return round(answer["ask_in"]), round(answer["every"]), answer["look_every"]

		self.assertEqual(pauses(), (60, 3, 2))
		waiting = self.job()
		waiting.db_set("next_try", add_to_date(now_datetime(), seconds=20))
		self.assertEqual(pauses(), (20, 3, 2))
		make_printer("Test Other")
		jobs.create_job(make_order(), "Test Other", print_format=RAW_FORMAT)
		self.assertEqual(pauses(), (1, 1, 2))
		frappe.db.set_single_value("Print Relay Settings", "poll_every", 10)
		frappe.clear_document_cache("Print Relay Settings", "Print Relay Settings")
		self.assertEqual(pauses(), (1, 1, 10))
		frappe.db.delete("Print Relay Job")
		self.assertEqual(pauses(), (60, 10, 10))

	def test_the_bell(self):
		def look():
			told = self.poll().json["message"]["bell"]
			file = frappe.get_site_path("public", told["path"].lstrip("/"))
			with open(file) as f:
				self.assertEqual(int(f.read()), told["number"])
			return told, file

		first, file = look()
		self.assertRegex(first["path"], r"^/files/print-relay-[0-9a-z]{32}\.txt$")
		self.assertEqual(os.stat(file).st_mode & 0o777, 0o644)
		self.assertEqual(look()[0], first)

		job = jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT)
		self.assertEqual(look()[0], first)
		self.prepare(job)
		self.assertEqual(int(frappe.read_file(file)), first["number"], "it rang before the job was saved")
		second = look()[0]
		self.assertGreater(second["number"], first["number"])

		make_printer(enabled=0)
		third = look()[0]
		self.assertGreater(third["number"], second["number"])
		frappe.get_doc("Print Relay Settings").save()
		self.assertGreater(look()[0]["number"], third["number"])

		os.unlink(file)
		self.assertEqual(look()[0]["path"], first["path"])

		station = make_station()
		station.set_new_key()
		station.save()
		self.headers = station_headers(station)
		self.assertNotEqual(look()[0]["path"], first["path"])
		self.assertFalse(os.path.exists(file))

	def test_a_station_without_a_bell(self):
		self.job()
		self.addCleanup(self.station.db_set, "bell", self.station.bell)
		self.station.db_set("bell", None)
		answer = self.poll().json["message"]
		self.assertEqual((answer["bell"], len(answer["jobs"])), (None, 1))
		self.prepare(jobs.create_job(make_order(), "Test Label Printer", print_format=RAW_FORMAT))
		self.assertEqual(len(self.listed()), 2)

	def test_the_bell_goes_with_its_station(self):
		station = make_station("Test Short Lived")
		path = frappe.get_site_path("public", bell.look(station.bell)["path"].lstrip("/"))
		self.assertTrue(os.path.exists(path))
		station.delete()
		self.assertFalse(os.path.exists(path))

	def test_an_agent_that_leaves_something_out(self):
		self.poll(printers=["A", "B"], version="1.0.0", platform="Linux 7")
		self.poll()
		station = frappe.db.get_value(
			"Print Station", "Test Counter", ["detected_printers", "agent_version", "platform"]
		)
		self.assertEqual(station, ("A\nB", "1.0.0", "Linux 7"))

	def test_the_last_agent_was_replaced(self):
		job = self.job()
		job.db_set({"status": "Sent", "instance": "agent-0", "sent_on": now_datetime()})
		self.assertEqual(self.listed(), [])
		job.reload()
		self.assertEqual(job.status, "Sent")
		job.db_set("sent_on", add_to_date(now_datetime(), seconds=-61))
		self.assertEqual(self.listed(), [])
		frappe.db.rollback()
		job.reload()
		self.assertEqual(job.status, "Unclear")

	def test_no_detour_around_the_guard(self):
		"""Frappe looks at "cmd" before it looks at the path."""
		door = f"/api/method/{self.POLL}"
		file = {"file_name": "x.txt", "content": "x"}
		for path, data in (
			(f"{door}?cmd=frappe.client.get_list&doctype=User", ""),
			(door, "cmd=frappe.client.get_list&doctype=User"),
			(door, {"cmd": "frappe.client.get_list", "doctype": "User"}),
			("/", {"cmd": "frappe.client.get_list", "doctype": "User"}),
			("/api/method/frappe.handler.upload_file", file),
			("/api/resource/File", file),
			("/api/v2/document/File", file),
			("/api/resource/Contact", {"first_name": "x"}),
			(f"/api/v2/method/{self.POLL}", {"instance": "agent-1"}),
			("/app", {}),
			("/private/files/x", {}),
		):
			with self.subTest(path, data=data):
				self.assertIn(self.http.post(path, data, self.headers).status_code, (401, 403))

	def test_a_station_key_opens_no_other_door(self):
		order = make_order()
		for method, data in (
			("frappe.client.get_list", {"doctype": "User"}),
			("frappe.client.get", {"doctype": ORDER, "name": order.name}),
			("frappe.client.get", {"doctype": "Print Station", "name": "Test Counter"}),
			("frappe.client.get_list", {"doctype": "Print Relay Job"}),
			("print_relay.api.printing.get_printers", {}),
			("print_relay.api.station.make_package", {"station": "Test Counter"}),
			(
				"print_relay.api.printing.print_documents",
				{"doctype": ORDER, "names": order.name, "printer": "Test Label Printer"},
			),
		):
			with self.subTest(method, data=data):
				self.assertIn(self.http.post(method, data, self.headers).status_code, (401, 403))

	def test_pause(self):
		self.job()
		frappe.get_doc("Print Relay Settings").update({"enabled": 0}).save()
		self.assertEqual(self.poll().json["message"]["jobs"], [])

	def test_a_lost_file_is_made_again(self):
		job = self.job()
		spool.delete(job.name)
		self.assertEqual(self.poll().json["message"]["jobs"], [])
		frappe.db.rollback()
		self.assertEqual(frappe.db.get_value("Print Relay Job", job.name, "status"), "Preparing")

	def test_strange_input_does_no_harm(self):
		for data in (
			{"results": [None, 5, "x", {}, {"job": 1}]},
			{"printers": [None, {"a": 1}, "x" * 5000]},
			{"version": "v" * 5000, "platform": "p" * 5000},
		):
			with self.subTest(str(data)[:40]):
				self.assertEqual(self.poll(**data).status_code, 200)
		self.assertIn(self.http.post(self.POLL, {}, self.headers).status_code, (400, 417, 500))

	def test_new_package_replaces_the_key(self):
		import base64
		import io
		import json
		import zipfile

		from print_relay.api.station import make_package

		package = make_package("Test Counter")
		self.assertEqual(package["filename"], "print-relay-test-counter.zip")
		with zipfile.ZipFile(io.BytesIO(base64.b64decode(package["content"]))) as z:
			self.assertEqual(
				sorted(z.namelist()),
				["print-relay/README.txt", "print-relay/agent.py", "print-relay/config.json"],
			)
			config = json.loads(z.read("print-relay/config.json"))
		self.assertIn(self.poll().status_code, (401, 403))
		new = {
			"Authorization": f"token {config['api_key']}:{config['api_secret']}",
			"Frappe-Authorization-Source": "Print Station",
		}
		self.assertEqual(self.poll(new).status_code, 200)

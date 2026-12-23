"""Tests for the station agent. They need nothing but Python:

python3 -m unittest discover -s tests/agent
"""

import contextlib
import hashlib
import http.server
import importlib.util
import json
import logging
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT = os.path.join(ROOT, "print_relay", "public", "agent", "agent.py")
spec = importlib.util.spec_from_file_location("agent", AGENT)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

logging.disable(logging.CRITICAL)
agent.FETCH_PAUSES = (0.05, 0.05)
agent.SHORTEST_PAUSE = 0.02
WINDOWS = os.name == "nt"


class FakeSite:
	"""Behaves like the server side: it lists a job until it gets a result."""

	def __init__(self):
		self.jobs = {}
		self.files = {}
		self.results = []
		self.polls = []
		self.auth = []
		self.downloads = []
		self.fail = {}  # method -> list of what to do on the next calls
		self.before = {}  # method -> function called before answering
		self.bell = None  # the number on the bell, if the site has one
		self.shown = None  # what the web server hands out, if it is something else
		self.looks = 0
		self.pauses = {"look_every": 0.02, "ask_in": 60, "every": 0.02}
		site = self

		class Handler(http.server.BaseHTTPRequestHandler):
			def log_message(self, *args):
				pass

			def do_GET(self):
				site.auth.append(("GET", self.headers.get("Authorization")))
				if self.path != "/files/print-relay-abc.txt" or site.bell is None:
					self.send_response(200)
					self.end_headers()
					return
				site.looks += 1
				action = (site.fail.get("bell") or [None]).pop(0)
				if action == "drop":
					self.connection.shutdown(socket.SHUT_RDWR)
					return
				shown = str(site.bell if site.shown is None else site.shown).encode()
				self.send_response(action or 200)
				self.send_header("Content-Length", str(len(shown)))
				self.end_headers()
				self.wfile.write(shown)

			def do_POST(self):
				method = self.path.rsplit(".", 1)[-1]
				data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
				site.auth.append((self.path, self.headers.get("Authorization")))
				if method in site.before:
					site.before[method](data)
				body = getattr(site, method)(data)
				action = (site.fail.get(method) or [None]).pop(0)
				if action == "drop":  # the site did its part but the answer is lost
					self.connection.shutdown(socket.SHUT_RDWR)
					return
				if action == "damage":
					body = body[:-1] + b"?"
				status = action if isinstance(action, int) else 200
				self.send_response(status)
				if 300 <= status < 400:
					self.send_header("Location", site.redirect_to)
				self.send_header("Content-Length", str(len(body)))
				self.end_headers()
				with contextlib.suppress(OSError):
					self.wfile.write(body)

		self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
		self.server.daemon_threads = True
		self.url = f"http://127.0.0.1:{self.server.server_port}"
		threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

	def close(self):
		self.server.shutdown()
		self.server.server_close()

	def add(self, job_id, data=b"%PDF-1.4 test", **job):
		self.files[job_id] = data
		self.jobs[job_id] = {
			"id": job_id,
			"kind": "pdf",
			"printer": "Office",
			"copies": 1,
			"sha256": hashlib.sha256(data).hexdigest(),
			**job,
		}

	def poll(self, data):
		self.polls.append(data)
		for r in data["results"]:
			self.results.append(r)
			self.jobs.pop(r["job"], None)
		bell = self.bell and {"path": "/files/print-relay-abc.txt", "number": self.bell}
		return json.dumps(
			{"message": {**self.pauses, "bell": bell, "jobs": list(self.jobs.values())}}
		).encode()

	def ring(self):
		self.bell += 1

	def download(self, data):
		self.downloads.append(data)
		return self.files[data["job"]]


class FakePrinters:
	def __init__(self):
		self.printed = []
		self.error = None

	def list(self):
		return ["Office", "Kitchen"]

	def _print(self, kind, printer, path, copies, extra):
		with open(path, "rb") as f:
			self.printed.append((kind, printer, f.read(), copies, extra))
		if self.error:
			raise self.error

	def pdf(self, printer, path, copies, options):
		self._print("pdf", printer, path, copies, options)

	def raw(self, printer, path, copies, title):
		self._print("raw", printer, path, copies, title)


class TcpPrinter:
	"""A printer with a network port."""

	def __init__(self):
		for port in agent.RAW_PORTS:
			try:
				self.server = socket.create_server(("127.0.0.1", port))
				break
			except OSError:
				continue
		else:
			raise unittest.SkipTest("no free port between 9100 and 9109")
		self.address = f"127.0.0.1:{port}"
		self.received = []
		threading.Thread(target=self._serve, daemon=True).start()

	def _serve(self):
		while True:
			try:
				connection, _ = self.server.accept()
			except OSError:
				return
			data = b""
			with connection:
				while chunk := connection.recv(65536):
					data += chunk
			self.received.append(data)

	def close(self):
		with contextlib.suppress(OSError):
			self.server.shutdown(socket.SHUT_RDWR)  # wakes the thread waiting in accept()
		self.server.close()


class AgentCase(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.folder = tmp.name
		self.site = FakeSite()
		self.addCleanup(self.site.close)
		self.printers = FakePrinters()

	def station(self, **kwargs):
		return agent.Station(
			agent.Site(self.site.url, "key", "secret"), self.folder, kwargs.get("printers", self.printers)
		)

	def rounds(self, station, n=2):
		for _ in range(n):
			with contextlib.suppress(agent.SiteError):
				station.poll()
			station.finish_jobs()


class TestPrinting(AgentCase):
	def test_prints_once_and_reports(self):
		self.site.add("A:1", b"%PDF one", copies=2, options=["fit"], title="SINV-1")
		self.rounds(self.station(), 3)
		self.assertEqual(self.printers.printed, [("pdf", "Office", b"%PDF one", 2, ["fit"])])
		self.assertEqual(self.site.results, [{"job": "A:1", "status": "done", "message": "", "retry": False}])

	def test_sends_key_printers_and_version(self):
		self.rounds(self.station(), 1)
		self.assertEqual(self.site.auth[0][1], "token key:secret")
		self.assertEqual(self.site.polls[0]["printers"], ["Office", "Kitchen"])
		self.assertEqual(self.site.polls[0]["version"], agent.__version__)

	def test_raw_job_keeps_every_byte(self):
		data = bytes(range(256))
		self.site.add("R:1", data, kind="raw", title="Label")
		self.rounds(self.station())
		self.assertEqual(self.printers.printed, [("raw", "Office", data, 1, "Label")])

	def test_jobs_of_one_printer_print_in_order(self):
		for i in range(20):
			self.site.add(f"J{i}:1", str(i).encode())
		self.rounds(self.station())
		self.assertEqual([p[2] for p in self.printers.printed], [str(i).encode() for i in range(20)])

	def test_copies_are_limited(self):
		self.site.add("A:1", copies=0)
		self.site.add("B:1", copies=100000)
		self.rounds(self.station())
		self.assertEqual([p[3] for p in self.printers.printed], [1, 100])

	def test_leaves_no_files_behind(self):
		self.site.add("A:1")
		self.site.add("B:1", printer="Kitchen", kind="raw")
		self.printers.error = agent.PrintError("no paper")
		self.rounds(self.station())
		self.assertEqual(os.listdir(self.folder), ["jobs.json"])

	def test_unknown_kind_is_refused(self):
		self.site.add("A:1", kind="exe")
		self.rounds(self.station())
		self.assertEqual(self.printers.printed, [])
		self.assertEqual(self.site.results[0]["status"], "failed")

	def test_bad_options_and_names_are_refused(self):
		self.site.add("A:1", options=["-print-to"])
		self.site.add("B:1", options=["fit\nx"])
		self.site.add("C:1", printer="-d")
		self.site.add("D:1", options=["paper=80(72.1) x 210 mm", "media=A4,Tray2"])
		self.rounds(self.station())
		self.assertEqual({r["job"]: r["status"] for r in self.site.results}["D:1"], "done")
		self.assertEqual(len(self.printers.printed), 1)


class TestNeverTwiceNeverLost(AgentCase):
	def test_lost_answer_to_poll(self):
		self.site.add("A:1")
		self.site.fail["poll"] = ["drop"]
		self.rounds(self.station(), 3)
		self.assertEqual(len(self.printers.printed), 1)
		self.assertEqual(len(self.site.results), 1)

	def test_lost_answer_when_reporting(self):
		self.site.add("A:1")
		self.site.fail["poll"] = [None, "drop", None]
		self.rounds(self.station(), 4)
		self.assertEqual(len(self.printers.printed), 1)
		self.assertEqual([r["status"] for r in self.site.results], ["done", "done"])

	def test_site_that_forgot_the_result_gets_it_again(self):
		station = self.station()
		self.site.add("A:1")
		self.rounds(station)
		self.site.add("A:1")  # as if the site's database had been restored
		self.rounds(station)
		self.assertEqual(len(self.printers.printed), 1)
		self.assertEqual([r["status"] for r in self.site.results], ["done", "done"])

	def test_restart_does_not_print_again(self):
		self.site.add("A:1")
		self.rounds(self.station(), 1)  # printed, not yet reported
		self.rounds(self.station(), 2)
		self.assertEqual(len(self.printers.printed), 1)
		self.assertEqual([r["status"] for r in self.site.results], ["done"])

	def test_uncertain_print_is_reported_as_unknown(self):
		self.site.add("A:1")
		self.printers.error = agent.PrintUnknown("cable pulled")
		self.rounds(self.station())
		self.assertEqual(self.site.results[0]["status"], "unknown")
		self.assertFalse(self.site.results[0]["retry"])

	def test_unexpected_error_while_printing_is_unknown(self):
		self.site.add("A:1")
		self.printers.error = RuntimeError("driver bug")
		self.rounds(self.station())
		self.assertEqual(self.site.results[0]["status"], "unknown")

	def test_damaged_file_is_not_printed(self):
		self.site.add("A:1")
		self.site.fail["download"] = ["damage"] * 3
		self.rounds(self.station())
		self.assertEqual(self.printers.printed, [])
		self.assertEqual(self.site.results[0]["status"], "failed")
		self.assertTrue(self.site.results[0]["retry"])

	def test_short_drop_during_download_is_retried(self):
		self.site.add("A:1")
		self.site.fail["download"] = ["drop", 502, None]
		self.rounds(self.station())
		self.assertEqual(len(self.printers.printed), 1)
		self.assertEqual(self.site.results[0]["status"], "done")

	def test_damaged_journal_is_kept_and_the_agent_still_starts(self):
		first = self.station().journal.instance
		with open(os.path.join(self.folder, "jobs.json"), "w") as f:
			f.write('{"jobs": {"A')
		self.site.add("A:1")
		station = self.station()
		self.assertNotEqual(station.journal.instance, first)
		self.rounds(station)
		self.assertEqual(len(self.printers.printed), 1)
		self.assertTrue(any("damaged" in n for n in os.listdir(self.folder)))

	def test_a_printer_that_is_off_is_tried_once_and_the_line_keeps_its_order(self):
		for i in range(5):
			self.site.add(f"J{i}:1", str(i).encode())
		self.site.add("K:1", printer="Kitchen")
		station = self.station()
		tried = []

		def pdf(printer, path, copies, options):
			tried.append(printer)
			if printer == "Office":
				raise agent.PrintError("did not answer", retry=True)

		self.printers.pdf = pdf
		self.rounds(station)
		self.assertEqual(sorted(tried), ["Kitchen", "Office"])
		results = {r["job"]: (r["status"], r["retry"], r["message"]) for r in self.site.results}
		self.assertEqual(results.pop("K:1"), ("done", False, ""))
		self.assertEqual(set(results), {f"J{i}:1" for i in range(5)})
		self.assertEqual(set(results.values()), {("failed", True, "did not answer")})

	def test_a_wrong_job_does_not_hold_up_the_next(self):
		self.site.add("A:1", kind="exe")
		self.site.add("B:1")
		self.rounds(self.station())
		self.assertEqual({r["job"]: r["status"] for r in self.site.results}, {"A:1": "failed", "B:1": "done"})

	def test_a_cancelled_job_is_not_fetched_again_and_again(self):
		self.site.add("A:1")
		self.site.add("B:1")
		self.site.fail["download"] = [409]
		self.rounds(self.station())
		self.assertEqual([d["job"] for d in self.site.downloads], ["A:1", "B:1"])
		self.assertEqual(len(self.printers.printed), 1)
		self.assertEqual({r["job"]: r["status"] for r in self.site.results}, {"A:1": "failed", "B:1": "done"})

	def test_journal_does_not_grow_forever(self):
		station = self.station()
		station.journal.jobs = {
			f"{i}:1": {"state": "done", "at": i, "reported": True} for i in range(agent.KEEP_FINISHED + 50)
		}
		self.site.add("new:1")
		self.rounds(station)
		self.assertEqual(len(station.journal.jobs), agent.KEEP_FINISHED)
		self.assertIn("new:1", station.journal.jobs)


class TestNetworkPrinter(AgentCase):
	def test_raw_job_over_the_network(self):
		printer = TcpPrinter()
		self.addCleanup(printer.close)
		self.site.add("N:1", b"^XA^FDhello^FS^XZ", kind="raw", printer=printer.address, network=1, copies=3)
		self.rounds(self.station())
		self.assertEqual(self.site.results[0]["status"], "done")
		self.assertEqual(printer.received, [b"^XA^FDhello^FS^XZ" * 3])

	def test_printer_that_is_off_can_be_retried(self):
		probe = TcpPrinter()
		probe.close()
		self.site.add("N:1", b"x", kind="raw", printer=probe.address, network=1)
		self.rounds(self.station())
		self.assertEqual(self.site.results[0]["status"], "failed")
		self.assertTrue(self.site.results[0]["retry"])

	def test_dead_printer_does_not_hold_up_another(self):
		release = threading.Event()
		self.addCleanup(release.set)
		printers = self.printers
		slow = printers.pdf

		def pdf(printer, path, copies, options):
			if printer == "Kitchen":
				release.wait(20)
			slow(printer, path, copies, options)

		printers.pdf = pdf
		self.site.add("K:1", b"kitchen", printer="Kitchen")
		self.site.add("O:1", b"office")
		station = self.station()
		station.poll()
		station.workers["Office"].jobs.join()
		self.assertEqual([p[2] for p in printers.printed], [b"office"])
		release.set()
		station.finish_jobs()
		self.assertEqual([p[2] for p in printers.printed], [b"office", b"kitchen"])

	def test_only_printers_on_the_local_network(self):
		for target in ("8.8.8.8", "8.8.8.8:9100", "[::ffff:8.8.8.8]", "0.0.0.0"):
			with self.subTest(target), self.assertRaises(agent.PrintError):
				agent.network_target(target)

	def test_only_printer_ports(self):
		for target in ("192.168.1.5:22", "192.168.1.5:80", "192.168.1.5:x", "127.0.0.1:3306", ""):
			with self.subTest(target), self.assertRaises(agent.PrintError):
				agent.network_target(target)
		self.assertEqual(agent.network_target("192.168.1.5"), ("192.168.1.5", 9100))
		self.assertEqual(agent.network_target("10.0.0.9:9101"), ("10.0.0.9", 9101))

	def test_pdf_to_a_bare_network_printer_is_refused(self):
		self.site.add("N:1", printer="192.168.1.5", network=1)
		self.rounds(self.station())
		self.assertIn("raw", self.site.results[0]["message"])


class TestSite(AgentCase):
	def test_plain_http_only_on_the_local_network(self):
		for url in ("http://example.com", "ftp://example.com", "example.com", "http://8.8.8.8"):
			with self.subTest(url), self.assertRaises(ValueError):
				agent.Site(url, "k", "s")
		for url in ("https://shop.example.com", "http://localhost:8000", "http://192.168.1.2"):
			agent.Site(url, "k", "s")

	def test_key_is_never_sent_after_a_redirect(self):
		other = FakeSite()
		self.addCleanup(other.close)
		for status in (301, 302, 303, 307, 308):
			with self.subTest(status):
				self.site.redirect_to = other.url
				self.site.fail["poll"] = [status]
				with self.assertRaises(agent.SiteError):
					self.station().poll()
		self.assertEqual(other.auth, [])

	def test_refused_key(self):
		for status in (401, 403):
			self.site.fail["poll"] = [status]
			with self.subTest(status), self.assertRaises(agent.AuthError):
				self.station().poll()

	def test_strange_answers(self):
		for body in (b"", b"<html>", b"[]", b'{"message": 5}', b'{"exc": "x"}'):
			self.site.poll = lambda _data, body=body: body
			with self.subTest(body), self.assertRaises(agent.SiteError):
				self.station().poll()

	def test_file_that_is_too_large(self):
		self.site.add("A:1", b"x" * 2000)
		limit, agent.MAX_JOB_BYTES = agent.MAX_JOB_BYTES, 1000
		self.addCleanup(setattr, agent, "MAX_JOB_BYTES", limit)
		self.rounds(self.station())
		self.assertEqual(self.printers.printed, [])


class TestRunning(AgentCase):
	"""The loop that decides when to ask the site."""

	def start(self):
		station = self.station()
		station.every = 0.05  # until the site gives a time of its own
		thread = threading.Thread(target=station.run, daemon=True)
		thread.start()

		def stop():
			station.quit()
			thread.join(5)
			self.assertFalse(thread.is_alive())

		self.addCleanup(stop)
		return station

	def until(self, test, seconds=10):
		deadline = time.monotonic() + seconds
		while not test():
			self.assertLess(time.monotonic(), deadline, "this took too long")
			time.sleep(0.01)

	def quiet(self, seconds=0.5):
		"""How many polls there are while nothing happens."""
		time.sleep(0.2)
		before = len(self.site.polls)
		time.sleep(seconds)
		return len(self.site.polls) - before

	def test_reports_quickly_and_survives_an_outage(self):
		self.site.fail["poll"] = [500, "drop"]
		self.start()
		self.site.add("A:1")
		self.until(lambda: self.site.results)
		self.assertEqual([r["status"] for r in self.site.results], ["done"])

	def test_a_site_with_a_bell_is_left_alone_until_it_rings(self):
		self.site.bell = 5
		station = self.start()
		self.until(lambda: station.bell.works)
		self.assertEqual(self.quiet(), 0)
		self.assertGreater(self.site.looks, 5)
		for i in range(3):
			self.site.add(f"J{i}:1")
			self.site.ring()
			self.until(lambda i=i: len(self.site.results) == i + 1, 2)
		self.assertEqual(self.quiet(), 0)
		self.assertLess(len(self.site.polls), 12)

	def test_a_bell_that_rings_during_a_poll_is_heard(self):
		"""The job was saved after the site had made its list, but the number is already new."""
		self.site.bell = 5
		station = self.start()
		self.until(lambda: station.bell.works)
		self.quiet(0)
		original = self.site.poll

		def poll(data):
			answer = original(data)
			self.site.poll = original
			self.site.add("late:1")
			self.site.ring()
			return answer.replace(b'"number": 6', b'"number": 7')

		self.site.poll = poll
		self.site.ring()
		self.until(lambda: self.site.results, 2)

	def test_asks_when_the_site_said_even_without_a_bell(self):
		self.site.bell = 5
		self.site.pauses["ask_in"] = 0.1
		station = self.start()
		self.until(lambda: station.bell.works)
		self.assertGreater(self.quiet(), 2)

	def test_a_bell_that_cannot_be_seen(self):
		for name, prepare in {
			"an old copy": lambda: setattr(self.site, "shown", 4),
			"a page": lambda: setattr(self.site, "shown", "<html>Please sign in</html>"),
			"no file": lambda: self.site.fail.update(bell=[404] * 1000),
			"no answer": lambda: self.site.fail.update(bell=["drop"] * 1000),
		}.items():
			with self.subTest(name):
				self.site.bell, self.site.shown, self.site.fail = 5, None, {}
				prepare()
				station = self.station()
				station.poll()
				self.assertFalse(station.bell.works)
				station.bell.close()

	def test_without_a_bell_it_asks_more_often(self):
		self.site.bell, self.site.shown = 5, 4
		self.start()
		self.assertGreater(self.quiet(), 5)
		self.assertLess(self.site.looks, 3)  # and does not try the bell every time
		self.site.add("A:1")
		self.until(lambda: self.site.results, 2)

	def test_a_bell_that_breaks_and_comes_back(self):
		self.site.bell = 5
		station = self.start()
		self.until(lambda: station.bell.works)
		self.site.fail["bell"] = ["drop"]  # one lost connection is nothing
		self.assertEqual(self.quiet(0.2), 0)
		self.assertTrue(station.bell.works)
		self.site.fail["bell"] = [404] * 5
		self.until(lambda: not station.bell.works, 2)
		self.assertGreater(self.quiet(0.3), 3)
		station.bell.checked -= agent.CHECK_BELL_EVERY
		self.site.fail["bell"] = []
		self.until(lambda: station.bell.works, 2)
		self.assertEqual(self.quiet(0.3), 0)

	def test_a_new_file_after_a_new_key(self):
		station = self.station()
		station.bell.set({"path": "/files/print-relay-old.txt", "number": 1})
		self.assertFalse(station.bell.works)
		self.site.bell = 5
		station.poll()
		self.assertTrue(station.bell.works)
		station.bell.close()

	def test_only_a_public_file_can_be_a_bell(self):
		station = self.station()
		for told in (
			None,
			{},
			{"path": "/api/method/x", "number": 1},
			{"path": 5, "number": 1},
			{"path": "/files/x"},
		):
			with self.subTest(told):
				station.bell.set(told)
				self.assertFalse(station.bell.works)
		self.assertEqual(self.site.auth, [])

	def test_strange_pauses(self):
		for value, expected in ((None, 2.0), ("x", 2.0), (0, 0.02), (-5, 0.02), (1e9, 60.0), ("7", 7.0)):
			with self.subTest(value):
				self.assertEqual(agent.seconds(value, 2), expected)


@unittest.skipIf(WINDOWS, "uses a stand-in for the lp command")
class TestRealProcess(AgentCase):
	"""Runs the agent the way a shop does, with stand-ins for lp and lpstat."""

	def setUp(self):
		super().setUp()
		self.bin = os.path.join(self.folder, "bin")
		os.mkdir(self.bin)
		self.printed = os.path.join(self.folder, "printed")
		self.command("lpstat", "echo Office; echo 'Front Desk'")
		self.lp()
		with open(os.path.join(self.folder, "config.json"), "w") as f:
			json.dump({"site": self.site.url, "api_key": "key", "api_secret": "secret"}, f)

	def command(self, name, script):
		path = os.path.join(self.bin, name)
		with open(path, "w") as f:
			f.write("#!/bin/sh\n" + script + "\n")
		os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

	def lp(self, then=""):
		# One write for the whole line, because two printers may be at work.
		self.command(
			"lp",
			'line=""; for a in "$@"; do line="$line$a|"; done\n'
			f"printf '%s\\n' \"$line\" >> {self.printed}\n{then}",
		)

	def start(self, *args):
		process = subprocess.Popen(
			[sys.executable, AGENT, "--folder", self.folder, *args],
			env={**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"]},
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
		)
		self.addCleanup(process.wait)
		self.addCleanup(process.kill)
		return process

	def lines(self):
		if not os.path.exists(self.printed):
			return []
		with open(self.printed) as f:
			return f.read().splitlines()

	def test_lp_command(self):
		self.site.add("A:1", printer="Front Desk", copies=2, options=["media=A4", "fit-to-page"])
		self.site.add("B:1", printer="Office", kind="raw")
		self.assertEqual(self.start("--once").wait(20), 0)
		lines = sorted(self.lines())
		self.assertRegex(lines[0], r"^-d\|Front Desk\|-n\|2\|-o\|media=A4\|-o\|fit-to-page\|--\|/.*\.pdf\|$")
		self.assertRegex(lines[1], r"^-d\|Office\|-n\|1\|-o\|raw\|--\|/.*\.raw\|$")
		self.assertEqual(self.site.polls[0]["printers"], ["Front Desk", "Office"])

	def test_lp_error_reaches_the_site(self):
		self.lp("echo 'lp: The printer or class does not exist.' >&2; exit 1")
		self.site.add("A:1")
		self.start("--once").wait(20)
		self.assertEqual(self.site.results[0]["status"], "failed")
		self.assertIn("does not exist", self.site.results[0]["message"])

	def test_power_cut_while_printing(self):
		self.lp('kill -9 "$PPID"')
		self.site.add("A:1")
		self.assertEqual(self.start().wait(20), -signal.SIGKILL)
		self.lp()
		self.assertEqual(self.start("--once").wait(20), 0)
		self.assertEqual(len(self.lines()), 1, "the job was printed twice")
		self.assertEqual([r["status"] for r in self.site.results], ["unknown"])

	def test_power_cut_before_printing(self):
		holder = {}
		self.site.before["download"] = lambda _data: holder["process"].kill()
		self.site.add("A:1")
		holder["process"] = self.start()
		holder["process"].wait(20)
		del self.site.before["download"]
		self.start("--once").wait(20)
		self.assertEqual(self.lines(), [])
		self.assertEqual([(r["status"], r["retry"]) for r in self.site.results], [("failed", True)])

	def test_stop_lets_the_current_job_finish(self):
		started = os.path.join(self.folder, "started")
		self.lp(f"touch {started}; sleep 1")
		self.site.add("A:1")
		process = self.start()
		deadline = time.monotonic() + 10
		while not os.path.exists(started) and time.monotonic() < deadline:
			time.sleep(0.02)
		process.terminate()
		self.assertEqual(process.wait(15), 0)
		self.lp()
		self.start("--once").wait(20)
		self.assertEqual(len(self.lines()), 1)
		self.assertEqual([r["status"] for r in self.site.results], ["done"])

	def test_second_agent_refuses_to_start(self):
		first = self.start()
		deadline = time.monotonic() + 10
		while not self.site.polls and time.monotonic() < deadline:
			time.sleep(0.02)
		self.assertEqual(self.start().wait(10), 3)
		self.assertIsNone(first.poll())

	def test_missing_config(self):
		os.unlink(os.path.join(self.folder, "config.json"))
		self.assertEqual(self.start().wait(10), 2)

	def test_the_key_never_reaches_the_log(self):
		with open(os.path.join(self.folder, "config.json"), "w") as f:
			json.dump({"site": self.site.url, "api_key": "KEY4321", "api_secret": "SECRET8765"}, f)
		self.site.fail["poll"] = [500, 403]
		self.site.add("A:1")
		self.start("--once").wait(20)
		self.start("--once").wait(20)
		self.start("--once").wait(20)
		with open(os.path.join(self.folder, "agent.log")) as f:
			text = f.read()
		self.assertIn("HTTP 500", text)
		self.assertNotIn("KEY4321", text)
		self.assertNotIn("SECRET8765", text)


if __name__ == "__main__":
	unittest.main()

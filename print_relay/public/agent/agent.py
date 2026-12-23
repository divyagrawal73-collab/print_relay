#!/usr/bin/env python3
"""Print Relay station agent.

Runs on the computer next to the printers. It asks your own ERPNext/Frappe site
for print jobs over HTTPS, sends them to the printer, and reports the result.
It needs no open ports and talks to nobody except your site and your printers.

Only the Python standard library is used. Python 3.8 or newer.

How a job moves, and why a crash cannot print it twice:

    claimed   the site gave us the job; nothing has been sent to a printer
    printing  written to disk just BEFORE the data goes to the printer
    done      written to disk just AFTER the printer accepted it
    failed    the job certainly did not reach the printer, so it may be retried
    unknown   it may have reached the printer, so only a person may retry it

Every attempt has its own id. The site lists open jobs on every poll and this
file remembers the ids it has seen, so a lost answer costs nothing: the job is
simply listed again.
"""

import argparse
import glob
import hashlib
import http.client
import ipaddress
import json
import logging
import logging.handlers
import os
import platform
import queue
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

__version__ = "1.0.0"

log = logging.getLogger("print-relay")

API = "/api/method/print_relay.api.agent."
IS_WINDOWS = os.name == "nt"

# Printers with a network port listen on 9100-9109. Nothing else may be opened,
# so the site can never use this computer to reach other machines or services.
RAW_PORTS = range(9100, 9110)

SHORTEST_PAUSE = 0.5
MAX_BACKOFF = 60.0
CHECK_BELL_EVERY = 60.0
HTTP_TIMEOUT = 30
MAX_JOB_BYTES = 50 * 1024 * 1024
KEEP_FINISHED = 500
FETCH_PAUSES = (1, 3)  # seconds to wait before fetching a file again


class PrintError(Exception):
	"""The job certainly did not reach the printer.

	``retry`` tells the site whether trying again by itself can help."""

	def __init__(self, message, retry=False):
		super().__init__(message)
		self.retry = retry


class PrintUnknown(Exception):
	"""Data may have reached the printer, so the job must not be repeated."""


class AuthError(Exception):
	"""The site refused this station's key."""


class SiteError(Exception):
	"""The site could not be reached or gave an unusable answer."""


class JobClosed(Exception):
	"""Somebody cancelled the job, or it expired, before it was fetched."""


# ---------------------------------------------------------------- the site


class NoRedirect(urllib.request.HTTPRedirectHandler):
	"""A redirect could carry the station's key to another host, so refuse it."""

	def redirect_request(self, req, fp, code, msg, headers, newurl):
		return None


class Site:
	def __init__(self, url, api_key, api_secret, timeout=HTTP_TIMEOUT):
		parts = urllib.parse.urlsplit(url)
		if parts.scheme not in ("https", "http") or not parts.hostname:
			raise ValueError(f"Not a valid site address: {url!r}")
		if parts.scheme == "http" and not is_local_host(parts.hostname):
			raise ValueError("The site address must start with https://")
		self.url = f"{parts.scheme}://{parts.netloc}"
		self.auth = f"token {api_key}:{api_secret}"
		self.timeout = timeout
		self.opener = urllib.request.build_opener(
			NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())
		)

	def _request(self, method, data):
		request = urllib.request.Request(
			self.url + API + method,
			data=json.dumps(data).encode(),
			headers={
				"Authorization": self.auth,
				"Frappe-Authorization-Source": "Print Station",
				"Content-Type": "application/json",
				"Accept": "application/json",
				"User-Agent": f"print-relay-agent/{__version__}",
			},
			method="POST",
		)
		try:
			with self.opener.open(request, timeout=self.timeout) as response:
				body = response.read(MAX_JOB_BYTES + 1)
				if len(body) > MAX_JOB_BYTES:
					raise SiteError("The print file is larger than 50 MB")
				return body
		except urllib.error.HTTPError as e:
			e.close()
			if e.code in (401, 403):
				raise AuthError(f"The site refused this station's key (HTTP {e.code})") from None
			if e.code == 409:
				raise JobClosed("The job is no longer open") from None
			raise SiteError(f"The site answered HTTP {e.code}") from None
		except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
			raise SiteError(f"Could not reach the site: {getattr(e, 'reason', e)}") from None

	def call(self, method, **data):
		body = self._request(method, data)
		try:
			return json.loads(body)["message"]
		except (ValueError, KeyError, TypeError):
			raise SiteError("The site gave an answer that is not from Print Relay") from None

	def download(self, job, instance, sha256):
		"""Fetch the file to print and check that it arrived whole."""
		body = self._request("download", {"job": job, "instance": instance})
		if hashlib.sha256(body).hexdigest() != sha256:
			raise SiteError("The print file arrived damaged")
		return body


class Bell:
	"""A tiny public file of the site. The number in it changes when there is something
	to print. The web server hands it out by itself, so looking at it every other second
	costs the site nothing. An agent that cannot see it asks the site more often."""

	def __init__(self, url):
		self.site = urllib.parse.urlsplit(url)
		self.path = None
		self.works = False
		self.heard = None  # the number just before the last poll
		self.checked = None
		self.connection = None

	def set(self, told):
		"""Take in what a poll says about the bell, and see whether it works: the file
		has to show the number the site has just told, or a newer one. Otherwise
		something on the way, such as a cache, keeps old copies."""
		path, number = (told.get("path"), told.get("number")) if isinstance(told, dict) else (None, None)
		if not isinstance(path, str) or not path.startswith("/files/") or not isinstance(number, int):
			self.works = False
			return
		now = time.monotonic()
		if path == self.path and self.checked is not None and now - self.checked < CHECK_BELL_EVERY:
			return
		if path != self.path:
			self.path, self.heard = path, None
		self.checked = now
		seen = self.read()
		self.works = seen is not None and seen >= number

	def look(self):
		"""Note the number before a poll. Whatever happens later changes it again."""
		self.heard = self.read() if self.works else None

	def rang(self):
		number = self.read()
		if number is None:
			self.works = False
		return number != self.heard

	def read(self):
		for _ in range(2):  # the site may have closed the connection in the meantime
			try:
				if self.connection is None:
					self.connection = self._connect()
				self.connection.request(
					"GET",
					self.path,
					headers={"User-Agent": f"print-relay-agent/{__version__}", "Cache-Control": "no-cache"},
				)
				response = self.connection.getresponse()
				body = response.read(100)
				if response.status == 200 and response.isclosed() and body.strip().isdigit():
					return int(body)
				self.close()
				return None
			except (OSError, http.client.HTTPException, ValueError):
				self.close()
		return None

	def _connect(self):
		host, port = self.site.hostname, self.site.port
		if self.site.scheme == "https":
			return http.client.HTTPSConnection(host, port, timeout=10, context=ssl.create_default_context())
		return http.client.HTTPConnection(host, port, timeout=10)

	def close(self):
		if self.connection is not None:
			self.connection.close()
			self.connection = None


def is_local_host(host):
	if host == "localhost" or host.endswith((".localhost", ".local", ".test")):
		return True
	try:
		return ipaddress.ip_address(host).is_private
	except ValueError:
		return False


# ---------------------------------------------------------------- the journal


class Journal:
	"""What happened to each job, kept on disk so that a crash or power cut
	can neither lose a job nor print it twice."""

	OPEN = ("claimed", "printing")

	def __init__(self, path):
		self.path = path
		self.lock = threading.Lock()
		data = self._load()
		# Names this installation. If the folder is lost and the agent is set up
		# again, the site sees a new id and will not repeat half-finished jobs.
		self.instance = data.get("instance") or uuid.uuid4().hex
		self.jobs = data.get("jobs") or {}
		self._save()

	def _load(self):
		if not os.path.exists(self.path):
			return {}
		try:
			with open(self.path, encoding="utf-8") as f:  # nosemgrep
				data = json.load(f)
			if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
				raise ValueError("not a job journal")
			return data
		except (ValueError, OSError) as e:
			# Keep the bad file for support instead of deleting evidence.
			backup = f"{self.path}.damaged-{int(time.time())}"
			os.replace(self.path, backup)
			log.error("The job journal was damaged (%s). It was kept as %s.", e, backup)
			return {}

	def set(self, job, state, **extra):
		with self.lock:
			self.jobs.setdefault(job, {}).update(state=state, at=time.time(), **extra)
			self._save()

	def state(self, job):
		with self.lock:
			return (self.jobs.get(job) or {}).get("state")

	def take(self, ids):
		"""Note new jobs in one write. Return the ids that were not known yet."""
		with self.lock:
			new = [i for i in ids if i not in self.jobs]
			for i in new:
				self.jobs[i] = {"state": "claimed", "at": time.time()}
			# The site still lists a job we already finished, so it has not
			# got our answer. Hand it in again.
			again = [i for i in ids if (self.jobs.get(i) or {}).get("reported")]
			for i in again:
				self.jobs[i]["reported"] = False
			if new or again:
				self._save()
			return new

	def mark_reported(self, results):
		with self.lock:
			for r in results:
				if r["job"] in self.jobs:
					self.jobs[r["job"]]["reported"] = True
			reported = [i for i, j in self.jobs.items() if j.get("reported")]
			for i in sorted(reported, key=lambda i: self.jobs[i]["at"])[:-KEEP_FINISHED]:
				del self.jobs[i]
			if results:
				self._save()

	def unreported(self):
		"""Results the site has not confirmed yet."""
		with self.lock:
			return [
				{
					"job": i,
					"status": j["state"],
					"message": j.get("message") or "",
					"retry": bool(j.get("retry")),
				}
				for i, j in self.jobs.items()
				if j["state"] not in self.OPEN and not j.get("reported")
			]

	def interrupted(self):
		with self.lock:
			return {i: j["state"] for i, j in self.jobs.items() if j["state"] in self.OPEN}

	def _save(self):
		folder = os.path.dirname(self.path) or "."
		fd, tmp = tempfile.mkstemp(prefix=".journal-", dir=folder)
		try:
			with os.fdopen(fd, "w", encoding="utf-8") as f:
				json.dump({"instance": self.instance, "jobs": self.jobs}, f)
				f.flush()
				os.fsync(f.fileno())
			replace(tmp, self.path)
		except BaseException:
			if os.path.exists(tmp):
				os.unlink(tmp)
			raise


def replace(source, target):
	"""Virus scanners on Windows hold on to new files for a moment."""
	for pause in (0.05, 0.1, 0.2, 0.5, 1):
		try:
			return os.replace(source, target)
		except PermissionError:
			if not IS_WINDOWS:
				raise
			time.sleep(pause)
	os.replace(source, target)


# ---------------------------------------------------------------- the printers


def run(command, timeout=60):
	"""Run a program without a console window and return (exit code, output)."""
	kwargs = {}
	if IS_WINDOWS:
		kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
	try:
		result = subprocess.run(
			command,
			stdin=subprocess.DEVNULL,
			stdout=subprocess.PIPE,
			stderr=subprocess.STDOUT,
			timeout=timeout,
			**kwargs,
		)
	except FileNotFoundError:
		raise PrintError(f"{command[0]} is not installed on this computer") from None
	except subprocess.TimeoutExpired:
		raise PrintUnknown(f"{os.path.basename(command[0])} did not finish in {timeout} seconds") from None
	return result.returncode, result.stdout.decode("utf-8", "replace").strip()


def network_target(target):
	"""Turn "192.168.1.50" or "192.168.1.50:9100" into a checked address."""
	host, _, port = target.strip().partition(":")
	if not host:  # Windows would take this computer
		raise PrintError("The printer has no address")
	try:
		port = int(port or 9100)
	except ValueError:
		raise PrintError(f"Not a valid printer address: {target}") from None
	if port not in RAW_PORTS:
		raise PrintError(f"Port {port} is not a printer port (9100 to 9109)")
	try:
		address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][4][0]
	except (OSError, UnicodeError):
		raise PrintError(f"No printer found at {host}", retry=True) from None
	ip = ipaddress.ip_address(address.split("%")[0])
	if not (ip.is_private or ip.is_link_local) or ip.is_unspecified:
		raise PrintError(f"{host} is not on the local network")
	return address, port


def print_network(target, data, timeout=15):
	address, port = network_target(target)
	try:
		connection = socket.create_connection((address, port), timeout=timeout)
	except OSError as e:
		raise PrintError(f"The printer at {target} did not answer ({e.strerror or e})", retry=True) from None
	try:
		with connection:
			connection.sendall(data)
			# Ask the printer to confirm it has read everything. Many label
			# printers simply close or stay silent; both are fine.
			connection.shutdown(socket.SHUT_WR)
			connection.settimeout(2)
			try:
				while connection.recv(1024):
					pass
			except (socket.timeout, ConnectionResetError):
				pass
	except OSError as e:
		raise PrintUnknown(
			f"The connection to {target} broke while printing ({e.strerror or e}). Check the printer."
		) from None


class CupsPrinters:
	"""Linux and macOS."""

	def list(self):
		try:
			code, out = run(["lpstat", "-e"], timeout=15)
		except (PrintError, PrintUnknown):
			return []
		return sorted({line.strip() for line in out.splitlines() if line.strip()}) if code == 0 else []

	def _lp(self, printer, copies, options, path):
		command = ["lp", "-d", printer, "-n", str(copies)]
		for option in options:
			command += ["-o", option]
		code, out = run([*command, "--", path])
		if code != 0:
			raise PrintError(out[:500] or f"lp stopped with code {code}")

	def pdf(self, printer, path, copies, options):
		self._lp(printer, copies, options, path)

	def raw(self, printer, path, copies, title):
		self._lp(printer, copies, ["raw"], path)


class WindowsPrinters:
	def __init__(self, folder):
		self.folder = folder

	def _winspool(self):
		import ctypes
		from ctypes import wintypes

		spool = ctypes.WinDLL("winspool.drv", use_last_error=True)

		class DocInfo(ctypes.Structure):
			_fields_ = [
				("pDocName", wintypes.LPWSTR),
				("pOutputFile", wintypes.LPWSTR),
				("pDatatype", wintypes.LPWSTR),
			]

		class PrinterInfo4(ctypes.Structure):
			_fields_ = [
				("pPrinterName", wintypes.LPWSTR),
				("pServerName", wintypes.LPWSTR),
				("Attributes", wintypes.DWORD),
			]

		handle = wintypes.HANDLE
		spool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(handle), ctypes.c_void_p]
		spool.OpenPrinterW.restype = wintypes.BOOL
		spool.StartDocPrinterW.argtypes = [handle, wintypes.DWORD, ctypes.POINTER(DocInfo)]
		spool.StartDocPrinterW.restype = wintypes.DWORD
		spool.WritePrinter.argtypes = [
			handle,
			ctypes.c_char_p,
			wintypes.DWORD,
			ctypes.POINTER(wintypes.DWORD),
		]
		spool.WritePrinter.restype = wintypes.BOOL
		for name in ("StartPagePrinter", "EndPagePrinter", "EndDocPrinter", "AbortPrinter", "ClosePrinter"):
			getattr(spool, name).argtypes = [handle]
			getattr(spool, name).restype = wintypes.BOOL
		spool.EnumPrintersW.argtypes = [
			wintypes.DWORD,
			wintypes.LPWSTR,
			wintypes.DWORD,
			ctypes.c_void_p,
			wintypes.DWORD,
			ctypes.POINTER(wintypes.DWORD),
			ctypes.POINTER(wintypes.DWORD),
		]
		spool.EnumPrintersW.restype = wintypes.BOOL
		return ctypes, wintypes, spool, DocInfo, PrinterInfo4

	def list(self):
		ctypes, wintypes, spool, _doc, Info = self._winspool()
		flags = 2 | 4  # local printers and the ones this user is connected to
		needed, count = wintypes.DWORD(), wintypes.DWORD()
		spool.EnumPrintersW(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(count))
		if not needed.value:
			return []
		buffer = ctypes.create_string_buffer(needed.value)
		if not spool.EnumPrintersW(
			flags, None, 4, buffer, needed.value, ctypes.byref(needed), ctypes.byref(count)
		):
			return []
		items = ctypes.cast(buffer, ctypes.POINTER(Info))
		return sorted({items[i].pPrinterName for i in range(count.value)})

	def raw(self, printer, path, copies, title):
		ctypes, wintypes, spool, DocInfo, _info = self._winspool()

		def reason():
			return ctypes.FormatError(ctypes.get_last_error()).strip()

		with open(path, "rb") as f:  # nosemgrep
			data = f.read()
		handle = wintypes.HANDLE()
		if not spool.OpenPrinterW(printer, ctypes.byref(handle), None):
			raise PrintError(f"Windows could not open the printer {printer}: {reason()}")
		try:
			for copy in range(copies):
				info = DocInfo(title, None, "RAW")
				if not spool.StartDocPrinterW(handle, 1, ctypes.byref(info)):
					message = f"Windows did not accept the job: {reason()}"
					raise PrintUnknown(message) if copy else PrintError(message)
				spool.StartPagePrinter(handle)
				written = wintypes.DWORD()
				ok = spool.WritePrinter(handle, data, len(data), ctypes.byref(written))
				if not ok or written.value != len(data):
					message = f"Windows stopped the job: {reason()}"
					spool.AbortPrinter(handle)
					raise PrintUnknown(message) if copy or written.value else PrintError(message)
				spool.EndPagePrinter(handle)
				if not spool.EndDocPrinter(handle):
					raise PrintUnknown(f"Windows could not finish the job: {reason()}")
		finally:
			spool.ClosePrinter(handle)

	def find_viewer(self):
		"""SumatraPDF next to the agent, where its name tells the version, or installed."""
		folders = [os.environ.get("LOCALAPPDATA"), os.environ.get("PROGRAMFILES")]
		for folder in [self.folder, *[os.path.join(f, "SumatraPDF") for f in folders if f]]:
			found = glob.glob(os.path.join(glob.escape(folder), "SumatraPDF*.exe"))
			programs = [f for f in found if "install" not in os.path.basename(f).lower()]
			if programs:
				return max(programs)
		raise PrintError("SumatraPDF is missing. Put it into the folder of the agent. See README.txt.")

	def pdf(self, printer, path, copies, options):
		if printer not in self.list():
			# SumatraPDF would fail too, but without saying why.
			raise PrintError(f"Windows has no printer called {printer}")
		viewer = self.find_viewer()
		settings = ",".join([f"{copies}x", *options])
		code, out = run(
			[viewer, "-print-to", printer, "-print-settings", settings, "-silent", "-exit-when-done", path],
			timeout=120,
		)
		if code != 0:
			# What it says is meant for its developers, except for lines about an error.
			lines = [line for line in out.splitlines() if "error" in line.lower() or "fail" in line.lower()]
			reason = " ".join(lines)[:300] or "Windows gave no reason"
			raise PrintError(f"SumatraPDF could not print the document (code {code}): {reason}")


# ---------------------------------------------------------------- the station


class Printer(threading.Thread):
	"""Prints the jobs of one printer in order, so that a printer that is
	switched off holds up nobody else."""

	def __init__(self, station, name):
		super().__init__(name=f"printer {name}", daemon=True)
		self.station = station
		self.jobs = queue.Queue()
		self.busy = threading.Event()

	def run(self):
		while True:
			job = self.jobs.get()
			self.busy.set()
			try:
				if not self.station.stop.is_set():
					problem = self.station.handle(job)
					if problem:
						self.hand_back(problem)
			finally:
				self.busy.clear()
				self.jobs.task_done()
				self.station.wake.set()

	def hand_back(self, problem):
		"""The printer does not answer. The jobs in line behind this one would only
		wait for the same timeout, one by one, and then print in the wrong order.
		So give them all back. The site offers them again in the right order."""
		while True:
			try:
				job = self.jobs.get_nowait()
			except queue.Empty:
				return
			self.station.journal.set(job["id"], "failed", message=problem, retry=True)
			self.jobs.task_done()

	def join_current(self, seconds):
		end = time.monotonic() + seconds
		while self.busy.is_set() and time.monotonic() < end:
			time.sleep(0.05)


class Station:
	def __init__(self, site, folder, printers=None):
		self.site = site
		self.folder = folder
		self.printers = printers or (WindowsPrinters(folder) if IS_WINDOWS else CupsPrinters())
		self.journal = Journal(os.path.join(folder, "jobs.json"))
		self.stop = threading.Event()
		self.wake = threading.Event()  # set when a result is ready to hand in
		self.workers = {}
		self.bell = Bell(site.url)
		self.look_every = 2.0
		self.ask_in = self.every = 3.0
		self.failures = 0
		self.printer_names = None
		self.printers_checked = 0.0
		self.resume()

	def resume(self):
		"""Settle the jobs that were open when the agent last stopped."""
		for job, state in self.journal.interrupted().items():
			if state == "printing":
				message = "The computer stopped while this job was being printed. Check the printer."
				self.journal.set(job, "unknown", message=message)
			else:
				message = "The computer stopped before this job was printed."
				self.journal.set(job, "failed", message=message, retry=True)

	def refresh_printers(self):
		"""Look up the installed printers once a minute."""
		now = time.monotonic()
		if self.printer_names is None or now - self.printers_checked > 60:
			try:
				self.printer_names = self.printers.list()
			except Exception:
				log.exception("Could not list the printers")
				self.printer_names = self.printer_names or []
			self.printers_checked = now
		return self.printer_names

	def poll(self):
		"""One round: hand in results and collect new jobs."""
		results = self.journal.unreported()
		answer = self.site.call(
			"poll",
			instance=self.journal.instance,
			results=results,
			printers=self.refresh_printers(),
			version=__version__,
			platform=f"{platform.system()} {platform.release()}"[:100],
		)
		if not isinstance(answer, dict):
			raise SiteError("The site gave an answer that is not from Print Relay")
		self.journal.mark_reported(results)
		self.bell.set(answer.get("bell"))
		self.look_every = seconds(answer.get("look_every"), 2)
		self.ask_in = seconds(answer.get("ask_in"), 3)
		self.every = seconds(answer.get("every"), 3)

		jobs = {job["id"]: job for job in answer.get("jobs") or []}
		# Every new job is on disk before the first one prints.
		new = self.journal.take(list(jobs))
		for job in new:
			self.worker(jobs[job]["printer"]).jobs.put(jobs[job])
		return len(new)

	def worker(self, printer):
		if printer not in self.workers:
			self.workers[printer] = Printer(self, printer)
			self.workers[printer].start()
		return self.workers[printer]

	def finish_jobs(self):
		"""Wait until every job collected so far has been dealt with."""
		for worker in self.workers.values():
			worker.jobs.join()

	def handle(self, job):
		"""Print one job. Returns what is wrong if the next one would fail as well."""
		name = job["id"]
		try:
			data = self.fetch(job)
			self.send(job, data)
		except PrintUnknown as e:
			log.warning("Job %s may have printed: %s", name, e)
			self.journal.set(name, "unknown", message=str(e))
		except PrintError as e:
			log.warning("Job %s did not print: %s", name, e)
			self.journal.set(name, "failed", message=str(e), retry=e.retry)
			return str(e) if e.retry else None
		except JobClosed as e:
			log.info("Job %s: %s", name, e)
			self.journal.set(name, "failed", message=str(e), retry=True)
		except (SiteError, AuthError) as e:
			log.warning("Job %s could not be fetched: %s", name, e)
			self.journal.set(name, "failed", message=str(e), retry=True)
			return str(e)
		except Exception as e:
			state = "unknown" if self.journal.state(name) == "printing" else "failed"
			log.exception("Job %s stopped on an unexpected error", name)
			self.journal.set(name, state, message=f"Unexpected error: {type(e).__name__}: {e}"[:500])
		else:
			log.info("Job %s printed on %s", name, job.get("printer"))
			self.journal.set(name, "done")
		return None

	def fetch(self, job):
		"""Get the file. A short network drop should not cost the customer a receipt."""
		for pause in (*FETCH_PAUSES, None):
			try:
				return self.site.download(job["id"], self.journal.instance, job.get("sha256"))
			except SiteError:
				if pause is None or self.stop.wait(pause):
					raise

	def send(self, job, data):
		kind, target = job["kind"], job["printer"]
		copies = min(max(int(job.get("copies") or 1), 1), 100)
		options = [str(o).strip() for o in job.get("options") or []]
		for option in options:
			if not option.isprintable() or option.startswith("-") or len(option) > 120:
				raise PrintError(f"Not a valid printer option: {option!r}")
		if kind not in ("pdf", "raw"):
			raise PrintError(f"This agent cannot print {kind!r}. Install the newest agent.")

		if job.get("network"):
			if kind != "raw":
				raise PrintError("A printer reached by its network address can only print raw formats")
			network_target(target)
			self.journal.set(job["id"], "printing")
			print_network(target, data * copies)
			return

		if target.startswith("-") or not target.isprintable():
			raise PrintError(f"Not a valid printer name: {target!r}")
		fd, path = tempfile.mkstemp(prefix=".print-", suffix="." + kind, dir=self.folder)
		try:
			with os.fdopen(fd, "wb") as f:
				f.write(data)
			self.journal.set(job["id"], "printing")
			if kind == "pdf":
				self.printers.pdf(target, path, copies, options)
			else:
				self.printers.raw(target, path, copies, str(job.get("title") or "Print Relay")[:100])
		finally:
			try:
				os.unlink(path)
			except OSError:
				log.warning("Could not delete the temporary file %s", path)

	def run(self):
		log.info("Print Relay agent %s started for %s", __version__, self.site.url)
		while not self.stop.is_set():
			self.wake.clear()
			try:
				self.bell.look()
				self.poll()
				if self.failures:
					log.info("Connected to the site again")
				self.failures = 0
				self.rest()
				continue
			except AuthError as e:
				self.failures += 1
				wait = MAX_BACKOFF
				if self.failures == 1:
					log.error("%s. Download the agent again from the Print Station page.", e)
			except (SiteError, JobClosed) as e:
				self.failures += 1
				wait = min(MAX_BACKOFF, self.every * 2 ** min(self.failures, 5))
				if self.failures in (1, 10, 100):
					log.warning("%s. Trying again.", e)
			except Exception:
				self.failures += 1
				wait = min(MAX_BACKOFF, self.every * 2 ** min(self.failures, 5))
				log.exception("Unexpected error")
			# While the site is down there is no point in rushing back with results.
			self.stop.wait(wait)
		self.bell.close()
		log.info("Print Relay agent stopped")

	def rest(self):
		"""Wait for a reason to ask the site again: the bell, a result to hand in,
		or the time the site has given."""
		end = time.monotonic() + (self.ask_in if self.bell.works else self.every)
		while not self.stop.is_set():
			left = end - time.monotonic()
			if left <= 0 or self.wake.wait(min(left, self.look_every)):
				return
			if self.bell.works and self.bell.rang():
				return

	def quit(self):
		self.stop.set()
		self.wake.set()


# ---------------------------------------------------------------- start-up


class SingleInstance:
	"""Two agents with the same key would share the jobs between them, so allow one."""

	def __init__(self, folder):
		self.path = os.path.join(folder, "agent.lock")
		self.file = None

	def acquire(self):
		self.file = open(self.path, "a+")  # nosemgrep
		try:
			if IS_WINDOWS:
				import msvcrt

				self.file.seek(0)
				msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
			else:
				import fcntl

				fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
		except OSError:
			self.file.close()
			return False
		return True


def seconds(value, default):
	"""A pause the site asks for, within reason."""
	try:
		return min(max(float(value), SHORTEST_PAUSE), MAX_BACKOFF)
	except (TypeError, ValueError):
		return float(default)


def load_config(folder):
	path = os.path.join(folder, "config.json")
	with open(path, encoding="utf-8-sig") as f:  # nosemgrep
		config = json.load(f)
	missing = [k for k in ("site", "api_key", "api_secret") if not config.get(k)]
	if missing:
		raise ValueError(f"{path} has no {', '.join(missing)}")
	return config


def set_up_log(folder, verbose):
	handler = logging.handlers.RotatingFileHandler(
		os.path.join(folder, "agent.log"), maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
	)
	handlers = [handler]
	if verbose and sys.stderr:
		handlers.append(logging.StreamHandler())
	logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def main(argv=None):
	parser = argparse.ArgumentParser(description="Print Relay station agent")
	parser.add_argument("--folder", default=os.path.dirname(os.path.abspath(__file__)))
	parser.add_argument("--once", action="store_true", help="ask for jobs once, then stop")
	parser.add_argument("--list-printers", action="store_true")
	parser.add_argument("--verbose", action="store_true")
	parser.add_argument("--version", action="version", version=__version__)
	args = parser.parse_args(argv)

	if args.list_printers:
		printers = WindowsPrinters(args.folder) if IS_WINDOWS else CupsPrinters()
		print("\n".join(printers.list()) or "No printers found")
		return 0

	set_up_log(args.folder, args.verbose)
	lock = SingleInstance(args.folder)
	if not lock.acquire():
		log.error("Another Print Relay agent is already running on this computer")
		return 3
	try:
		config = load_config(args.folder)
		station = Station(Site(config["site"], config["api_key"], config["api_secret"]), args.folder)
	except (OSError, ValueError) as e:
		log.error("The agent cannot start: %s", e)
		return 2

	signal.signal(signal.SIGINT, lambda *_: station.quit())
	signal.signal(signal.SIGTERM, lambda *_: station.quit())
	if args.once:
		try:
			while station.poll() or station.journal.unreported():
				station.finish_jobs()
		except (SiteError, AuthError, JobClosed) as e:
			log.error("%s", e)
			return 1
		return 0
	station.run()
	# Let a job that is already on its way to the printer finish.
	for worker in station.workers.values():
		worker.join_current(20)
	return 0


if __name__ == "__main__":
	sys.exit(main())

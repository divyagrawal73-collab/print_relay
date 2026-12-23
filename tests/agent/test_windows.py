"""Real printing on Windows. The printers are made by .github/workflows/agent-windows.yml:
a label printer whose port leads to this test, and a PDF printer that writes to a file.

They run only where PRINT_RELAY_PDF_OUT says which file that is."""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest

from test_agent import AGENT, AgentCase, agent

OUT = os.environ.get("PRINT_RELAY_PDF_OUT")
LABELS, PAPER = "Relay Étiquettes", "Relay PDF"
LABEL_PORT = 9107


def make_pdf(width, height, pages=1):
	"""Pages of this size in mm with a line of text at the top and at the bottom."""
	width, height = width * 72 / 25.4, height * 72 / 25.4
	kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(pages))
	objects = [
		"<< /Type /Catalog /Pages 2 0 R >>",
		f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>",
		"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
	]
	for page in range(1, pages + 1):
		text = (
			f"BT /F1 10 Tf 10 {height - 20:.0f} Td (Top {page}) Tj 0 {40 - height:.0f} Td (End {page}) Tj ET"
		)
		objects.append(
			f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width:.1f} {height:.1f}] "
			f"/Contents {len(objects) + 2} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
		)
		objects.append(f"<< /Length {len(text)} >>\nstream\n{text}\nendstream")
	out, offsets = b"%PDF-1.4\n", []
	for number, data in enumerate(objects, 1):
		offsets.append(len(out))
		out += f"{number} 0 obj\n{data}\nendobj\n".encode()
	table = "".join(f"{o:010} 00000 n \n" for o in offsets)
	size = len(objects) + 1
	trailer = f"trailer << /Size {size} /Root 1 0 R >>\nstartxref\n{len(out)}\n%%EOF\n"
	return out + f"xref\n0 {size}\n0000000000 65535 f \n{table}{trailer}".encode()


class LabelPrinter:
	def __init__(self):
		self.server = socket.create_server(("127.0.0.1", LABEL_PORT))
		self.received = []
		threading.Thread(target=self.serve, daemon=True).start()

	def serve(self):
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

	def wait(self, count, seconds=30):
		end = time.monotonic() + seconds
		while len(self.received) < count and time.monotonic() < end:
			time.sleep(0.05)
		return self.received


@unittest.skipUnless(OUT, "needs the printers of the Windows workflow")
class TestWindows(AgentCase):
	def setUp(self):
		super().setUp()
		self.real = agent.WindowsPrinters(self.folder)
		if os.path.exists(OUT):
			os.unlink(OUT)

	def save(self, name, data):
		path = os.path.join(self.folder, name)
		with open(path, "wb") as f:
			f.write(data)
		return path

	def printed_pdf(self, seconds=60):
		from pypdf import PdfReader

		end = time.monotonic() + seconds
		while True:
			try:
				return PdfReader(OUT)
			except Exception:
				if time.monotonic() > end:
					raise
				time.sleep(0.2)

	def test_list(self):
		self.assertLessEqual({LABELS, PAPER}, set(self.real.list()))

	def test_every_byte_reaches_a_label_printer(self):
		printer = LabelPrinter()
		self.addCleanup(printer.server.close)
		data = b"^XA^FD\xc3\x89^FS^XZ" + bytes(range(256)) * 50
		self.real.raw(LABELS, self.save("a.raw", data), 2, "Étiquette 1")
		self.assertEqual(printer.wait(2), [data, data])

	def test_unknown_printer(self):
		for kind, data in (("raw", b"x"), ("pdf", make_pdf(100, 100))):
			with self.subTest(kind), self.assertRaises(agent.PrintError) as caught:
				getattr(self.real, kind)("No Such Printer", self.save("a." + kind, data), 1, [])
			print(kind, "to an unknown printer:", caught.exception)

	def test_pdf(self):
		for name, page, count, copies, options in (
			("A4", (210, 297), 3, 1, []),
			("copies", (210, 297), 1, 2, []),
			("receipt", (72, 180), 1, 1, []),
			("receipt noscale", (72, 180), 1, 1, ["noscale"]),
		):
			with self.subTest(name):
				start = time.monotonic()
				self.real.pdf(PAPER, self.save("a.pdf", make_pdf(*page, count)), copies, options)
				took = time.monotonic() - start
				result = self.printed_pdf()
				sizes = [tuple(round(float(v) * 25.4 / 72) for v in p.mediabox[2:]) for p in result.pages]
				print(f"{name}: {took:.1f} s, pages {sizes}, text {[p.extract_text() for p in result.pages]}")
				self.assertEqual(len(result.pages), count * copies)
			if os.path.exists(OUT):
				os.unlink(OUT)

	def test_damaged_pdf(self):
		for name, data in (("cut off", make_pdf(100, 100)[:200]), ("empty", b"")):
			with self.subTest(name):
				start = time.monotonic()
				with self.assertRaises(agent.PrintError) as caught:
					self.real.pdf(PAPER, self.save("a.pdf", data), 1, [])
				print(f"{name}: {caught.exception} ({time.monotonic() - start:.1f} s)")

	def test_the_viewer_is_found_under_any_name(self):
		viewer = self.real.find_viewer()
		self.save("SumatraPDF-9.9-64-install.exe", b"")
		self.assertEqual(self.real.find_viewer(), viewer)
		self.save("SumatraPDF-9.9-64.exe", b"")
		self.assertEqual(os.path.basename(self.real.find_viewer()), "SumatraPDF-9.9-64.exe")

	def start(self, *args):
		process = subprocess.Popen(
			[sys.executable, os.path.join(self.folder, "agent.py"), *args],
			stdout=subprocess.PIPE,
			stderr=subprocess.STDOUT,
		)
		self.addCleanup(process.wait)
		self.addCleanup(process.stdout.close)
		self.addCleanup(process.kill)
		return process

	def test_the_whole_agent(self):
		printer = LabelPrinter()
		self.addCleanup(printer.server.close)
		shutil.copy(AGENT, self.folder)
		with open(os.path.join(self.folder, "config.json"), "w") as f:
			json.dump({"site": self.site.url, "api_key": "key", "api_secret": "secret"}, f)
		self.site.add("L:1", b"^XA^XZ", kind="raw", printer=LABELS, title="Ä 1")
		self.site.add("P:1", make_pdf(210, 297), printer=PAPER)
		self.site.add("X:1", printer="No Such Printer")
		first = self.start()
		end = time.monotonic() + 60
		while len(self.site.results) < 3 and time.monotonic() < end:
			time.sleep(0.05)
		self.assertEqual(self.start().wait(20), 3, "a second agent has to refuse")
		first.kill()
		first.wait()
		self.assertEqual(
			{r["job"]: r["status"] for r in self.site.results},
			{"L:1": "done", "P:1": "done", "X:1": "failed"},
		)
		self.assertEqual(printer.wait(1), [b"^XA^XZ"])
		self.assertEqual(len(self.printed_pdf().pages), 1)
		self.assertIn(LABELS, self.site.polls[0]["printers"])
		self.assertTrue(self.site.polls[0]["platform"].startswith("Windows"))
		left = [n for n in os.listdir(self.folder) if n.startswith(".")]
		self.assertEqual(left, [])
		# It starts again although it was stopped without a warning.
		again = self.start("--once")
		self.assertEqual(again.wait(30), 0)
		listed = self.start("--list-printers")
		self.assertIn(PAPER, listed.communicate(timeout=30)[0].decode(errors="replace"))


if __name__ == "__main__":
	unittest.main()

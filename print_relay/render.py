"""Turns a document into the bytes a printer needs."""

from contextlib import contextmanager
from io import BytesIO

import frappe
from frappe import _
from frappe.translate import print_language
from frappe.utils import flt, now_datetime

from print_relay.roll import POINTS_PER_MM, cut_roll

# Long enough for any receipt. PDF pages may not be longer than 5080 mm.
ROLL_LENGTH_MM = 3000
ROLL_ENDS = "100mm"


def render(job) -> tuple[str, bytes]:
	"""Return "PDF" or "Raw" and the bytes to send."""
	printer = frappe.get_cached_doc("Station Printer", job.printer)
	if job.test:
		return test_page(job.test, printer)

	doc = frappe.get_doc(job.reference_doctype, job.reference_name)
	print_format = get_print_format(doc.doctype, job.print_format)
	check_docstatus(doc)
	language = (
		job.language or (print_format and print_format.default_print_language) or doc.get("language") or None
	)
	with print_language(language):
		if is_raw(print_format):
			return "Raw", render_raw(doc, print_format, printer.encoding)
		if printer.connection == "Network address":
			frappe.throw(
				_("{0} is reached by its network address, so it needs a raw print format").format(
					printer.name
				)
			)
		return "PDF", render_pdf(doc, job, printer)


def get_print_format(doctype: str, name: str | None = None):
	"""The Print Format document, or None for the Standard format."""
	name = name or frappe.get_meta(doctype).default_print_format
	if not name or name == "Standard":
		return None
	print_format = frappe.get_cached_doc("Print Format", name)
	if print_format.doc_type and print_format.doc_type != doctype:
		frappe.throw(_("The print format {0} is not for {1}").format(name, _(doctype)))
	return print_format


def is_raw(print_format) -> bool:
	"""Whether the format holds printer commands. A format keeps the Raw Printing mark
	when Custom Format is switched off, but then Frappe renders the Standard page."""
	return bool(
		print_format
		and print_format.raw_printing
		and (print_format.custom_format or print_format.standard == "Yes")
	)


def check_docstatus(doc) -> None:
	"""The same rule as the print dialog: drafts and cancelled documents print
	only if Print Settings allows it."""
	if not doc.meta.is_submittable:
		return
	settings = frappe.get_cached_doc("Print Settings")
	if doc.docstatus == 0 and not settings.allow_print_for_draft:
		frappe.throw(_("Print Settings does not allow printing draft documents"), frappe.PermissionError)
	if doc.docstatus == 2 and not settings.allow_print_for_cancelled:
		frappe.throw(_("Print Settings does not allow printing cancelled documents"), frappe.PermissionError)


def render_raw(doc, print_format, encoding: str | None) -> bytes:
	from frappe.www.printview import get_rendered_template, validate_print_permission

	# Version 15 leaves this question to the caller, version 16 asks it itself.
	if not frappe.flags.ignore_print_permissions:
		validate_print_permission(doc)
	text = get_rendered_template(doc=doc, print_format=print_format, meta=doc.meta)
	if not text.strip():
		frappe.throw(_("The print format {0} gave an empty page").format(print_format.name))
	return text.encode(encoding or "UTF-8", errors="replace")


def render_pdf(doc, job, printer) -> bytes:
	# A roll is one long page, so there is nothing to repeat. As a repeated header, the
	# letter head would be put into the margin of the page.
	settings = {"repeat_header_footer": 0} if printer.paper == "Receipt roll" else None
	with print_settings(settings):
		pdf = frappe.get_print(
			doc.doctype,
			doc.name,
			job.print_format or None,
			doc=doc,
			as_pdf=True,
			letterhead=job.letter_head or None,
			no_letterhead=job.no_letterhead,
			pdf_options=page_options(printer),
		)
	if printer.paper == "Receipt roll":
		pdf = cut_roll(pdf, flt(printer.margin))
		if not pdf:
			frappe.throw(_("The print format gave an empty page"))
		check_width(pdf, printer)
	return pdf


@contextmanager
def print_settings(settings: dict | None):
	"""The only way to pass settings that versions 15 and 16 have in common."""
	previous = frappe.local.form_dict.get("settings")
	frappe.local.form_dict.settings = settings
	try:
		yield
	finally:
		frappe.local.form_dict.settings = previous


def check_width(pdf: bytes, printer) -> None:
	"""Formats made with the designer have a paper size of their own. Office paper on a
	receipt roll would be cut off or too small to read."""
	from pypdf import PdfReader

	width = float(PdfReader(BytesIO(pdf)).pages[0].mediabox.width) / POINTS_PER_MM
	if width > flt(printer.paper_width) * 1.25:
		frappe.throw(
			_(
				"This print format is {0} mm wide, but the paper of {1} is {2} mm wide. Choose another format."
			).format(round(width), printer.name, round(flt(printer.paper_width)))
		)


def page_options(printer) -> dict:
	if printer.paper not in ("Receipt roll", "Custom size"):
		return {}
	height = ROLL_LENGTH_MM if printer.paper == "Receipt roll" else flt(printer.paper_height)
	margin = f"{flt(printer.margin)}mm"
	# Some formats have a header or footer of their own, which wkhtmltopdf puts into the
	# margin. On a roll it can be as large as they need, for what stays empty is cut off.
	ends = ROLL_ENDS if printer.paper == "Receipt roll" else margin
	return {
		"page-width": f"{flt(printer.paper_width)}mm",
		"page-height": f"{height}mm",
		"margin-top": ends,
		"margin-bottom": ends,
		"margin-left": margin,
		"margin-right": margin,
	}


def test_page(kind: str, printer) -> tuple[str, bytes]:
	lines = ["Print Relay", "This printer works.", printer.name, str(now_datetime())[:16]]
	if kind == "Label":
		fields = "".join(f"^FO30,{30 + i * 50}^A0N,34,34^FD{zpl(line)}^FS" for i, line in enumerate(lines))
		return "Raw", f"^XA^CI28{fields}^XZ".encode()
	if kind == "Receipt":
		text = "\r\n".join(lines).encode("ascii", "replace")
		return "Raw", b"\x1b@" + text + b"\r\n" * 5 + b"\x1dV\x42\x00"  # reset, text, feed, cut
	return "PDF", test_pdf(lines, printer)


def zpl(text: str) -> str:
	return text.replace("^", " ").replace("~", " ")


def test_pdf(lines: list[str], printer) -> bytes:
	width, height = 210.0, 297.0
	if printer.paper != "As in Print Settings":
		width = flt(printer.paper_width)
		height = flt(printer.paper_height) if printer.paper == "Custom size" else 45.0
	width, height = width * POINTS_PER_MM, height * POINTS_PER_MM

	def escape(text):
		text = text.encode("cp1252", "replace").decode("cp1252")
		return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

	size = max(6, min(14, width / 16))
	body = f"BT /F1 {size:.1f} Tf {size * 1.4:.1f} TL {size:.1f} {height - size * 2:.1f} Td "
	body += " ".join(f"({escape(line)}) Tj T*" for line in lines) + " ET"
	stream = body.encode("cp1252")
	page = f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width:.1f} {height:.1f}] /Contents 4 0 R "
	page += "/Resources << /Font << /F1 5 0 R >> >> >>"
	objects = [
		b"<< /Type /Catalog /Pages 2 0 R >>",
		b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
		page.encode(),
		b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
		b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
	]
	out, offsets = b"%PDF-1.4\n", []
	for number, data in enumerate(objects, 1):
		offsets.append(len(out))
		out += b"%d 0 obj\n%s\nendobj\n" % (number, data)
	start = len(out)
	out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
	out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
	return out + b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)

from io import BytesIO
from unittest.mock import patch

import frappe
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
	ArrayObject,
	DecodedStreamObject,
	DictionaryObject,
	FloatObject,
	NameObject,
)

from print_relay import render
from print_relay.roll import POINTS_PER_MM, cut_roll, find_marks
from print_relay.tests.utils import TestCase

WHITE_PAPER = "1 1 1 rg 0 0 200 1000 re f 0 g "


def make_pdf(*pages: str, form: dict | None = None) -> bytes:
	"""Pages of 200 x 1000 points that hold these drawing commands. /F1 is a font, /Im1 a
	picture and /Fm1 a drawing that is kept separately."""
	writer = PdfWriter()

	def stream(data: str, **entries):
		out = DecodedStreamObject()
		out.set_data(data.encode())
		out.update({NameObject(f"/{key}"): value for key, value in entries.items()})
		return writer._add_object(out)

	def numbers(*values):
		return ArrayObject(FloatObject(v) for v in values)

	font = DictionaryObject(
		{
			NameObject("/Type"): NameObject("/Font"),
			NameObject("/Subtype"): NameObject("/Type1"),
			NameObject("/BaseFont"): NameObject("/Helvetica"),
		}
	)
	drawings = DictionaryObject({NameObject("/Im1"): stream("", Subtype=NameObject("/Image"))})
	if form:
		drawings[NameObject("/Fm1")] = stream(
			form["commands"],
			Subtype=NameObject("/Form"),
			BBox=numbers(*form["box"]),
			Matrix=numbers(*form["matrix"]),
		)
	for commands in pages:
		page = writer.add_blank_page(200, 1000)
		page[NameObject("/Contents")] = stream(commands)
		page[NameObject("/Resources")] = DictionaryObject(
			{
				NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
				NameObject("/XObject"): drawings,
			}
		)
	out = BytesIO()
	writer.write(out)
	return out.getvalue()


def extent(page, reader):
	"""The lowest and the highest point that is drawn on."""
	marks = find_marks(page, reader)
	return (min(low for low, _ in marks), max(high for _, high in marks)) if marks else None


class TestRoll(TestCase):
	def assert_marks(self, commands: str, expected, **options):
		reader = PdfReader(BytesIO(make_pdf(commands, **options)))
		marks = extent(reader.pages[0], reader)
		self.assertEqual(marks and tuple(round(m, 1) for m in marks), expected)

	def test_boxes_and_lines(self):
		self.assert_marks("0 g 10 800 50 20 re f", (800, 820))
		self.assert_marks("0 G 10 900 m 90 300 l S 10 500 5 5 re S", (300, 900))

	def test_white_is_not_printed(self):
		self.assert_marks(WHITE_PAPER, None)
		self.assert_marks(WHITE_PAPER + "10 800 50 20 re f", (800, 820))
		self.assert_marks("0 0 0 0 k 0 0 200 1000 re f", None)
		self.assert_marks("0 0 200 1000 re n", None)
		# But a white box may have a black border.
		self.assert_marks("1 g 0 100 200 200 re B", (100, 300))

	def test_text(self):
		self.assert_marks("BT /F1 10 Tf 20 700 Td (Hello) Tj ET", (697, 710))
		self.assert_marks("BT /F1 10 Tf 20 TL 20 700 Td (One) Tj T* (Two) Tj (Three) ' ET", (657, 710))
		self.assert_marks("BT /F1 10 Tf 0 700 TD 0 -30 TD (One) Tj T* [(T) 20 (wo)] TJ ET", (637, 680))
		self.assert_marks("BT /F1 10 Tf 2 0 0 2 20 700 Tm (Hello) Tj ET", (694, 720))

	def test_text_that_runs_downwards(self):
		self.assert_marks("BT /F1 10 Tf 0 -1 1 0 50 700 Tm (ABCDE) Tj ET", (650, 700))

	def test_moved_and_scaled(self):
		self.assert_marks("q 0.5 0 0 0.5 0 100 cm 0 0 10 100 re f Q 0 900 1 1 re f", (100, 901))

	def test_only_what_is_inside_the_clip(self):
		self.assert_marks("q 0 600 100 50 re W n 0 0 100 1000 re f Q", (600, 650))
		self.assert_marks("q 0 600 100 50 re W n 0 0 9 9 re f Q 0 700 9 9 re f", (700, 709))
		self.assert_marks("0 -500 100 700 re f", (0, 200))

	def test_pictures(self):
		self.assert_marks("q 50 0 0 40 10 500 cm /Im1 Do Q", (500, 540))
		self.assert_marks("/NoSuchPicture Do", None)

	def test_drawings_inside_the_drawing(self):
		form = {"commands": "0 -50 100 400 re f", "box": (0, 0, 100, 100), "matrix": (1, 0, 0, 1, 0, 300)}
		self.assert_marks("/Fm1 Do", (300, 400), form=form)
		self.assert_marks("q 1 0 0 1 0 50 cm /Fm1 Do Q", (350, 450), form=form)

	def test_the_cut(self):
		pdf = cut_roll(make_pdf(WHITE_PAPER + "0 g 10 880 50 20 re f 10 500 50 20 re f"), margin_mm=10)
		reader = PdfReader(BytesIO(pdf))
		(page,) = reader.pages
		margin = 10 * POINTS_PER_MM
		for box in (page.mediabox, page.cropbox):
			for value, expected in zip(box, (0, 0, 200, 400 + 2 * margin), strict=True):
				self.assertAlmostEqual(float(value), expected, places=1)
		low, high = extent(page, reader)
		self.assertAlmostEqual(low, margin, places=1)
		self.assertAlmostEqual(high, margin + 400, places=1)

	def test_a_footer_at_the_end_of_the_page_moves_up(self):
		drawn = "0 g 0 780 200 200 re f q 100 0 0 50 0 700 cm /Im1 Do Q 5 10 100 20 re f"
		reader = PdfReader(BytesIO(cut_roll(make_pdf(WHITE_PAPER + drawn), margin_mm=3)))
		(page,) = reader.pages
		margin, gap = 3 * POINTS_PER_MM, 5 * POINTS_PER_MM
		# 280 points of text and picture, a short gap, and a footer of 20.
		self.assertAlmostEqual(float(page.mediabox.height), 280 + gap + 20 + 2 * margin, places=1)
		low, high = extent(page, reader)
		self.assertAlmostEqual(low, margin, places=1)
		self.assertAlmostEqual(high, margin + 300 + gap, places=1)

	def test_office_paper_is_refused_on_a_roll(self):
		pdf = make_pdf("0 0 9 900 re f")  # 200 points are 70.6 mm
		render.check_width(pdf, frappe._dict(name="Roll", paper_width=58))
		with self.assertRaises(frappe.ValidationError):
			render.check_width(pdf, frappe._dict(name="Roll", paper_width=50))

	def test_never_shorter_than_wide(self):
		reader = PdfReader(BytesIO(cut_roll(make_pdf("0 0 9 9 re f"), margin_mm=0)))
		(page,) = reader.pages
		self.assertEqual([float(v) for v in page.mediabox], [0, 0, 200, 200])
		self.assertEqual(extent(page, reader), (191, 200))

	def test_empty_pages_are_left_out(self):
		self.assertIsNone(cut_roll(make_pdf(WHITE_PAPER, ""), margin_mm=3))
		pdf = cut_roll(make_pdf(WHITE_PAPER, "0 0 9 900 re f"), margin_mm=3)
		self.assertEqual(len(PdfReader(BytesIO(pdf)).pages), 1)

	def test_what_the_pdf_engine_is_asked_for(self):
		printer = frappe._dict(name="Roll", paper="Receipt roll", paper_width=80, paper_height=0, margin=3)
		doc = frappe._dict(doctype="ToDo", name="1")
		job = frappe._dict(print_format=None, letter_head=None, no_letterhead=0)
		with patch("frappe.get_print", return_value=make_pdf("0 100 9 800 re f")) as get_print:
			pdf = render.render_pdf(doc, job, printer)
			options = get_print.call_args.kwargs["pdf_options"]
			self.assertEqual((options["page-width"], options["page-height"]), ("80.0mm", "3000mm"))
			self.assertEqual(options["margin-left"], "3.0mm")
			height = float(PdfReader(BytesIO(pdf)).pages[0].mediabox.height)
			self.assertAlmostEqual(height, 800 + 6 * POINTS_PER_MM, places=1)

			# Other printers get the PDF as it is.
			for paper, expected in (("As in Print Settings", {}), ("Custom size", "50.0mm")):
				printer.update({"paper": paper, "paper_width": 100, "paper_height": 50})
				self.assertEqual(render.render_pdf(doc, job, printer), get_print.return_value)
				options = get_print.call_args.kwargs["pdf_options"]
				self.assertEqual(options.get("page-height") if options else {}, expected)

		with patch("frappe.get_print", return_value=make_pdf(WHITE_PAPER)):
			printer.paper = "Receipt roll"
			self.assertRaises(frappe.ValidationError, render.render_pdf, doc, job, printer)

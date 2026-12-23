"""Cuts PDF pages just above the first and below the last thing that is printed on them.

A receipt printer needs a page as long as the receipt, but most PDF engines want to
know the length beforehand. So they get a page that is long enough for any receipt,
and it is cut to size here. This follows the drawing commands of the page instead of
turning it into a picture, which would need additional software on the server.
"""

from io import BytesIO

POINTS_PER_MM = 72 / 25.4
IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
# More empty paper than this has no meaning on a receipt. It is there because a footer
# is kept at the end of the page, so the footer moves up.
LONGEST_GAP = 150 * POINTS_PER_MM
SHORT_GAP = 5 * POINTS_PER_MM


def cut_roll(pdf: bytes, margin_mm: float) -> bytes | None:
	"""Returns None if nothing is drawn on any page."""
	from pypdf import PdfReader, PdfWriter, Transformation
	from pypdf.generic import RectangleObject

	reader, writer = PdfReader(BytesIO(pdf)), PdfWriter()
	margin = margin_mm * POINTS_PER_MM
	for page in reader.pages:
		blocks = find_blocks(find_marks(page, reader))
		if not blocks:
			continue
		if len(blocks) > 1:
			page, blocks = close_gaps(page, blocks)
		left, _, right, top = (float(v) for v in page.mediabox)
		width = right - left
		# Frappe leaves 15 mm free above the text for wkhtmltopdf, whatever it is told.
		top = min(top, blocks[0][1] + margin)
		# Print systems like to turn a page that is wider than it is long.
		bottom = min(blocks[-1][0] - margin, top - width)
		page.add_transformation(Transformation().translate(-left, -bottom))
		size = RectangleObject((0, 0, width, top - bottom))
		page.mediabox = page.cropbox = page.trimbox = page.bleedbox = page.artbox = size
		writer.add_page(page)
	if not writer.pages:
		return None
	out = BytesIO()
	writer.write(out)
	return out.getvalue()


def close_gaps(page, blocks: list[tuple[float, float]]):
	"""A page on which the blocks follow each other closely, and where they are now."""
	from pypdf import PageObject, Transformation
	from pypdf.generic import RectangleObject

	left, bottom, right, top = (float(v) for v in page.mediabox)
	short = PageObject.create_blank_page(width=right - left, height=top - bottom)
	moved, end = [], blocks[0][1] - bottom
	for low, high in blocks:
		up = end - high
		# Only this block is copied: pypdf leaves out what is outside of these boxes.
		page.cropbox = page.trimbox = RectangleObject(
			(left, low - SHORT_GAP / 2, right, high + SHORT_GAP / 2)
		)
		short.merge_transformed_page(page, Transformation().translate(-left, up))
		moved.append((low + up, high + up))
		end = low + up - SHORT_GAP
	return short, moved


def find_blocks(marks: list[tuple[float, float]]) -> list[tuple[float, float]]:
	"""The parts of the page that have a very long gap between them, from top to bottom."""
	blocks = []
	for low, high in sorted(marks, key=lambda mark: -mark[1]):
		if blocks and blocks[-1][0] - high <= LONGEST_GAP:
			blocks[-1] = (min(low, blocks[-1][0]), blocks[-1][1])
		else:
			blocks.append((low, high))
	return blocks


def find_marks(page, reader) -> list[tuple[float, float]]:
	"""Between which heights something is drawn, in the order of drawing."""
	contents = page.get_contents()
	if contents is None:
		return []
	pen = Pen(reader)
	bottom, top = (float(page.mediabox[i]) for i in (1, 3))
	pen.follow(contents, page.get("/Resources"), IDENTITY, (bottom, top))
	return pen.marks


class Pen:
	FILL = (b"f", b"F", b"f*")
	PAINT = (*FILL, b"S", b"s", b"B", b"B*", b"b", b"b*")
	SHOW_TEXT = (b"Tj", b"TJ", b"'", b'"')
	NEXT_LINE = (b"T*", b"'", b'"')

	def __init__(self, reader):
		self.reader = reader
		self.marks = []

	def touch(self, heights, clip) -> None:
		"""Something was drawn between these heights, but only what is inside the clip shows."""
		low, high = max(min(heights), clip[0]), min(max(heights), clip[1])
		if low <= high:
			self.marks.append((low, high))

	def follow(self, stream, resources, matrix, clip, depth=0) -> None:
		from pypdf.generic import ContentStream

		white, font_size, leading, saved = False, 0.0, 0.0, []
		line, path, clipping, bytes_per_letter = IDENTITY, [], False, 1
		for operands, operator in ContentStream(stream, self.reader, "bytes").operations:
			if operator == b"q":
				saved.append((matrix, clip, white, font_size, leading))
			elif operator == b"Q":
				if saved:
					matrix, clip, white, font_size, leading = saved.pop()
			elif operator == b"cm":
				matrix = multiply(operands, matrix)

			elif operator == b"re":
				x, y, width, height = (float(o) for o in operands)
				path += [y_of(matrix, a, b) for a in (x, x + width) for b in (y, y + height)]
			elif operator in (b"m", b"l", b"c", b"v", b"y"):
				path += [y_of(matrix, operands[i], operands[i + 1]) for i in range(0, len(operands) - 1, 2)]
			elif operator in (b"W", b"W*"):
				clipping = True
			elif operator in self.PAINT or operator == b"n":
				if path:
					# White boxes, such as the background of the page, leave no mark.
					if operator != b"n" and not (white and operator in self.FILL):
						self.touch(path, clip)
					if clipping:
						clip = (max(clip[0], min(path)), min(clip[1], max(path)))
				path, clipping = [], False

			elif operator in (b"g", b"rg", b"k", b"sc", b"scn"):
				white = is_white(operator, operands)

			elif operator == b"BT":
				line = IDENTITY
			elif operator == b"Tm":
				line = tuple(float(o) for o in operands)
			elif operator in (b"Td", b"TD"):
				x, y = (float(o) for o in operands)
				line = multiply((1, 0, 0, 1, x, y), line)
				leading = -y if operator == b"TD" else leading
			elif operator == b"TL":
				leading = float(operands[0])
			elif operator == b"Tf":
				font_size = abs(float(operands[1]))
				font = find(resources, "/Font", operands[0])
				bytes_per_letter = 2 if font and font.get("/Subtype") == "/Type0" else 1

			elif operator == b"INLINE IMAGE":
				self.touch(unit_square(matrix), clip)
			elif operator == b"Do":
				self.draw(operands[0], resources, matrix, clip, depth)

			if operator in self.NEXT_LINE:
				line = multiply((1, 0, 0, 1, 0, -leading), line)
			if operator in self.SHOW_TEXT:
				here = multiply(line, matrix)
				# Some letters reach below their line. And text may run downwards. How long it
				# is depends on the font, but hardly any letter is wider than it is high.
				length = count_bytes(operands[-1]) / bytes_per_letter * font_size
				ends, edges = (0, length), (-0.3 * font_size, font_size)
				self.touch([y_of(here, x, y) for x in ends for y in edges], clip)

	def draw(self, name, resources, matrix, clip, depth) -> None:
		"""A picture, or a drawing that is kept separately."""
		drawing = find(resources, "/XObject", name)
		if drawing is None:
			return
		if drawing.get("/Subtype") != "/Form":
			self.touch(unit_square(matrix), clip)
			return
		if depth >= 10:
			return
		if "/Matrix" in drawing:
			matrix = multiply(drawing["/Matrix"], matrix)
		if "/BBox" in drawing:
			x1, y1, x2, y2 = (float(v) for v in drawing["/BBox"])
			box = [y_of(matrix, x, y) for x in (x1, x2) for y in (y1, y2)]
			clip = (max(clip[0], min(box)), min(clip[1], max(box)))
		self.follow(drawing, drawing.get("/Resources", resources), matrix, clip, depth + 1)


def find(resources, kind: str, name: str):
	try:
		return resources.get_object()[kind].get_object()[name].get_object()
	except (AttributeError, KeyError, TypeError):
		return None


def count_bytes(shown) -> int:
	parts = shown if isinstance(shown, list) else [shown]
	return sum(len(part) for part in parts if isinstance(part, bytes | str))


def y_of(matrix, x, y) -> float:
	return matrix[1] * float(x) + matrix[3] * float(y) + matrix[5]


def unit_square(matrix) -> list[float]:
	return [y_of(matrix, x, y) for x in (0, 1) for y in (0, 1)]


def multiply(m, n) -> tuple:
	a, b, c, d, e, f = (float(v) for v in m)
	return (
		a * n[0] + b * n[2],
		a * n[1] + b * n[3],
		c * n[0] + d * n[2],
		c * n[1] + d * n[3],
		e * n[0] + f * n[2] + n[4],
		e * n[1] + f * n[3] + n[5],
	)


def is_white(operator: bytes, operands) -> bool:
	values = [float(o) for o in operands if isinstance(o, int | float)]
	if operator == b"k" or (operator in (b"sc", b"scn") and len(values) == 4):
		return bool(values) and all(v <= 0 for v in values)
	if operator in (b"sc", b"scn") and len(values) != 3:
		return False  # one number may be an amount of ink as well as an amount of light
	return bool(values) and all(v >= 1 for v in values)

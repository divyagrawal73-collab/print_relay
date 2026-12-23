"""Tells an agent that there is something to do, without bothering Frappe.

Each station has a tiny public file with a number in it. The web server hands it
out by itself, so an agent can look at it every other second at no cost to the
site, and asks for jobs only when the number has changed. The number means nothing
and the name of the file cannot be guessed. An agent that cannot see the file, for
example because of an unusual web server, simply asks more often.
"""

import os
import tempfile
import time

import frappe


def ring(station: str) -> None:
	"""Ring once the change that the agent should see has been saved."""
	name = frappe.db.get_value("Print Station", station, "bell")
	if name:
		path = _path(name)
		frappe.db.after_commit.add(lambda: _write(path))


def look(name: str | None) -> dict | None:
	"""Where the agent finds the bell, and the number that is on it now."""
	if not name:
		return None
	path = _path(name)
	number = _read(path)
	if number is None:
		_write(path)
		number = _read(path)
	return {"path": f"/files/{os.path.basename(path)}", "number": number}


def remove(name: str | None) -> None:
	if name and os.path.exists(_path(name)):
		os.unlink(_path(name))


def _path(name: str) -> str:
	# Letters and digits only, so a name cannot lead to another folder.
	if not name.isalnum():
		raise ValueError("Not the name of a bell")
	return os.path.abspath(frappe.get_site_path("public", "files", f"print-relay-{name}.txt"))


def _read(path: str) -> int | None:
	try:
		with open(path) as f:  # nosemgrep
			return int(f.read())
	except (FileNotFoundError, ValueError):
		return None


def _write(path: str) -> None:
	fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".print-relay-")
	try:
		with os.fdopen(fd, "w") as f:
			f.write(str(time.time_ns()))
		os.chmod(tmp, 0o644)  # the web server runs as another user
		os.replace(tmp, path)
	except BaseException:
		os.unlink(tmp)
		raise

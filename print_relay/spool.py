"""Files waiting to be printed.

They live in a folder of their own inside the site's private files, not as File
documents: they exist for seconds, belong in no backup and nobody should browse them.
"""

import os
import tempfile
import time
from contextlib import suppress

import frappe


def _path(job: str) -> str:
	if not job.isalnum():
		raise ValueError("Not a job name")
	folder = frappe.get_site_path("private", "print_relay")
	os.makedirs(folder, mode=0o700, exist_ok=True)
	return os.path.join(folder, job)


def write(job: str, content: bytes) -> None:
	path = _path(job)
	fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".")
	try:
		with os.fdopen(fd, "wb") as f:
			f.write(content)
		os.replace(tmp, path)
	except BaseException:
		os.unlink(tmp)
		raise


def read(job: str) -> bytes | None:
	try:
		with open(_path(job), "rb") as f:  # nosemgrep
			return f.read()
	except FileNotFoundError:
		return None


def exists(job: str) -> bool:
	return os.path.exists(_path(job))


def delete(job: str) -> None:
	with suppress(FileNotFoundError):
		os.unlink(_path(job))


def clean(older_than_days: float) -> None:
	"""Remove what was left behind, for example by a site restored from a backup."""
	folder = os.path.dirname(_path("x"))
	limit = time.time() - older_than_days * 86400
	for entry in os.scandir(folder):
		if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < limit:
			os.unlink(entry.path)

import frappe


def extend_bootinfo(bootinfo):
	"""Tell the desk whether there is a printer to offer."""
	bootinfo.print_relay = {
		"ready": bool(
			frappe.db.exists("DocType", "Station Printer")
			and frappe.db.exists("Station Printer", {"enabled": 1})
		)
	}


def has_app_permission() -> bool:
	"""Only managers set up printers. Everybody else finds the command in their documents."""
	return "System Manager" in frappe.get_roles()

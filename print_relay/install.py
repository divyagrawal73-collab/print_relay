import frappe

# Agents sign in as this user, which has no role and so can do nothing except ask
# for the jobs of its own station. example.com is reserved: nobody can receive its mail.
STATION_USER = "print-relay-station@example.com"


def after_install():
	create_station_user()


def before_uninstall():
	frappe.db.set_single_value("Print Relay Settings", "station_user", None)
	for station in frappe.get_all("Print Station", pluck="name"):
		frappe.db.set_value("Print Station", station, "user", None)
	frappe.delete_doc("User", STATION_USER, ignore_missing=True, ignore_permissions=True, force=True)


def create_station_user() -> str:
	if not frappe.db.exists("User", STATION_USER):
		user = frappe.new_doc("User")
		user.update(
			{
				"email": STATION_USER,
				"first_name": "Print Relay Station",
				"user_type": "Website User",
				"send_welcome_email": 0,
				"enabled": 1,
			}
		)
		user.flags.no_welcome_mail = True
		user.insert(ignore_permissions=True)
	frappe.db.set_single_value("Print Relay Settings", "station_user", STATION_USER)
	return STATION_USER

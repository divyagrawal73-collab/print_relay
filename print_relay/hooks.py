app_name = "print_relay"
app_title = "Print Relay"
app_publisher = "Print Relay"
app_description = "Print documents straight to your printers, without the print dialog"
app_email = "305712058+divyagrawal73-collab@users.noreply.github.com"
app_license = "gpl-3.0"
app_logo_url = "/assets/print_relay/images/print-relay-logo.svg"

add_to_apps_screen = [
	{
		"name": "print_relay",
		"logo": "/assets/print_relay/images/print-relay-logo.svg",
		"title": "Print Relay",
		"route": "/app/print-relay",
		"has_permission": "print_relay.boot.has_app_permission",
	}
]

app_include_js = "print_relay.bundle.js"
page_js = {"print": "public/js/print_page.js"}
extend_bootinfo = "print_relay.boot.extend_bootinfo"

after_install = "print_relay.install.after_install"
before_uninstall = "print_relay.install.before_uninstall"

auth_hooks = ["print_relay.api.agent.guard"]

# The list of print jobs is a log. It must not stop anybody from deleting a document.
ignore_links_on_delete = ["Print Relay Job"]

doc_events = {
	"*": {
		"after_insert": "print_relay.rules.on_event",
		"on_update": "print_relay.rules.on_event",
		"on_submit": "print_relay.rules.on_event",
		"on_update_after_submit": "print_relay.rules.on_event",
		"on_cancel": "print_relay.rules.on_event",
	}
}

scheduler_events = {"cron": {"* * * * *": ["print_relay.jobs.tidy"]}}

# Days to keep the list of finished jobs. Can be changed in Log Settings.
default_log_clearing_doctypes = {"Print Relay Job": 30}

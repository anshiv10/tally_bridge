app_name = "tally_bridge"
app_title = "Tally Bridge"
app_publisher = "Anshiv Dixit"
app_description = "Sync ERPNext accounting entries to TallyPrime and record employee working hours automatically"
app_email = "anshivdixit@example.com"
app_license = "mit"
required_apps = ["erpnext"]

# Activity ping for automatic working hours (loads on every desk page)
app_include_js = "/assets/tally_bridge/js/activity_tracker.js"

# "Tally" buttons on the documents that sync
doctype_js = {
    "Sales Invoice": "public/js/tally_buttons.js",
    "Purchase Invoice": "public/js/tally_buttons.js",
    "Payment Entry": "public/js/tally_buttons.js",
    "Journal Entry": "public/js/tally_buttons.js",
}

after_install = "tally_bridge.install.after_install"
after_migrate = "tally_bridge.install.after_install"

_sync = {
    "on_submit": "tally_bridge.tally.sync.on_submit",
    "on_cancel": "tally_bridge.tally.sync.on_cancel",
}
doc_events = {
    "Sales Invoice": _sync,
    "Purchase Invoice": _sync,
    "Payment Entry": _sync,
    "Journal Entry": _sync,
}

# Login / logout create Employee Checkin IN / OUT
on_session_creation = "tally_bridge.work_hours.on_login"
on_logout = "tally_bridge.work_hours.on_logout"

scheduler_events = {
    "cron": {
        # send anything still waiting for Tally (e.g. Tally was closed)
        "*/2 * * * *": ["tally_bridge.tally.sync.process_pending"],
        # close idle sessions and run the day-end safety close
        "* * * * *": ["tally_bridge.work_hours.close_idle_sessions"],
    }
}

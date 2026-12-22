app_name = "tally_bridge"
app_title = "Tally Bridge"
app_publisher = "Anshiv Dixit"
app_description = "Two-way sync and migration between ERPNext and TallyPrime"
app_email = "anshivdixit@example.com"
app_license = "mit"
required_apps = ["erpnext"]

# Activity ping for automatic working hours (does nothing until Activity Tracking Settings is enabled)
app_include_js = "/assets/tally_bridge/js/activity_tracker.js"

doctype_js = {dt: "public/js/tally_buttons.js" for dt in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry")}

after_install = "tally_bridge.install.after_install"
after_migrate = "tally_bridge.install.after_install"

_E = "tally_bridge.tally.events."
_voucher = {"on_submit": _E + "on_submit", "on_cancel": _E + "on_cancel", "on_trash": _E + "on_trash"}
_master = {"on_update": _E + "on_master_update", "on_trash": _E + "on_trash"}
doc_events = {
    **{dt: _voucher for dt in ("Sales Invoice", "Purchase Invoice", "Payment Entry", "Journal Entry")},
    **{dt: _master for dt in ("Customer", "Supplier", "Item", "Account", "Cost Center", "Warehouse", "Item Group", "UOM")},
}

for _dt in ("Sales Invoice", "Purchase Invoice"):
    doc_events[_dt] = {**_voucher, "before_validate": _E + "keep_tally_gst"}

# The link records are bookkeeping of this app; they must never stop anyone from deleting or cancelling
ignore_links_on_delete = ["Tally Link", "Tally Sync Log", "Tally Request"]
auto_cancel_exempted_doctypes = ["Tally Link", "Tally Sync Log"]

on_session_creation = "tally_bridge.work_hours.on_login"
on_logout = "tally_bridge.work_hours.on_logout"

scheduler_events = {
    "cron": {
        "*/2 * * * *": ["tally_bridge.tally.engine.tick"],
        "* * * * *": ["tally_bridge.work_hours.close_idle_sessions"],
    },
    "daily_long": ["tally_bridge.tally.engine.cleanup"],
}

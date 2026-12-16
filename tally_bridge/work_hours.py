"""Automatic working hours.

Login            -> Employee Checkin IN  + Work Session (Open)
Activity ping    -> Work Session.last_activity = now (browser sends it every few minutes,
                    only after real mouse / keyboard use)
Logout           -> Employee Checkin OUT at logout time
Idle N minutes   -> Employee Checkin OUT at the LAST ACTIVITY time (scheduler, every minute)
Activity again   -> new Employee Checkin IN (so breaks are not counted)
Day-end time     -> any session still open is closed at its last activity time
"""
import frappe
from frappe.utils import add_to_date, get_datetime, get_time, now_datetime

SETTINGS = "Activity Tracking Settings"


def _settings():
    return frappe.get_cached_doc(SETTINGS)


def _employee(user):
    if not user or user in ("Guest", "Administrator"):
        return None
    return frappe.db.get_value("Employee", {"user_id": user, "status": "Active"}, "name")


def _open_session(employee):
    return frappe.db.get_value("Work Session", {"employee": employee, "status": "Open"}, "name")


def _checkin(employee, log_type, time, reason):
    if not frappe.db.exists("DocType", "Employee Checkin"):
        return None  # HRMS not installed: Work Session still records the hours
    doc = frappe.get_doc({
        "doctype": "Employee Checkin",
        "employee": employee,
        "log_type": log_type,
        "time": time,
        "device_id": reason[:140],
    })
    doc.flags.ignore_permissions = True
    doc.insert()
    return doc.name


def _start(employee, user, reason):
    now = now_datetime()
    ck = _checkin(employee, "IN", now, reason)
    frappe.get_doc({
        "doctype": "Work Session",
        "employee": employee,
        "user": user,
        "date": now.date(),
        "status": "Open",
        "in_time": now,
        "last_activity": now,
        "start_reason": reason,
        "checkin_in": ck,
    }).insert(ignore_permissions=True)


def _end(session_name, out_time, reason):
    ws = frappe.get_doc("Work Session", session_name)
    out_time = max(get_datetime(out_time), get_datetime(ws.in_time))
    ck = _checkin(ws.employee, "OUT", out_time, reason)
    ws.update({
        "status": "Closed",
        "out_time": out_time,
        "close_reason": reason,
        "checkin_out": ck,
        "minutes_worked": int((out_time - get_datetime(ws.in_time)).total_seconds() // 60),
    })
    ws.save(ignore_permissions=True)


# ------------------------------------------------------------------ hooks
def on_login(login_manager=None):
    try:
        if not _settings().enabled:
            return
        user = getattr(login_manager, "user", None) or frappe.session.user
        emp = _employee(user)
        if emp and not _open_session(emp):
            _start(emp, user, "ERPNext Login")
    except Exception:
        frappe.log_error(title="Tally Bridge: login hours")  # never block a login


def on_logout(login_manager=None):
    try:
        if not _settings().enabled:
            return
        emp = _employee(frappe.session.user)
        ws = emp and _open_session(emp)
        if ws:
            _end(ws, now_datetime(), "ERPNext Logout")
            frappe.db.commit()
    except Exception:
        frappe.log_error(title="Tally Bridge: logout hours")


@frappe.whitelist()
def ping():
    """Called by activity_tracker.js after real mouse / keyboard activity."""
    s = _settings()
    out = {"tracked": False, "ping_minutes": s.ping_minutes or 5}
    if not s.enabled:
        return out
    user = frappe.session.user
    emp = _employee(user)
    if not emp:
        return out
    ws = _open_session(emp)
    if ws:
        frappe.db.set_value("Work Session", ws, "last_activity", now_datetime(), update_modified=False)
    else:
        _start(emp, user, "Activity resumed")
    out["tracked"] = True
    return out


def close_idle_sessions():
    s = _settings()
    if not s.enabled:
        return
    now = now_datetime()
    idle_limit = add_to_date(now, minutes=-(s.idle_minutes or 30))
    day_end = s.day_end_time and now.time() >= get_time(s.day_end_time)
    for ws in frappe.get_all("Work Session", filters={"status": "Open"},
                             fields=["name", "last_activity", "date"]):
        last = get_datetime(ws.last_activity)
        if last < idle_limit:
            _end(ws.name, last, f"No activity for {s.idle_minutes or 30} min")
        elif day_end or ws.date < now.date():
            _end(ws.name, last, "Day-end safety close")
    frappe.db.commit()

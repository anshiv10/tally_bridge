import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

SYNC_STATUS = "\nNot Synced\nQueued\nSynced\nFailed\nCancelled in Tally\nSkipped"


def _fields(insert_after):
    common = {"read_only": 1, "allow_on_submit": 1, "no_copy": 1, "print_hide": 1}
    return [
        {"fieldname": "tally_sync_section", "label": "Tally Sync", "fieldtype": "Section Break",
         "insert_after": insert_after, "collapsible": 0},
        {"fieldname": "tally_sync_status", "label": "Tally Sync Status", "fieldtype": "Select",
         "options": SYNC_STATUS, "insert_after": "tally_sync_section", "in_standard_filter": 1, **common},
        {"fieldname": "tally_voucher_no", "label": "Tally Voucher No", "fieldtype": "Data",
         "insert_after": "tally_sync_status", **common},
        {"fieldname": "tally_col_break", "fieldtype": "Column Break", "insert_after": "tally_voucher_no"},
        {"fieldname": "tally_synced_on", "label": "Last Synced On", "fieldtype": "Datetime",
         "insert_after": "tally_col_break", **common},
        {"fieldname": "tally_sync_log", "label": "Tally Sync Log", "fieldtype": "Link",
         "options": "Tally Sync Log", "insert_after": "tally_synced_on", **common},
    ]


def after_install():
    if not frappe.db.exists("Role", "Tally Connector"):
        # desk_access stays on because API keys belong to System Users; the role itself has no permission on anything
        frappe.get_doc({"doctype": "Role", "role_name": "Tally Connector", "desk_access": 1}).insert(ignore_permissions=True)
    create_custom_fields(
        {
            "Sales Invoice": _fields("remarks"),
            "Purchase Invoice": _fields("remarks"),
            "Payment Entry": _fields("remarks"),
            "Journal Entry": _fields("user_remark"),
        },
        update=True,
    )

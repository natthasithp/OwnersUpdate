import frappe


def execute():
    """only the newer images have it (Dockerfile): installing an app marks the patches it has as done. So it runs once, in `bench migrate`"""
    frappe.get_doc({"doctype": "Note", "title": "left by the custom app", "public": 1}).insert(ignore_permissions=True)

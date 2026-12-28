"""An invented company with customers and a submitted invoice, made through ERPNext itself. Runs in the container of the old version."""
import json
import sys

import frappe

frappe.init(site=sys.argv[1], sites_path=".")  # in the folder `sites`
frappe.connect()
frappe.set_user("Administrator")
frappe.flags.mute_emails = True
from frappe.desk.page.setup_wizard.setup_wizard import setup_complete  # noqa: E402

setup_complete({"currency": "USD", "full_name": "Test User", "company_name": "Invented Ltd", "timezone": "UTC", "company_abbr": "INV",
                "industry": "Manufacturing", "country": "United States", "fy_start_date": "2026-01-01", "fy_end_date": "2026-12-31",
                "language": "English", "company_tagline": "x", "email": "test@shop.example", "password": "test", "chart_of_accounts": "Standard"})
frappe.db.commit()


def make(doctype, **fields):
    return frappe.get_doc(dict(doctype=doctype, **fields)).insert(ignore_permissions=True)


for i in range(20):
    make("Customer", customer_name="Customer %d ü ไทย" % i, customer_type="Company", customer_group=frappe.db.get_value("Customer Group", {"is_group": 0}),
         territory=frappe.db.get_value("Territory", {"is_group": 0}))
bill = None
if frappe.conf.db_type != "postgres":     # there ERPNext itself (15.129, 16.60) fails to submit one: its SQL is not valid on PostgreSQL
    make("Item", item_code="hours", item_name="Hours", item_group=frappe.db.get_value("Item Group", {"is_group": 0}), stock_uom="Nos", is_stock_item=0)
    bill = make("Sales Invoice", company="Invented Ltd", customer=frappe.get_all("Customer", pluck="name")[0], posting_date="2026-06-01", due_date="2026-12-31",
                set_posting_time=1, items=[{"item_code": "hours", "qty": 3, "rate": 12.5, "income_account": "Sales - INV", "cost_center": "Main - INV"}])
    bill.submit()
frappe.get_doc({"doctype": "File", "file_name": "kept.txt", "is_private": 1, "content": "a private file"}).insert(ignore_permissions=True)
user = frappe.get_doc("User", "Administrator")
user.api_key, user.api_secret = "invented-key", "invented-secret"
user.save(ignore_permissions=True)
frappe.db.commit()
print(json.dumps({"customers": frappe.db.count("Customer"), "bill": bill and bill.name, "ledger": frappe.db.count("GL Entry")}))

"""Give the new "Maximum Shift Length" setting a real value.

WHY A PATCH
-----------
`max_shift_hours` is a new column on the KG Attendance Settings Single.
When a column is added to a Single that already exists, the column lands
with the database default (0) - the doctype default is NOT applied to the
stored row.

That matters: a maximum of 0 would refuse every punch pair, so no employee
would have a shift at all. `settings.max_shift_seconds()` also treats 0 as
"not set" and falls back to the policy default, but the settings page would
show a meaningless 0.00, so this patch writes the intended value (30 hours)
wherever the stored value is still 0/unset.

An HR who deliberately wants a different ceiling can set it in the settings
page - the patch only runs once.

WHY 30 HOURS
------------
Measured on the real punch history (Nov+Dec 2026, device truth): every
genuine shift is 24.04 hours or shorter - the night workers punch in at
20:00 and out at 08:00 the next morning - while every shift of 31.94 hours
or more is an artifact of a missing punch, where an IN was left open and
swallowed an OUT from days later. The longest shift the company says it runs
is 30 hours, so 30 sits exactly in the empty gap between the two groups.
"""
import frappe

DEFAULT_MAX_SHIFT_HOURS = 30.0


def execute():
    # The field lives on a SINGLE, so its value is stored in `tabSingles` and
    # `frappe.db.has_column("KG Attendance Settings", ...)` would raise
    # TableMissingError and abort the migration. Ask the doctype meta.
    if not frappe.get_meta("KG Attendance Settings").has_field("max_shift_hours"):
        return

    current = frappe.db.get_single_value("KG Attendance Settings", "max_shift_hours")
    try:
        current = float(current or 0)
    except (TypeError, ValueError):
        current = 0.0

    if current > 0:
        print(f"\nMaximum Shift Length already set to {current}h - left alone.")
        return

    frappe.db.set_single_value("KG Attendance Settings", "max_shift_hours",
                               DEFAULT_MAX_SHIFT_HOURS)
    frappe.db.commit()
    print(f"\nMaximum Shift Length set to {DEFAULT_MAX_SHIFT_HOURS}h.")
    print("  An IN punch is no longer paired with an OUT more than 30 hours")
    print("  later. A longer gap means a punch is missing in between, so the")
    print("  pair is reported as a missing check-out instead of being credited")
    print("  as hundreds of hours of work.")

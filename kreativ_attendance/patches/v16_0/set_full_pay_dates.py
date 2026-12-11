"""Give the new "Full Pay Dates" setting its first value.

WHY A PATCH
-----------
`full_pay_dates` is a new column on the KG Attendance Settings Single. When a
column is added to a Single that already exists, the column lands with the
database default (empty) - the doctype default is NOT applied to the stored
row. The value that matters is a POLICY decision, so it is written here
explicitly instead of relying on a default.

WHAT IT DOES
------------
On a listed date every shift is credited with the employee's ASSIGNED shift
hours (their `working_hours`), whatever the punches show. The credit is a
floor: a shift that is already longer than the assigned shift keeps its real
hours, and a credited shift creates no overtime.

2026-11-07 and 2026-11-14 were company festival days. The floor worked short
hours and the device lost punches, so the punches on those days showed 3.2h to
7.9h for people who were there all day - and for five people one punch of the
pair was missing altogether. The company decided both days are paid as full
days, so the day does not depend on how the device happened to upload.

The rule lives in attendance/full_pay.py and is applied where the shift is
built from the punches, so every rebuild reproduces it.
"""
import frappe

# The layout helper already exists in the sibling patch that moved the
# "Maximum Shift Length" field the same way.
from kreativ_attendance.patches.v16_0.set_max_shift_hours import move_field_after

DEFAULT_FULL_PAY_DATES = "2026-11-07, 2026-11-14"


def execute():
    # The field lives on a SINGLE, so its value is stored in `tabSingles` and
    # `frappe.db.has_column("KG Attendance Settings", ...)` would raise
    # TableMissingError and abort the migration. Ask the doctype meta.
    if not frappe.get_meta("KG Attendance Settings").has_field("full_pay_dates"):
        return

    current = frappe.db.get_single_value("KG Attendance Settings", "full_pay_dates")
    if current:
        print(f"\nFull Pay Dates already set to '{current}' - left alone.")
    else:
        frappe.db.set_single_value("KG Attendance Settings", "full_pay_dates",
                                   DEFAULT_FULL_PAY_DATES)
        frappe.db.commit()
        print(f"\nFull Pay Dates set to '{DEFAULT_FULL_PAY_DATES}'.")
        print("  On these days every shift is credited with the employee's")
        print("  assigned shift hours, so a short or lost punch cannot shorten")
        print("  the pay for a festival day.")

    if move_field_after("KG Attendance Settings", "full_pay_dates",
                        "max_shift_hours"):
        frappe.db.commit()
        print("  Moved the field next to 'Maximum Shift Length' in the settings form.")

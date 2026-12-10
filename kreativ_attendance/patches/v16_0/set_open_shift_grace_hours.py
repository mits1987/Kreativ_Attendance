"""Give the new "Open Shift Grace" setting a real value.

WHY A PATCH
-----------
`open_shift_grace_hours` is a new column on the KG Attendance Settings
Single. When a column is added to a Single that already exists, the column
lands with the database default (0) — the doctype default is NOT applied to
the stored row.

That matters: a grace of 0 means "every open shift is blocking", which is
exactly the behaviour the field was added to remove. On a site that has
already been migrated this value would stay 0 and every employee still at
work would hold up the month close.

So this patch writes the intended value (36 hours, which covers the 24-hour
sessions this floor runs) wherever the stored value is still 0/unset. An
HR who deliberately wants 0 back can set it again in the settings page — the
patch only runs once.
"""
import frappe

DEFAULT_GRACE_HOURS = 36.0


def execute():
    # The field lives on a SINGLE, so its value is stored in `tabSingles` and
    # there is no `tabKG Attendance Settings` table to inspect.
    # `frappe.db.has_column("KG Attendance Settings", ...)` therefore raises
    # TableMissingError and ABORTS the whole migration — which is what
    # happened: this patch never completed and `bench migrate` could not run
    # past it. The field's existence is a question for the doctype meta, not
    # for the database schema.
    if not frappe.get_meta("KG Attendance Settings").has_field("open_shift_grace_hours"):
        return

    current = frappe.db.get_single_value("KG Attendance Settings", "open_shift_grace_hours")
    try:
        current = float(current or 0)
    except (TypeError, ValueError):
        current = 0.0

    if current > 0:
        print(f"\nOpen Shift Grace already set to {current}h — left alone.")
        return

    frappe.db.set_single_value("KG Attendance Settings", "open_shift_grace_hours",
                              DEFAULT_GRACE_HOURS)
    frappe.db.commit()
    print(f"\nOpen Shift Grace set to {DEFAULT_GRACE_HOURS}h.")
    print("  An open shift (IN punch, no OUT punch) is now informational for")
    print("  this many hours, so employees who are still at work no longer")
    print("  block the month close.")

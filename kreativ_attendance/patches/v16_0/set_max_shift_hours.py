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
import json

import frappe

DEFAULT_MAX_SHIFT_HOURS = 30.0


def move_field_after(doctype: str, fieldname: str, after_fieldname: str) -> bool:
    """Put `fieldname` directly after `after_fieldname` in the form layout.

    Frappe appends a field added to an existing doctype at the END of the
    form, even when the JSON puts it somewhere else - so on a site that was
    already migrated the new field lands in the wrong section. The
    supported way to pin the layout is the `field_order` Property Setter,
    the same mechanism the Customize Form screen uses when a field is
    dragged. A fresh install reads the JSON order and needs no fix.

    Returns True when the layout changed.
    """
    meta = frappe.get_meta(doctype, cached=False)
    order = [f.fieldname for f in meta.fields]
    if fieldname not in order or after_fieldname not in order:
        return False
    if order.index(fieldname) == order.index(after_fieldname) + 1:
        return False

    order.remove(fieldname)
    order.insert(order.index(after_fieldname) + 1, fieldname)

    frappe.make_property_setter(
        {
            "doctype": doctype,
            "doctype_or_field": "DocType",
            "property": "field_order",
            "value": json.dumps(order),
        },
        is_system_generated=False,
    )
    frappe.clear_cache(doctype=doctype)
    return True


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
    else:
        frappe.db.set_single_value("KG Attendance Settings", "max_shift_hours",
                                   DEFAULT_MAX_SHIFT_HOURS)
        frappe.db.commit()
        print(f"\nMaximum Shift Length set to {DEFAULT_MAX_SHIFT_HOURS}h.")
        print("  An IN punch is no longer paired with an OUT more than 30 hours")
        print("  later. A longer gap means a punch is missing in between, so the")
        print("  pair is reported as a missing check-out instead of being credited")
        print("  as hundreds of hours of work.")

    if move_field_after("KG Attendance Settings", "max_shift_hours",
                        "open_shift_grace_hours"):
        frappe.db.commit()
        print("  Moved the field next to 'Open Shift Grace' in the settings form.")

"""Give the new "Approved Missing Punch Credits" setting its first value.

WHY A PATCH
-----------
`missing_punch_credits` is a new column on the KG Attendance Settings
Single. When a column is added to a Single that already exists, the column
lands with the database default (empty) - the doctype default is NOT applied
to the stored row. The value that matters is a POLICY decision, so it is
written here explicitly instead of relying on a default.

WHAT IT IS
----------
November 2026 had 16 shifts where the device recorded only one of the two
punches. For every one of them the device ledger, the WhatsApp message log
and the leave records agree on the same thing: the employee was at work and
the punch simply never arrived. The company ruled (2026-12-12) that each of
those shifts is paid as a FULL assigned shift, the same way the two festival
days are, so a dropped punch can never cost an employee a day's pay.

The credit is not a one-off edit of the shift table: the missing half is
created as a POLICY punch, so the pairing engine rebuilds the shift from it
every time the month is recalculated. The month can be rebuilt as often as
the device syncs and the credit never falls off.

The rule lives in attendance/missing_punch.py and is applied by
attendance/service.py::apply_missing_punch_credits. The registry is the
DECISION; the punch rows are the EXECUTION.
"""
import frappe

# The 16 blocking anomalies of November 2026, as they stood on 2026-12-12.
#
#   employee   the employee
#   date       the day the case belongs to
#   known      the punch that DID arrive - the missing half hangs off it
#   direction  the direction of the MISSING half
#   hours      the employee's assigned shift hours
#
# A missing IN sits `hours` BEFORE the known OUT; a missing OUT sits `hours`
# AFTER the known IN. See attendance/missing_punch.py.
APPROVED_CASES = [
    {"employee": "HR-EMP-84", "date": "2026-11-01", "known": "2026-11-01 18:33:19",
     "direction": "IN", "hours": 9,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-106", "date": "2026-11-02", "known": "2026-11-02 08:10:30",
     "direction": "IN", "hours": 12,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-84", "date": "2026-11-06", "known": "2026-11-06 17:44:11",
     "direction": "IN", "hours": 9,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-99", "date": "2026-11-22", "known": "2026-11-22 08:01:16",
     "direction": "OUT", "hours": 12,
     "reason": "the device never recorded the exit punch"},
    {"employee": "HR-EMP-131", "date": "2026-11-23", "known": "2026-11-23 19:59:40",
     "direction": "IN", "hours": 12,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-99", "date": "2026-11-23", "known": "2026-11-23 20:12:28",
     "direction": "IN", "hours": 12,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-108", "date": "2026-11-24", "known": "2026-11-24 08:01:56",
     "direction": "OUT", "hours": 12,
     "reason": "the device never recorded the exit punch"},
    {"employee": "HR-EMP-131", "date": "2026-11-24", "known": "2026-11-24 08:00:59",
     "direction": "OUT", "hours": 12,
     "reason": "the device never recorded the exit punch"},
    {"employee": "HR-EMP-133", "date": "2026-11-25", "known": "2026-11-25 17:53:26",
     "direction": "IN", "hours": 9,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-106", "date": "2026-11-26", "known": "2026-11-26 20:02:19",
     "direction": "OUT", "hours": 12,
     "reason": "the device never recorded the exit punch"},
    {"employee": "HR-EMP-126", "date": "2026-11-26", "known": "2026-11-26 19:57:33",
     "direction": "OUT", "hours": 12,
     "reason": "the device never recorded the exit punch"},
    {"employee": "HR-EMP-43", "date": "2026-11-27", "known": "2026-11-27 05:13:20",
     "direction": "IN", "hours": 9,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-106", "date": "2026-11-28", "known": "2026-11-28 08:00:53",
     "direction": "IN", "hours": 12,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-126", "date": "2026-11-28", "known": "2026-11-28 08:00:42",
     "direction": "IN", "hours": 12,
     "reason": "the device never recorded the entry punch"},
    {"employee": "HR-EMP-128", "date": "2026-11-28", "known": "2026-11-28 08:00:29",
     "direction": "OUT", "hours": 12,
     "reason": "the device never recorded the exit punch"},
    {"employee": "HR-EMP-134", "date": "2026-11-28", "known": "2026-11-28 18:51:50",
     "direction": "IN", "hours": 9,
     "reason": "the device never recorded the entry punch"},
]


def execute():
    # The field lives on a SINGLE, so its value is stored in `tabSingles` and
    # `frappe.db.has_column("KG Attendance Settings", ...)` would raise
    # TableMissingError and abort the migration. Ask the doctype meta.
    if not frappe.get_meta("KG Attendance Settings").has_field("missing_punch_credits"):
        return

    from kreativ_attendance.attendance.missing_punch import format_cases

    current = frappe.db.get_single_value("KG Attendance Settings", "missing_punch_credits")
    if current:
        print("\nApproved Missing Punch Credits already set - left alone.")
    else:
        value = format_cases(APPROVED_CASES)
        frappe.db.set_single_value("KG Attendance Settings", "missing_punch_credits", value)
        frappe.db.commit()
        print(f"\nApproved Missing Punch Credits set to {len(APPROVED_CASES)} cases.")
        print("  Each one is a shift where the device recorded only one punch and")
        print("  the employee worked the shift anyway. The missing half is created")
        print("  as a policy punch and the shift is credited with the assigned")
        print("  shift hours, so a dropped punch can never cost a day's pay.")

"""Push the LWF month rule from KG Attendance Settings onto the payroll objects.

WHY A SEPARATE PATCH
--------------------
`setup_payroll_structure` creates the Salary Components. It does not touch the
Salary Structure rows or the Salary Structure Assignments — those carry a
snapshot of the components when the assignment is made, so a change to the
component does not reach them.

The LWF rule therefore has to be pushed onto three places:
    1. the Salary Component "LWF"
    2. the "Kreativ Gravures Monthly" Salary Structure rows
    3. every draft Salary Structure Assignment (these are what the slip reads)

Submitted structures and assignments are frozen by design. The patch reports
what it could not change rather than pretending it did.
"""
import frappe

from kreativ_attendance.attendance.lwf import sync_lwf_component


def execute():
    result = sync_lwf_component()
    frappe.db.commit()

    print("\nLWF rule synced from KG Attendance Settings.")
    print(f"  months  : {result['months']}")
    print(f"  amount  : {result['amount']}")
    print(f"  condition: {result['condition']}")
    print(f"  component updated: {result['component_updated']}")
    print(f"  structure updated: {result['structure_updated']}")
    print(f"  assignments updated: {result['assignments_updated']}")
    for note in result["skipped"]:
        print(f"  SKIPPED: {note}")

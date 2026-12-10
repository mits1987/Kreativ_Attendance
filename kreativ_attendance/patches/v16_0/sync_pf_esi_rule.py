"""Push the statutory PF / ESI rules from KG Attendance Settings onto payroll.

Run automatically by `bench migrate`. Safe to re-run: it updates the existing
records in place and never duplicates anything.
"""
import frappe

from kreativ_attendance.attendance.statutory_sync import (
    ensure_employee_fields,
    seed_statutory_settings,
    sync_statutory_components,
)


def execute():
    # The ESI formula reads the disability flag from the Employee record, so
    # the field has to be there before the formula goes live.
    ensure_employee_fields()
    # A ceiling field that has never been written to reads back as 0. The
    # full seeding happens again in the post-model-sync patch, once the
    # fields actually exist.
    seed_statutory_settings()

    result = sync_statutory_components()
    frappe.db.commit()

    print("\nStatutory PF / ESI rules synced from KG Attendance Settings.")
    for component, rule in result["rules"].items():
        print(f"  {component}")
        print(f"    formula  : {rule['formula']}")
        print(f"    condition: {rule['condition']}")
    print(f"  components updated  : {', '.join(result['component_updated']) or 'none'}")
    print(f"  structure updated   : {result['structure_updated']}")
    print(f"  assignments updated : {result['assignments_updated']}")
    for note in result["skipped"]:
        print(f"  SKIPPED: {note}")

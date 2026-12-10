"""Seed the statutory ceilings into KG Attendance Settings and re-sync the rules.

WHY A SEPARATE PATCH
--------------------
`setup_payroll_structure` adds the four ceiling fields to the KG Attendance
Settings Single. A Currency field that has never been written to reads back
as 0 — Frappe casts a missing value to the field type — so the settings start
at 0 rather than at their doctype default, and a ceiling of 0 caps PF and ESI
at nothing.

The fields only EXIST after the model sync, so this has to run after it:
`bench migrate` runs the [pre_model_sync] patches, then syncs the models, then
runs the [post_model_sync] patches. `sync_pf_esi_rule` is a pre-model-sync
patch (it has to create the Employee field before the formulas can read it);
this one is the post-model-sync counterpart.

It also re-runs the formula sync, so the formulas on the Salary Component,
the Salary Structure and the draft assignments are written from the SEEDED
values rather than from the fallbacks.
"""
import frappe

from kreativ_attendance.attendance.statutory_sync import (
    ensure_employee_fields,
    seed_statutory_settings,
    sync_statutory_components,
)


def execute():
    ensure_employee_fields()

    written = seed_statutory_settings()
    result = sync_statutory_components()
    frappe.db.commit()

    print("\nStatutory ceilings seeded and PF / ESI rules synced.")
    for field, value in written.items():
        print(f"  seeded  KG Attendance Settings.{field} = {value}")
    if not written:
        print("  all four ceilings already held a value — left alone.")
    for component, rule in result["rules"].items():
        print(f"  {component}")
        print(f"    formula  : {rule['formula']}")
        print(f"    condition: {rule['condition']}")
    print(f"  components updated  : {', '.join(result['component_updated']) or 'none'}")
    print(f"  structure updated   : {result['structure_updated']}")
    print(f"  assignments updated : {result['assignments_updated']}")
    for note in result["skipped"]:
        print(f"  SKIPPED: {note}")

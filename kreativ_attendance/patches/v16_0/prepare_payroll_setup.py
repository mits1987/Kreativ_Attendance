"""Submit the Salary Structure and the Salary Structure Assignments.

WHY A PATCH
-----------
HRMS refuses to build a Salary Slip until the Salary Structure is submitted
and the employee has a submitted Salary Structure Assignment. On both sites
every one of them was still a draft, so the system could compute a perfect
payroll preview and had no way to turn it into a real payslip. This patch
does that mechanical work so the payroll can actually run.

It is idempotent and it refuses to guess:

  * a submitted structure is left exactly as it is;
  * an employee who already has a submitted assignment is left alone;
  * an employee with NO wage data gets NO assignment — a payslip of zero for
    somebody who should have been paid is the worst possible outcome, so
    those employees are reported instead;
  * the PF / ESI formulas are verified against the current settings BEFORE
    the structure is submitted, because a submitted structure is frozen and a
    wrong wage ceiling written into it would need an amend every month after.

It also mirrors the legacy `Employee.holiday_list` field into the new
"Holiday List Assignment" records that HRMS v16 reads — without them every
Salary Slip dies with "No Holiday List was found for Employee …".

It does NOT touch Shadow Mode and does NOT mark any attendance summary
Reviewed. Those two are the human decisions.
"""
import frappe

from kreativ_attendance.attendance.payroll_setup import prepare_all


def execute():
    result = prepare_all()
    frappe.db.commit()

    s = result["summary"]
    print("\nPayroll objects prepared.")
    print(f"  Salary Structure submitted    : {s['structure_submitted']}")
    print(f"  Holiday List Assignments      : {s['holiday_assignments_created']} created, "
          f"{s['holiday_assignments_already']} already there")
    print(f"  Assignments created           : {s['assignments_created']}")
    print(f"  Assignments reused (drafts)   : {s['assignments_reused']}")
    print(f"  Assignments submitted         : {s['assignments_submitted']}")
    print(f"  Already had one               : {s['already_had_one']}")
    print(f"  Redundant drafts removed      : {s['drafts_removed']}")
    print(f"  NO WAGE DATA (skipped)        : {s['no_wage_data']}")

    structure = result["structure"]
    for note in structure.get("notes", []):
        print(f"  NOTE: {note}")

    holidays = result["holidays"]
    for f in holidays["failed"]:
        print(f"  FAILED (holiday list): {f['employee']}: {f['error']}")

    assignments = result["assignments"]
    if assignments["no_wage"]:
        names = ", ".join(assignments["no_wage"])
        print(f"  NO WAGE DATA: {names}")
        print("  These employees have no Basic / HRA / Conveyance / Medical / Other")
        print("  on their Employee record. Set their wages, then run:")
        print("    bench --site <site> execute "
              "kreativ_attendance.patches.v16_0.prepare_payroll_setup.execute")

    for f in assignments["failed"]:
        print(f"  FAILED: {f['employee']}: {f['error']}")

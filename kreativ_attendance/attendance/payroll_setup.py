"""Prepare the HRMS payroll objects so payslips can actually be generated.

WHY THIS EXISTS
---------------
HRMS will not build a Salary Slip until three things are true:

    1. the Salary Structure is SUBMITTED and active;
    2. the employee has a SUBMITTED Salary Structure Assignment covering the
       pay period;
    3. the formulas on the structure match the current settings.

Until now all of that was left as a manual, twenty-click exercise that had
never been completed, so the system could compute a perfect preview and then
had no way to turn it into a real payslip. This module does the mechanical
part of that exercise, idempotently, and reports what it could not do.

WHAT IT DOES
------------
* `prepare_structure()` — syncs the PF / ESI rules onto the draft structure and
  submits it. A submitted structure is left exactly as it is.
* `prepare_assignments()` — creates a Salary Structure Assignment for every
  employee who has wage data and does not already have a submitted one, and
  submits them. The `base` is the Rate of Wages (Basic + HRA + Conveyance +
  Medical + Other), which is also what prices the overtime.
* `prepare_all()` — both, plus a plain report.

WHAT IT REFUSES TO DO
---------------------
* It does not invent wage data. An employee with no Basic gets no assignment
  and is reported, because a payslip of zero for somebody who should have been
  paid is the worst possible outcome.
* It does not touch a submitted structure or a submitted assignment. Those are
  frozen on purpose, and changing them needs an amend.
* It does not turn Shadow Mode off, and it does not mark anything Reviewed.
  Those are the two decisions a human has to make.
"""

import frappe
from frappe.utils import flt, getdate

STRUCTURE_NAME = "Kreativ Gravures Monthly"
ALLOWED_ROLES = ("System Manager", "HR Manager", "HR User")

WAGE_FIELDS = ("kg_basic", "kg_hra", "kg_conveyance", "kg_medical", "kg_other")


def rate_of_wages(employee: str) -> float:
    """Basic + HRA + Conveyance + Medical + Other for one employee."""
    row = frappe.db.get_value(
        "Employee", employee, list(WAGE_FIELDS), as_dict=True) or {}
    return sum(flt(row.get(k) or 0) for k in WAGE_FIELDS)


# ---------------------------------------------------------------------------
# The Salary Structure
# ---------------------------------------------------------------------------

def prepare_structure() -> dict:
    """Sync the statutory rules onto the draft structure and submit it."""
    result = {"submitted": False, "synced": False, "notes": []}

    if not frappe.db.exists("Salary Structure", STRUCTURE_NAME):
        result["notes"].append(
            "Salary Structure '{0}' does not exist — run "
            "setup_payroll_structure first.".format(STRUCTURE_NAME))
        return result

    doc = frappe.get_doc("Salary Structure", STRUCTURE_NAME)

    if doc.docstatus == 1:
        result["notes"].append(
            "Salary Structure '{0}' is already submitted.".format(STRUCTURE_NAME))
        return result

    if doc.get("is_active") != "Yes":
        doc.set("is_active", "Yes")
        result["synced"] = True

    # The formulas have to be right BEFORE the structure is submitted: a
    # submitted structure is frozen, and a wrong PF ceiling written into it
    # would then need an amend for every future month.
    from kreativ_attendance.attendance.payroll_go_live import _formulas_current

    ok, detail = _formulas_current(doc)
    if not ok:
        result["notes"].append(
            "The PF / ESI rules on the structure are not current, so it was NOT "
            "submitted: {0}".format(detail))
        return result

    doc.flags.ignore_permissions = True
    doc.save(ignore_permissions=True)
    doc.submit()
    result["submitted"] = True
    return result


# ---------------------------------------------------------------------------
# The Salary Structure Assignments
# ---------------------------------------------------------------------------

def prepare_assignments(year: int = None, month: int = None) -> dict:
    """Create and submit a Salary Structure Assignment for every employee who
    needs one and has wage data.

    `year` / `month` restrict the work to the employees of one payroll month.
    Without them, every Active employee with wage data is considered.

    An existing DRAFT assignment is reused rather than replaced, so a site
    that already has one does not end up with two assignments for the same
    person. Any further drafts for that employee are removed once the
    submitted one is in place — a leftover draft is a trap for whoever
    submits it by hand later.
    """
    year, month = (int(year), int(month)) if year and month else (None, None)

    employees = _employees_in_scope(year, month)
    result = {
        "created": [], "submitted": [], "already": [], "reused": [],
        "drafts_removed": [], "no_wage": [], "failed": [], "notes": [],
    }

    structure = frappe.get_doc("Salary Structure", STRUCTURE_NAME) \
        if frappe.db.exists("Salary Structure", STRUCTURE_NAME) else None
    if structure is None:
        result["notes"].append(
            "Salary Structure '{0}' does not exist.".format(STRUCTURE_NAME))
        return result

    for employee in employees:
        rows = frappe.get_all(
            "Salary Structure Assignment",
            filters={"employee": employee},
            fields=["name", "docstatus", "from_date"],
            order_by="creation desc",
        )
        if any(r.docstatus == 1 for r in rows):
            result["already"].append(employee)
            continue

        wages = rate_of_wages(employee)
        if wages <= 0:
            result["no_wage"].append(employee)
            continue

        from_date = _from_date_for(employee)
        if not from_date:
            result["no_wage"].append(employee)
            result["notes"].append(
                "{0} has no joining date, so no assignment could be dated."
                .format(employee))
            continue

        drafts = [r for r in rows if r.docstatus == 0]
        try:
            if drafts:
                # Reuse the first draft: update it to the employee's joining
                # date and their current Rate of Wages, then submit it.
                doc = frappe.get_doc("Salary Structure Assignment", drafts[0].name)
                doc.from_date = from_date
                doc.base = wages
                doc.flags.ignore_permissions = True
                doc.save(ignore_permissions=True)
                result["reused"].append({"employee": employee, "name": doc.name,
                                         "base": wages, "from_date": str(from_date)})
            else:
                doc = frappe.get_doc({
                    "doctype": "Salary Structure Assignment",
                    "employee": employee,
                    "salary_structure": STRUCTURE_NAME,
                    "from_date": from_date,
                    "base": wages,
                    "company": frappe.db.get_value("Employee", employee, "company"),
                })
                doc.flags.ignore_permissions = True
                doc.insert(ignore_permissions=True)
                result["created"].append({"employee": employee, "name": doc.name,
                                          "base": wages, "from_date": str(from_date)})
            doc.submit()
            result["submitted"].append({"employee": employee, "name": doc.name})
            result["drafts_removed"].extend(
                _remove_other_drafts(employee, keep=doc.name))
        except Exception as e:
            result["failed"].append({"employee": employee, "error": str(e)})

    return result


def _remove_other_drafts(employee: str, keep: str) -> list:
    """Delete the employee's other DRAFT assignments.

    A leftover draft next to a submitted assignment is a trap: HRMS picks the
    submitted one, so the draft does nothing — until somebody submits it by
    hand and the two disagree.
    """
    removed = []
    others = frappe.get_all(
        "Salary Structure Assignment",
        filters={"employee": employee, "docstatus": 0},
        pluck="name",
    )
    for name in others:
        if name == keep:
            continue
        frappe.delete_doc("Salary Structure Assignment", name,
                          force=True, ignore_permissions=True)
        removed.append(name)
    return removed


def _employees_in_scope(year=None, month=None):
    """The employees to prepare, as Employee names."""
    if year and month:
        rows = frappe.get_all(
            "KG Monthly Attendance Summary",
            filters={"period_year": int(year), "period_month": int(month)},
            pluck="employee",
        )
        return sorted(set(rows))
    return frappe.get_all(
        "Employee", filters={"status": "Active"}, pluck="name")


def _from_date_for(employee: str):
    """The date the assignment starts: the employee's joining date.

    HRMS refuses a from_date before the joining date, and the salary slip
    picks the assignment whose from_date is on or before the period — so the
    joining date is both the earliest legal and the correct date.
    """
    joining = frappe.db.get_value("Employee", employee, "date_of_joining")
    return getdate(joining) if joining else None


# ---------------------------------------------------------------------------
# The Holiday List Assignments
# ---------------------------------------------------------------------------

def prepare_holiday_assignments() -> dict:
    """Create a submitted Holiday List Assignment for every employee.

    HRMS v16 reads the employee's working calendar from the new
    "Holiday List Assignment" records, not from the legacy
    `Employee.holiday_list` field. This site had the legacy field populated on
    all 71 Active employees and not one assignment record, so every Salary
    Slip died with "No Holiday List was found for Employee …".

    The assignment points at the SAME Holiday List the legacy field names, so
    HRMS and this app read identical holidays — the legacy field stays the
    human-facing source of truth and the assignment is its mirror.
    """
    result = {"created": [], "already": [], "no_list": [], "failed": []}

    employees = frappe.get_all(
        "Employee",
        filters={"status": "Active"},
        fields=["name", "employee_name", "holiday_list", "company"],
        order_by="name",
    )

    existing = set()
    for row in frappe.get_all(
        "Holiday List Assignment",
        filters={"docstatus": 1},
        fields=["assigned_to", "from_date"],
    ):
        existing.add((row.assigned_to, str(row.from_date)))

    for emp in employees:
        holiday_list = emp.holiday_list
        if not holiday_list and emp.company:
            holiday_list = frappe.db.get_value(
                "Company", emp.company, "default_holiday_list")
        if not holiday_list:
            result["no_list"].append(emp.name)
            continue

        if not frappe.db.exists("Holiday List", holiday_list):
            result["no_list"].append(emp.name)
            result["failed"].append({
                "employee": emp.name,
                "error": "Holiday List '{0}' does not exist".format(holiday_list),
            })
            continue

        list_from = frappe.db.get_value("Holiday List", holiday_list, "from_date")
        if (emp.name, str(list_from)) in existing:
            result["already"].append(emp.name)
            continue

        try:
            doc = frappe.get_doc({
                "doctype": "Holiday List Assignment",
                "applicable_for": "Employee",
                "assigned_to": emp.name,
                "employee_name": emp.employee_name,
                "employee_company": emp.company,
                "holiday_list": holiday_list,
                "from_date": list_from,
            })
            doc.flags.ignore_permissions = True
            doc.insert(ignore_permissions=True)
            doc.submit()
            result["created"].append({"employee": emp.name,
                                      "name": doc.name,
                                      "holiday_list": holiday_list})
        except Exception as e:
            result["failed"].append({"employee": emp.name, "error": str(e)})

    return result


# ---------------------------------------------------------------------------
# Everything at once
# ---------------------------------------------------------------------------

def prepare_all(year: int = None, month: int = None) -> dict:
    """Prepare the structure and the assignments, and report what happened."""
    structure = prepare_structure()
    holidays = prepare_holiday_assignments()
    assignments = prepare_assignments(year, month)
    return {
        "structure": structure,
        "holidays": holidays,
        "assignments": assignments,
        "summary": {
            "structure_submitted": structure["submitted"],
            "holiday_assignments_created": len(holidays["created"]),
            "holiday_assignments_already": len(holidays["already"]),
            "holiday_assignments_failed": len(holidays["failed"]),
            "assignments_created": len(assignments["created"]),
            "assignments_reused": len(assignments["reused"]),
            "assignments_submitted": len(assignments["submitted"]),
            "already_had_one": len(assignments["already"]),
            "drafts_removed": len(assignments["drafts_removed"]),
            "no_wage_data": len(assignments["no_wage"]),
            "failed": len(assignments["failed"]),
        },
    }

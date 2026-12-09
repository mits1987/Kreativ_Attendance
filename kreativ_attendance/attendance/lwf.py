"""Keep the LWF (Labour Welfare Fund) rule in step with KG Attendance Settings.

THE PROBLEM
-----------
LWF is a HALF-YEARLY deduction in Gujarat: June and December. The Salary
Component formula was the bare constant `6` with no condition at all, so the
Rs 6 was taken out EVERY month — twelve times a year instead of twice. At 40
employees that is Rs 2,880 a year taken where only Rs 480 was due.

The `lwf_months` setting existed and said "6,12", but nothing read it, so the
knob on the settings page controlled nothing.

WHY A SYNC RATHER THAN A FORMULA THAT READS THE SETTING
-------------------------------------------------------
The Salary Component formula sandbox has no access to app settings. The
condition therefore has to be written into the component, the Salary Structure
and every Salary Structure Assignment, and those three have to be kept in
agreement. Once the structure and assignments are submitted their rows are
frozen — that is correct behaviour for a signed-off structure, and the sync
reports what it could not change rather than pretending it did.

THE CONDITION
-------------
    getdate(start_date).month in (6, 12)

`start_date` is the salary slip's own start date, so the test follows the
month being PAID. HRMS seeds `start_date` in both evaluation contexts (the
salary slip and the assignment's full-cycle preview), so the condition never
raises a NameError.
"""
import frappe

from kreativ_attendance.attendance import settings as kg_settings

LWF_COMPONENT = "LWF"


def lwf_condition(months) -> str:
    """The Salary Component condition string for the given LWF months."""
    wanted = sorted({
        int(part) for part in str(months or "").replace(" ", "").split(",")
        if part.isdigit()
    })
    if not wanted:
        return "False"
    return "getdate(start_date).month in ({0})".format(
        ", ".join(str(m) for m in wanted)
    )


def sync_lwf_component() -> dict:
    """Push the LWF amount and month rule onto the payroll objects.

    Returns a report of what was changed and what was left alone.
    """
    months = kg_settings.lwf_months()
    amount = kg_settings.lwf_amount()
    condition = lwf_condition(months)
    formula = str(int(amount)) if float(amount).is_integer() else str(amount)

    result = {
        "months": months,
        "amount": amount,
        "condition": condition,
        "component_updated": False,
        "structure_updated": False,
        "assignments_updated": 0,
        "skipped": [],
    }

    # 1. The Salary Component itself.
    if frappe.db.exists("Salary Component", LWF_COMPONENT):
        doc = frappe.get_doc("Salary Component", LWF_COMPONENT)
        changed = False
        if doc.get("formula") != formula:
            doc.set("formula", formula)
            changed = True
        if doc.get("condition") != condition:
            doc.set("condition", condition)
            changed = True
        if changed:
            doc.flags.ignore_permissions = True
            doc.save(ignore_permissions=True)
            result["component_updated"] = True

    # 2. The draft Salary Structure row (new assignments copy from here).
    struct_name = "Kreativ Gravures Monthly"
    if frappe.db.exists("Salary Structure", struct_name):
        doc = frappe.get_doc("Salary Structure", struct_name)
        if doc.docstatus == 1:
            result["skipped"].append(
                "Salary Structure '{0}' is submitted — amend it to change the "
                "LWF rule.".format(struct_name)
            )
        else:
            changed = False
            for table in ("earnings", "deductions"):
                for row in doc.get(table) or []:
                    if row.salary_component != LWF_COMPONENT:
                        continue
                    if row.formula != formula:
                        row.formula = formula
                        changed = True
                    if row.condition != condition:
                        row.condition = condition
                        changed = True
            if changed:
                doc.flags.ignore_permissions = True
                doc.save(ignore_permissions=True)
                result["structure_updated"] = True

    # 3. The draft assignments — these are what the salary slip actually reads.
    assignments = frappe.get_all(
        "Salary Structure Assignment",
        filters={"docstatus": 0},
        pluck="name",
    )
    for name in assignments:
        doc = frappe.get_doc("Salary Structure Assignment", name)
        changed = False
        for table in ("earnings", "deductions"):
            for row in doc.get(table) or []:
                if row.salary_component != LWF_COMPONENT:
                    continue
                if row.formula != formula:
                    row.formula = formula
                    changed = True
                if row.condition != condition:
                    row.condition = condition
                    changed = True
        if changed:
            doc.flags.ignore_permissions = True
            doc.save(ignore_permissions=True)
            result["assignments_updated"] += 1

    submitted = frappe.db.count(
        "Salary Structure Assignment", filters={"docstatus": 1}
    )
    if submitted:
        result["skipped"].append(
            "{0} submitted Salary Structure Assignment(s) keep their old LWF "
            "rule — amend them to change it.".format(submitted)
        )

    return result

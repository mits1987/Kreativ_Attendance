"""Keep the PF / ESI rules in step with KG Attendance Settings.

THE SAME PATTERN AS THE LWF RULE
---------------------------------
The Salary Component formula sandbox has no access to app settings, so the
statutory ceilings have to be written into the component, the Salary Structure
and every Salary Structure Assignment, and those three have to be kept in
agreement. Once the structure and assignments are submitted their rows are
frozen — that is correct behaviour for a signed-off structure, and the sync
reports what it could not change rather than pretending it did.

The formulas themselves come from `attendance/statutory.py`, the same module
the pure arithmetic uses, so the desk, the slip and the unit tests cannot
disagree about the rule.

THE THREE PLACES
----------------
    1. the Salary Components "PF" and "ESI"
    2. the "Kreativ Gravures Monthly" Salary Structure rows
    3. every draft Salary Structure Assignment (these are what the slip reads)
"""
import frappe

from kreativ_attendance.attendance import settings as kg_settings
from kreativ_attendance.attendance import statutory

STRUCTURE_NAME = "Kreativ Gravures Monthly"
PF_COMPONENT = "PF"
ESI_COMPONENT = "ESI"

# The ESI formula reads the disability flag from the Employee record, so the
# field has to exist before the formula is written — otherwise the first
# payslip raises a NameError. `setup_payroll_structure` creates it on a fresh
# site, but that patch has already run on the existing sites, so the sync
# ensures it too.
EMPLOYEE_FIELDS = [
    {
        "fieldname": "is_person_with_disability", "fieldtype": "Check",
        "label": "Person with Disability", "insert_after": "esi_applicable",
        "default": "0",
        "description": "Decides which ESI coverage ceiling applies: Rs 25,000 "
                       "for a person with disability, Rs 21,000 otherwise.",
    },
]


def ensure_employee_fields():
    """Create the Employee fields the statutory formulas read."""
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({"Employee": EMPLOYEE_FIELDS}, ignore_validate=True)


def seed_statutory_settings() -> dict:
    """Write the statutory defaults into the KG Attendance Settings Single.

    A Currency field that has never been written to reads back as 0 — Frappe
    casts a missing value to the field type — so a new setting starts at 0
    rather than at its doctype default. A ceiling of 0 would cap PF and ESI
    at nothing, so the defaults are written explicitly.

    An existing, deliberately set value is left alone.
    """
    defaults = {
        "pf_wage_ceiling": statutory.PF_WAGE_CEILING,
        "pf_wage_ceiling_previous": statutory.PF_WAGE_CEILING_PREVIOUS,
        "esi_wage_ceiling": statutory.ESI_WAGE_CEILING,
        "esi_wage_ceiling_pwd": statutory.ESI_WAGE_CEILING_PWD,
    }
    written = {}
    for field, value in defaults.items():
        try:
            current = float(frappe.db.get_single_value("KG Attendance Settings", field) or 0)
        except (TypeError, ValueError):
            current = 0.0
        if current > 0:
            continue
        frappe.db.set_single_value("KG Attendance Settings", field, value)
        written[field] = value
    return written

# component -> (formula, condition) built from the current settings
RULES = {
    PF_COMPONENT: ("pf", "pf"),
    ESI_COMPONENT: ("esi", "esi"),
}


def _rules():
    """{component: {"formula": str, "condition": str}} from the settings."""
    s = kg_settings.statutory_settings()
    return {
        PF_COMPONENT: {
            "formula": statutory.pf_formula(
                current=s["pf_wage_ceiling"],
                previous=s["pf_wage_ceiling_previous"],
            ),
            "condition": statutory.pf_condition(),
        },
        ESI_COMPONENT: {
            "formula": statutory.esi_formula(),
            "condition": statutory.esi_condition(
                normal=s["esi_wage_ceiling"],
                pwd=s["esi_wage_ceiling_pwd"],
            ),
        },
    }


def sync_statutory_components() -> dict:
    """Push the PF / ESI formulas and conditions onto the payroll objects.

    Returns a report of what was changed and what was left alone.
    """
    rules = _rules()
    result = {
        "rules": {k: dict(v) for k, v in rules.items()},
        "component_updated": [],
        "structure_updated": False,
        "assignments_updated": 0,
        "skipped": [],
    }

    # 1. The Salary Components themselves.
    for component, rule in rules.items():
        if not frappe.db.exists("Salary Component", component):
            result["skipped"].append(
                "Salary Component '{0}' does not exist — run "
                "setup_payroll_structure first.".format(component)
            )
            continue
        doc = frappe.get_doc("Salary Component", component)
        changed = False
        if doc.get("formula") != rule["formula"]:
            doc.set("formula", rule["formula"])
            changed = True
        if doc.get("condition") != rule["condition"]:
            doc.set("condition", rule["condition"])
            changed = True
        if changed:
            doc.flags.ignore_permissions = True
            doc.save(ignore_permissions=True)
            result["component_updated"].append(component)

    # 2. The draft Salary Structure rows (new assignments copy from here).
    if frappe.db.exists("Salary Structure", STRUCTURE_NAME):
        doc = frappe.get_doc("Salary Structure", STRUCTURE_NAME)
        if doc.docstatus == 1:
            result["skipped"].append(
                "Salary Structure '{0}' is submitted — amend it to change the "
                "PF / ESI rule.".format(STRUCTURE_NAME)
            )
        else:
            changed = False
            for table in ("earnings", "deductions"):
                for row in doc.get(table) or []:
                    rule = rules.get(row.salary_component)
                    if not rule:
                        continue
                    if row.formula != rule["formula"]:
                        row.formula = rule["formula"]
                        changed = True
                    if row.condition != rule["condition"]:
                        row.condition = rule["condition"]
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
                rule = rules.get(row.salary_component)
                if not rule:
                    continue
                if row.formula != rule["formula"]:
                    row.formula = rule["formula"]
                    changed = True
                if row.condition != rule["condition"]:
                    row.condition = rule["condition"]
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
            "{0} submitted Salary Structure Assignment(s) keep their old PF / ESI "
            "rule — amend them to change it.".format(submitted)
        )

    return result

"""Create every HRMS object the approved salary sheet needs.

Fully idempotent: safe to re-run. Existing records are updated in place, never
duplicated, and anything a human has customised (GL accounts, extra conditions)
is preserved.

CREATES
-------
1. Employee custom fields — the per-employee component amounts that columns
   M..Q of the salary sheet hold, plus the PF/ESI applicability flags:
       kg_basic, kg_hra, kg_conveyance, kg_medical, kg_other
       pf_applicable, esi_applicable
2. Salary Components — 7 earnings, 4 deductions, with the approved formulas
3. Salary Structure "Kreativ Gravures Monthly" wiring them together

DOES NOT CREATE (and cannot)
----------------------------
* Salary Structure Assignments — these carry each employee's actual amounts and
  a from_date. Use the import template in docs/salary_structure_assignments.csv.
* GL account mapping on the components — company-specific; set once in the desk
  if you post payroll to accounts.
* Holiday Lists — these encode your actual working calendar.

WHY EMPLOYEE FIELDS RATHER THAN STRUCTURE AMOUNTS
-------------------------------------------------
Your component amounts are absolute per-employee figures, not ratios of a base
(KR011 is 21500/3200; KR018 is 25000/10000). A single Salary Structure with
percentage formulas cannot express that, and one structure per employee would
mean 29 structures to maintain. Putting the five amounts on the Employee record
lets one structure serve everyone, and HRMS makes Employee fields directly
available to salary formulas by fieldname.

The Assignment `base` should be set to Rate of Wages (the sum of the five),
which is also what prices overtime.
"""
import frappe

from kreativ_attendance.attendance.lwf import lwf_condition
from kreativ_attendance.attendance import statutory

STRUCTURE_NAME = "Kreativ Gravures Monthly"


def _lwf_months():
    """The LWF months from KG Attendance Settings, falling back to 6,12."""
    try:
        from kreativ_attendance.attendance import settings as kg_settings
        return kg_settings.lwf_months()
    except Exception:
        return "6,12"


def _statutory():
    """The statutory ceilings from KG Attendance Settings.

    Falls back to the statutory defaults when the settings cannot be read (a
    fresh install, or a patch run before the settings doctype exists).
    """
    try:
        from kreativ_attendance.attendance import settings as kg_settings
        return kg_settings.statutory_settings()
    except Exception:
        return {
            "pf_wage_ceiling": statutory.PF_WAGE_CEILING,
            "pf_wage_ceiling_previous": statutory.PF_WAGE_CEILING_PREVIOUS,
            "esi_wage_ceiling": statutory.ESI_WAGE_CEILING,
            "esi_wage_ceiling_pwd": statutory.ESI_WAGE_CEILING_PWD,
        }

# --- Employee custom fields ------------------------------------------------
EMPLOYEE_FIELDS = [
    {
        "fieldname": "kg_payroll_section", "fieldtype": "Section Break",
        "label": "Kreativ Payroll", "insert_after": "holiday_list",
        "collapsible": 1,
    },
    {
        "fieldname": "kg_basic", "fieldtype": "Currency", "label": "Basic",
        "insert_after": "kg_payroll_section", "non_negative": 1,
        "description": "Full-month Basic (column M of the salary sheet). Prorated by pay days on the slip.",
    },
    {
        "fieldname": "kg_hra", "fieldtype": "Currency", "label": "HRA",
        "insert_after": "kg_basic", "non_negative": 1,
        "description": "Full-month HRA (column N). Excluded from the PF wage base.",
    },
    {
        "fieldname": "kg_conveyance", "fieldtype": "Currency",
        "label": "Conveyance Allowance", "insert_after": "kg_hra", "non_negative": 1,
        "description": "Full-month Conveyance (column O).",
    },
    {
        "fieldname": "kg_column_break_payroll", "fieldtype": "Column Break",
        "insert_after": "kg_conveyance",
    },
    {
        "fieldname": "kg_medical", "fieldtype": "Currency",
        "label": "Medical / Special Allowance", "insert_after": "kg_column_break_payroll",
        "non_negative": 1,
        "description": "Full-month Medical / Special (column P).",
    },
    {
        "fieldname": "kg_other", "fieldtype": "Currency", "label": "Other Allowance",
        "insert_after": "kg_medical", "non_negative": 1,
        "description": "Full-month Other Allowance (column Q).",
    },
    {
        "fieldname": "pf_applicable", "fieldtype": "Check", "label": "PF Applicable",
        "insert_after": "kg_other", "default": "0",
        "description": "Column K of the salary sheet.",
    },
    {
        "fieldname": "esi_applicable", "fieldtype": "Check", "label": "ESI Applicable",
        "insert_after": "pf_applicable", "default": "0",
        "description": "Column L. This is a registration flag, not a gross-pay test: "
                       "whether ESI is actually deducted also depends on the statutory "
                       "coverage ceiling (see KG Attendance Settings).",
    },
    {
        "fieldname": "is_person_with_disability", "fieldtype": "Check",
        "label": "Person with Disability", "insert_after": "esi_applicable", "default": "0",
        "description": "Decides which ESI coverage ceiling applies: Rs 25,000 for a "
                       "person with disability, Rs 21,000 otherwise.",
    },
]

# --- Salary Components -----------------------------------------------------
# Proration: `payment_days / total_working_days` is set by KGSalarySlip from the
# reviewed Monthly Attendance Summary, and equals pay_days / days_in_month.
# depends_on_payment_days is 0 everywhere because the formulas prorate
# explicitly; leaving it 1 as well would prorate twice.
#
# ROUNDING: the approved salary sheet uses Excel ROUND(), which rounds half
# AWAY FROM ZERO. Python's builtin round() rounds half to EVEN, so a component
# landing exactly on .5 came out one rupee different on the slip than it did in
# the preview. `floor(x + 0.5)` is Excel ROUND() for the non-negative amounts
# every component here deals with, and it is evaluated identically by the
# formula sandbox and by payroll_math._round().
PRORATE = "* payment_days / total_working_days"


def excel_round(expr: str) -> str:
    """Wrap a formula in Excel-style ROUND (half away from zero)."""
    return f"floor(({expr}) + 0.5)"


def _pf_formula() -> str:
    """The PF formula, with the ceilings read from KG Attendance Settings."""
    s = _statutory()
    return statutory.pf_formula(
        current=s["pf_wage_ceiling"],
        previous=s["pf_wage_ceiling_previous"],
    )


def _esi_condition() -> str:
    """The ESI coverage condition, with the ceilings read from KG Attendance
    Settings."""
    s = _statutory()
    return statutory.esi_condition(
        normal=s["esi_wage_ceiling"],
        pwd=s["esi_wage_ceiling_pwd"],
    )


COMPONENTS = [
    # (name, abbr, type, formula, condition, depends_on_payment_days, extras)
    ("Basic", "B", "Earning", excel_round(f"kg_basic {PRORATE}"), "", 0,
     {"is_tax_applicable": 1}),
    ("HRA", "HRA", "Earning", excel_round(f"kg_hra {PRORATE}"), "", 0,
     {"is_tax_applicable": 1}),
    ("Conveyance Allowance", "CA", "Earning", excel_round(f"kg_conveyance {PRORATE}"), "", 0,
     {"is_tax_applicable": 1}),
    ("Medical Allowance", "MA", "Earning", excel_round(f"kg_medical {PRORATE}"), "", 0,
     {"is_tax_applicable": 1}),
    ("Other Allowance", "OA", "Earning", excel_round(f"kg_other {PRORATE}"), "", 0,
     {"is_tax_applicable": 1}),
    # Overtime and Production Bonus arrive as Additional Salary amounts and are
    # already period-correct. They must NOT be prorated again.
    ("Overtime", "OT", "Earning", "", "", 0,
     {"is_tax_applicable": 1, "is_additional_component": 1}),
    ("Production Bonus", "PB", "Earning", "", "", 0,
     {"is_tax_applicable": 1, "is_additional_component": 1}),

    # --- Deductions ---
    # PF wage = Basic + Conveyance + Medical + Other  (NOT HRA, NOT OT, NOT bonus),
    # capped at the statutory wage ceiling, at 12%.
    # Verified against the issued June slips for both PF employees:
    #   KR016  9772 -> 1173      KR052  17610 -> capped 15000 -> 1800
    # The ceiling moved from 15000 to 25000 with effect from 17 Sep 2026
    # (S.O. 5109(E)); the formula picks the ceiling by the pay period's start
    # date, so June and earlier keep reproducing the issued slips and every
    # month from October 2026 uses 25000 in full.
    ("PF", "PF", "Deduction",
     _pf_formula(), statutory.pf_condition(), 0,
     {"component_type": "Provident Fund"}),

    # ESI = 0.75% of the PAID basic wage, rounded UP (statutory).
    # Coverage is judged on the FULL-CYCLE monthly wage (kg_basic on the
    # Employee record), so a month of loss of pay cannot pull a high earner
    # into ESI; the contribution follows the wage actually paid.
    #   KR016  9772 * 0.75% = 73.29 -> 74     KR052  14000 -> 105
    ("ESI", "ESI", "Deduction",
     statutory.esi_formula(), _esi_condition(), 0, {}),

    # Gujarat Professional Tax slab: 200 when gross reaches 12000.
    # Gross is summed explicitly rather than using gross_pay, which is not
    # reliably populated at deduction-evaluation time in every HRMS version.
    ("PT", "PT", "Deduction", "200",
     "(B + HRA + CA + MA + OA + OT + PB) >= 12000", 0,
     {"component_type": "Professional Tax"}),

    # LWF is a HALF-YEARLY deduction in Gujarat: June and December only.
    # The formula used to be the bare constant "6", so the Rs 6 was taken out
    # EVERY month — twelve times a year instead of twice. The month test
    # below reads the slip's own start date, which is the month being paid.
    #
    # `getdate(start_date).month` (not `month(getdate(start_date))`) — the
    # payroll formula sandbox exposes getdate but not a bare `month()`.
    # The months come from KG Attendance Settings, so changing the setting
    # and re-running this patch moves the deduction.
    ("LWF", "LWF", "Deduction", "6",
     lwf_condition(_lwf_months()), 0, {}),
]

EARNINGS = [c for c in COMPONENTS if c[2] == "Earning"]
DEDUCTIONS = [c for c in COMPONENTS if c[2] == "Deduction"]


def execute():
    company = _default_company()
    if not company:
        print("SKIPPED: no Company found. Create a Company, then re-run:\n"
              "  bench --site <site> execute "
              "kreativ_attendance.patches.v16_0.setup_payroll_structure.execute")
        return

    _create_employee_fields()
    _create_components(company)
    _create_structure(company)
    frappe.db.commit()

    print(f"\nPayroll objects ready for '{company}'.")
    print(f"  Salary Structure : {STRUCTURE_NAME}")
    print(f"  Components       : {len(EARNINGS)} earnings, {len(DEDUCTIONS)} deductions")
    print("\nSTILL TO DO BY HAND:")
    print("  1. Set kg_basic / kg_hra / kg_conveyance / kg_medical / kg_other and")
    print("     the PF / ESI flags on each Employee (or import the CSV template).")
    print("  2. Create a Salary Structure Assignment per employee with")
    print("     base = Rate of Wages (the sum of those five amounts).")
    print("  3. Map GL accounts on the components if you post payroll to accounts.")
    print("  4. Confirm every Employee has a Holiday List.")


# ---------------------------------------------------------------------------

def _default_company():
    return (
        frappe.defaults.get_global_default("company")
        or frappe.db.get_value("Company", {}, "name")
    )


def _create_employee_fields():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
    create_custom_fields({"Employee": EMPLOYEE_FIELDS}, ignore_validate=True)
    print(f"Employee custom fields ensured ({len(EMPLOYEE_FIELDS)} fields).")


def _has_component_type_field() -> bool:
    """True when HRMS's India-layer `component_type` field exists on Salary
    Component. It is created by hrms.regional.india.setup."""
    try:
        meta = frappe.get_meta("Salary Component")
    except Exception:
        return False
    return any(df.fieldname == "component_type" for df in meta.fields)


def _create_components(company):
    for name, abbr, ctype, formula, condition, dopd, extras in COMPONENTS:
        values = {
            "salary_component": name,
            "salary_component_abbr": abbr,
            "type": ctype,
            "depends_on_payment_days": dopd,
            "amount_based_on_formula": 1 if formula else 0,
            "formula": formula or None,
            "condition": condition or None,
            "disabled": 0,
        }
        values.update(extras)
        # `component_type` is HRMS's own India-layer field on Salary Component
        # (Provident Fund / Professional Tax). It only exists once the HRMS
        # India regional setup has run, so it is set only when present.
        if "component_type" in values and not _has_component_type_field():
            values.pop("component_type")

        if frappe.db.exists("Salary Component", name):
            doc = frappe.get_doc("Salary Component", name)
            changed = False
            for k, v in values.items():
                # Never clobber the abbreviation of an existing component:
                # formulas elsewhere may already reference it.
                if k == "salary_component_abbr":
                    continue
                if doc.get(k) != v:
                    doc.set(k, v)
                    changed = True
            if changed:
                doc.flags.ignore_permissions = True
                doc.save(ignore_permissions=True)
                print(f"  updated  Salary Component: {name}")
            continue

        doc = frappe.get_doc(dict(doctype="Salary Component", **values))
        # accounts row is optional; leave GL mapping to the operator
        doc.flags.ignore_permissions = True
        doc.insert(ignore_permissions=True)
        print(f"  created  Salary Component: {name} ({abbr})")


def _create_structure(company):
    is_new = False
    if frappe.db.exists("Salary Structure", STRUCTURE_NAME):
        doc = frappe.get_doc("Salary Structure", STRUCTURE_NAME)
        if doc.docstatus == 1:
            print(f"  Salary Structure '{STRUCTURE_NAME}' is already submitted — "
                  "left untouched. Amend it manually if the components changed.")
            return
    else:
        is_new = True
        doc = frappe.get_doc({
            "doctype": "Salary Structure",
            "__newname": STRUCTURE_NAME,
            "company": company,
            "is_active": "Yes",
            "payroll_frequency": "Monthly",
            "salary_slip_based_on_timesheet": 0,
            "currency": frappe.db.get_value("Company", company, "default_currency") or "INR",
        })

    doc.set("earnings", [])
    doc.set("deductions", [])
    for name, abbr, ctype, formula, condition, dopd, _extras in COMPONENTS:
        row = {
            "salary_component": name,
            "abbr": abbr,
            "amount_based_on_formula": 1 if formula else 0,
            "formula": formula or None,
            "condition": condition or None,
            "depends_on_payment_days": dopd,
            "amount": 0,
        }
        doc.append("earnings" if ctype == "Earning" else "deductions", row)

    doc.flags.ignore_permissions = True
    doc.flags.ignore_mandatory = True
    if is_new:
        doc.insert(ignore_permissions=True)
    else:
        doc.save(ignore_permissions=True)
    print(f"  saved    Salary Structure: {STRUCTURE_NAME} (left in DRAFT — "
          "review it, then Submit)")

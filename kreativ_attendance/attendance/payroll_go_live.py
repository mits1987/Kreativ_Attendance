"""Payroll readiness, draft-slip generation and reconciliation.

THE THREE THINGS THIS DOES
--------------------------
1. `readiness(year, month)`
   A checklist of everything that has to be true before a payslip can be
   generated. Every item says what it is, whether it BLOCKS, and what to do
   about it. Nothing is created until the blocking items are clear.

2. `create_salary_slips(year, month, dry_run=False)`
   Creates DRAFT Salary Slips for the employees whose Monthly Attendance
   Summary has been reviewed, and reconciles every one of them against the
   pure engine before it is kept. A slip that does not reconcile is deleted,
   not kept. With `dry_run=True` the whole run is rolled back at the end, so
   the operator sees the REAL slips — HRMS's own numbers, not a preview —
   without leaving anything behind.

3. `reconcile(year, month)`
   Compares the preview (the pure engine, `payroll_math`) with the slips that
   exist, line by line, so a human can sign the month off before anything is
   submitted.

WHY THE ENGINE IS CHECKED AGAINST THE SLIP
------------------------------------------
The preview is computed by `payroll_math`. The payslip is computed by HRMS's
own formula engine, running the formulas stored on the Salary Structure. Two
engines, two sets of numbers — and they only agree if the structure's
formulas, the employee's wage data and the attendance figures are all correct
and current. A stale formula (an old PF ceiling, a month test that no longer
matches the settings) would show up as a silent difference on the payslip.
Comparing them turns that into a refusal.

THE CORRECTION LAYER
--------------------
Errors are corrected where they are made, not in the payslip:

    punch  ->  KG Employee Attendance Shift  ->  Monthly Attendance Summary
            ->  (HR reviews it: Draft -> Reviewed -> Locked)  ->  Salary Slip

A slip is only ever built from a Reviewed or Locked summary, and the slip
refuses to build if the summary no longer matches the shift table. So a
correction made after review sends the summary back to Draft (the summary
build preserves reviewed rows only when the underlying data has not changed)
rather than producing a payslip that silently disagrees with the attendance.
"""

import frappe
from frappe.utils import flt, getdate

from kreativ_attendance.attendance import settings as kg_settings
from kreativ_attendance.attendance import statutory

STRUCTURE_NAME = "Kreativ Gravures Monthly"
ALLOWED_ROLES = ("System Manager", "HR Manager", "HR User")

# The components the engine computes and the slip must reproduce exactly.
RECONCILED_COMPONENTS = ("PF", "ESI", "PT", "LWF")
TOLERANCE = 1.0


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------

def readiness(year: int, month: int, allow_unpriced: bool = False) -> dict:
    """Everything that has to be true before slips can be generated.

    `allow_unpriced=True` lets the month go out for the employees whose wage
    IS set, while the employees whose wage is NOT set are left unpaid and
    reported. It is a deliberate choice, never a default: a payslip of zero
    for somebody who should have been paid is the worst possible outcome, so
    an unpriced employee is skipped rather than guessed at.
    """
    from datetime import date

    year, month = int(year), int(month)
    period_start = date(year, month, 1)
    if month == 12:
        period_end = date(year + 1, 1, 1)
    else:
        period_end = date(year, month + 1, 1)

    checks = []

    def check(key, label, ok, blocking, detail=""):
        checks.append({
            "key": key, "label": label, "ok": bool(ok),
            "blocking": bool(blocking), "detail": detail,
        })

    # --- The month itself -------------------------------------------------
    summaries = frappe.get_all(
        "KG Monthly Attendance Summary",
        filters={"period_year": year, "period_month": month},
        # `period_year` / `period_month` are NOT optional here: the staleness
        # guards read them to work out which month to check. Without them
        # every row silently answered "not stale".
        fields=["name", "employee", "employee_name", "status", "pay_days",
                "period_year", "period_month", "total_hours", "credited_hours",
                "wd", "wo", "ph",
                "holiday_list",
                "rate_of_wages", "standard_hours", "ot_hours",
                "days_in_month", "ot_amount", "bonus_amount"],
        order_by="employee",
    )
    check("summaries_exist", "The month has attendance summaries",
          bool(summaries), True,
          "{0} summary rows".format(len(summaries)) if summaries
          else "No summary rows for {0}-{1:02d}. Run the month close first."
               .format(year, month))

    # --- The review layer -------------------------------------------------
    unreviewed = [s for s in summaries
                  if (s.status or "Draft") not in ("Reviewed", "Locked")]
    check("summaries_reviewed", "Every summary has been reviewed by HR",
          not unreviewed, True,
          "{0} row(s) are still in Draft: {1}".format(
              len(unreviewed),
              ", ".join(s.employee for s in unreviewed[:10])
              + (" ..." if len(unreviewed) > 10 else ""))
          if unreviewed else "{0} rows reviewed or locked".format(len(summaries)))

    # --- The summary still matches the punches and the employee record -----
    # Three kinds of staleness, and ALL block:
    #   * the CALENDAR moved - the Holiday List was edited after the summary
    #     was built, so WD/WO/PH (and therefore Pay Days) no longer describe
    #     the month the slip would be paid for;
    #   * the hours moved - the shift table no longer produces the worked
    #     hours the summary recorded;
    #   * the MONEY moved - the employee's wage or working_hours was changed
    #     after the summary was built, so the stored overtime amount is no
    #     longer that employee's overtime.
    stale_calendar = _stale_calendar_map(summaries)
    stale_hours = _stale_summaries(summaries)
    stale_pay = _stale_pay_input_map(summaries)
    stale_employees = []
    for s in summaries:
        employee = s["employee"]
        reason = stale_calendar.get(employee)
        if reason:
            stale_employees.append("{0} ({1})".format(employee, reason))
        elif stale_pay.get(employee):
            stale_employees.append("{0} ({1})".format(employee, stale_pay[employee]))
        elif any(h["employee"] == employee for h in stale_hours):
            stale_employees.append("{0} ({1})".format(
                employee,
                next(h["reason"] for h in stale_hours
                     if h["employee"] == employee)))
    check("summaries_current",
          "Every summary still matches the shift table and the employee record",
          not stale_employees, True,
          "{0} stale row(s): {1}".format(
              len(stale_employees), ", ".join(stale_employees[:10]))
          if stale_employees else "no stale rows")

    # --- Wage data --------------------------------------------------------
    employees = _employees_for(summaries)
    unpriced = [e for e in employees if _wage_total(e) <= 0]
    payable = [e for e in employees if _wage_total(e) > 0]
    check("wages_present", "Every employee in the month has a wage",
          not unpriced or allow_unpriced, True,
          "{0} employee/employees have no wage at all and will NOT be paid: {1}. "
          "Set their Basic / HRA / Conveyance / Medical / Other on the Employee "
          "record and run payroll again, or approve paying the month without "
          "them.".format(
              len(unpriced), ", ".join(e["employee"] for e in unpriced[:10]))
          if unpriced else "{0} employees priced".format(len(payable)))

    # --- The employees can actually be paid --------------------------------
    # HRMS refuses to create a Salary Slip for an employee whose status is
    # "Inactive" ("Transactions cannot be created for an Inactive Employee").
    # A leaver who was active during the month still earned that month's pay,
    # so they need their status set to "Left" before the slip can be built —
    # the mistake is easy to make and it used to surface only as a failed
    # slip halfway through a run.
    inactive = [e for e in employees if (e.get("status") or "") == "Inactive"]
    check("employees_payable", "Every employee in the month can be paid",
          not inactive, True,
          "{0} employee(s) are Inactive, so HRMS will refuse to build their "
          "payslip: {1}. Set their status to 'Left' (they still earned the "
          "month) or leave them out of this run.".format(
              len(inactive),
              ", ".join("{0} ({1})".format(e["employee"], e.get("employee_name"))
                        for e in inactive[:10]))
          if inactive else "no Inactive employees in this month")

    # --- The salary structure ---------------------------------------------
    structure = (frappe.get_doc("Salary Structure", STRUCTURE_NAME)
                 if frappe.db.exists("Salary Structure", STRUCTURE_NAME) else None)
    check("structure_submitted", "The salary structure is submitted",
          structure is not None and structure.docstatus == 1, True,
          "'{0}' is {1}".format(
              STRUCTURE_NAME,
              "submitted" if structure and structure.docstatus == 1
              else "still a DRAFT — review it and submit it")
          if structure else "Salary Structure '{0}' does not exist".format(STRUCTURE_NAME))

    # --- A submitted assignment for every employee -------------------------
    # One query for every employee, not one query per employee: the readiness
    # check is called on every screen refresh.
    submitted_ssa = {}
    if payable:
        for row in frappe.get_all(
            "Salary Structure Assignment",
            filters={"employee": ["in", [e["employee"] for e in payable]],
                     "docstatus": 1},
            fields=["employee", "from_date"],
        ):
            submitted_ssa.setdefault(row.employee, []).append(row.from_date)

    missing_ssa = []
    for e in payable:
        dates = submitted_ssa.get(e["employee"]) or []
        if not dates:
            missing_ssa.append((e["employee"], "no submitted assignment"))
        elif not any(getdate(d) <= period_end for d in dates if d):
            # HRMS picks the assignment with the LATEST from_date among those
            # where from_date <= start_date OR <= end_date OR <= joining_date
            # (SalarySlip.check_sal_struct). Comparing against the END of the
            # period is what HRMS does — a mid-month joiner's assignment
            # starts on their joining date and is still the right one for the
            # month they joined in.
            missing_ssa.append(
                (e["employee"],
                 "no assignment covering {0}-{1:02d}".format(year, month)))
    check("assignments_submitted",
          "Every employee has a submitted salary structure assignment",
          not missing_ssa, True,
          "{0} employee(s) without one: {1}".format(
              len(missing_ssa),
              ", ".join("{0} ({1})".format(a, b) for a, b in missing_ssa[:10]))
          if missing_ssa else "{0} assignments in place".format(len(payable)))

    # --- The formulas on the structure match the settings ------------------
    formulas_ok, formulas_detail = _formulas_current(structure)
    check("formulas_current", "The payroll formulas match the current settings",
          formulas_ok, True, formulas_detail)

    # --- Overtime and bonus have reached payroll --------------------------
    missing_payroll_rows = _missing_additional_salaries(summaries, year, month)
    check("payroll_rows_present",
          "Overtime and Production Bonus have been written to payroll",
          not missing_payroll_rows, True,
          "{0} employee/employees are missing an overtime or bonus row: {1}. "
          "Run 'Write payroll to HRMS' first.".format(
              len(missing_payroll_rows),
              ", ".join("{0} ({1})".format(a, b)
                        for a, b in missing_payroll_rows[:10]))
          if missing_payroll_rows else
          "every overtime and bonus amount has a payroll row")

    # --- Statutory registration (a WARNING, not a blocker) ----------------
    pf_registered = [e for e in payable if int(e.get("pf_applicable") or 0)]
    esi_registered = [e for e in payable if int(e.get("esi_applicable") or 0)]
    above_esi = [
        e for e in esi_registered
        if flt(e.get("kg_basic")) > kg_settings.esi_wage_ceiling()
    ]
    check("statutory_registration", "PF / ESI registration confirmed",
          True, False,
          "{0} of {1} employees in this month are registered for PF, {2} for ESI."
          .format(len(pf_registered), len(payable), len(esi_registered))
          + (" {0} registered ESI employee(s) are ABOVE the Rs {1:,.0f} ceiling, "
             "so no ESI is deducted for them: {2}.".format(
                 len(above_esi), kg_settings.esi_wage_ceiling(),
                 ", ".join(e["employee"] for e in above_esi[:10]))
             if above_esi else ""))

    # --- GL accounts (needed to POST, not to draft) -----------------------
    without_account = _components_without_gl_account()
    check("gl_accounts", "Salary components have GL accounts",
          not without_account, False,
          "{0} component(s) have no account: {1}. Draft slips can still be "
          "created, but the Payroll Entry cannot post journals until these "
          "are mapped.".format(len(without_account), ", ".join(without_account))
          if without_account else "all components mapped")

    # --- Income tax --------------------------------------------------------
    has_slab = (frappe.db.exists("Income Tax Slab")
                or frappe.db.exists("Taxable Salary Slab"))
    check("income_tax", "Income tax is configured",
          bool(has_slab), False,
          "No Income Tax Slab on this site, so no tax is deducted and the "
          "net pay shown is gross minus the statutory deductions only."
          if not has_slab else "income tax is configured")

    # --- Operating mode ----------------------------------------------------
    check("shadow_mode", "Shadow Mode is off",
          not kg_settings.is_shadow_mode(), True,
          "Shadow Mode is ON: the close does not write payroll documents."
          if kg_settings.is_shadow_mode() else "Shadow Mode is off")

    blocking = [c for c in checks if c["blocking"] and not c["ok"]]
    warnings = [c for c in checks if not c["blocking"] and not c["ok"]]

    return {
        "period": "{0}-{1:02d}".format(year, month),
        "checks": checks,
        "ready": not blocking,
        "blocking": blocking,
        "warnings": warnings,
        "employees": len(employees),
        "payable": len(payable),
        # The employees with no wage at all. They are NOT paid and NOT guessed
        # at — they are reported, loudly, every single time.
        "unpriced": [{"employee": e["employee"], "employee_name": e["employee_name"]}
                     for e in unpriced],
        "allow_unpriced": bool(allow_unpriced),
    }


def _wage_total(employee: dict) -> float:
    """Basic + HRA + Conveyance + Medical + Other for one Employee row."""
    return sum(flt(employee.get(k) or 0) for k in
               ("kg_basic", "kg_hra", "kg_conveyance", "kg_medical", "kg_other"))


def _employees_for(summaries):
    """The Employee rows for the employees in a period."""
    if not summaries:
        return []
    emp_ids = [s.employee for s in summaries]
    rows = frappe.get_all(
        "Employee",
        filters={"name": ["in", emp_ids]},
        fields=["name", "employee_name", "status", "kg_basic", "kg_hra",
                "kg_conveyance", "kg_medical", "kg_other", "pf_applicable",
                "esi_applicable", "is_person_with_disability"],
    )
    return [{"employee": r.name, "employee_name": r.employee_name, **dict(r)}
            for r in rows]


def _stale_summaries(summaries):
    """Summary rows whose hours no longer match the shift table.

    A row we CANNOT check is returned as stale. Skipping it quietly is how
    this guard stayed broken for months: the query that feeds it did not
    load `period_year`, `frappe._dict` answered None for the missing key,
    and every row looked "not stale".

    Returns [{"employee", "reason"}].
    """
    from kreativ_attendance.attendance.salary_slip_override import (
        _stale_hours,
        _summary_period,
    )

    stale = []
    for s in summaries:
        year, month = _summary_period(s)
        if not year or not month:
            stale.append({"employee": s.get("employee"), "reason": "cannot be checked"})
            continue
        try:
            result = _stale_hours(s)
        except Exception:
            frappe.log_error(
                title="KG Attendance: could not check a summary row for stale hours",
                message=frappe.get_traceback(),
            )
            result = True
        if result is not None:
            reason = "attendance hours changed"
            if isinstance(result, tuple) and len(result) == 3:
                live, stored, what = result
                reason = "{0} changed ({1} -> {2})".format(
                    what, round(stored, 2), round(live, 2))
            stale.append({"employee": s.get("employee"), "reason": reason})
    return stale


def _stale_pay_input_map(summaries):
    """{employee: reason} for summaries whose wage/standard hours moved."""
    from kreativ_attendance.attendance.salary_slip_override import _stale_pay_input_map

    return _stale_pay_input_map(summaries)


def _stale_calendar_map(summaries):
    """{employee: reason} for summaries whose holiday calendar moved."""
    from kreativ_attendance.attendance.salary_slip_override import _stale_calendar_map

    return _stale_calendar_map(summaries)


def _formulas_current(structure):
    """True when the structure's PF / ESI rows match the settings.

    Both the FORMULA and the CONDITION are compared: the PF deduction is one
    formula with a flag condition, ESI is a formula plus a coverage condition,
    and a stale condition is just as dangerous as a stale formula.
    """
    if structure is None:
        return False, "Salary Structure '{0}' does not exist".format(STRUCTURE_NAME)

    s = kg_settings.statutory_settings()
    expected = {
        "PF": {
            "formula": statutory.pf_formula(
                current=s["pf_wage_ceiling"], previous=s["pf_wage_ceiling_previous"]),
            "condition": statutory.pf_condition(),
        },
        "ESI": {
            "formula": statutory.esi_formula(),
            "condition": statutory.esi_condition(
                normal=s["esi_wage_ceiling"], pwd=s["esi_wage_ceiling_pwd"]),
        },
    }
    rows = {}
    for table in ("earnings", "deductions"):
        for row in structure.get(table) or []:
            rows[row.salary_component] = row

    problems = []
    for component, want in expected.items():
        row = rows.get(component)
        if row is None:
            problems.append("{0} is missing from the structure".format(component))
            continue
        if (row.formula or "") != want["formula"]:
            problems.append(
                "{0}'s formula is out of date (structure: {1})".format(
                    component, row.formula or "(none)"))
        if (row.condition or "") != want["condition"]:
            problems.append(
                "{0}'s condition is out of date (structure: {1})".format(
                    component, row.condition or "(none)"))
    if problems and structure.docstatus == 1:
        problems.append(
            "the structure is submitted — amend it to change a formula, "
            "then the assignments as well")
    return (not problems), "; ".join(problems) if problems else \
        "PF and ESI rules are current"


def _components_without_gl_account():
    """Salary components used by the structure that have no GL account."""
    if not frappe.db.exists("Salary Structure", STRUCTURE_NAME):
        return []
    structure = frappe.get_doc("Salary Structure", STRUCTURE_NAME)
    names = set()
    for table in ("earnings", "deductions"):
        for row in structure.get(table) or []:
            names.add(row.salary_component)
    if not names:
        return []
    mapped = set(frappe.get_all(
        "Salary Component Account",
        filters={"parent": ["in", list(names)]},
        pluck="parent",
    ))
    return sorted(names - mapped)


def _missing_additional_salaries(summaries, year, month):
    """Employees whose overtime or bonus has no submitted Additional Salary.

    HRMS picks a non-recurring Additional Salary up only when its payroll_date
    falls inside the payroll period, so a row that was never written (or was
    written for a different period) means the payslip silently pays no
    overtime. KGSalarySlip refuses that slip; this check says so up front.
    """
    from kreativ_attendance.attendance.calendar_util import period_bounds

    _, end = period_bounds(int(year), int(month))
    payroll_date = frappe.utils.add_days(end, -1)

    wanted = []
    for s in summaries:
        if flt(s.get("ot_amount") or 0) > 0:
            wanted.append((s.employee, "Overtime"))
        if flt(s.get("bonus_amount") or 0) > 0:
            wanted.append((s.employee, "Production Bonus"))
    if not wanted:
        return []

    rows = frappe.get_all(
        "Additional Salary",
        filters=[
            ["salary_component", "in", ["Overtime", "Production Bonus"]],
            ["payroll_date", "=", payroll_date],
            ["docstatus", "=", 1],
        ],
        fields=["employee", "salary_component"],
    )
    have = {(r.employee, r.salary_component) for r in rows}
    return [(emp, comp) for emp, comp in wanted if (emp, comp) not in have]


# ---------------------------------------------------------------------------
# Slip creation
# ---------------------------------------------------------------------------

def create_salary_slips(year: int, month: int, dry_run: bool = False,
                        commit: bool = True, allow_unpriced: bool = False) -> dict:
    """Create DRAFT Salary Slips for the reviewed month.

    Every slip is reconciled against the engine before it is kept. A slip that
    does not reconcile is deleted and reported — it is never left on the desk
    to be submitted by mistake.

    With `dry_run=True` the whole run is rolled back: the operator sees the
    real HRMS numbers without anything being left behind.

    `commit=False` leaves the transaction open, for a caller that wants to
    inspect the slips before deciding to keep them.

    `allow_unpriced=True` pays the month for the employees whose wage is set
    and leaves the others unpaid. It is never the default.
    """
    year, month = int(year), int(month)
    state = readiness(year, month, allow_unpriced=allow_unpriced)
    if not state["ready"]:
        return {
            "created": [], "failed": [], "skipped": [], "dry_run": bool(dry_run),
            "readiness": state,
            "message": "Not ready: {0} blocking check(s) failed.".format(
                len(state["blocking"])),
        }

    preview = _preview_rows(year, month)
    period_start, period_end = _period_bounds(year, month)

    payroll_entry = _payroll_entry(year, month, period_start, period_end)
    if payroll_entry is None:
        return {
            "created": [], "failed": [], "skipped": [], "dry_run": bool(dry_run),
            "readiness": state,
            "message": "Could not create the Payroll Entry.",
        }

    existing = set(frappe.get_all(
        "Salary Slip",
        filters={"payroll_entry": payroll_entry, "docstatus": ["<", 2]},
        pluck="employee",
    ))
    unpriced = {u["employee"] for u in state.get("unpriced") or []}

    created, failed, skipped = [], [], []
    for employee in sorted(preview):
        if employee in unpriced:
            skipped.append({
                "employee": employee,
                "reason": "no wage on the Employee record — NOT PAID",
            })
            continue
        if employee in existing:
            skipped.append({"employee": employee, "reason": "a slip already exists"})
            continue
        savepoint = "kg_slip_{0}".format(employee.replace("-", "_"))
        try:
            frappe.db.savepoint(savepoint)
            slip = _make_slip(payroll_entry, employee, period_start, period_end)
            problems = _reconcile_slip(slip, preview[employee])
            if problems:
                frappe.db.rollback(save_point=savepoint)
                failed.append({"employee": employee, "problems": problems})
                continue
            frappe.db.release_savepoint(savepoint)
            created.append({
                "employee": employee,
                "name": slip.name,
                "gross": flt(slip.gross_pay),
                "deduction": flt(slip.total_deduction),
                "net": flt(slip.net_pay),
            })
        except Exception as e:
            frappe.db.rollback(save_point=savepoint)
            failed.append({"employee": employee, "problems": [str(e)]})

    totals = {
        "gross": sum(c["gross"] for c in created),
        "deduction": sum(c["deduction"] for c in created),
        "net": sum(c["net"] for c in created),
    }

    if dry_run:
        # Nothing this run wrote stays on the site.
        frappe.db.rollback()
        message = ("DRY RUN — {0} slip(s) were built and checked, then rolled "
                   "back. Nothing was saved.".format(len(created)))
    elif commit:
        frappe.db.commit()
        message = ("{0} draft slip(s) created, {1} failed, {2} skipped."
                   .format(len(created), len(failed), len(skipped)))
    else:
        message = ("{0} draft slip(s) created, {1} failed, {2} skipped. "
                   "Nothing committed yet.".format(
                       len(created), len(failed), len(skipped)))

    not_paid = [s for s in skipped
                if "NOT PAID" in (s.get("reason") or "")]
    if not_paid:
        message += (" {0} employee(s) were NOT paid because their wage is not "
                    "set: {1}.".format(
                        len(not_paid), ", ".join(s["employee"] for s in not_paid)))

    return {
        "created": created,
        "failed": failed,
        "skipped": skipped,
        "totals": totals,
        "payroll_entry": payroll_entry,
        "readiness": state,
        "dry_run": bool(dry_run),
        "message": message,
    }


def _preview_rows(year, month):
    """{employee: preview row} from the pure engine."""
    from kreativ_attendance.attendance.api import preview_payroll

    result = preview_payroll(year=year, month=month)
    return {r["employee"]: r for r in result["rows"]}


def _period_bounds(year, month):
    """(first day, last day) of the pay period, as dates."""
    from datetime import date
    from datetime import timedelta

    start = date(int(year), int(month), 1)
    if int(month) == 12:
        end = date(int(year) + 1, 1, 1) - timedelta(days=1)
    else:
        end = date(int(year), int(month) + 1, 1) - timedelta(days=1)
    return start, end


def _payroll_entry(year, month, period_start, period_end):
    """The draft Payroll Entry for the month, created if it is not there yet."""
    company = frappe.defaults.get_global_default("company")
    if not company:
        frappe.throw("No default Company is set. Set one in Global Defaults.")

    name = frappe.db.get_value(
        "Payroll Entry",
        {"start_date": period_start, "end_date": period_end, "docstatus": ["<", 2]},
        "name",
    )
    if name:
        return name

    pe = frappe.get_doc({
        "doctype": "Payroll Entry",
        "company": company,
        "posting_date": period_end,
        "start_date": period_start,
        "end_date": period_end,
        "payroll_frequency": "Monthly",
        "exchange_rate": 1,
        "currency": frappe.db.get_value("Company", company, "default_currency") or "INR",
        "payroll_payable_account": frappe.db.get_value(
            "Company", company, "default_payroll_payable_account"),
    })
    pe.insert(ignore_permissions=True)
    try:
        pe.fill_employee_details()
        pe.save(ignore_permissions=True)
    except Exception:
        frappe.log_error(title="Payroll Entry {0}: could not fill employees".format(pe.name),
                         message=frappe.get_traceback())
    return pe.name


def _make_slip(payroll_entry, employee, period_start, period_end):
    """One DRAFT Salary Slip, built the way HRMS builds it.

    This mirrors hrms/payroll/doctype/payroll_entry/payroll_entry.py
    `create_salary_slips_for_employees` exactly, so the slip goes through the
    same validate() path — which is where KGSalarySlip's guards run.
    """
    company = frappe.defaults.get_global_default("company")
    slip = frappe.get_doc({
        "doctype": "Salary Slip",
        "employee": employee,
        "salary_slip_based_on_timesheet": 0,
        "payroll_frequency": "Monthly",
        "start_date": period_start,
        "end_date": period_end,
        "company": company,
        "posting_date": period_end,
        "payroll_entry": payroll_entry,
        "exchange_rate": 1,
        "currency": frappe.db.get_value("Company", company, "default_currency") or "INR",
    })
    slip.insert(ignore_permissions=True)
    return slip


def _reconcile_slip(slip, preview):
    """Compare a slip with the engine. Returns a list of problems (empty = ok)."""
    problems = []

    gross = flt(slip.gross_pay)
    if abs(gross - flt(preview["gross"])) > TOLERANCE:
        problems.append(
            "gross pay is {0:.2f} on the slip but the engine gives {1:.2f}".format(
                gross, flt(preview["gross"])))

    slip_components = {}
    for row in slip.deductions or []:
        if row.get("additional_salary"):
            continue
        slip_components[row.salary_component] = flt(row.get("amount"))

    expected = {
        "PF": flt(preview["pf"]),
        "ESI": flt(preview["esi"]),
        "PT": flt(preview["pt"]),
        "LWF": flt(preview["lwf"]),
    }
    for component, amount in expected.items():
        actual = slip_components.get(component, 0.0)
        if abs(actual - amount) > TOLERANCE:
            problems.append(
                "{0} is {1:.2f} on the slip but the engine gives {2:.2f}".format(
                    component, actual, amount))

    return problems


# ---------------------------------------------------------------------------
# Reconciliation for the reviewer
# ---------------------------------------------------------------------------

def reconcile(year: int, month: int) -> dict:
    """Preview against the slips that exist, line by line."""
    year, month = int(year), int(month)
    preview = _preview_rows(year, month)
    period_start, period_end = _period_bounds(year, month)

    slips = frappe.get_all(
        "Salary Slip",
        filters={
            "start_date": ["between", [period_start, period_end]],
            "docstatus": ["<", 2],
        },
        fields=["name", "employee", "employee_name", "docstatus", "gross_pay",
                "total_deduction", "net_pay", "payroll_entry"],
        order_by="employee",
    )

    rows = []
    for slip in slips:
        expected = preview.get(slip.employee)
        row = {
            "employee": slip.employee,
            "employee_name": slip.employee_name,
            "slip": slip.name,
            "docstatus": slip.docstatus,
            "slip_gross": flt(slip.gross_pay),
            "slip_deduction": flt(slip.total_deduction),
            "slip_net": flt(slip.net_pay),
            "engine_gross": flt(expected["gross"]) if expected else None,
            "engine_deduction": flt(expected["total_deduction"]) if expected else None,
            "engine_net": flt(expected["net"]) if expected else None,
            "problems": [],
        }
        if not expected:
            row["problems"].append("no preview row for this employee")
        else:
            if abs(row["slip_gross"] - row["engine_gross"]) > TOLERANCE:
                row["problems"].append(
                    "gross {0:.2f} vs {1:.2f}".format(
                        row["slip_gross"], row["engine_gross"]))
            if abs(row["slip_deduction"] - row["engine_deduction"]) > TOLERANCE:
                row["problems"].append(
                    "deduction {0:.2f} vs {1:.2f}".format(
                        row["slip_deduction"], row["engine_deduction"]))
        rows.append(row)

    missing = sorted(e for e in preview if e not in {s.employee for s in slips})
    return {
        "period": "{0}-{1:02d}".format(year, month),
        "rows": rows,
        "slips": len(rows),
        "missing_slips": missing,
        "problems": sum(1 for r in rows if r["problems"]),
    }

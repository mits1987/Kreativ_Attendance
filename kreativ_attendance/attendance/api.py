"""Whitelisted (client-callable) API endpoints for the attendance module.

Exposed via /api/method/kreativ_attendance.attendance.api.<name>
"""
import frappe
from frappe import _

from datetime import date

from kreativ_attendance.attendance.service import (
    recalculate_period,
    recalculate_employee_for_period,
)
# Alias: this module defines a whitelisted function with the same name below.
# Without the alias the endpoint would shadow the import and call itself
# (infinite recursion).
from kreativ_attendance.attendance.service import (
    recalculate_for_checkin as _service_recalculate_for_checkin,
)
# Alias: this module defines a whitelisted function with the same name below.
# Without the alias the endpoint would shadow the import and call itself
# (infinite recursion).
from kreativ_attendance.attendance.service import (
    apply_missing_punch_credits as _service_apply_missing_punch_credits,
)

ALLOWED_ROLES = ("System Manager", "HR Manager", "HR User")


def _format_hhmm(seconds: int) -> str:
    """Convert seconds to HH:MM string."""
    h = seconds // 3600
    m = (seconds % 3600) // 60
    return f"{h}:{m:02d}"


@frappe.whitelist()
def month_summary(year: int = None, month: int = None) -> dict:
    """Return monthly attendance summary for the dashboard.

    Returns:
        {
            "totals": {employees, present_days, total_hours, overtime, anomalies},
            "rows": [{employee, employee_name, department, present_days, total_hours, overtime, anomalies}],
            "missing_standard_hours": [employee, ...]
        }
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    year = int(year)
    month = int(month)
    if not (1 <= month <= 12):
        frappe.throw(_("Month must be between 1 and 12"))

    from datetime import date
    period_start = date(year, month, 1)
    period_end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

    # Get all shifts for the period
    shifts = frappe.db.get_all(
        "KG Employee Attendance Shift",
        filters=[
            ["shift_date", ">=", period_start],
            ["shift_date", "<", period_end],
        ],
        fields=["employee", "employee_name", "department", "shift_date",
                "worked_seconds", "overtime_seconds", "status", "anomaly_reason"],
    )

    # Build per-employee aggregation
    emp_data = {}
    worked_dates = {}
    for s in shifts:
        emp = s.employee
        if emp not in emp_data:
            emp_data[emp] = {
                "employee": emp,
                "employee_name": s.employee_name,
                "department": s.department,
                "present_days": 0,
                "worked_seconds": 0,
                "overtime_seconds": 0,
                "anomalies": 0,
            }
            worked_dates[emp] = set()
        d = emp_data[emp]
        if s.status == "Paired" or s.status == "Manual":
            # A shift row is an IN/OUT PAIR, not a day. One row per paired
            # shift means two rows on the same date are one day of presence,
            # so present days are counted as DISTINCT DATES — the same way
            # the shift summary report counts them. Counting rows made the
            # dashboard disagree with the report by construction.
            worked_dates[emp].add(str(s.shift_date))
            d["worked_seconds"] += s.worked_seconds or 0
            d["overtime_seconds"] += s.overtime_seconds or 0
        if s.status in ("Anomaly", "Missing Check-Out"):
            d["anomalies"] += 1

    for emp, d in emp_data.items():
        d["present_days"] = len(worked_dates[emp])

    # Totals
    totals = {
        "employees": len(emp_data),
        "present_days": sum(d["present_days"] for d in emp_data.values()),
        "total_hours": _format_hhmm(sum(d["worked_seconds"] for d in emp_data.values())),
        "overtime": _format_hhmm(sum(d["overtime_seconds"] for d in emp_data.values())),
        "anomalies": sum(d["anomalies"] for d in emp_data.values()),
    }

    # Rows for table
    rows = []
    for d in sorted(emp_data.values(), key=lambda x: x["employee"]):
        rows.append({
            "employee": d["employee"],
            "employee_name": d["employee_name"],
            "department": d["department"],
            "present_days": d["present_days"],
            "total_hours": _format_hhmm(d["worked_seconds"]),
            "overtime": _format_hhmm(d["overtime_seconds"]),
            "anomalies": d["anomalies"],
        })

    # Missing standard hours
    emps_with_shifts = set(emp_data.keys())
    have_hours = set(frappe.get_all("Employee", filters={"working_hours": [">", 0]}, pluck="name"))
    missing_standard_hours = sorted(emps_with_shifts - have_hours)

    return {
        "totals": totals,
        "rows": rows,
        "missing_standard_hours": missing_standard_hours,
    }


@frappe.whitelist()
def recalculate_year_month(year: int = None, month: int = None) -> dict:
    """Recalculate KG Employee Attendance Shift records for the given month/year.

    Args:
        year: e.g. 2026
        month: e.g. 5 (May)

    Returns dict with counts of paired/anomalies/employees affected.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    year = int(year)
    month = int(month)
    if not (1 <= month <= 12):
        frappe.throw(_("Month must be between 1 and 12"))
    return recalculate_period(year=year, month=month, employee=None)


@frappe.whitelist()
def recalculate_employee(emp: str = None, year: int = None, month: int = None) -> dict:
    """Recalculate KG Employee Attendance Shift records for ONE employee in a given period."""
    frappe.only_for(ALLOWED_ROLES)
    if not emp or not year or not month:
        frappe.throw(_("Employee, year and month are all required"))
    return recalculate_employee_for_period(emp_id=emp, year=int(year), month=int(month))


@frappe.whitelist()
def apply_missing_punch_credits(year: int = None, month: int = None,
                                dry_run: int = 0) -> dict:
    """Apply the approved missing-punch credits of a period.

    A case in `KG Attendance Settings.missing_punch_credits` says: this
    employee worked this shift and one of the two punches was never
    recorded, so the shift is credited with the assigned shift hours. The
    missing half is created as a policy punch and the month is rebuilt, so
    the credit survives every later rebuild.

    See attendance/missing_punch.py for the rule.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    year = int(year)
    month = int(month)
    if not (1 <= month <= 12):
        frappe.throw(_("Month must be between 1 and 12"))
    return _service_apply_missing_punch_credits(year=year, month=month,
                                                 dry_run=bool(int(dry_run or 0)))


@frappe.whitelist()
def recalculate_for_checkin(checkin_name: str = None) -> dict:
    """Manual trigger — same as what runs when an Employee Checkin is saved.

    Wipes & rebuilds the affected employee's shifts for current AND previous month.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not checkin_name:
        frappe.throw(_("checkin_name is required"))
    return _service_recalculate_for_checkin(checkin_name)


@frappe.whitelist()
def unlock_period(emp: str = None, year: int = None, month: int = None, reason: str = "") -> dict:
    """Unlock a KG Employee Shift Lock period so corrections can be made.

    Requires: emp, year, month, and a non-empty reason for audit trail.
    Clears the `locked` flag and `lock_period` on all affected KG Employee Attendance Shift records.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not emp:
        frappe.throw(_("Employee is required"))
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    if not reason or not reason.strip():
        frappe.throw(_("An unlock reason is required for audit trail"))

    year = int(year)
    month = int(month)

    from frappe.utils import now_datetime
    from kreativ_attendance.attendance.lock import release_shift_flags

    lock = frappe.db.get_value(
        "KG Employee Shift Lock",
        [
            ["employee", "=", emp],
            ["period_year", "=", year],
            ["period_month", "=", month],
            ["unlocked_at", "is", "not set"],
        ],
        "name",
    )
    if not lock:
        frappe.throw(_("No active lock found for {0} in {1}-{2}. Already unlocked?").format(emp, year, month))

    # Unlock the lock record
    lock_doc = frappe.get_doc("KG Employee Shift Lock", lock)
    lock_doc.is_unlocked = 1
    lock_doc.unlocked_at = now_datetime()
    lock_doc.unlocked_by = frappe.session.user
    lock_doc.unlock_reason = reason.strip()
    lock_doc.save(ignore_permissions=True)

    released = release_shift_flags(emp, year, month)

    frappe.db.commit()
    return {
        "status": "unlocked",
        "lock": lock,
        "shifts_released": released,
        "period": f"{year}-{month:02d}",
    }


@frappe.whitelist()
def preview_payroll(year: int = None, month: int = None) -> dict:
    """Dry-run payroll computation for a month — no records written.

    Returns per-employee salary breakdown using KG Monthly Attendance Summary
    data + Employee custom fields (kg_basic, etc.) + payroll_math.compute_salary().

    ONE SOURCE OF TRUTH: pay days and the proration divisor are read straight
    off the summary row, not recomputed here. The preview used to rebuild
    pay_days from PD + WO + PH while the summary applied the absent-deduction
    rule, so the two disagreed on every row where the rule bit.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    year, month = int(year), int(month)

    from kreativ_attendance.attendance.payroll_math import compute_salary, lwf_for_month
    from kreativ_attendance.attendance import settings as kg_settings

    lwf_amount = float(kg_settings.get("lwf_amount", 6) or 0)
    lwf_months = kg_settings.get("lwf_months", "6,12")
    lwf = lwf_for_month(month, lwf_months, lwf_amount)
    statutory = kg_settings.statutory_settings()

    summaries = frappe.get_all(
        "KG Monthly Attendance Summary",
        filters={"period_year": year, "period_month": month},
        # `period_year` / `period_month` are needed by the staleness check -
        # without them it answered "not stale" for every row.
        fields=["name", "employee", "employee_name", "pd", "wo", "ph", "pay_days",
                "period_year", "period_month", "holiday_list",
                "ot_hours", "ot_amount", "standard_hours", "total_hours",
                "credited_hours",
                "wd", "rate_of_wages", "anomaly_count", "days_in_month",
                "bonus_amount"],
        order_by="employee",
    )
    if not summaries:
        return {"rows": [], "totals": {}}

    emp_ids = [s.employee for s in summaries]
    emps = frappe.get_all(
        "Employee",
        filters={"name": ["in", emp_ids]},
        fields=["name", "employee_name", "salary_sheet_id",
                "kg_basic", "kg_hra", "kg_conveyance", "kg_medical", "kg_other",
                "pf_applicable", "esi_applicable", "is_person_with_disability"],
    )
    emp_map = {e.name: e for e in emps}

    bonuses = _production_bonus_map(emp_ids, year, month)

    # The pay period runs from the 1st to the last day of the month. It
    # selects which PF wage ceiling is in force (see attendance/statutory.py).
    period_start = date(year, month, 1)

    rows = []
    for s in summaries:
        e = emp_map.get(s.employee, {})
        # The bonus is the figure HR entered on the summary row, PLUS any
        # Production Bonus Additional Salary added directly in HRMS. Rows
        # this app created from the summary are excluded, so the same money
        # is never counted twice.
        bonus = float(s.bonus_amount or 0) + bonuses.get(s.employee, 0.0)
        result = compute_salary(
            basic=e.get("kg_basic") or 0,
            hra=e.get("kg_hra") or 0,
            con=e.get("kg_conveyance") or 0,
            med=e.get("kg_medical") or 0,
            other=e.get("kg_other") or 0,
            pay_days=s.pay_days or 0,
            days_in_month=s.days_in_month or 30,
            incentive=bonus,
            overtime=s.ot_amount or 0,
            pf_applicable=bool(e.get("pf_applicable")),
            esi_applicable=bool(e.get("esi_applicable")),
            lwf=lwf,
            period_start=period_start,
            pf_ceiling=statutory["pf_wage_ceiling"],
            pf_ceiling_previous=statutory["pf_wage_ceiling_previous"],
            esi_ceiling=statutory["esi_wage_ceiling"],
            esi_ceiling_pwd=statutory["esi_wage_ceiling_pwd"],
            is_person_with_disability=bool(e.get("is_person_with_disability")),
        )
        result["employee"] = s.employee
        result["employee_name"] = s.employee_name
        result["salary_sheet_id"] = e.get("salary_sheet_id") or ""
        result["pd"] = s.pd
        result["wo"] = s.wo
        result["ph"] = s.ph
        result["total_hours"] = s.total_hours
        result["ot_hours"] = s.ot_hours
        result["anomaly_count"] = s.anomaly_count or 0
        result["stale"] = _is_stale(s)
        rows.append(result)

    totals = {
        "gross": sum(r["gross"] for r in rows),
        "total_deduction": sum(r["total_deduction"] for r in rows),
        "net": sum(r["net"] for r in rows),
        "ot_amount": sum(r["overtime"] for r in rows),
        "bonus": sum(r["incentive"] for r in rows),
        "pf": sum(r["pf"] for r in rows),
        "esi": sum(r["esi"] for r in rows),
        "lwf": sum(r["lwf"] for r in rows),
        "employees": len(rows),
        "stale_rows": sum(1 for r in rows if r["stale"]),
        # Statutory coverage — how many employees are actually inside the
        # ESI ceiling, and who is registered but above it.
        "pf_ceiling": rows[0]["pf_ceiling"] if rows else 0,
        "esi_ceiling": rows[0]["esi_ceiling"] if rows else 0,
        "esi_covered": sum(1 for r in rows if r["esi_covered"]),
        # Employees who ARE registered for ESI but whose full-cycle wage is
        # above the ceiling: the ceiling stops the deduction, it does not
        # remove the registration.
        "esi_registered_above_ceiling": [
            {"employee": r["employee"], "employee_name": r["employee_name"],
             "coverage_wage": r["esi_coverage_wage"], "ceiling": r["esi_ceiling"]}
            for r in rows
            if r["esi_applicable"] and r["esi_coverage_wage"] > r["esi_ceiling"]
        ],
    }

    return {"rows": rows, "totals": totals, "lwf_month": lwf}


def _production_bonus_map(employees, year: int, month: int) -> dict:
    """{employee: bonus amount} from HAND-ENTERED Production Bonus rows.

    Only rows added directly in HRMS count here. The rows this app creates
    from the summary's `bonus_amount` are excluded, because that amount is
    already on the summary row and would otherwise be counted twice.

    The Production Bonus is a discretionary figure HR enters. When it is
    entered inside the console it must show up in the preview, otherwise the
    preview contradicts the number that was just keyed in.
    """
    if not employees:
        return {}
    if not frappe.db.exists("Salary Component", "Production Bonus"):
        return {}
    from datetime import date
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    rows = frappe.get_all(
        "Additional Salary",
        filters=[
            ["employee", "in", list(employees)],
            ["salary_component", "=", "Production Bonus"],
            ["docstatus", "=", 1],
            ["payroll_date", "between", [start, frappe.utils.add_days(end, -1)]],
            ["ref_doctype", "!=", "KG Monthly Attendance Summary"],
        ],
        fields=["employee", "amount"],
    )
    out = {}
    for r in rows:
        out[r["employee"]] = out.get(r["employee"], 0.0) + float(r["amount"] or 0)
    return out


def _is_stale(summary) -> bool:
    """True when the summary no longer describes the employee's month.

    Three different kinds of staleness:
      * the hours moved - the shift table no longer produces the worked
        hours the summary recorded;
      * the MONEY moved - the employee's wage or working_hours was changed
        after the summary was built, so the stored overtime amount is no
        longer the employee's overtime;
      * the CALENDAR moved - the employee's Holiday List was edited after
        the month was built, so the stored WD/WO/PH (and therefore the
        Pay Days) describe a month that no longer exists.
    """
    from kreativ_attendance.attendance.salary_slip_override import (
        _stale_calendar,
        _stale_hours,
        _stale_pay_inputs,
    )
    return (_stale_hours(summary) is not None
            or _stale_pay_inputs(summary) is not None
            or _stale_calendar(summary) is not None)


@frappe.whitelist()
def sync_month_to_hrms(year: int = None, month: int = None, employee: str = None) -> dict:
    """Create HRMS Attendance records + Overtime Additional Salary for a month.

    Run this once shifts for the month are reviewed (all rows green). Then use
    a standard HRMS Payroll Entry -> Create Salary Slips: payment days come from
    the Attendance records, overtime pay from the Additional Salary rows.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    from kreativ_attendance.attendance.hrms import sync_month_to_hrms as _sync
    return _sync(int(year), int(month), employee=employee or None)
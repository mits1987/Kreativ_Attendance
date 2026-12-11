"""Derive WD / WO / PH from the standard ERPNext Holiday List.

This replaces the previous situation where WD and WO were typed into the salary
sheet by hand each month.

    WO = count of Holiday rows in the period flagged `weekly_off`
    PH = count of Holiday rows in the period NOT flagged `weekly_off`
    WD = days_in_month - WO - PH

Employees can sit on different Holiday Lists (Employee.holiday_list), which is
how June produced WO=4 for most people, WO=3 for two, and WO=0 for one.

Resolution order for an employee's list, matching HRMS:
    Employee.holiday_list -> Company.default_holiday_list
"""
import calendar
from datetime import date, timedelta

import frappe


def days_in_month(year: int, month: int) -> int:
    return calendar.monthrange(int(year), int(month))[1]


def period_bounds(year: int, month: int):
    """Return (first_day, first_day_of_next_month)."""
    year, month = int(year), int(month)
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end


def resolve_holiday_list(employee: str) -> str:
    """Employee's Holiday List, falling back to the company default."""
    emp = frappe.db.get_value(
        "Employee", employee, ["holiday_list", "company"], as_dict=True
    )
    if not emp:
        return None
    if emp.get("holiday_list"):
        return emp["holiday_list"]
    if emp.get("company"):
        return frappe.db.get_value("Company", emp["company"], "default_holiday_list")
    return None


def calendar_for_list(holiday_list: str, year: int, month: int) -> dict:
    """Return {'days_in_month', 'wo', 'ph', 'wd', 'holiday_list'} for one list."""
    dim = days_in_month(year, month)
    result = {
        "days_in_month": dim,
        "wo": 0.0,
        "ph": 0.0,
        "wd": float(dim),
        "holiday_list": holiday_list,
    }
    if not holiday_list:
        return result

    start, end = period_bounds(year, month)
    rows = frappe.get_all(
        "Holiday",
        filters=[
            ["parent", "=", holiday_list],
            ["parenttype", "=", "Holiday List"],
            ["holiday_date", ">=", start],
            ["holiday_date", "<", end],
        ],
        fields=["holiday_date", "weekly_off"],
    )
    wo = sum(1 for r in rows if r.get("weekly_off"))
    ph = len(rows) - wo
    result["wo"] = float(wo)
    result["ph"] = float(ph)
    result["wd"] = float(dim - wo - ph)
    return result


def calendar_for_employee(employee: str, year: int, month: int,
                          use_cache: bool = True) -> dict:
    """The WD/WO/PH breakdown for one employee-month.

    The calendar is cached per (holiday_list, year, month) because most
    employees share a list and a monthly close resolves this once per
    employee.

    TENURE: the calendar is then trimmed to the days the employee was actually
    employed. An employee who joined on the 21st of a 30-day month cannot be
    absent on the 1st to the 20th — those days are not working days for them.
    Without this, a mid-month joiner is charged a full month of absences and
    loses their weekly offs to the absent-deduction rule.

    `use_cache=False` reads the Holiday List fresh. The readiness guard uses
    that: a cached calendar would hide the very change the guard exists to
    catch (a Holiday List edited after the summaries were built).
    """
    hl = resolve_holiday_list(employee)
    if not use_cache:
        return trim_to_tenure(calendar_for_list(hl, year, month), employee, year, month)

    cache_key = f"kg_cal::{hl}::{year}::{month}"
    cached = frappe.local.cache.get(cache_key) if hasattr(frappe.local, "cache") else None
    if cached:
        base = dict(cached)
    else:
        base = calendar_for_list(hl, year, month)
        try:
            frappe.local.cache[cache_key] = dict(base)
        except Exception:
            pass
    return trim_to_tenure(base, employee, year, month)


def trim_to_tenure(cal: dict, employee: str, year: int, month: int) -> dict:
    """Cut WD / WO / PH down to the employee's days of employment.

    The Employee record carries `date_of_joining` and `relieving_date`. Days
    before the joining date and after the relieving date are not working days
    for that person — they are neither present, nor absent, nor a weekly off.

    Stock HRMS does the same thing in `_get_days_outside_period`: it subtracts
    the days before the joining date and after the relieving date from
    `total_working_days`. This is that rule, applied to the KG calendar.

    WO and PH are both trimmed, because a person who joined on the 25th was
    not here for the six Diwali holidays earlier in the month, and must not be
    paid for them. WD is recomputed from the days that are left.
    """
    start, end = period_bounds(year, month)
    emp = frappe.db.get_value(
        "Employee", employee, ["date_of_joining", "relieving_date"], as_dict=True
    )
    if not emp:
        return cal

    joining = frappe.utils.getdate(emp.date_of_joining) if emp.date_of_joining else None
    relieving = frappe.utils.getdate(emp.relieving_date) if emp.relieving_date else None

    # The employee was not here at all during this month.
    if joining and joining >= end:
        return {**cal, "wd": 0.0, "wo": 0.0, "ph": 0.0, "outside_tenure": True}
    if relieving and relieving < start:
        return {**cal, "wd": 0.0, "wo": 0.0, "ph": 0.0, "outside_tenure": True}

    lo = max(start, joining) if joining else start
    hi = min(end, relieving + timedelta(days=1)) if relieving else end
    if lo == start and hi == end:
        return cal

    hl = cal.get("holiday_list")
    rows = []
    if hl:
        rows = frappe.get_all(
            "Holiday",
            filters=[
                ["parent", "=", hl],
                ["parenttype", "=", "Holiday List"],
                ["holiday_date", ">=", lo],
                ["holiday_date", "<", hi],
            ],
            fields=["holiday_date", "weekly_off"],
        )
    wo = sum(1 for r in rows if r.get("weekly_off"))
    ph = len(rows) - wo
    dim = (hi - lo).days

    return {
        "days_in_month": cal.get("days_in_month", dim),
        "wd": float(dim - wo - ph),
        "wo": float(wo),
        "ph": float(ph),
        "holiday_list": hl,
        "tenure_start": lo,
        "tenure_end": hi - timedelta(days=1),
        "outside_tenure": False,
    }


def employees_without_holiday_list(employees) -> list:
    """Subset of `employees` with neither an Employee nor a Company holiday list.

    These fall back to WD = days_in_month with WO = 0, which almost always
    understates their pay days, so the quality gate reports them.
    """
    missing = []
    for emp in employees:
        if not resolve_holiday_list(emp):
            missing.append(emp)
    return sorted(missing)

"""Build KG Monthly Attendance Summary rows from paired shifts.

This is the bridge between the daily layer (pairing, which exists to catch bad
punches) and payroll (which needs only PD, WO, PH and the overtime figure).

    total_hours    = sum of worked_seconds over Paired/Manual shifts in the month
    capped_hours   = the same shifts, each capped at standard_hours (reference only)
    standard_hours = Employee.working_hours, else the settings default
    WD/WO/PH       = from the Holiday List (calendar_util)
    PD             = min(WD, total_hours / standard_hours), to nearest 0.5
    ot_hours       = max(0, total_hours - WD * standard_hours)
    ot_amount      = ot_hours * (rate_of_wages / (WD * standard_hours))

PD and overtime both come from the RAW worked hours, and PD is capped at WD.
That keeps the rule self-consistent: PD == WD means the month was fully
attended, so the only thing left to pay for is the overtime; PD < WD means
days were missed, and a missed day is never also an overtime day.

`capped_hours` is stored for reference only. It shows how much of the month's
time sits above one standard day per shift — a big gap between total_hours
and capped_hours is the fingerprint of a missed middle punch.

    pay_days       = PD + effective_WO + PH
    effective_WO   = WO - min(absent_days // ratio, WO)
                     (the absent-deduction rule; ratio from KG Attendance Settings)

Rows in status Reviewed or Locked are never overwritten — a rebuild only
touches Draft rows, so a manual correction survives the next recalculation.
"""
import frappe
from frappe.utils import now_datetime

from kreativ_attendance.attendance import settings as kg_settings
from kreativ_attendance.attendance.calendar_util import (
    calendar_for_employee,
    period_bounds,
)
from kreativ_attendance.attendance.payroll_math import (
    compute_attendance,
    compute_overtime_amount,
    compute_pay_days,
)

SUMMARY_DOCTYPE = "KG Monthly Attendance Summary"
SHIFT_DOCTYPE = "KG Employee Attendance Shift"

WORKED_STATUSES = ("Paired", "Manual")
ANOMALY_STATUSES = ("Anomaly", "Missing Check-Out")

# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def get_standard_hours_map() -> dict:
    """Return {employee: (hours, source)} from Employee.working_hours."""
    default = kg_settings.default_standard_hours()
    rows = frappe.get_all(
        "Employee", filters={"working_hours": [">", 0]},
        fields=["name", "working_hours"],
    )
    out = {r["name"]: (float(r["working_hours"]), "Employee.working_hours") for r in rows}
    return out, default


def get_rate_of_wages(employee: str, on_date) -> float:
    """Return the employee's Rate of Wages — the divisor for the overtime rate.

    Rate of Wages = Basic + HRA + Conveyance + Medical + Other
                  = column R of the approved salary sheet.

    SINGLE SOURCE OF TRUTH: the Employee `kg_*` component fields.

    An earlier version preferred the Salary Structure Assignment `base` and
    only fell back to `kg_*`. That was a trap: the assignments ship as Draft,
    so the `docstatus = 1` filter meant the SSA branch NEVER fired, and the
    moment HR submitted them the overtime rate would silently switch to a
    `base` value nobody had reviewed — for one employee (HR-EMP-89) it already
    disagreed with `kg_*` by 1,200.

    The assignment `base` is now kept in sync with `kg_*` by
    hooks.on_salary_structure_assignment_validate, so both agree. The SSA is
    consulted ONLY when the employee has no `kg_*` amounts at all, which keeps
    a hand-configured assignment usable without letting it override the
    authoritative figures.

    With Overtime Rate Base = "Basic Only", returns kg_basic instead.
    """
    basic_only = kg_settings.ot_rate_base() == "Basic Only"

    emp = frappe.db.get_value(
        "Employee", employee,
        ["kg_basic", "kg_hra", "kg_conveyance", "kg_medical", "kg_other"],
        as_dict=True,
    ) or {}

    if basic_only:
        return float(emp.get("kg_basic") or 0)

    kg_sum = sum(float(emp.get(k) or 0) for k in
                 ("kg_basic", "kg_hra", "kg_conveyance", "kg_medical", "kg_other"))
    if kg_sum > 0:
        return kg_sum

    # No kg_* amounts on the Employee — fall back to a submitted assignment.
    assignment = frappe.get_all(
        "Salary Structure Assignment",
        filters=[
            ["employee", "=", employee],
            ["docstatus", "=", 1],
            ["from_date", "<=", on_date],
        ],
        fields=["base"],
        order_by="from_date desc",
        limit=1,
    )
    if assignment and float(assignment[0].get("base") or 0) > 0:
        return float(assignment[0]["base"])

    return 0.0


def aggregate_hours(year: int, month: int, employee: str = None) -> dict:
    """Return {employee: {'total_hours', 'credited_hours', 'capped_hours',
                          'shift_count', 'anomaly_count'}}.

    total_hours = raw sum (used for Pay Days AND for OT amount).
    credited_hours = the part of `total_hours` that was credited by POLICY
        (a festival day paid as a full assigned shift). It counts towards
        attendance but never towards overtime: the monthly overtime baseline
        already assumes a full assigned shift on every working day.
    capped_hours = each shift capped at standard_hours. Reference only: it
        shows how much time sits above one standard day per shift, which is
        the fingerprint of a missed middle punch.
    """
    start, end = period_bounds(year, month)
    filters = [["shift_date", ">=", start], ["shift_date", "<", end]]
    if employee:
        filters.append(["employee", "=", employee])

    rows = frappe.get_all(
        SHIFT_DOCTYPE, filters=filters,
        fields=["employee", "status", "worked_seconds", "credited_seconds"],
    )

    std_map, std_default = get_standard_hours_map()

    out = {}
    for r in rows:
        d = out.setdefault(r["employee"], {
            "total_hours": 0.0, "credited_hours": 0.0, "capped_hours": 0.0,
            "shift_count": 0, "anomaly_count": 0,
        })
        if r["status"] in WORKED_STATUSES:
            raw_secs = float(r.get("worked_seconds") or 0)
            d["total_hours"] += raw_secs / 3600.0
            d["credited_hours"] += float(r.get("credited_seconds") or 0) / 3600.0
            std, _ = std_map.get(r["employee"], (std_default, ""))
            max_secs = float(std) * 3600.0
            d["capped_hours"] += min(raw_secs, max_secs) / 3600.0
            d["shift_count"] += 1
        elif r["status"] in ANOMALY_STATUSES:
            d["anomaly_count"] += 1
    for d in out.values():
        d["total_hours"] = round(d["total_hours"], 2)
        d["credited_hours"] = round(d["credited_hours"], 2)
        d["capped_hours"] = round(d["capped_hours"], 2)
    return out


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def build_month(year: int, month: int, employee: str = None) -> dict:
    """Create or refresh Draft summary rows for the period.

    Reviewed and Locked rows are left untouched and counted as `preserved`.
    """
    year, month = int(year), int(month)
    period = f"{year}-{month:02d}"
    _, end = period_bounds(year, month)
    on_date = frappe.utils.add_days(end, -1)

    std_map, std_default = get_standard_hours_map()
    hours_map = aggregate_hours(year, month, employee=employee)

    created = updated = preserved = 0
    using_default = []

    for emp, agg in sorted(hours_map.items()):
        existing = frappe.db.get_value(
            SUMMARY_DOCTYPE,
            {"employee": emp, "period_year": year, "period_month": month},
            ["name", "status"], as_dict=True,
        )
        if existing and existing["status"] in ("Reviewed", "Locked"):
            preserved += 1
            continue

        std, source = std_map.get(emp, (std_default, "Settings default"))
        if source == "Settings default":
            using_default.append(emp)

        cal = calendar_for_employee(emp, year, month)
        derived = compute_attendance(
            total_hours=agg["total_hours"], standard_hours=std, wd=cal["wd"],
            # Overtime is measured against the hours actually worked. The
            # credited festival hours fill attendance up to the baseline the
            # overtime rule already assumes - they must not be paid twice.
            ot_base_hours=agg["total_hours"] - agg.get("credited_hours", 0.0),
        )
        row = get_rate_of_wages(emp, on_date)

        absent_days = max(0.0, float(cal["wd"] or 0) - derived["pd"])
        wo_deduction = 0.0
        if kg_settings.absent_deduction_enabled():
            ratio = kg_settings.absent_deduction_ratio()
            if ratio > 0:
                wo_deduction = min(absent_days // ratio, float(cal["wo"] or 0))
        effective_wo = float(cal["wo"] or 0) - wo_deduction

        values = {
            "employee": emp,
            "period_year": year,
            "period_month": month,
            "period": period,
            "status": "Draft",
            "days_in_month": cal["days_in_month"],
            "wd": cal["wd"],
            "wo": cal["wo"],
            "wo_deduction": wo_deduction,
            "effective_wo": effective_wo,
            "ph": cal["ph"],
            "holiday_list": cal["holiday_list"],
            "standard_hours": std,
            "hours_source": source,
            "required_hours": derived["required_hours"],
            "total_hours": agg["total_hours"],
            "credited_hours": agg.get("credited_hours", 0.0),
            "capped_hours": agg["capped_hours"],
            "shift_count": agg["shift_count"],
            "anomaly_count": agg["anomaly_count"],
            "pd": derived["pd"],
            "pay_days": compute_pay_days(derived["pd"], effective_wo, cal["ph"]),
            "ot_hours": derived["ot_hours"],
            "rate_of_wages": row,
            "ot_amount": compute_overtime_amount(
                derived["ot_hours"], row, cal["wd"], std
            ),
            "computed_at": now_datetime(),
            "computed_by": frappe.session.user,
        }

        if existing:
            doc = frappe.get_doc(SUMMARY_DOCTYPE, existing["name"])
            doc.flags.recompute_pd = True
            _save_summary(doc, values)
            updated += 1
        else:
            doc = frappe.get_doc(dict(doctype=SUMMARY_DOCTYPE, **values))
            doc.flags.recompute_pd = True
            doc.insert(ignore_permissions=True)
            created += 1

    # The ghost sweep is a WHOLE-MONTH operation. When `build_month` is
    # called for ONE employee (the per-checkin refresh path) the other
    # employees' rows are perfectly alive — they simply are not in
    # `hours_map` — so sweeping them here would zero out the whole company's
    # Pay Days for that month. The sweep therefore only runs on a full-month
    # build; a single-employee build may only touch its own row.
    ghosts = []
    if not employee:
        ghosts = _clear_ghost_rows(year, month, set(hours_map))

    return {
        "period": period,
        "created": created,
        "updated": updated,
        "preserved": preserved,
        "employees": len(hours_map),
        "ghost_rows_cleared": ghosts,
        "using_default_standard_hours": sorted(using_default),
    }


def _save_summary(doc, values: dict, attempts: int = 3):
    """Save a summary row, surviving a concurrent writer.

    Two recalcs can be in flight at the same time — the ZKTeco sync and a
    manual rebuild, say — and both load the same summary row. The second one
    to save then hits Frappe's TimestampMismatchError, because the row's
    `modified` moved under it. The fix is to reload the row, re-apply the
    values and try again: the values are a pure function of the shift table,
    so writing them again is harmless and correct.

    The values are re-applied after every reload — `reload()` throws the
    pending update away, so a retry that did not re-apply them would quietly
    write the OLD figures back.
    """
    for attempt in range(attempts):
        doc.update(values)
        doc.flags.recompute_pd = True
        try:
            doc.save(ignore_permissions=True)
            return
        except frappe.TimestampMismatchError:
            if attempt == attempts - 1:
                raise
            doc.reload()


def _clear_ghost_rows(year: int, month: int, employees_with_shifts: set) -> list:
    """Zero out summary rows whose employee has no shift rows in the month.

    `build_month` iterates the employees it found in the shift table, so a
    summary row can outlive the shifts behind it — the employee transferred,
    was deleted, or their punches were removed. Such a row keeps its old
    hours and Pay Days, and `KGSalarySlip` trusts it absolutely, so a stale
    payslip could be built from it.

    Reviewed and Locked rows are never touched: those are deliberate, signed
    off figures.
    """
    ghosts = []
    rows = frappe.get_all(
        SUMMARY_DOCTYPE,
        filters={
            "period_year": int(year),
            "period_month": int(month),
            "status": "Draft",
        },
        fields=["name", "employee", "employee_name"],
    )
    for r in rows:
        if r["employee"] in employees_with_shifts:
            continue
        doc = frappe.get_doc(SUMMARY_DOCTYPE, r["name"])
        _save_summary(doc, {
            "total_hours": 0.0,
            "capped_hours": 0.0,
            "shift_count": 0,
            "anomaly_count": 0,
            "pd": 0.0,
            "ot_hours": 0.0,
            "ot_amount": 0.0,
            "required_hours": 0.0,
        })
        ghosts.append(r["employee"])
    return ghosts


def get_summary(employee: str, year: int, month: int):
    """Return the summary doc for one employee-month, or None."""
    name = frappe.db.get_value(
        SUMMARY_DOCTYPE,
        {"employee": employee, "period_year": int(year), "period_month": int(month)},
        "name",
    )
    return frappe.get_doc(SUMMARY_DOCTYPE, name) if name else None


def lock_month(year: int, month: int, employee: str = None) -> int:
    """Mark summaries Locked once payroll is final. Returns rows locked."""
    filters = {"period_year": int(year), "period_month": int(month)}
    if employee:
        filters["employee"] = employee
    names = frappe.get_all(SUMMARY_DOCTYPE, filters=filters, pluck="name")
    for n in names:
        frappe.db.set_value(SUMMARY_DOCTYPE, n, "status", "Locked", update_modified=False)
    return len(names)

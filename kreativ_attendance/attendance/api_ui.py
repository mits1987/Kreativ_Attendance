"""Whitelisted endpoints backing the Month Console UI.

Kept separate from api.py so the UI layer can evolve without touching the
payroll endpoints.

Design goal: ONE round trip per screen. The old dashboard made four separate
calls (summary, issues, settings, shift counts) and still could not tell the
operator what to do next. `month_status` returns everything the console needs,
including an explicit `next_action` the UI renders as the primary button.
"""
import frappe
from frappe import _

from kreativ_attendance.attendance import settings as kg_settings
from kreativ_attendance.attendance.calendar_util import days_in_month

ALLOWED_ROLES = ("System Manager", "HR Manager", "HR User")

SUMMARY_DOCTYPE = "KG Monthly Attendance Summary"
SHIFT_DOCTYPE = "KG Employee Attendance Shift"


# ---------------------------------------------------------------------------
# One call, whole screen
# ---------------------------------------------------------------------------

@frappe.whitelist()
def month_status(year: int = None, month: int = None) -> dict:
    """Everything the Month Console needs, in a single round trip."""
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    year, month = int(year), int(month)

    from kreativ_attendance.attendance.quality import get_month_issues

    issues = get_month_issues(year, month)
    shadow = kg_settings.is_shadow_mode()

    counts = _summary_counts(year, month)
    shift_count = frappe.db.count(SHIFT_DOCTYPE, _period_filter(year, month))
    bonus = _bonus_totals(year, month)

    # --- What should the operator do next? -------------------------------
    # A single explicit instruction beats four cards the reader has to
    # interpret. This is the string the console renders as its primary button.
    if not shift_count:
        step, action, label = 1, "recalculate", _("Recalculate this month")
        hint = _("No shifts have been built yet for this month.")
    elif issues.get("blocking"):
        step, action, label = 2, "fix_issues", _("Fix {0} blocking issue(s)").format(
            len(issues.get("anomalies", []))
        )
        hint = _("Payroll is blocked until every punch is corrected. "
                 "Each issue below has a Fix button.")
    elif not counts["total"]:
        step, action, label = 3, "build_summary", _("Build monthly summary")
        hint = _("Punches are clean. Build the Pay Days figures.")
    elif counts["draft"]:
        step, action, label = 4, "review", _("Review {0} draft row(s)").format(counts["draft"])
        hint = _("Check the Pay Days against your salary sheet, then mark them Reviewed.")
    elif shadow:
        step, action, label = 5, "shadow_blocked", _("Shadow Mode is ON")
        hint = _("Everything is reviewed. Payroll will not be written while "
                 "Shadow Mode is on — this is correct until cutover.")
    else:
        step, action, label = 5, "payroll", _("Write payroll to HRMS")
        hint = _("Reviewed and ready. Remember to enter the Production Bonus first.")

    return {
        "period": f"{year}-{month:02d}",
        "year": year,
        "month": month,
        "days_in_month": days_in_month(year, month),
        "shadow_mode": 1 if shadow else 0,
        "long_session_hours": float(kg_settings.get("long_session_hours", 13) or 13),
        # A long session is a VISUAL FLAG, not a blocker. The console shows
        # them in an "Info" band and the month close runs regardless.
        "block_on_long_sessions": int(kg_settings.get("block_on_long_sessions", 0) or 0),
        "shift_count": shift_count,
        "summary": counts,
        "issues": issues,
        # How many people are still at work (IN punch, no OUT punch yet).
        # Informational — it never blocks the close.
        "open_shifts": len(issues.get("open_shifts", [])),
        "bonus": bonus,
        "next": {"step": step, "action": action, "label": label, "hint": hint},
        "last_close": {
            "period": kg_settings.get("last_closed_period") or "",
            "status": kg_settings.get("last_close_status") or "",
            "at": str(kg_settings.get("last_close_at") or ""),
        },
    }


def _period_filter(year, month):
    from kreativ_attendance.attendance.calendar_util import period_bounds
    start, end = period_bounds(year, month)
    return [["shift_date", ">=", start], ["shift_date", "<", end]]


def _summary_counts(year, month) -> dict:
    rows = frappe.get_all(
        SUMMARY_DOCTYPE,
        filters={"period_year": year, "period_month": month},
        fields=["status", "anomaly_count"],
    )
    return {
        "total": len(rows),
        "draft": sum(1 for r in rows if r.status == "Draft"),
        "reviewed": sum(1 for r in rows if r.status == "Reviewed"),
        "locked": sum(1 for r in rows if r.status == "Locked"),
        "with_anomalies": sum(1 for r in rows if (r.anomaly_count or 0) > 0),
    }


def _bonus_totals(year, month) -> dict:
    """Total Production Bonus entered for the month, and how many people got one."""
    row = frappe.db.sql(
        """SELECT COALESCE(SUM(bonus_amount), 0), COUNT(CASE WHEN bonus_amount > 0 THEN 1 END)
           FROM `tabKG Monthly Attendance Summary`
           WHERE period_year = %s AND period_month = %s""",
        (int(year), int(month)),
    )
    total = float(row[0][0] or 0) if row else 0.0
    count = int(row[0][1] or 0) if row else 0
    return {"total": total, "count": count}


# ---------------------------------------------------------------------------
# Issue list, shaped for one-click fixing
# ---------------------------------------------------------------------------

@frappe.whitelist()
def month_issue_rows(year: int = None, month: int = None) -> list:
    """Flat, actionable issue list.

    Each row carries the Employee Checkin name where available, so the console
    can offer a Fix button that opens the exact punch to correct — instead of
    printing a name and a date the operator has to go hunting for.
    """
    frappe.only_for(ALLOWED_ROLES)
    year, month = int(year), int(month)

    from kreativ_attendance.attendance.quality import get_month_issues
    issues = get_month_issues(year, month)

    from kreativ_attendance.attendance.calendar_util import period_bounds
    p_start, p_end = period_bounds(year, month)
    month_from, month_to = str(p_start), str(frappe.utils.add_days(p_end, -1))

    rows = []
    for a in issues.get("anomalies", []):
        rows.append({
            "kind": "anomaly",
            "severity": "red",
            "employee": a["employee"],
            "employee_name": a.get("employee_name") or a["employee"],
            "date": str(a["shift_date"]),
            "what": a["status"],
            "detail": a.get("anomaly_reason") or "",
            "advice": _advice_for(a.get("anomaly_reason"), a["status"]),
            "shift": a["name"],
            # Navigation context. The console sends the operator to the FULL
            # punch list for this employee, not to one record: when a punch is
            # missing there is no record to open, and the surrounding punches
            # are what you need to see to work out what is wrong.
            "month_from": month_from,
            "month_to": month_to,
            "verified": 0,
            "can_verify": 0,
        })

    for a in issues.get("open_shifts", []):
        rows.append({
            "kind": "open_shift",
            # Informational. The employee punched IN and has not punched OUT
            # yet — they are still at work. The hours are not final, so this
            # must never hold up the payroll.
            "severity": "info",
            "employee": a["employee"],
            "employee_name": a.get("employee_name") or a["employee"],
            "date": str(a["shift_date"]),
            "what": _("Shift still open (no OUT punch yet)"),
            "detail": _("IN at {0}").format(
                frappe.utils.format_datetime(a.get("check_in"), "HH:mm")
            ) if a.get("check_in") else "",
            "advice": _("The employee is probably still at work. The OUT punch "
                        "will close it. If they have left, add the missing OUT "
                        "punch — this does not hold up the payroll."),
            "shift": a["name"],
            "month_from": month_from,
            "month_to": month_to,
            "verified": 0,
            "can_verify": 0,
        })

    for s in issues.get("long_sessions", []):
        hours = round(float(s.get("worked_seconds") or 0) / 3600.0, 2) \
            if s.get("worked_seconds") is not None else s.get("worked_hours")
        rows.append({
            "kind": "long_session",
            # Informational. A long session is a flag for the operator, not a
            # blocker — the month close is not held up by one genuine 13.5h
            # shift. The severity is "info" so the console renders it in a
            # separate band from the things that actually stop payroll.
            "severity": "info",
            "employee": s["employee"],
            "employee_name": s.get("employee_name") or s["employee"],
            "date": str(s["shift_date"]),
            "what": _("Long session: {0} hrs").format(hours),
            "detail": "",
            "advice": _("Usually a missed middle punch that merged two days. "
                        "Look at it if you have time, but it does not hold up "
                        "the payroll — the hours are paid as worked."),
            "shift": s["name"],
            "month_from": month_from,
            "month_to": month_to,
            "verified": 0,
            "can_verify": 0,
        })

    for emp in issues.get("missing_standard_hours", []):
        rows.append({
            "kind": "config", "severity": "orange",
            "employee": emp,
            "employee_name": frappe.db.get_value("Employee", emp, "employee_name") or emp,
            "date": "", "what": _("No Working Hours set"), "detail": "",
            "advice": _("Set Working Hours on the Employee record. Without it "
                        "the system falls back to the default and Pay Days may be wrong."),
            "shift": None, "employee_link": emp,
            "verified": 0, "can_verify": 0,
        })

    for emp in issues.get("missing_holiday_list", []):
        rows.append({
            "kind": "config", "severity": "orange",
            "employee": emp,
            "employee_name": frappe.db.get_value("Employee", emp, "employee_name") or emp,
            "date": "", "what": _("No Holiday List"), "detail": "",
            "advice": _("Assign a Holiday List to this Employee. Weekly offs and "
                        "public holidays cannot be counted without it."),
            "shift": None, "employee_link": emp,
            "verified": 0, "can_verify": 0,
        })

    # Order: blocking problems first, then configuration warnings, then the
    # informational long-session flags at the bottom.
    severity_order = {"red": 0, "orange": 1, "info": 2}
    rows.sort(key=lambda r: (
        severity_order.get(r.get("severity"), 3),
        r["employee_name"],
        r["date"],
    ))
    return rows


def _advice_for(reason: str, status: str) -> str:
    reason = (reason or "").lower()
    if "missing_checkin" in reason:
        return _("The employee punched OUT but never punched IN, so the hours of "
                 "that shift are not in the payroll. Add the missing IN punch "
                 "if they did work, or confirm they did not.")
    if "missing_checkout" in reason or status == "Missing Check-Out":
        return _("The employee punched IN but never punched OUT. Add the missing "
                 "OUT punch, or delete the stray IN if they never worked.")
    if "carryover" in reason:
        return _("An OUT punch with no matching IN — usually a night shift that "
                 "started last month. Normally safe to ignore.")
    if "break" in reason:
        return _("A Break key was pressed instead of Check In/Out. Correct the "
                 "punch type on the Employee Checkin record.")
    return _("Unpaired punch. Open it and correct the time or type.")


# ---------------------------------------------------------------------------
# Bulk actions — the click-count fix
# ---------------------------------------------------------------------------

@frappe.whitelist()
def review_summaries(year: int = None, month: int = None,
                     employees: str = None, only_clean: int = 1) -> dict:
    """Mark Draft summaries as Reviewed, in bulk.

    Reviewing 29 employees one form at a time was ~116 clicks. This is one.

    `only_clean=1` (the default) refuses to review any row that still has
    unresolved anomalies, because an anomaly means unpaid hours and a reviewed
    row is what unlocks payroll. Pass 0 to override deliberately.
    """
    frappe.only_for(ALLOWED_ROLES)
    year, month = int(year), int(month)
    only_clean = int(only_clean or 0)

    filters = {"period_year": year, "period_month": month, "status": "Draft"}
    if employees:
        names = frappe.parse_json(employees) if isinstance(employees, str) else employees
        if names:
            filters["employee"] = ["in", names]

    rows = frappe.get_all(SUMMARY_DOCTYPE, filters=filters,
                          fields=["name", "employee_name", "anomaly_count"])

    reviewed, skipped = 0, []
    for r in rows:
        if only_clean and (r.anomaly_count or 0) > 0:
            skipped.append(r.employee_name)
            continue
        doc = frappe.get_doc(SUMMARY_DOCTYPE, r.name)
        doc.status = "Reviewed"
        doc.save(ignore_permissions=True)
        reviewed += 1

    frappe.db.commit()
    return {"reviewed": reviewed, "skipped": skipped, "period": f"{year}-{month:02d}"}


@frappe.whitelist()
def unreview_summaries(year: int = None, month: int = None) -> dict:
    """Send Reviewed rows back to Draft so a rebuild can refresh them.

    Locked rows are never touched — those are payroll-final.
    """
    frappe.only_for(ALLOWED_ROLES)
    year, month = int(year), int(month)
    names = frappe.get_all(
        SUMMARY_DOCTYPE,
        filters={"period_year": year, "period_month": month, "status": "Reviewed"},
        pluck="name",
    )
    for n in names:
        frappe.db.set_value(SUMMARY_DOCTYPE, n, "status", "Draft", update_modified=False)
    frappe.db.commit()
    return {"unreviewed": len(names)}


@frappe.whitelist()
def build_summary(year: int = None, month: int = None) -> dict:
    """Build/refresh the monthly summary rows (Draft only)."""
    frappe.only_for(ALLOWED_ROLES)
    from kreativ_attendance.attendance.summary import build_month
    return build_month(int(year), int(month))


@frappe.whitelist()
def summary_rows(year: int = None, month: int = None) -> list:
    """Summary table for the console, with a per-row warning flag."""
    frappe.only_for(ALLOWED_ROLES)
    year, month = int(year), int(month)
    rows = frappe.get_all(
        SUMMARY_DOCTYPE,
        filters={"period_year": year, "period_month": month},
        fields=["name", "employee", "employee_name", "status", "standard_hours",
                "total_hours", "wd", "wo", "ph", "pd", "pay_days",
                "ot_hours", "ot_amount", "anomaly_count", "hours_source",
                "days_in_month"],
        order_by="employee_name",
    )
    for r in rows:
        warn = []
        if (r.anomaly_count or 0) > 0:
            warn.append(_("{0} unresolved anomaly(s) — hours are understated")
                        .format(r.anomaly_count))
        if r.hours_source and r.hours_source != "Employee.working_hours":
            warn.append(_("Using the default standard hours"))
        if (r.pay_days or 0) > (r.days_in_month or 0):
            warn.append(_("Pay Days exceeds days in month"))
        r["warnings"] = warn
    return rows


@frappe.whitelist()
def verified_long_sessions(year: int = None, month: int = None) -> list:
    """Long sessions an operator has accepted as genuine.

    Kept for the record. The console no longer asks anyone to accept a long
    session — it is a flag, not a gate — but the earlier verifications are
    still worth showing so the decision stays visible.
    """
    frappe.only_for(ALLOWED_ROLES)
    year, month = int(year), int(month)

    from kreativ_attendance.attendance.calendar_util import period_bounds
    start, end = period_bounds(year, month)

    rows = frappe.get_all(
        SHIFT_DOCTYPE,
        filters=[
            ["shift_date", ">=", start],
            ["shift_date", "<", end],
            ["long_session_verified", "=", 1],
        ],
        fields=["name", "employee", "employee_name", "shift_date",
                "worked_seconds", "verification_note", "verified_by", "verified_at"],
        order_by="shift_date",
    )
    for r in rows:
        r["hours"] = round(float(r.get("worked_seconds") or 0) / 3600.0, 2)
    return rows


# ---------------------------------------------------------------------------
# Production Bonus
# ---------------------------------------------------------------------------

@frappe.whitelist()
def bonus_rows(year: int = None, month: int = None) -> list:
    """The Production Bonus entered for each employee of the month.

    The bonus lives on the Monthly Attendance Summary row, so it is entered
    and reviewed in the same place as Pay Days, and it survives a rebuild of
    the month (the builder never touches it).
    """
    frappe.only_for(ALLOWED_ROLES)
    year, month = int(year), int(month)

    rows = frappe.get_all(
        SUMMARY_DOCTYPE,
        filters={"period_year": year, "period_month": month},
        fields=["name", "employee", "employee_name", "bonus_amount",
                "bonus_note", "status"],
        order_by="employee_name",
    )
    for r in rows:
        r["bonus_amount"] = float(r.get("bonus_amount") or 0)
    return rows


@frappe.whitelist()
def set_bonus(year: int = None, month: int = None, employee: str = None,
              amount: float = 0, note: str = None) -> dict:
    """Set (or clear) the Production Bonus for one employee-month.

    Refuses on a Locked row: a locked month is payroll-final and the bonus
    has already been paid.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month or not employee:
        frappe.throw(_("Year, month and employee are required"))
    year, month = int(year), int(month)
    amount = float(amount or 0)
    if amount < 0:
        frappe.throw(_("The bonus cannot be negative"))

    name = frappe.db.get_value(
        SUMMARY_DOCTYPE,
        {"employee": employee, "period_year": year, "period_month": month},
        ["name", "status", "employee_name"],
        as_dict=True,
    )
    if not name:
        frappe.throw(
            _("There is no attendance summary for {0} in {1}-{2}. Build the "
              "month first.").format(employee, year, month)
        )
    if name["status"] == "Locked":
        frappe.throw(
            _("The summary for {0} in {1}-{2} is Locked — payroll has already "
              "been finalised for it, so the bonus can no longer be changed.")
            .format(name["employee_name"], year, month)
        )

    doc = frappe.get_doc(SUMMARY_DOCTYPE, name["name"])
    doc.bonus_amount = amount
    if note is not None:
        doc.bonus_note = note
    doc.save(ignore_permissions=True)
    frappe.db.commit()

    return {
        "employee": employee,
        "employee_name": name["employee_name"],
        "bonus_amount": amount,
        "period": f"{year}-{month:02d}",
    }


@frappe.whitelist()
def clear_bonus(year: int = None, month: int = None, employee: str = None) -> dict:
    """Remove the Production Bonus for one employee-month."""
    frappe.only_for(ALLOWED_ROLES)
    return set_bonus(year=year, month=month, employee=employee, amount=0)


# ---------------------------------------------------------------------------
# Payroll — readiness, draft slips and reconciliation
# ---------------------------------------------------------------------------

@frappe.whitelist()
def payroll_readiness(year: int = None, month: int = None,
                      allow_unpriced: int = 0) -> dict:
    """The checklist that has to be clear before payslips can be generated.

    Every item says whether it BLOCKS and what to do about it, so the console
    can say "fix this" instead of just "not ready".
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))

    from kreativ_attendance.attendance.payroll_go_live import readiness

    return readiness(int(year), int(month),
                     allow_unpriced=bool(int(allow_unpriced or 0)))


@frappe.whitelist()
def payroll_generate(year: int = None, month: int = None,
                     dry_run: int = 0, allow_unpriced: int = 0) -> dict:
    """Create DRAFT Salary Slips for the reviewed month.

    `dry_run=1` builds every slip, reconciles it against the engine and then
    rolls the whole thing back — the operator sees the REAL HRMS numbers
    without anything being left on the site.

    `allow_unpriced=1` pays the month for the employees whose wage is set and
    leaves the others unpaid. It is never the default.

    A slip that does not reconcile with the engine is deleted, not kept.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))

    from kreativ_attendance.attendance.payroll_go_live import create_salary_slips

    return create_salary_slips(
        int(year), int(month),
        dry_run=bool(int(dry_run or 0)),
        allow_unpriced=bool(int(allow_unpriced or 0)),
    )


@frappe.whitelist()
def payroll_reconcile(year: int = None, month: int = None) -> dict:
    """Line-by-line comparison of the preview and the slips that exist."""
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))

    from kreativ_attendance.attendance.payroll_go_live import reconcile

    return reconcile(int(year), int(month))


@frappe.whitelist()
def payroll_prepare(year: int = None, month: int = None) -> dict:
    """Submit the Salary Structure and create the missing Salary Structure
    Assignments for the month.

    This is the mechanical part of the cutover. It refuses to guess: an
    employee with no wage data gets no assignment and is reported.
    """
    frappe.only_for(ALLOWED_ROLES)

    from kreativ_attendance.attendance.payroll_setup import prepare_all

    result = prepare_all(int(year) if year else None,
                         int(month) if month else None)
    frappe.db.commit()
    return result


@frappe.whitelist()
def payroll_status(year: int = None, month: int = None,
                   allow_unpriced: int = 0) -> dict:
    """Everything the Payroll tab needs, in one round trip."""
    frappe.only_for(ALLOWED_ROLES)
    if not year or not month:
        frappe.throw(_("Both year and month are required"))
    year, month = int(year), int(month)

    from kreativ_attendance.attendance.payroll_go_live import readiness, reconcile

    allow = bool(int(allow_unpriced or 0))
    state = readiness(year, month, allow_unpriced=allow)
    comparison = reconcile(year, month) if state["ready"] else {
        "rows": [], "slips": 0, "missing_slips": [], "problems": 0,
    }
    return {"readiness": state, "reconcile": comparison}


# ---------------------------------------------------------------------------
# Device ledger reconciliation
# ---------------------------------------------------------------------------

@frappe.whitelist()
def zkteco_reconcile(days: int = None, dry_run: int = 0) -> dict:
    """Heal punches the 5-minute sync dropped.

    Reads the device's own transaction ledger back over a rolling window and
    compares it to Frappe by TRANSACTION ID. A punch that never reached
    Frappe is inserted and the employee-month is rebuilt.

    A punch whose time the DEVICE has edited is reported, never applied -
    it can change pay, so it is a human decision.

    `dry_run=1` reports what would happen and writes nothing.
    """
    frappe.only_for(ALLOWED_ROLES)

    from kreativ_attendance.attendance import settings as kg_settings
    from kreativ_attendance.attendance.zkteco_reconcile import (
        DEFAULT_WINDOW_DAYS,
        reconcile_device_ledger,
    )

    window = int(days or kg_settings.get("zkteco_reconcile_days", DEFAULT_WINDOW_DAYS)
                  or DEFAULT_WINDOW_DAYS)
    result = reconcile_device_ledger(days=window, dry_run=bool(int(dry_run or 0)))
    frappe.db.commit()
    return _jsonable_reconcile(result)


@frappe.whitelist()
def zkteco_reconcile_status() -> dict:
    """What the last daily sweep did."""
    frappe.only_for(ALLOWED_ROLES)

    report = frappe.cache().get_value("zkteco_reconcile_last_report")
    return {"has_run": bool(report), "report": report}


def _jsonable_reconcile(report):
    """Make the reconcile report safe to send to the browser."""
    def convert(value):
        if isinstance(value, dict):
            return {k: convert(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [convert(v) for v in value]
        if hasattr(value, "isoformat"):
            return value.isoformat(sep=" ")
        return value

    return convert(report)


# ---------------------------------------------------------------------------
# Daily check-in view
# ---------------------------------------------------------------------------

@frappe.whitelist()
def daily_checkins(date: str = None, employee: str = None) -> dict:
    """The day's attendance for every active employee.

    Returns a list of employees with their check-in/out times, hours, and status.

    THREE THINGS THIS GETS RIGHT, WHICH THE OLD VERSION GOT WRONG:

    1. THE EMPLOYEE FILTER searched `Employee.name LIKE %text%` only. The
       operator types a NAME — "Ramesh" — and the Employee document name is
       "HR-EMP-107", so the filter matched nothing and the screen came back
       empty. It now matches the employee's id OR their name.
    2. A HOLIDAY WAS CALLED "Absent". On a weekly off or a public holiday the
       employee is not absent, they are off, and calling it "Absent" put a
       false alarm in front of the operator every single week. The Holiday
       List is now consulted and the status says Weekly Off / Public Holiday.
    3. HOURS CAME FROM first-IN to last-OUT. Two separate shifts in one day
       therefore showed as one very long shift, and a shift that crossed
       midnight showed as negative. The hours now come from the PAIRED SHIFT
       rows, which is the same source the monthly Pay Days are built from.
    """
    frappe.only_for(ALLOWED_ROLES)
    if not date:
        frappe.throw(_("Date is required"))

    from datetime import datetime

    # --- The employees to show -------------------------------------------
    emp_filters = {"status": "Active"}
    if employee:
        term = (employee or "").strip()
        if term:
            emp_filters = {
                "status": "Active",
                "or_filters": [
                    ["name", "like", f"%{term}%"],
                    ["employee_name", "like", f"%{term}%"],
                ],
            }

    employees = frappe.get_all(
        "Employee",
        filters=emp_filters,
        fields=["name", "employee_name", "department", "default_shift", "user_id"],
        order_by="employee_name",
    )

    # --- The day's shifts (paired) ---------------------------------------
    shifts = frappe.get_all(
        SHIFT_DOCTYPE,
        filters=[
            ["shift_date", "=", date],
            ["status", "in", ["Paired", "Manual"]],
        ],
        fields=["employee", "shift_date", "check_in", "check_out", "worked_seconds",
                "worked_hours", "status"],
        order_by="employee, check_in",
    )
    shifts_by_emp = {}
    for s in shifts:
        d = shifts_by_emp.setdefault(s.employee, {
            "seconds": 0.0, "in": None, "out": None, "sessions": 0,
        })
        d["seconds"] += float(s.worked_seconds or 0)
        d["sessions"] += 1
        if s.check_in and (not d["in"] or s.check_in < d["in"]):
            d["in"] = s.check_in
        if s.check_out and (not d["out"] or s.check_out > d["out"]):
            d["out"] = s.check_out

    # --- The day's raw punches (for people with no paired shift) ---------
    checkins = frappe.get_all(
        "Employee Checkin",
        filters=[
            ["time", ">=", f"{date} 00:00:00"],
            ["time", "<=", f"{date} 23:59:59"],
        ],
        fields=["employee", "time", "log_type", "device_id", "name"],
        order_by="employee, time",
    )
    checkins_by_emp = {}
    for c in checkins:
        checkins_by_emp.setdefault(c.employee, []).append(c)

    # --- Holiday List lookup for the day ---------------------------------
    holidays = _holiday_status_map(employees, date)

    rows = []
    stats = {"total_employees": 0, "checked_in": 0, "not_checked_in": 0,
             "missing_checkout": 0, "on_holiday": 0}

    for emp in employees:
        emp_checkins = checkins_by_emp.get(emp.name, [])
        shift = shifts_by_emp.get(emp.name)
        holiday = holidays.get(emp.name)

        in_punches = [c for c in emp_checkins if c.log_type == "IN"]
        out_punches = [c for c in emp_checkins if c.log_type == "OUT"]

        check_in = shift["in"] if shift else (in_punches[0]["time"] if in_punches else None)
        check_out = shift["out"] if shift else (out_punches[-1]["time"] if out_punches else None)

        # Hours come from the paired shift, summed over every session that day.
        work_hours = "—"
        if shift and shift["seconds"] > 0:
            total_seconds = int(shift["seconds"])
            h = total_seconds // 3600
            m = (total_seconds % 3600) // 60
            work_hours = f"{h:02d}:{m:02d}"

        # --- Status ------------------------------------------------------
        if shift and shift["seconds"] > 0:
            status = "Present"
            stats["checked_in"] += 1
        elif check_in and not check_out:
            status = "Missing Check-out"
            stats["missing_checkout"] += 1
        elif holiday:
            status = holiday
            stats["on_holiday"] += 1
        elif check_in:
            status = "Present"
            stats["checked_in"] += 1
        else:
            status = "Absent"
            stats["not_checked_in"] += 1

        stats["total_employees"] += 1

        devices = sorted({c.device_id for c in emp_checkins if c.device_id})

        rows.append({
            "employee": emp.name,
            "employee_name": emp.employee_name,
            "department": emp.department,
            "shift": emp.default_shift,
            "check_in": check_in,
            "check_out": check_out,
            "work_hours": work_hours,
            "sessions": shift["sessions"] if shift else 0,
            "status": status,
            "device": ", ".join(devices),
        })

    return {"rows": rows, "stats": stats}


def _holiday_status_map(employees, date) -> dict:
    """{employee: "Weekly Off" | "Public Holiday"} for the people who are off.

    Each employee's own Holiday List decides: two people on different lists
    can be on very different calendars, and one person's weekly off is
    another person's working day.
    """
    from kreativ_attendance.attendance.calendar_util import resolve_holiday_list

    lists = {}
    for emp in employees:
        hl = resolve_holiday_list(emp.name)
        if hl:
            lists.setdefault(hl, []).append(emp.name)

    out = {}
    for hl, emps in lists.items():
        rows = frappe.get_all(
            "Holiday",
            filters=[
                ["parent", "=", hl],
                ["parenttype", "=", "Holiday List"],
                ["holiday_date", "=", date],
            ],
            fields=["weekly_off"],
        )
        if not rows:
            continue
        label = _("Weekly Off") if rows[0].get("weekly_off") else _("Public Holiday")
        for emp in emps:
            out[emp] = label
    return out

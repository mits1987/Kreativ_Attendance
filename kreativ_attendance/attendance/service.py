"""Glue between the pure pairing logic and Frappe DB + doctypes.

Public entrypoints:
    recalculate_period(year, month, employee=None) -> dict
    recalculate_employee_for_period(emp_id, year, month) -> dict
    recalculate_from_checkin(checkin_name) -> dict  (called on save/edit)
"""
from datetime import datetime, timedelta
import frappe
from frappe.utils import get_datetime

from kreativ_attendance.attendance.full_pay import (
    credit_note,
    credit_shift,
    is_policy_device,
    policy_kind,
)
from kreativ_attendance.attendance.pairing import (
    pair_checkins,
    format_hhmm,
    seconds_from_hours,
)
from kreativ_attendance.attendance.verification import (
    restore_verifications,
    snapshot_verifications,
)


def _default_standard_seconds() -> int:
    """The 8h default now lives in KG Attendance Settings, not in code."""
    from kreativ_attendance.attendance import settings as kg_settings
    return int(kg_settings.default_standard_hours() * 3600)


def _max_shift_seconds() -> int:
    """The longest IN -> OUT gap that is still one shift. See pairing.py."""
    from kreativ_attendance.attendance import settings as kg_settings
    return kg_settings.max_shift_seconds()


def _full_pay_dates() -> set:
    """The dates on which a shift is paid as a full assigned shift."""
    from kreativ_attendance.attendance import settings as kg_settings
    return kg_settings.full_pay_dates()


DOCTYPE = "KG Employee Attendance Shift"
LOCK_DOCTYPE = "KG Employee Shift Lock"


def build_standard_hours_map() -> dict:
    """Return {employee_doc_name: standard_seconds} from Employee.working_hours.

    Single source of truth. Employees with no value fall back to the settings
    default and are reported by the quality gate, so the fallback is visible
    rather than silent.
    """
    rows = frappe.db.get_all(
        "Employee",
        filters={"working_hours": [">", 0]},
        fields=["name", "working_hours"],
    )
    return {r["name"]: seconds_from_hours(r["working_hours"]) for r in rows}


def default_standard_seconds(standard_map: dict, employee: str) -> int:
    return standard_map.get(employee) or _default_standard_seconds()


def fetch_checkins_for_period(start: datetime, end: datetime, employee: str = None) -> dict:
    """Return {employee: [sorted list of checkin dicts]} for the inclusive [start, end) window."""
    filters = {"time": ["between", [start, end]]}
    if employee:
        filters["employee"] = employee

    records = frappe.db.get_all(
        "Employee Checkin",
        filters=filters,
        fields=["name", "employee", "employee_name", "time", "log_type", "device_id"],
        order_by="employee, time",
    )

    # Single source of truth for break detection: punch_state_raw, which is what
    # zkteco_sync writes. The previous device_id string-sniffing disagreed with
    # quality.py and would have caused inconsistent behaviour the day break
    # punches are switched on.
    has_raw = frappe.db.has_column("Employee Checkin", "punch_state_raw")
    raw_map = {}
    if has_raw and records:
        for row in frappe.get_all(
            "Employee Checkin",
            filters=[["name", "in", [r["name"] for r in records]]],
            fields=["name", "punch_state_raw"],
        ):
            raw_map[row["name"]] = str(row.get("punch_state_raw") or "")

    BREAK_STATES = {"2", "3", "BREAK"}
    for r in records:
        state = raw_map.get(r["name"], "")
        if state.upper() in BREAK_STATES:
            r["_raw_log_type"] = "Break In" if r["log_type"] == "IN" else "Break Out"
        else:
            r["_raw_log_type"] = ""

    grouped = {}
    for r in records:
        grouped.setdefault(r["employee"], []).append(r)
    return grouped


def _serialize_checkin_for_pairing(checkins):
    """Convert DB rows to format expected by pure pair_checkins()."""
    out = []
    for c in checkins:
        ct = c["time"]
        if isinstance(ct, str):
            ct = get_datetime(ct)
        out.append({
            "time": ct,
            "log_type": c["log_type"],
            "log_type_raw": c.get("_raw_log_type", ""),
            "checkin_name": c["name"],
            "employee": c.get("employee"),
            "employee_name": c.get("employee_name"),
            "device_id": c.get("device_id"),
            # A punch created by policy (the missing half of a festival day,
            # or of a shift where the device never recorded one punch) is not
            # device truth - the pairing engine counts it as no work.
            "policy": is_policy_device(c.get("device_id")),
            # WHICH policy created it, so the shift row can say why.
            "policy_kind": policy_kind(c.get("device_id")),
        })
    return out


def delete_existing_shifts(year: int, month: int, employee: str = None,
                           exclude_employees: set = None) -> int:
    """Wipe KG Employee Attendance Shift rows for the period before recalc. Returns count deleted.

    Deletes ONLY shifts dated inside the target month. shift_date is always the
    check-in date and pairs are bucketed by check-in month, so the ±2 day fetch
    window (needed to *pair* cross-month checkins) must never widen the delete —
    otherwise a May recalc destroys June 1-2 shifts it will not recreate.

    No commit here: recalculate_period commits once after the rebuild, so a
    failed rebuild rolls the deletes back instead of losing the month.
    """
    period_start = datetime(year, month, 1)
    period_end = (
        datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
    )

    filters = [
        ["shift_date", ">=", period_start.date()],
        ["shift_date", "<", period_end.date()],
    ]
    if employee:
        filters = [["employee", "=", employee]] + filters
    if exclude_employees:
        filters.append(["employee", "not in", list(exclude_employees)])

    # frappe.db.delete() returns an empty tuple, not a row count - capture the
    # affected row count from the cursor so the caller gets a real number.
    frappe.db.delete(DOCTYPE, filters=filters)
    count = frappe.db._cursor.rowcount or 0
    return count


def create_shift_record(employee, paired_shift) -> str:
    """Insert one KG Employee Attendance Shift. Returns name."""
    total_seconds = int(paired_shift["total_seconds"])
    standard_seconds = int(paired_shift.get("standard_seconds") or 0)
    if not standard_seconds:
        standard_seconds = int(round(
            float(paired_shift.get("standard_hours") or (_default_standard_seconds() / 3600.0))
            * 3600
        ))

    # FULL-DAY CREDIT
    # ---------------
    # On a full-pay date (a festival day) the company pays the whole assigned
    # shift to everyone who worked, whatever the punches show. The credit is
    # applied HERE, where the shift is built from the punches, so every
    # rebuild reproduces it - the month can be recalculated as often as the
    # device syncs and the credit never falls off.
    #
    # `natural_seconds` is the part of the shift that was really worked. The
    # credit is POLICY, not work: the monthly overtime baseline already
    # assumes a full assigned shift on every working day, so counting the
    # credited hours as overtime would pay for the same hours twice.
    worked_seconds, natural_seconds, overtime_seconds, credited = credit_shift(
        total_seconds,
        standard_seconds,
        full_pay=bool(paired_shift.get("full_pay")),
        policy_punch=bool(paired_shift.get("policy_punch")),
    )
    credited_seconds = max(0, worked_seconds - natural_seconds)

    # WHY the hours do not match the punches, written on the row.
    #   "festival"      a festival day (the date rule or a festival policy punch)
    #   "missing_punch" one punch of the shift was never recorded
    kind = paired_shift.get("policy_kind")
    if not kind and paired_shift.get("full_pay"):
        kind = "festival"

    doc = frappe.get_doc({
        "doctype": DOCTYPE,
        "employee": employee,
        "shift_date": paired_shift["shift_date"],
        "check_in": paired_shift["check_in_time"],
        "check_out": paired_shift.get("check_out_time"),
        "worked_hours": format_hhmm(worked_seconds),
        "overtime_hours": format_hhmm(overtime_seconds),
        "worked_seconds": worked_seconds,
        "overtime_seconds": overtime_seconds,
        "credited_seconds": credited_seconds,
        "standard_hours": paired_shift.get("standard_hours")
                          or (_default_standard_seconds() / 3600.0),
        "check_in_record": paired_shift.get("check_in_name"),
        "check_out_record": paired_shift.get("check_out_name"),
        "status": "Paired" if paired_shift.get("check_out_time") else "Missing Check-Out",
        "anomaly_reason": "" if paired_shift.get("check_out_time") else "missing_checkout",
        # A credited shift is not the punch record - say so on the row.
        "manual_correction": 1 if credited else 0,
        "verification_note": credit_note(total_seconds, standard_seconds, kind) if credited else "",
    })
    doc.insert(ignore_permissions=True)
    return doc.name


def has_active_lock(employee: str, year: int, month: int) -> bool:
    """Return True if there is a non-unlocked KG Employee Shift Lock for this (emp, year, month).

    An active lock has unlocked_at == None. Used by recalculate_period / recalculate_for_checkin
    to refuse re-pairing if the period is payroll-finalized.
    """
    name = frappe.db.get_value(
        LOCK_DOCTYPE,
        [
            ["employee", "=", employee],
            ["period_year", "=", int(year)],
            ["period_month", "=", int(month)],
            ["unlocked_at", "is", "not set"],
        ],
        "name",
    )
    return bool(name)


def _map_anomaly_reason(reason: str) -> str:
    """Map internal pairing reason -> doctype Anomaly Reason select values.

    The pairing reason carries the DIRECTION of the unpaired punch
    (`unpaired_current_OUT`, `unpaired_final_IN`, ...), and the direction
    decides what HR has to do:

      * an IN with no OUT -> missing CHECK-OUT. The shift ran, the exit
        punch was lost.
      * an OUT with no IN -> missing CHECK-IN. The employee worked and
        punched out, but their entry punch was never recorded, so the
        hours of that shift are NOT in the payroll.

    Collapsing both into "missing_checkout" told HR to look for an OUT
    punch that was already there. A night-shift worker who forgot to
    punch IN was told to add a checkout - which would invent work that
    never happened.
    """
    r = reason.lower()
    if "break" in r:
        return "break_punch"
    if "carryover" in r:
        return "previous_month_carryover"
    if "unpaired" in r or "missing" in r:
        # The reason ends with the log type of the punch that has no pair.
        if r.endswith("_out") or "_out" in r.split("unpaired")[-1]:
            return "missing_checkin"
        return "missing_checkout"
    return ""


def recalculate_period(year: int, month: int, employee: str = None) -> dict:
    """
    Wipe & rebuild KG Employee Attendance Shift records for the given month.
    Includes cross-month carryover (extends window by ±2 days).

    Returns {employees_processed, paired, anomalies, deleted}.
    """
    period_start = datetime(year, month, 1)
    if month == 12:
        period_end = datetime(year + 1, 1, 1)
    else:
        period_end = datetime(year, month + 1, 1)
    # Extend window by 2 days on each side to catch cross-month pairs
    fetch_start = period_start - timedelta(days=2)
    fetch_end = period_end + timedelta(days=2)

    standard_map = build_standard_hours_map()
    grouped = fetch_checkins_for_period(fetch_start, fetch_end, employee=employee)

    # PRE-FLIGHT: never delete/rewrite a payroll-locked employee-month.
    # Single-employee recalc: throw (the caller explicitly asked for this employee).
    # Bulk recalc: skip locked employees so one payroll lock doesn't block everyone.
    locked_emps = set(frappe.db.get_all(
        LOCK_DOCTYPE,
        filters=[
            ["period_year", "=", int(year)],
            ["period_month", "=", int(month)],
            ["unlocked_at", "is", "not set"],
        ],
        pluck="employee",
    ))
    if employee and employee in locked_emps:
        frappe.throw(
            f"Cannot recalculate: a KG Employee Shift Lock for "
            f"{employee} / {year}-{month:02d} is active. "
            "Click 'Unlock Period' on the lock record with a reason to allow edits."
        )

    deleted = delete_existing_shifts(
        year, month, employee=employee, exclude_employees=locked_emps
    )

    # Verifications are stored on the shift rows, and this function deletes
    # and recreates every one of them. Without a snapshot, a verification the
    # operator made an hour ago would silently vanish on the next 5-minute
    # device sync and the month would block again for no visible reason.
    # verification.snapshot_verifications/restore_verifications exist for
    # exactly this and were never wired up.
    #
    # The snapshot covers the whole month (not just the employee being
    # recalculated): restore_verifications only re-applies a verification to a
    # row whose duration is unchanged, so rows belonging to other employees
    # are simply set back to the value they already have.
    snapshot = snapshot_verifications(
        employees=None,
        start=period_start.date(),
        end=period_end.date(),
    ) if not employee else snapshot_verifications(
        employees=[employee],
        start=period_start.date(),
        end=period_end.date(),
    )

    total_paired = 0
    total_anomalies = 0
    total_credited = 0
    emps_processed = 0

    # The full-pay dates are read ONCE per rebuild, not once per shift.
    full_pay_dates = _full_pay_dates()

    for emp, checkins in grouped.items():
        if emp in locked_emps:
            continue
        emps_processed += 1
        standard = default_standard_seconds(standard_map, emp)
        sorted_ck = sorted(checkins, key=lambda c: c["time"])
        prepared = _serialize_checkin_for_pairing(sorted_ck)
        paired, anomalies = pair_checkins(
            prepared,
            standard_seconds=standard,
            period_year=year,
            period_month=month,
            max_shift_seconds=_max_shift_seconds(),
            # The fetch window decides whether a leading OUT is a real
            # cross-month carryover or an employee who forgot to punch IN.
            # Without it, every leading OUT was dismissed as "carryover"
            # and the missing hours were never flagged.
            window_start=fetch_start,
        )

        for p in paired:
            p["standard_hours"] = standard / 3600.0
            p["standard_seconds"] = standard
            p["full_pay"] = str(p["shift_date"]) in full_pay_dates
            total_credited += 1 if p["full_pay"] else 0
            create_shift_record(emp, p)
            total_paired += 1

        # Anomalies: persist as separate KG Employee Attendance Shift with status = "Anomaly".
        # Only for the target month — checkins from the ±2 day fetch window
        # belong to the adjacent month's recalc, and persisting them here
        # creates phantom anomaly rows at month edges.
        for a in anomalies:
            a_time = a["time"]
            if not (a_time.year == year and a_time.month == month):
                continue
            doc = frappe.get_doc({
                "doctype": DOCTYPE,
                "employee": emp,
                "shift_date": a["time"].date() if hasattr(a["time"], "date") else a["time"],
                "check_in": a["time"] if a.get("log_type") == "IN" else None,
                "check_out": a["time"] if a.get("log_type") == "OUT" else None,
                "worked_hours": "",
                "overtime_hours": "",
                "standard_hours": standard / 3600.0 if standard else (_default_standard_seconds() / 3600.0),
                "status": "Anomaly",
                "anomaly_reason": _map_anomaly_reason(a.get("reason", "")),
                "check_in_record": a.get("checkin_name") if a.get("log_type") == "IN" else None,
                "check_out_record": a.get("checkin_name") if a.get("log_type") == "OUT" else None,
            })
            doc.insert(ignore_permissions=True)
            total_anomalies += 1

    frappe.db.commit()

    # Re-apply the verifications onto the rebuilt rows.
    verification_result = restore_verifications(
        snapshot, period_start.date(), period_end.date()
    )

    # Refresh the Draft summary rows so they agree with the shift table.
    #
    # WHY THIS MATTERS
    # ----------------
    # The Monthly Attendance Summary holds the Pay Days, the hours and the
    # anomaly count. It was built from the shift table at some point in time,
    # and a punch that arrives later changes the shift table without touching
    # the summary.
    #
    # The December 2026 close showed the damage: the OUT punch for the 9th
    # arrived at 18:44, after the summary had been built at 16:05. The shift
    # became a clean pair, but the summary still said "1 anomaly" and still
    # held the hours from before the OUT punch — nine hours short on one
    # employee. The dashboard then linked to an anomaly that no longer existed,
    # and the link landed on an empty list.
    #
    # Only DRAFT rows are refreshed. A Reviewed or Locked row is a signed-off
    # figure: it is deliberately left alone so that a late punch cannot
    # rewrite what a human has already approved. The payroll's stale-hours
    # guard refuses to build a payslip from a row that no longer matches the
    # shift table, so a Reviewed row that has gone stale is caught before it
    # can be paid.
    summary_result = {}
    try:
        from kreativ_attendance.attendance.summary import build_month

        summary_result = build_month(year, month, employee=employee)
        frappe.db.commit()
    except Exception:
        frappe.log_error(
            title="KG Attendance: could not refresh the summary after a recalc",
            message=frappe.get_traceback(),
        )

    return {
        "employees": emps_processed,
        "paired": total_paired,
        "anomalies": total_anomalies,
        "deleted": deleted,
        "full_pay_shifts": total_credited,
        "skipped_locked": sorted(locked_emps) if not employee else [],
        "verifications_restored": verification_result.get("restored", 0),
        "verifications_dropped": verification_result.get("dropped", []),
        "summary_updated": summary_result.get("updated", 0),
        "summary_preserved": summary_result.get("preserved", 0),
        "period": f"{year}-{month:02d}",
    }


def recalculate_employee_for_period(emp_id: str, year: int, month: int) -> dict:
    return recalculate_period(year, month, employee=emp_id)


def recalculate_for_checkin(checkin_name: str) -> dict:
    """Called after Employee Checkin save / edit. Wipes & rebuilds the affected employee's
    shifts for the month containing that checkin (and previous month, because of carryovers)."""
    c = frappe.get_doc("Employee Checkin", checkin_name)
    t = get_datetime(c.time)
    year, month = t.year, t.month
    result = recalculate_employee_for_period(c.employee, year, month)
    # also re-process previous month for carryover that may now belong to it —
    # unless that month is payroll-locked (normal after month-end); the checkin
    # being edited belongs to the current month, so just skip quietly instead
    # of failing the background job.
    prev_year, prev_month = (year, month - 1) if month > 1 else (year - 1, 12)
    if has_active_lock(c.employee, prev_year, prev_month):
        prev = {"skipped": "locked", "period": f"{prev_year}-{prev_month:02d}"}
    else:
        prev = recalculate_employee_for_period(c.employee, prev_year, prev_month)
    return {"current": result, "previous": prev}


def create_checkin(employee: str, log_type: str, time: datetime = None) -> dict:
    """Create an Employee Checkin record for the given employee."""
    if time is None:
        time = datetime.now()

    doc = frappe.get_doc({
        "doctype": "Employee Checkin",
        "employee": employee,
        "time": time,
        "log_type": log_type.upper(),
    })
    doc.insert(ignore_permissions=True)

    # Trigger recalculation for this checkin's month
    recalculate_for_checkin(doc.name)

    return {"name": doc.name, "time": doc.time, "log_type": doc.log_type}


# ---------------------------------------------------------------------------
# Approved missing-punch credits
# ---------------------------------------------------------------------------

def apply_missing_punch_credits(year: int, month: int, dry_run: bool = False) -> dict:
    """Create the approved missing-punch credits for a period.

    A case in `KG Attendance Settings.missing_punch_credits` says: this
    employee worked this shift, and one of the two punches was never
    recorded. The missing half is added as a POLICY punch, so the pairing
    engine rebuilds the shift from it every time the month is recalculated
    and the credit can never fall off.

    See attendance/missing_punch.py for the rule and the registry format.

    SAFETY
    ------
    * The punch that DID arrive must still be there, pointing the other
      way. A case whose known punch has gone is reported as `unresolved`
      and NOTHING is created - a credit must never be invented.
    * The assigned shift hours come from the LIVE Employee record, so a
      changed `working_hours` moves the synthetic punch with it. The
      registry's hours are only a warning.
    * Running it twice creates nothing the second time: a policy punch
      that already exists is skipped.
    """
    from kreativ_attendance.attendance import settings as kg_settings
    from kreativ_attendance.attendance.full_pay import MISSING_PUNCH_DEVICE_ID
    from kreativ_attendance.attendance.missing_punch import (
        case_key,
        cases_for_period,
        known_direction,
        parse_cases,
        synthetic_time,
    )

    year, month = int(year), int(month)
    cases = cases_for_period(parse_cases(kg_settings.missing_punch_credits()), year, month)

    standard_map = build_standard_hours_map()

    report = {
        "period": f"{year}-{month:02d}",
        "cases": len(cases),
        "created": [],
        "skipped": [],
        "unresolved": [],
        "warnings": [],
        "months": [],
    }
    if not cases:
        return report

    months = set()
    created = False

    # The rebuild is done ONCE, on purpose, at the end. The after_insert
    # hook of Employee Checkin queues a rebuild of its own, and two
    # rebuilds of the same month can double the shift rows.
    from kreativ_attendance.attendance import hooks as kg_hooks

    previous_skip = kg_hooks.set_skip_recalc(True)
    try:
        for case in cases:
            key = case_key(case)
            employee = case["employee"]

            assigned_seconds = standard_map.get(employee)
            if not assigned_seconds:
                report["unresolved"].append({
                    "case": key, "employee": employee,
                    "why": "the employee has no assigned shift hours",
                })
                continue

            hours = assigned_seconds / 3600.0
            if abs(hours - float(case["hours"])) > 0.001:
                report["warnings"].append({
                    "case": key, "employee": employee,
                    "why": f"the assigned shift hours changed from "
                           f"{case['hours']:g}h to {hours:g}h - the live value was used",
                })

            known = case["known_dt"]
            when = synthetic_time({**case, "hours": hours})
            direction = case["direction"]

            # The punch that DID arrive must still be there, pointing the
            # other way. Without it the case cannot be applied safely.
            known_rows = frappe.db.sql(
                """SELECT name, time, log_type FROM `tabEmployee Checkin`
                   WHERE employee=%s AND time BETWEEN %s AND %s""",
                (employee, known - timedelta(seconds=2), known + timedelta(seconds=2)),
                as_dict=True,
            )
            wanted = known_direction(case)
            if not [r for r in known_rows if str(r["log_type"]).upper() == wanted]:
                report["unresolved"].append({
                    "case": key, "employee": employee,
                    "why": f"the punch that arrived ({known:%Y-%m-%d %H:%M:%S} {wanted}) "
                           f"is not on this site",
                })
                continue

            # Idempotency: a policy punch for the same moment is already there.
            existing = frappe.db.sql(
                """SELECT name FROM `tabEmployee Checkin`
                   WHERE employee=%s AND device_id=%s AND log_type=%s
                     AND time BETWEEN %s AND %s""",
                (employee, MISSING_PUNCH_DEVICE_ID, direction,
                 when - timedelta(seconds=2), when + timedelta(seconds=2)),
                as_dict=True,
            )
            if existing:
                report["skipped"].append({
                    "case": key, "employee": employee,
                    "why": "the credit is already applied",
                    "checkin": existing[0]["name"],
                })
                continue

            if dry_run:
                report["created"].append({
                    "case": key, "employee": employee,
                    "direction": direction,
                    "time": when.strftime("%Y-%m-%d %H:%M:%S"),
                    "hours": hours,
                })
                continue

            doc = frappe.get_doc({
                "doctype": "Employee Checkin",
                "employee": employee,
                "time": when,
                "log_type": direction,
                "device_id": MISSING_PUNCH_DEVICE_ID,
                "skip_auto_attendance": 1,
            })
            doc.insert(ignore_permissions=True)
            created = True

            report["created"].append({
                "case": key, "employee": employee,
                "direction": direction,
                "time": when.strftime("%Y-%m-%d %H:%M:%S"),
                "hours": hours,
                "checkin": doc.name,
            })
            months.add((when.year, when.month))
            months.add((known.year, known.month))
    finally:
        kg_hooks.set_skip_recalc(previous_skip)

    if dry_run or not created:
        report["months"] = sorted(f"{y}-{m:02d}" for y, m in months)
        return report

    frappe.db.commit()

    # Rebuild every month the credit touches, so the shift rows and the
    # summary agree with the punches again.
    for (y, m) in sorted(months):
        res = recalculate_period(y, m)
        report["months"].append(f"{y}-{m:02d}")
        report.setdefault("rebuilds", []).append({
            "period": f"{y}-{m:02d}",
            "employees": res.get("employees"),
            "paired": res.get("paired"),
            "anomalies": res.get("anomalies"),
        })

    return report
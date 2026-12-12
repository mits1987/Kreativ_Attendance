"""
Pure pairing logic for Employee Attendance Shifts.
Testable without Frappe context.
Mirrors user's existing pandas script logic exactly.
"""
from datetime import datetime, timedelta
from typing import List, Dict, Tuple, Optional

# The longest a single shift may be. A punch IN with its matching OUT further
# away than this means a punch is MISSING in between, not that the employee
# worked for three weeks.
#
# The data sets the number. Over Nov+Dec 2026 (930 paired shifts, device
# truth) the durations fall into two groups with nothing in between:
#
#   * 8h .. 24.04h  - 923 shifts. The company runs 9h and 12h shifts, and
#     the night workers punch in at 19:00-20:00 and out at 08:00 the next
#     morning, so 19h-24h shifts are real.
#   * 31.94h and up - 16 shifts, every one of them an artifact: an IN was
#     left open and swallowed an OUT from days later, manufacturing hundreds
#     of hours and overtime out of nothing.
#
# 30h sits in the empty gap between the two groups and is the longest shift
# the company says it runs ("20, 24 or even 30 hours"). Anything longer is a
# missing punch, never a shift.
DEFAULT_MAX_SHIFT_SECONDS = 30 * 3600


def seconds_from_hours(hours_value) -> int:
    """Convert '8:30' or 8.5 or 8 to seconds. Mirrors load_employee_hours() in user's script."""
    if isinstance(hours_value, str) and ':' in hours_value:
        h, m = map(int, hours_value.split(':'))
        return h * 3600 + m * 60
    elif isinstance(hours_value, str):
        return int(float(hours_value) * 3600)
    else:
        return int(hours_value * 3600)


def classify_leading_out(
    out_time: datetime,
    period_year: int,
    period_month: int,
    window_start: Optional[datetime] = None,
    max_shift_seconds: int = DEFAULT_MAX_SHIFT_SECONDS,
) -> str:
    """Classify an OUT that is the employee's FIRST punch in the fetch window.

    The old rule called every leading OUT a "previous_month_carryover" and
    treated it as INFORMATIONAL - "a night shift that started last month,
    safe to ignore". That is only true when the OUT really does close a
    shift that began BEFORE the fetch window.

    A leading OUT can close an earlier shift only if that shift's IN is

      (a) earlier than the OUT, and
      (b) OUTSIDE the fetch window - otherwise the IN would be the first
          record and the leading OUT would never be seen, and
      (c) no longer than a shift can physically be (`max_shift_seconds`).

    (b) puts the IN before `window_start`; (c) then puts the OUT before
    `window_start + max_shift_seconds`. So an OUT at or after that point
    CANNOT belong to any shift at all: it is an orphan, i.e. an employee who
    punched OUT and never punched IN.

    With the real fetch window (period_start - 2 days) and a 30h cap, that
    bound is period_start - 18h - which is BEFORE the month starts. Every
    anomaly row that lands inside the target month is therefore an orphan,
    never a carryover. Labelling it "carryover" hid it from the blocking
    quality gate and silently cost the employee the hours of that shift.

    Real case (November 2026, on kreativ316): all 5 "carryover" rows were
    orphan OUTs - HR-EMP-84 (Nov 1), 106 (Nov 2), 131 (Nov 23), 133 (Nov 25)
    and 134 (Nov 28). The device ledger confirms the device holds the OUT and
    no IN on any of those days.

    Returns "previous_month_carryover" (informational) only when a genuine
    carryover is possible, otherwise "unpaired_current_OUT" (which the
    service maps to `missing_checkin`).
    """
    if window_start is not None and max_shift_seconds:
        if out_time < window_start + timedelta(seconds=max_shift_seconds):
            return "previous_month_carryover"
        return "unpaired_current_OUT"

    # Without a window (or with the max-shift cap switched off) the bound
    # cannot be tested. Fall back to the period test: a caller that fetched
    # from the period start cannot have a carryover inside the period.
    if out_time.year == period_year and out_time.month == period_month:
        return "unpaired_current_OUT"
    return "previous_month_carryover"


def pair_checkins(
    sorted_checkins: List[Dict],
    standard_seconds: int,
    period_year: int,
    period_month: int,
    max_shift_seconds: int = DEFAULT_MAX_SHIFT_SECONDS,
    window_start: Optional[datetime] = None,
) -> Tuple[List[Dict], List[Dict]]:
    """
    Pair IN/OUT checkins alternately. Mirrors process_attendance_data().

    sorted_checkins: list of dicts with keys:
        - time: datetime
        - log_type: "IN" or "OUT"
        - log_type_raw: optional original state ("Check In" / "Check Out" / "Break In" / "Break Out")
        - checkin_name: str
        - policy: optional bool - the punch was created by policy, not by a device

    max_shift_seconds: the longest IN -> OUT gap that is still a shift. A
        longer gap means a punch is missing in between, so the pair is
        refused and the unpaired punches are reported as anomalies instead
        of being credited as hundreds of hours of work.

    window_start: the first instant of the fetch window. A punch that is the
        employee's FIRST in the window and is an OUT can only be a genuine
        cross-month carryover if it could still close a shift that began
        before the window - see `classify_leading_out`. Passing it is what
        separates "the employee forgot to punch IN" from "that OUT belongs to
        last month's shift".

    Returns: (paired_shifts, anomalies)

    Each paired_shift dict:
        - check_in_time, check_out_time, total_seconds, overtime_seconds,
          shift_date, check_in_name, check_out_name

    Each anomaly dict:
        - time, log_type, log_type_raw, reason, checkin_name
    """
    paired = []
    anomalies = []

    # Never mutate the caller's list: the FIRST-RECORD-OUT rule below pops the
    # first record, and a caller that runs the pairing twice (old vs new rules,
    # or a retry) would silently lose that punch the second time.
    sorted_checkins = list(sorted_checkins)

    # FIRST-RECORD-OUT rule: the first punch in the window is an OUT.
    #
    # It is either the tail of a shift that began before the window (a real
    # cross-month carryover) or an orphan: an employee who punched OUT and
    # never punched IN. `classify_leading_out` decides which, from the fetch
    # window - because the first rule of payroll accuracy is that a missing
    # punch must never be hidden.
    if sorted_checkins and sorted_checkins[0]["log_type"] == "OUT":
        skipped = sorted_checkins.pop(0)
        anomalies.append({
            "time": skipped["time"],
            "log_type": skipped["log_type"],
            "log_type_raw": skipped.get("log_type_raw"),
            "reason": classify_leading_out(
                skipped["time"],
                period_year,
                period_month,
                window_start,
                max_shift_seconds,
            ),
            "checkin_name": skipped.get("checkin_name"),
        })
        if not sorted_checkins:
            return paired, anomalies

    def emit_pair(in_rec, out_rec, next_i):
        """Record one IN -> OUT shift.

        Returns the next index to process, or None when the pair is refused
        because the gap is longer than a shift can physically be.
        """
        check_in = in_rec["time"]
        check_out = out_rec["time"]
        total_seconds = int((check_out - check_in).total_seconds())

        if max_shift_seconds and total_seconds > max_shift_seconds:
            return None

        # A POLICY punch was created by policy, not by a device: it is the
        # missing half of a festival day, or of a shift where the device
        # never recorded one punch. The work behind it is unknown, so the
        # pair counts as ZERO natural hours - the whole assigned shift is a
        # policy credit. See attendance/full_pay.py.
        policy_punch = bool(in_rec.get("policy") or out_rec.get("policy"))
        natural_seconds = 0 if policy_punch else total_seconds
        # WHICH policy created the punch, so the shift row can say why.
        policy_kind = None
        if policy_punch:
            policy_kind = in_rec.get("policy_kind") or out_rec.get("policy_kind")

        # Only include if IN is in target month (matches user's `if check_in.month == process_month`)
        if check_in.year == period_year and check_in.month == period_month:
            overtime_seconds = max(0, natural_seconds - standard_seconds)
            paired.append({
                "check_in_time": check_in,
                "check_out_time": check_out,
                "check_in_name": in_rec.get("checkin_name"),
                "check_out_name": out_rec.get("checkin_name"),
                "total_seconds": total_seconds,
                "natural_seconds": natural_seconds,
                "policy_punch": policy_punch,
                "policy_kind": policy_kind,
                "overtime_seconds": overtime_seconds,
                "shift_date": check_in.date(),
            })
        return next_i

    def unpaired(rec, reason=None):
        """Report one punch that has no partner."""
        anomalies.append({
            "time": rec["time"],
            "log_type": rec["log_type"],
            "log_type_raw": rec.get("log_type_raw"),
            "reason": reason or f"unpaired_current_{rec['log_type']}",
            "checkin_name": rec.get("checkin_name"),
        })

    # pair alternately
    i = 0
    while i < len(sorted_checkins) - 1:
        cur = sorted_checkins[i]
        nxt = sorted_checkins[i + 1]

        # break entries flag as anomaly (do not pair)
        if cur.get("log_type_raw") and "break" in cur["log_type_raw"].lower():
            anomalies.append({
                "time": cur["time"],
                "log_type": cur["log_type"],
                "log_type_raw": cur.get("log_type_raw"),
                "reason": "break_punch_orig",
                "checkin_name": cur.get("checkin_name"),
            })
            i += 1
            continue

        if nxt.get("log_type_raw") and "break" in nxt["log_type_raw"].lower():
            anomalies.append({
                "time": nxt["time"],
                "log_type": nxt["log_type"],
                "log_type_raw": nxt.get("log_type_raw"),
                "reason": "break_punch_next",
                "checkin_name": nxt.get("checkin_name"),
            })
            i += 1
            continue

        if cur["log_type"] == "IN" and nxt["log_type"] == "OUT":
            next_i = emit_pair(cur, nxt, i + 2)
            if next_i is not None:
                i = next_i
                continue
            # The OUT is far too late for this IN: a punch is missing in
            # between. The IN gets no shift and is reported as a missing
            # check-out. The OUT is NOT consumed - it may belong to a later
            # IN (the "first punch in -> next punch out" rule), and if it
            # does not, it is reported as an unmatched OUT in its own right.
            unpaired(cur)
            i += 1
            continue

        if cur["log_type"] == "IN" and nxt["log_type"] == "IN":
            # A REPEATED IN.
            #
            # The rule is "first punch in -> next punch out". An employee who
            # punches IN twice in a row was in the building from the FIRST
            # punch, so the shift runs from the first IN to the next OUT.
            #
            # The old code fell into the generic branch and dropped the first
            # IN as an "unpaired_current_IN" anomaly, pairing only the SECOND
            # IN with the OUT. Two things went wrong: the hours worked
            # between the two punches were lost, and a false
            # "missing_checkout" anomaly was raised on a day the employee had
            # actually punched in and out.
            #
            # Real case: 2026-12-07, IN 09:20:10, IN 14:53:58, OUT 18:33:32
            # -> 3:39 credited instead of 9:13, plus a false anomaly.
            j = i + 1
            clean = True
            while j < len(sorted_checkins) and sorted_checkins[j]["log_type"] == "IN":
                raw = sorted_checkins[j].get("log_type_raw") or ""
                if "break" in raw.lower():
                    clean = False
                    break
                j += 1

            if clean and j < len(sorted_checkins) and sorted_checkins[j]["log_type"] == "OUT":
                next_i = emit_pair(cur, sorted_checkins[j], j + 1)
                if next_i is not None:
                    i = next_i
                    continue
                # Too far apart. The FIRST IN has no OUT of its own - a punch
                # is missing in between. Report it and try the NEXT IN in the
                # run against the same OUT.
                #
                # Real case: 2026-11-07, IN 08:17:15, IN 2026-11-28 07:57:27,
                # OUT 2026-11-28 20:08:35. Pairing the first IN with the OUT
                # produced a 515-hour "shift"; the truth is a missing check-out
                # on Nov 7 and a normal 12h shift on Nov 28.
                unpaired(cur)
                i += 1
                continue

            if clean:
                # No OUT follows the run of INs: the employee never punched
                # out. Report the FIRST IN of the run (that is when they
                # arrived) and consume the whole run.
                unpaired(cur)
                i = j
                continue

            # A break punch sits inside the run of INs — do not pair across
            # it. Fall back to the generic handling below.

        anomalies.append({
            "time": cur["time"],
            "log_type": cur["log_type"],
            "log_type_raw": cur.get("log_type_raw"),
            "reason": f"unpaired_current_{cur['log_type']}",
            "checkin_name": cur.get("checkin_name"),
        })
        i += 1

    # Last unpaired record
    if i < len(sorted_checkins):
        last = sorted_checkins[i]
        anomalies.append({
            "time": last["time"],
            "log_type": last["log_type"],
            "log_type_raw": last.get("log_type_raw"),
            "reason": f"unpaired_final_{last['log_type'].lower()}",
            "checkin_name": last.get("checkin_name"),
        })

    return paired, anomalies


def format_hhmm(seconds: int) -> str:
    """Format seconds as HH:MM (no seconds)."""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    return f"{hours}:{minutes:02d}"

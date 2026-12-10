"""
Pure pairing logic for Employee Attendance Shifts.
Testable without Frappe context.
Mirrors user's existing pandas script logic exactly.
"""
from datetime import datetime, timedelta
from typing import List, Dict, Tuple, Optional


def seconds_from_hours(hours_value) -> int:
    """Convert '8:30' or 8.5 or 8 to seconds. Mirrors load_employee_hours() in user's script."""
    if isinstance(hours_value, str) and ':' in hours_value:
        h, m = map(int, hours_value.split(':'))
        return h * 3600 + m * 60
    elif isinstance(hours_value, str):
        return int(float(hours_value) * 3600)
    else:
        return int(hours_value * 3600)


def pair_checkins(
    sorted_checkins: List[Dict],
    standard_seconds: int,
    period_year: int,
    period_month: int,
) -> Tuple[List[Dict], List[Dict]]:
    """
    Pair IN/OUT checkins alternately. Mirrors process_attendance_data().

    sorted_checkins: list of dicts with keys:
        - time: datetime
        - log_type: "IN" or "OUT"
        - log_type_raw: optional original state ("Check In" / "Check Out" / "Break In" / "Break Out")
        - checkin_name: str

    Returns: (paired_shifts, anomalies)

    Each paired_shift dict:
        - check_in_time, check_out_time, total_seconds, overtime_seconds,
          shift_date, check_in_name, check_out_name

    Each anomaly dict:
        - time, log_type, log_type_raw, reason, checkin_name
    """
    paired = []
    anomalies = []

    # FIRST-RECORD-OUT rule: skip first if it's OUT (carryover from prev month)
    if sorted_checkins and sorted_checkins[0]["log_type"] == "OUT":
        skipped = sorted_checkins.pop(0)
        anomalies.append({
            "time": skipped["time"],
            "log_type": skipped["log_type"],
            "log_type_raw": skipped.get("log_type_raw"),
            "reason": "previous_month_carryover",
            "checkin_name": skipped.get("checkin_name"),
        })
        if not sorted_checkins:
            return paired, anomalies

    def emit_pair(in_rec, out_rec, next_i):
        """Record one IN -> OUT shift. Returns the next index to process."""
        check_in = in_rec["time"]
        check_out = out_rec["time"]

        # Only include if IN is in target month (matches user's `if check_in.month == process_month`)
        if check_in.year == period_year and check_in.month == period_month:
            total_seconds = int((check_out - check_in).total_seconds())
            overtime_seconds = max(0, total_seconds - standard_seconds)
            paired.append({
                "check_in_time": check_in,
                "check_out_time": check_out,
                "check_in_name": in_rec.get("checkin_name"),
                "check_out_name": out_rec.get("checkin_name"),
                "total_seconds": total_seconds,
                "overtime_seconds": overtime_seconds,
                "shift_date": check_in.date(),
            })
        return next_i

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
            i = emit_pair(cur, nxt, i + 2)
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
                i = emit_pair(cur, sorted_checkins[j], j + 1)
                continue

            if clean:
                # No OUT follows the run of INs: only the LAST IN is the
                # unpaired one. Leave it to the "last unpaired record" block.
                i = j - 1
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

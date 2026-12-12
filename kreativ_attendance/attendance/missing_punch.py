"""Approved credits for shifts where one punch never arrived.

THE RULE
--------
    When the company has confirmed that an employee worked a shift but the
    device never recorded one of the two punches, the shift is credited with
    the employee's ASSIGNED shift hours (their `working_hours`, the same
    number that divides total hours into pay days).

    The missing half is added as a POLICY punch - a punch that records no
    work - so the pairing engine rebuilds the shift from it every time the
    month is recalculated. The credit is therefore not a one-off edit that
    the next device sync wipes off: it lives in the punch table and the
    month can be rebuilt as often as the device syncs.

    Like the festival-day credit (see attendance/full_pay.py) the credit is
    a FLOOR, never a cap, and it creates NO overtime: the monthly overtime
    baseline already assumes a full assigned shift on every working day, so
    a credited shift lands on exactly one present day.

    WHERE THE MISSING HALF SITS
    ---------------------------
        missing half = IN   -> the known punch is the OUT, and the missing IN
                               sits `hours` BEFORE it
        missing half = OUT  -> the known punch is the IN, and the missing OUT
                               sits `hours` AFTER it

    The same rule repaired the two festival days of November 2026; this
    module generalises it to individual, APPROVED cases.

THE REGISTRY
------------
    `KG Attendance Settings.missing_punch_credits` holds the approved cases
    as a JSON array:

        [
          {
            "employee": "HR-EMP-84",
            "date": "2026-11-01",
            "known": "2026-11-01 18:33:19",
            "direction": "IN",
            "hours": 9,
            "reason": "the device never recorded the entry punch"
          }
        ]

        employee   the employee the case belongs to
        date       the day the case belongs to (the known punch's day)
        known      the punch that DID arrive - the missing half hangs off it
        direction  the direction of the MISSING half ("IN" or "OUT")
        hours      the employee's assigned shift hours at approval time
        reason     why the case was approved (free text, for the audit trail)

    The registry is the DECISION. The punch rows are the EXECUTION. Both
    are kept, so an auditor can see what was approved and why, and the
    month can be rebuilt without losing the credit.

Pure - no Frappe import - so it can be unit-tested without a site.
"""
import json
from datetime import datetime, timedelta

# The two directions a punch can point.
DIRECTIONS = ("IN", "OUT")


def _parse_dt(value):
    """Parse an ISO-ish timestamp. Raises ValueError on anything else."""
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip()
    if not text:
        raise ValueError("a timestamp is required")
    if text.endswith("Z"):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{text!r} is not a valid timestamp: {exc}")


def normalize_case(case) -> dict:
    """Validate one approved case and return it in a usable shape.

    Raises ValueError with a message that names the offending case - a
    malformed registry must never be silently ignored, because the registry
    decides who gets paid.
    """
    if not isinstance(case, dict):
        raise ValueError(
            f"every approved credit must be an object, got {type(case).__name__}"
        )

    employee = str(case.get("employee") or "").strip()
    if not employee:
        raise ValueError("every approved credit needs an employee")

    direction = str(case.get("direction") or "").strip().upper()
    if direction not in DIRECTIONS:
        raise ValueError(
            f"{employee}: the missing half must be IN or OUT, "
            f"got {case.get('direction')!r}"
        )

    known = _parse_dt(case.get("known"))
    hours = float(case.get("hours") or 0)
    if hours <= 0:
        raise ValueError(f"{employee}: the assigned shift hours must be positive")

    return {
        "employee": employee,
        "direction": direction,
        "known": known.strftime("%Y-%m-%d %H:%M:%S"),
        "known_dt": known,
        "hours": hours,
        "date": str(case.get("date") or known.date()),
        "reason": str(case.get("reason") or ""),
    }


def parse_cases(raw) -> list:
    """Parse the registry. Raises ValueError when it is malformed.

    An empty registry is not an error - it just means no case was approved.
    """
    text = str(raw or "").strip()
    if not text:
        return []

    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"the approved missing-punch credits are not valid JSON: {exc}"
        )

    if isinstance(data, dict):
        data = data.get("cases") or []
    if not isinstance(data, list):
        raise ValueError(
            "the approved missing-punch credits must be a JSON array of cases"
        )

    return [normalize_case(c) for c in data]


def synthetic_time(case) -> datetime:
    """When the missing half sits, and which way it points."""
    known = case.get("known_dt")
    if not isinstance(known, datetime):
        known = _parse_dt(case.get("known"))
    hours = float(case.get("hours") or 0)
    if case["direction"] == "IN":
        return known - timedelta(hours=hours)
    return known + timedelta(hours=hours)


def known_direction(case) -> str:
    """The direction of the punch that DID arrive."""
    return "OUT" if case["direction"] == "IN" else "IN"


def case_key(case) -> str:
    """A stable identity for a case - used to apply it only once."""
    known = case.get("known_dt")
    if not isinstance(known, datetime):
        known = _parse_dt(case.get("known"))
    return (
        f"{case['employee']}|{known:%Y-%m-%d %H:%M:%S}|"
        f"{case['direction']}|{float(case['hours']):g}"
    )


def cases_for_period(cases, year: int, month: int) -> list:
    """The cases that belong to a period.

    A case belongs to the month of the punch that DID arrive - that is the
    day the anomaly was raised on.
    """
    year, month = int(year), int(month)
    out = []
    for c in cases:
        known = c.get("known_dt")
        if not isinstance(known, datetime):
            known = _parse_dt(c.get("known"))
        if known.year == year and known.month == month:
            out.append(c)
    return out


def format_cases(cases) -> str:
    """The registry as the JSON string that goes into the setting."""
    out = []
    for c in cases:
        known = c.get("known_dt")
        if not isinstance(known, datetime):
            known = _parse_dt(c.get("known"))
        out.append({
            "employee": c["employee"],
            "date": str(c.get("date") or known.date()),
            "known": known.strftime("%Y-%m-%d %H:%M:%S"),
            "direction": c["direction"],
            "hours": float(c["hours"]),
            "reason": c.get("reason") or "",
        })
    return json.dumps(out, indent=1)

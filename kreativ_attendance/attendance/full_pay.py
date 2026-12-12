"""Full-day credit — a festival day is paid as a FULL assigned shift.

THE RULE
--------
    On a date listed in `KG Attendance Settings.full_pay_dates`, a shift is
    credited with the employee's ASSIGNED shift hours (their `working_hours`,
    the same number that divides total hours into pay days), whatever the
    punches actually say.

WHY
---
    2026-11-07 and 2026-11-14 were company festival days. The floor worked
    short hours and the device lost punches, so the punches on those days
    showed 3.2h to 7.9h for people who were there all day - and for five
    people one punch of the pair was missing altogether. The company decided
    both days are paid as full days.

    Without this rule a day's pay would depend on how the device happened to
    upload, which is exactly the "a dropped punch silently costs an employee
    pay" failure this app exists to prevent.

THE CREDIT IS A FLOOR, NEVER A CAP
----------------------------------
    A shift that is ALREADY longer than the assigned shift keeps its real
    hours. The rule can only bring a short shift up to the assigned length;
    it can never shorten a genuine long night shift.

    Crediting to exactly the assigned length also means the credit creates no
    overtime: overtime is the part of a shift beyond the assigned length, so
    a credited shift lands on exactly 1.0 present day and no OT.

POLICY HOURS ARE NOT OVERTIME
-----------------------------
    The overtime rule is

        ot_hours = max(0, total_hours - wd * standard_hours)

    and `wd * standard_hours` ALREADY assumes a full assigned shift on every
    working day of the month - the festival days included. Crediting a short
    festival day up to the assigned length therefore brings the employee UP TO
    that baseline, never above it: the credited hours are already paid for by
    the baseline.

    So the credited hours must not be counted a second time as overtime. An
    employee who was already at full attendance gains NOTHING from the
    credit - their pay days are already maxed out - and if the credited hours
    were allowed into the overtime pool they would be paid overtime for hours
    nobody worked. That happened: the first run of the festival credit gave
    12 employees Rs 6,253 of pure overtime out of thin air.

    The fix is to keep two numbers on every shift:

        worked_seconds   the hours the payroll pays for (includes the credit)
        natural_seconds  the hours actually worked (excludes the credit)

    Pay days are computed from `worked_seconds`; overtime from
    `natural_seconds`.

Pure - no Frappe import - so it can be unit-tested without a site.
"""

# The device_id written on a punch that was CREATED by policy rather than by
# a device. It is deliberately unmistakable in the punch list, so nobody ever
# mistakes a policy punch for device truth.
POLICY_DEVICE_ID = "Manual - Assigned Shift (pay-full)"

# The device_id written on the missing half of a shift where the device and
# the employee both agree one punch was lost: the employee has the other
# half, the other half never reached us, and the company pays the ASSIGNED
# shift instead of letting a dropped punch silently cost the employee a day.
#
# Same treatment as the festival day, different reason - which is why the
# note on the shift row says which of the two it was.
MISSING_PUNCH_DEVICE_ID = "Manual - Assigned Shift (missing punch)"

# Every device_id that marks a punch as created by policy rather than by a
# device.
POLICY_DEVICE_IDS = (POLICY_DEVICE_ID, MISSING_PUNCH_DEVICE_ID)

# The note written on a credited shift row, so anyone reading the shift can
# see WHY the hours do not match the punches.
NOTE = (
    "Full-day credit: festival day, credited to the assigned shift hours "
    "({hours:.0f}h) instead of the {actual:.2f}h the punches show."
)

MISSING_PUNCH_NOTE = (
    "Assigned-shift credit: one punch of this shift was never recorded, so "
    "the shift is credited to the assigned shift hours ({hours:.0f}h) "
    "instead of the {actual:.2f}h the punches show."
)


def is_policy_device(device_id) -> bool:
    """True when the punch was created by policy, not by a device."""
    return str(device_id or "").strip() in POLICY_DEVICE_IDS


def policy_kind(device_id):
    """Which policy created this punch: "festival" or "missing_punch".

    None when the punch is not a policy punch at all.
    """
    device_id = str(device_id or "").strip()
    if device_id == MISSING_PUNCH_DEVICE_ID:
        return "missing_punch"
    if device_id == POLICY_DEVICE_ID:
        return "festival"
    return None


def credit_shift(total_seconds: int, standard_seconds: int, full_pay: bool = False,
                 policy_punch: bool = False):
    """Credit a shift up to the assigned shift length on a full-pay date.

    Returns (worked_seconds, natural_seconds, overtime_seconds, credited).

        worked_seconds    the hours the payroll will pay for
        natural_seconds   the hours actually worked (policy hours excluded)
        overtime_seconds  the part beyond the assigned shift length
        credited          True when a policy credit changed the numbers

    `policy_punch` marks a pair where one of the two punches was created by
    policy (the missing half of a festival day). The recorded work for such a
    pair is unknown, so it counts as ZERO natural hours: the whole assigned
    shift is a credit.
    """
    total_seconds = int(total_seconds or 0)
    standard_seconds = int(standard_seconds or 0)

    # A pair with a policy punch has no recorded work behind it.
    natural_seconds = 0 if policy_punch else total_seconds
    natural_overtime = max(0, natural_seconds - standard_seconds)

    if policy_punch:
        if standard_seconds <= 0:
            return total_seconds, natural_seconds, natural_overtime, False
        return standard_seconds, natural_seconds, 0, True

    if not full_pay or standard_seconds <= 0:
        return total_seconds, natural_seconds, natural_overtime, False
    if total_seconds >= standard_seconds:
        # Already at or beyond the assigned shift: the real hours stand.
        return total_seconds, natural_seconds, natural_overtime, False

    # Credit to exactly the assigned length - no overtime is created.
    return standard_seconds, natural_seconds, 0, True


def credit_note(total_seconds: int, standard_seconds: int, kind: str = None) -> str:
    """The note stored on a credited shift row.

    `kind` says WHICH policy paid for the shift:
        "festival"      a festival day (the date rule or a festival policy punch)
        "missing_punch" one punch of the shift was never recorded
    """
    template = MISSING_PUNCH_NOTE if kind == "missing_punch" else NOTE
    return template.format(
        hours=standard_seconds / 3600.0,
        actual=total_seconds / 3600.0,
    )

"""Statutory PF / ESI rules — the single source of truth.

Pure stdlib, no Frappe imports, so it can be unit-tested offline and imported
by the pure arithmetic module (``payroll_math``) as well as by the Frappe-side
patch that writes the Salary Component formulas.

WHY A SEPARATE MODULE
---------------------
The rules have to be expressed twice: once as arithmetic (the preview and the
unit tests) and once as a Salary Component formula (HRMS evaluates that string
inside its own sandbox when it builds a Salary Slip). When the two are written
separately they drift, and a drift between "what the desk shows" and "what the
slip says" is exactly the kind of error this app exists to prevent. Every
formula string below is generated from the same constants the arithmetic uses.

PROVIDENT FUND
--------------
    pf_wage = basic_p + con_p + med_p + other_p     (no HRA, no OT, no bonus)
    pf      = ROUND(min(pf_wage, ceiling) * 12%, 0)

The wage ceiling moved from Rs 15,000 to Rs 25,000 with effect from
17 September 2026 (S.O. 5109(E)). The rule applied here is:

    the ceiling in force is chosen by the pay period's START date — the first
    period beginning on or after 17 September 2026 uses Rs 25,000, every
    earlier period keeps Rs 15,000.

Consequences:
  * June 2026 and earlier reproduce the slips that were actually issued
    (Rs 15,000 ceiling), so the reconciliation fixture stays a true test of
    the slips rather than of the new rule.
  * October 2026 onwards — and therefore every month this system pays from
    November 2026 — uses Rs 25,000 in full.

September 2026 is deliberately NOT day-weighted: the revision date falls in
the middle of the month, and the day-weighted split (16 days at Rs 15,000 and
14 days at Rs 25,000) is out of scope for this system. September therefore
keeps the old ceiling for the whole month.

EMPLOYEE STATE INSURANCE
-------------------------
    coverage  : judged on the FULL-CYCLE wage (the employee's monthly wage,
                before loss-of-pay proration). A high earner must not be
                pulled into ESI by a month of low pay.
    contribution: levied on the PAID wage (the prorated wage actually paid),
                  at 0.75%, rounded UP.

    esi_ceiling = Rs 21,000, or Rs 25,000 for a person with disability.

The wage base is Basic only, which is the company's established rule (proven
against the issued June 2026 slips: KR016 and KR052). It is NOT changed here.
"""

from datetime import date

# --- Provident Fund --------------------------------------------------------
PF_RATE = 0.12
PF_WAGE_CEILING = 25000.0
PF_WAGE_CEILING_PREVIOUS = 15000.0
# S.O. 5109(E) — the ceiling revision takes effect on this date.
PF_CEILING_EFFECTIVE_FROM = date(2026, 9, 17)

# --- Employee State Insurance ---------------------------------------------
ESI_RATE = 0.0075
ESI_WAGE_CEILING = 21000.0
ESI_WAGE_CEILING_PWD = 25000.0


def _as_date(value):
    """Coerce to a date. ISO strings only — the site's date_format is
    dd-mm-yyyy, so a locale-formatted string would silently mean a different
    day. Callers pass `frappe.utils.getdate()` results."""
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            raise ValueError(
                "Expected an ISO date (YYYY-MM-DD) or a datetime.date, got {0!r}".format(value)
            )
    raise TypeError("Cannot read a date from {0!r}".format(value))


def pf_wage_ceiling(
    period_start=None,
    current=PF_WAGE_CEILING,
    previous=PF_WAGE_CEILING_PREVIOUS,
    effective_from=PF_CEILING_EFFECTIVE_FROM,
):
    """The PF wage ceiling in force for a pay period.

    `period_start` is the first day of the period being paid. `None` means
    "the current ceiling" — used for a live period with no explicit date.
    """
    current = float(current)
    previous = float(previous)
    if period_start is None:
        return current
    start = _as_date(period_start)
    return current if start >= effective_from else previous


def esi_wage_ceiling(is_person_with_disability=False, normal=ESI_WAGE_CEILING,
                     pwd=ESI_WAGE_CEILING_PWD):
    """The ESI coverage ceiling: Rs 25,000 for a person with disability."""
    return float(pwd) if is_person_with_disability else float(normal)


# ---------------------------------------------------------------------------
# Salary Component formula strings
# ---------------------------------------------------------------------------
# The HRMS formula sandbox (hrms/payroll/utils.py COMPONENT_EVAL_GLOBALS) exposes
# int, float, long, round, rounded, date, getdate, get_first_day, get_last_day,
# ceil, floor, min and max — and the evaluation context carries the Employee
# document, so a custom Employee field is readable by name.

def pf_condition() -> str:
    """PF applies to the employees the company has registered for PF."""
    return "pf_applicable"


def pf_formula(current=PF_WAGE_CEILING, previous=PF_WAGE_CEILING_PREVIOUS,
               effective_from=PF_CEILING_EFFECTIVE_FROM) -> str:
    """The Salary Component formula for the PF deduction.

    `floor(x + 0.5)` is Excel's ROUND() (half away from zero); Python's
    builtin round() is banker's rounding and would move a component that lands
    exactly on .5 by one rupee.

    The ceiling is chosen by the period's start date, so one formula serves
    every month and still reproduces the pre-revision slips.
    """
    eff = _as_date(effective_from)
    return (
        "floor((min((B + CA + MA + OA), "
        "{current} if getdate(start_date) >= date({y}, {m}, {d}) else {previous}"
        ") * {rate}) + 0.5)"
    ).format(
        current=_num(current),
        previous=_num(previous),
        y=eff.year, m=eff.month, d=eff.day,
        rate=_num(PF_RATE),
    )


def esi_condition(normal=ESI_WAGE_CEILING, pwd=ESI_WAGE_CEILING_PWD) -> str:
    """ESI applies to a registered employee whose FULL-CYCLE wage is within
    the ceiling.

    `kg_basic` is the employee's monthly Basic on the Employee record — the
    full-cycle wage, not the prorated one. The loss of pay in a month can
    therefore never pull a high earner into ESI, and a mid-month joiner is
    still judged on their monthly wage.
    """
    return "esi_applicable and kg_basic <= ({pwd} if is_person_with_disability else {normal})".format(
        pwd=_num(pwd), normal=_num(normal)
    )


def esi_formula() -> str:
    """0.75% of the PAID basic wage, rounded UP (the statutory rounding)."""
    return "ceil(B * {rate})".format(rate=_num(ESI_RATE))


def _num(value) -> str:
    """Render a number for a formula: 25000.0 -> '25000', 0.12 -> '0.12'."""
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return repr(number)

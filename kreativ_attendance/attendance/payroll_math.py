"""Pure payroll arithmetic — mirrors the approved KREATIV GRAVURES salary sheet.

Zero Frappe imports so it can be unit-tested and reconciled offline.

APPROVED FORMULAS (from SALARY_SHEET_JUNE-2026_NEW.xlsx, verified against the
issued June 2026 salary slips and wage register):

    pay_days      = PD + WO + PH
    <component>_payable = ROUND(actual / days_in_month * pay_days, 0)
    gross         = sum(payable components) + incentive

    pf_wage       = basic_p + con_p + med_p + other_p        (excludes HRA, incentive)
    pf_wage_capped= min(pf_wage, ceiling)   -- 15000 before 17 Sep 2026, 25000 after
    pf            = ROUND(pf_wage_capped * 12%, 0)

    esi coverage  = full-cycle monthly basic <= 21000 (25000 if person with disability)
    esi_wage      = basic_p                                   (basic only, PAID wage)
    esi           = CEIL(esi_wage * 0.75%)                     -- statutory: rounds UP

    pt            = 200 if gross >= 12000 else 0               (Gujarat slab)
    lwf           = 6 in the LWF months (June, December), else 0

    total_ded     = pf + esi + pt + it + advance + loan + lwf
    net           = gross - total_ded

TWO DELIBERATE DEVIATIONS from literal spreadsheet cells, both to match the
salary slips that were actually issued:

  1. pf_wage: row 9 (KR052) uses `=T9` (basic only); every other row and BOTH
     issued slips use `T+V+W+X`. Treated as a typing error.
       KR052 sheet -> PF 1680, net 17942
       KR052 slip  -> PF 1800, net 17822   <-- we match this
  2. esi rounding: the sheet uses ROUND(); the slips and ESI statute round UP.
       KR016 sheet -> ESI 73, net 8520
       KR016 slip  -> ESI 74, net 8519     <-- we match this

OVERTIME (approved rule, confirmed by worked example 20000/243 -> 250 hrs -> 20576):
    required_hours = wd * standard_hours
    hourly_rate    = rate_of_wages / required_hours      (rate_of_wages = column R)
    pd             = min(wd, total_hours / standard_hours)
    ot_hours       = max(0, total_hours - required_hours)
    ot_amount      = ROUND(ot_hours * hourly_rate, 0)

Because pd is capped at wd, ot_hours > 0 implies pd == wd: overtime and partial
attendance are mutually exclusive.
"""

import math

from kreativ_attendance.attendance.statutory import (
    ESI_RATE,
    ESI_WAGE_CEILING,
    ESI_WAGE_CEILING_PWD,
    PF_RATE,
    PF_WAGE_CEILING,
    PF_WAGE_CEILING_PREVIOUS,
    esi_wage_ceiling,
    pf_wage_ceiling,
)

# Re-exported so `from ...payroll_math import PF_WAGE_CEILING` keeps working.
__all__ = [
    "PF_WAGE_CEILING", "PF_WAGE_CEILING_PREVIOUS", "PF_RATE",
    "ESI_RATE", "ESI_WAGE_CEILING", "ESI_WAGE_CEILING_PWD",
    "PT_THRESHOLD", "PT_AMOUNT", "LWF_AMOUNT", "DEFAULT_LWF_MONTHS",
    "compute_salary", "compute_attendance", "compute_overtime_amount",
    "compute_pay_days", "prorate", "lwf_applies", "lwf_for_month",
]

PT_THRESHOLD = 12000.0
PT_AMOUNT = 200.0
LWF_AMOUNT = 6.0
DEFAULT_LWF_MONTHS = "6,12"


def lwf_applies(month, lwf_months=DEFAULT_LWF_MONTHS) -> bool:
    """True when the Labour Welfare Fund deduction applies in `month`.

    Gujarat's LWF is a half-yearly deduction (June and December). The
    `lwf_months` setting is a comma-separated list of month numbers, e.g.
    "6,12". An empty list disables the deduction entirely.

    Kept here, in the pure module, so the Salary Component formula, the
    preview and the tests all agree on WHEN the deduction happens.
    """
    wanted = set()
    for part in str(lwf_months or "").replace(" ", "").split(","):
        if part.isdigit():
            wanted.add(int(part))
    return int(month) in wanted


def lwf_for_month(month, lwf_months=DEFAULT_LWF_MONTHS, amount=LWF_AMOUNT) -> float:
    """The LWF deduction to apply in `month` — 0 outside the configured months."""
    if not lwf_applies(month, lwf_months):
        return 0.0
    return float(amount or 0)


def _round(value):
    """Excel ROUND(): half away from zero. Python's round() is banker's rounding
    (round-half-to-even), which gives 0.5 -> 0 instead of 1. Must not be used here."""
    return float(math.floor(float(value) + 0.5)) if value >= 0 else -float(math.floor(-float(value) + 0.5))


def prorate(actual, days_in_month, pay_days):
    """ROUND(actual / days_in_month * pay_days, 0)."""
    if not days_in_month:
        return 0.0
    return _round(float(actual or 0) / float(days_in_month) * float(pay_days))


def compute_pay_days(pd, wo, ph):
    return float(pd or 0) + float(wo or 0) + float(ph or 0)


def compute_attendance(total_hours, standard_hours, wd, ot_base_hours=None):
    """Convert monthly worked hours to present days + overtime hours.

    Returns {"pd": float, "ot_hours": float, "required_hours": float}.
    pd is rounded to the nearest 0.5 (the granularity used on the register).

    `ot_base_hours` is the pool the overtime is measured against. It defaults
    to `total_hours`. It is lower ONLY when part of the month was credited by
    policy (a festival day paid as a full assigned shift): the monthly
    baseline `wd * standard_hours` ALREADY assumes a full assigned shift on
    every working day, so the credited hours are already paid for by the
    baseline and must not be counted a second time as overtime. Without this
    the festival credit silently became overtime money for employees who were
    already at full attendance.
    """
    standard_hours = float(standard_hours or 0)
    wd = float(wd or 0)
    total_hours = float(total_hours or 0)
    if standard_hours <= 0:
        return {"pd": 0.0, "ot_hours": 0.0, "required_hours": 0.0}

    required_hours = wd * standard_hours
    raw_days = total_hours / standard_hours
    pd = min(wd, _round(raw_days * 2.0) / 2.0)
    ot_base = total_hours if ot_base_hours is None else float(ot_base_hours)
    ot_hours = max(0.0, ot_base - required_hours)
    return {"pd": pd, "ot_hours": round(ot_hours, 2), "required_hours": required_hours}


def compute_overtime_amount(ot_hours, rate_of_wages, wd, standard_hours):
    """ot_hours * (rate_of_wages / (wd * standard_hours)), rounded to rupees."""
    required_hours = float(wd or 0) * float(standard_hours or 0)
    if required_hours <= 0 or not ot_hours:
        return 0.0
    hourly_rate = float(rate_of_wages or 0) / required_hours
    return _round(float(ot_hours) * hourly_rate)


def compute_salary(
    basic=0, hra=0, con=0, med=0, other=0,
    pd=0, wo=0, ph=0, days_in_month=30,
    incentive=0, overtime=0,
    pf_applicable=False, esi_applicable=False,
    it=0, advance=0, loan=0, lwf=LWF_AMOUNT,
    pay_days=None,
    period_start=None,
    pf_ceiling=None,
    pf_ceiling_previous=None,
    esi_ceiling=None,
    esi_ceiling_pwd=None,
    is_person_with_disability=False,
):
    """Full salary computation. Returns a dict of every intermediate figure.

    `pay_days` overrides the PD + WO + PH calculation. The preview and the
    real Salary Slip must use the SAME number, and that number lives on the
    Monthly Attendance Summary row — so the preview passes the stored value
    rather than recomputing it and drifting.

    STATUTORY PARAMETERS
    --------------------
    period_start           first day of the period being paid. It selects the
                          PF wage ceiling in force (Rs 15,000 before the
                          S.O. 5109(E) revision, Rs 25,000 from the first
                          period starting on or after 17 Sep 2026). `None`
                          means the current ceiling.
    pf_ceiling             overrides the current PF wage ceiling.
    pf_ceiling_previous    overrides the pre-revision PF wage ceiling.
    esi_ceiling            ESI coverage ceiling (Rs 21,000).
    esi_ceiling_pwd        ESI coverage ceiling for a person with disability
                          (Rs 25,000).
    is_person_with_disability
                          which ESI ceiling applies.
    """
    if pay_days is None:
        pay_days = compute_pay_days(pd, wo, ph)
    else:
        pay_days = float(pay_days or 0)

    basic_p = prorate(basic, days_in_month, pay_days)
    hra_p = prorate(hra, days_in_month, pay_days)
    con_p = prorate(con, days_in_month, pay_days)
    med_p = prorate(med, days_in_month, pay_days)
    other_p = prorate(other, days_in_month, pay_days)

    incentive = float(incentive or 0)
    overtime = float(overtime or 0)
    gross = basic_p + hra_p + con_p + med_p + other_p + incentive + overtime

    # --- PF: basic + con + med + other (no HRA, no incentive, no OT), capped ---
    pf = 0.0
    pf_wage = 0.0
    pf_wage_capped = 0.0
    pf_cap = float(
        pf_wage_ceiling(
            period_start,
            PF_WAGE_CEILING if pf_ceiling is None else pf_ceiling,
            PF_WAGE_CEILING_PREVIOUS if pf_ceiling_previous is None else pf_ceiling_previous,
        )
    )
    if pf_applicable:
        pf_wage = basic_p + con_p + med_p + other_p
        pf_wage_capped = min(pf_wage, pf_cap)
        pf = _round(pf_wage_capped * PF_RATE)

    # --- ESI: coverage on the FULL-CYCLE wage, contribution on the PAID wage ---
    # A high earner must not be pulled into ESI by a month of low pay, so
    # coverage is judged on the unprorated monthly wage; the contribution
    # follows the wage actually paid.
    esi = 0.0
    esi_wage = 0.0
    esi_coverage_wage = float(basic or 0)
    esi_cap = esi_wage_ceiling(
        is_person_with_disability,
        esi_ceiling if esi_ceiling is not None else ESI_WAGE_CEILING,
        esi_ceiling_pwd if esi_ceiling_pwd is not None else ESI_WAGE_CEILING_PWD,
    )
    esi_covered = bool(
        esi_applicable and esi_coverage_wage > 0 and esi_coverage_wage <= esi_cap
    )
    if esi_covered:
        esi_wage = basic_p
        esi = float(math.ceil(esi_wage * ESI_RATE))

    pt = PT_AMOUNT if gross >= PT_THRESHOLD else 0.0
    lwf = float(lwf or 0)

    total_ded = pf + esi + pt + float(it or 0) + float(advance or 0) + float(loan or 0) + lwf

    return {
        "pay_days": pay_days,
        "basic_payable": basic_p, "hra_payable": hra_p, "con_payable": con_p,
        "med_payable": med_p, "other_payable": other_p,
        "incentive": incentive, "overtime": overtime,
        "gross": gross,
        "pf_wage": pf_wage, "pf_wage_capped": pf_wage_capped,
        "pf_ceiling": pf_cap, "pf": pf,
        "pf_applicable": bool(pf_applicable),
        "esi_wage": esi_wage, "esi": esi,
        "esi_coverage_wage": esi_coverage_wage, "esi_ceiling": esi_cap,
        "esi_covered": esi_covered,
        "esi_applicable": bool(esi_applicable),
        "pt": pt, "lwf": lwf,
        "it": float(it or 0), "advance": float(advance or 0), "loan": float(loan or 0),
        "total_deduction": total_ded,
        "net": gross - total_ded,
    }

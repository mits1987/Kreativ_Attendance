"""Salary Slip subclass: take payment days from the Monthly Attendance Summary.

WHY THIS EXISTS
---------------
Stock HRMS derives `payment_days` by counting Attendance records — one per day,
present or absent. The approved KREATIV GRAVURES rule derives present days from
*hours*:

    PD = min(WD, total_hours / standard_hours)

Those two disagree whenever daily hours are uneven, which with 9-12 hour
sessions is always. An employee who physically appeared on 15 days
totalling 96 hours has 15 Attendance records but a PD of 12 at an 8h standard.

Rather than fabricate absences on days the employee demonstrably worked, this
subclass overrides only the working-days calculation and leaves the whole of the
rest of HRMS payroll — components, formulas, statutory deductions, rounding,
Payroll Entry, journal postings — completely untouched.

Wire-up (hooks.py):
    override_doctype_class = {
        "Salary Slip": "kreativ_attendance.attendance.salary_slip_override.KGSalarySlip"
    }

Salary Structure earning formulas should then read:
    base * payment_days / total_working_days
which evaluates to  base * pay_days / days_in_month  — exactly column T..X of
the approved salary sheet.

SAFETY: if no Reviewed/Locked summary exists for the period, this class does
nothing at all and stock HRMS behaviour applies unchanged. A Draft summary is
deliberately ignored: draft figures have not been reviewed by HR and must never
reach a Salary Slip.

GUARDS
------
Four checks refuse to let a wrong payslip through:

  1. STALE SUMMARY — the summary is compared against a fresh aggregate of the
     shift table. A summary built before the last punches arrived would
     otherwise silently under-pay (in November 2026, 36 of 43 rows were
     stale, one of them showing 0 hours against 198 hours in the shift table).
  2. LEAVE WITHOUT PAY — stock HRMS computes leave_without_pay from Leave
     Applications and then the override throws that away, so an approved
     unpaid leave would be paid. Leave is handled through hours here, so an
     LWP day is refused rather than paid.
  3. OVERTIME NOT PICKED UP — HRMS only picks up a non-recurring Additional
     Salary whose payroll_date falls inside the Payroll Entry period. If the
     overtime row exists but sits outside the period, the overtime would be
     silently dropped from the payslip.
  4. STATUTORY MISMATCH — after HRMS calculates the PF and ESI rows, they are
     recomputed independently from the slip's own earnings using the same
     rule the pure engine uses. A stale formula on a submitted Salary
     Structure Assignment, a changed ceiling, or a hand-edited component
     shows up as a refusal instead of a wrong payslip.
"""
import math

import frappe

try:
    from hrms.payroll.doctype.salary_slip.salary_slip import SalarySlip
except ImportError:  # pragma: no cover - older layouts
    from erpnext.payroll.doctype.salary_slip.salary_slip import SalarySlip

# The wage components PF is charged on, by the abbreviation the Salary
# Structure uses (B + CA + MA + OA — no HRA, no overtime, no bonus).
PF_WAGE_ABBRS = ("B", "CA", "MA", "OA")
ESI_WAGE_ABBR = "B"
PF_COMPONENT = "PF"
ESI_COMPONENT = "ESI"

# A rupee of tolerance: HRMS stores the amounts as floats rounded to the
# component's precision, so an exact match is not guaranteed on a .5 boundary.
STATUTORY_TOLERANCE = 1.0


class KGSalarySlip(SalarySlip):
    def get_working_days_details(self, *args, **kwargs):
        # Let HRMS do its normal work first, so every attribute it sets exists.
        super().get_working_days_details(*args, **kwargs)

        summary = self._kg_get_summary()
        if not summary:
            return

        self._kg_guard_stale(summary)
        self._kg_guard_lwp(summary)

        self.total_working_days = float(summary.days_in_month or 0)
        self.payment_days = float(summary.pay_days or 0)
        self.absent_days = max(0.0, float(summary.wd or 0) - float(summary.pd or 0))
        self._kg_summary = summary

        self._kg_guard_overtime_pickup(summary)

    def calculate_net_pay(self, *args, **kwargs):
        """Recompute the statutory rows after HRMS has calculated them.

        HRMS evaluates the PF and ESI formulas inside its own sandbox. This
        recomputes both from the slip's own earnings using the same rule the
        pure engine uses, and refuses the slip when the two disagree. It is
        the last line of defence: a stale formula on a submitted Salary
        Structure Assignment, a changed ceiling, or a hand-edited component
        all show up here as a mismatch instead of as a wrong payslip.
        """
        super().calculate_net_pay(*args, **kwargs)
        self._kg_verify_statutory_rows()

    # ------------------------------------------------------------------
    # Statutory cross-check
    # ------------------------------------------------------------------

    def _kg_verify_statutory_rows(self):
        from kreativ_attendance.attendance import settings as kg_settings
        from kreativ_attendance.attendance import statutory
        from kreativ_attendance.attendance.payroll_math import _round

        earnings = {}
        for row in self.earnings or []:
            abbr = row.get("abbr")
            if abbr:
                earnings[abbr] = row

        employee = frappe.db.get_value(
            "Employee",
            self.employee,
            ["kg_basic", "pf_applicable", "esi_applicable", "is_person_with_disability"],
            as_dict=True,
        ) or {}

        # --- PF: capped wage x 12%, on the wages actually paid ---
        cap = statutory.pf_wage_ceiling(
            frappe.utils.getdate(self.start_date) if self.start_date else None,
            kg_settings.pf_wage_ceiling(),
            kg_settings.pf_wage_ceiling_previous(),
        )
        paid_pf_wage = sum(
            frappe.utils.flt((earnings.get(a) or {}).get("amount")) for a in PF_WAGE_ABBRS
        )
        expected_pf = (
            _round(min(paid_pf_wage, cap) * statutory.PF_RATE)
            if int(employee.get("pf_applicable") or 0)
            else 0.0
        )

        # --- ESI: coverage on the full-cycle wage, contribution on the paid wage ---
        coverage_wage = frappe.utils.flt(employee.get("kg_basic"))
        esi_cap = statutory.esi_wage_ceiling(
            bool(int(employee.get("is_person_with_disability") or 0)),
            kg_settings.esi_wage_ceiling(),
            kg_settings.esi_wage_ceiling_pwd(),
        )
        esi_covered = bool(
            int(employee.get("esi_applicable") or 0)
            and coverage_wage > 0
            and coverage_wage <= esi_cap
        )
        expected_esi = 0.0
        if esi_covered:
            paid_esi_wage = frappe.utils.flt((earnings.get(ESI_WAGE_ABBR) or {}).get("amount"))
            expected_esi = float(math.ceil(paid_esi_wage * statutory.ESI_RATE))

        actual_pf = self._kg_deduction_total(PF_COMPONENT)
        actual_esi = self._kg_deduction_total(ESI_COMPONENT)

        problems = []
        if abs(actual_pf - expected_pf) > STATUTORY_TOLERANCE:
            problems.append(
                "PF is {0:.2f} on this slip but the statutory rule gives {1:.2f} "
                "(PF wage {2:.2f}, ceiling {3:.2f}).".format(
                    actual_pf, expected_pf, paid_pf_wage, cap
                )
            )
        if abs(actual_esi - expected_esi) > STATUTORY_TOLERANCE:
            if not esi_covered and actual_esi:
                reason = "this employee is outside the ESI coverage ceiling of {0:.2f}".format(esi_cap)
            else:
                reason = "the ESI wage paid is {0:.2f}".format(
                    frappe.utils.flt((earnings.get(ESI_WAGE_ABBR) or {}).get("amount"))
                )
            problems.append(
                "ESI is {0:.2f} on this slip but the statutory rule gives {1:.2f} ({2}).".format(
                    actual_esi, expected_esi, reason
                )
            )

        if not problems:
            return

        frappe.throw(
            "The statutory deductions on this payslip do not match the "
            "statutory rule.\n\n"
            + "\n".join(problems)
            + "\n\nThe PF / ESI formula on the Salary Component, the Salary Structure "
              "or this employee's Salary Structure Assignment is out of date. "
              "Run the sync_pf_esi_rule patch (bench migrate), then create the "
              "slip again. The payslip was NOT created.",
            title="Statutory deduction mismatch",
        )

    def _kg_deduction_total(self, component: str) -> float:
        """The slip's own total for one statutory component.

        Rows that came from an Additional Salary are left out: they are a
        deliberate correction on top of the structure row, not the statutory
        calculation itself.
        """
        total = 0.0
        for row in self.deductions or []:
            if row.salary_component != component:
                continue
            if row.get("additional_salary"):
                continue
            total += frappe.utils.flt(row.get("amount"))
        return total

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------

    def _kg_guard_stale(self, summary):
        """Refuse a payslip built from a summary that no longer matches the shifts."""
        stale = _stale_hours(summary)
        if stale is not None:
            live_hours, stored_hours, what = stale
            frappe.throw(
                "The Monthly Attendance Summary for {0} / {1} is out of date: it "
                "records {2} {4} but the shift table now holds {3} {4}.\n\n"
                "Rebuild the month (Attendance Month Console -> Recalculate, then "
                "Build Pay Days) and review it again before running payroll. "
                "A payslip must not be built from stale attendance figures."
                .format(summary.employee, summary.period,
                        round(stored_hours, 2), round(live_hours, 2), what),
                title="Attendance summary is stale",
            )

        # The hours can be perfectly consistent while the MONEY is not: the
        # summary stores the wage and the standard hours it used, and the
        # slip takes its overtime from the stored amount.
        reason = _stale_pay_inputs(summary)
        if reason:
            frappe.throw(
                "The Monthly Attendance Summary for {0} / {1} was built with "
                "figures that no longer match the employee record: {2}.\n\n"
                "Rebuild the month (Attendance Month Console -> Build Pay Days) "
                "and review it again before running payroll. A payslip must not "
                "be built from a wage that has changed since the month was built."
                .format(summary.employee, summary.period, reason),
                title="Attendance summary is stale",
            )

        # The hours and the wage can both be perfectly consistent while the
        # CALENDAR is not: the summary stores the WD/WO/PH breakdown it was
        # built with, and those come from the employee's Holiday List. Edit
        # the list after the month was built and every Pay Days figure in the
        # summary describes a month that no longer exists.
        reason = _stale_calendar(summary)
        if reason:
            frappe.throw(
                "The Monthly Attendance Summary for {0} / {1} was built with a "
                "holiday calendar that no longer applies: {2}.\n\n"
                "Rebuild the month (Attendance Month Console -> Build Pay Days) "
                "and review it again before running payroll. A payslip must not "
                "be paid on a month that has since changed its working days."
                .format(summary.employee, summary.period, reason),
                title="Attendance summary is stale",
            )

    def _kg_guard_lwp(self, summary):
        """Refuse to pay an approved Leave Without Pay day.

        Leave in this system is expressed through hours: an employee who is
        absent has fewer hours, so fewer present days. Stock HRMS additionally
        subtracts Leave Without Pay from payment days — but this override
        replaces payment days wholesale, so that subtraction would be lost and
        the leave would be paid.
        """
        lwp = frappe.utils.flt(self.leave_without_pay or 0)
        if not lwp:
            return
        frappe.throw(
            "This employee has {0} day(s) of approved Leave Without Pay in "
            "{1}.\n\nIn this system absence is already counted through the "
            "attendance hours, so a paid leave day would be paid twice. "
            "Reduce the employee's Present Days on the Monthly Attendance "
            "Summary to account for the leave, then run payroll again."
            .format(lwp, summary.period),
            title="Leave Without Pay not handled",
        )

    def _kg_guard_overtime_pickup(self, summary):
        """Refuse a payslip whose overtime Additional Salary falls outside the period.

        HRMS picks up a non-recurring Additional Salary only when its
        `payroll_date` lies inside the payroll period. The overtime row is
        dated to the last day of the attendance month, so a Payroll Entry
        whose period ends earlier would silently pay no overtime at all.
        """
        ot_amount = frappe.utils.flt(summary.ot_amount or 0)
        if ot_amount <= 0:
            return

        employee = self.employee
        start = frappe.utils.getdate(self.start_date)
        end = frappe.utils.getdate(self.end_date)

        picked_up = frappe.db.exists(
            "Additional Salary",
            {
                "employee": employee,
                "salary_component": "Overtime",
                "docstatus": 1,
                "payroll_date": ["between", [start, end]],
            },
        )
        if picked_up:
            return

        frappe.throw(
            "The overtime of {0} for {1} has not been picked up by this payslip.\n\n"
            "The Overtime Additional Salary row is dated to the last day of the "
            "attendance month, and this payroll period ({2} to {3}) does not "
            "include that date. Use a payroll period that covers the whole "
            "attendance month, then create the salary slips again."
            .format(employee, summary.period, start, end),
            title="Overtime outside the payroll period",
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _kg_get_summary(self):
        """Reviewed or Locked summary matching this slip's period, else None."""
        if not self.employee or not self.start_date:
            return None
        start = frappe.utils.getdate(self.start_date)
        name = frappe.db.get_value(
            "KG Monthly Attendance Summary",
            {
                "employee": self.employee,
                "period_year": start.year,
                "period_month": start.month,
                "status": ["in", ["Reviewed", "Locked"]],
            },
            "name",
        )
        if not name:
            return None
        return frappe.get_doc("KG Monthly Attendance Summary", name)


def _summary_period(summary):
    """(year, month) for a summary row, or (0, 0) when it has no period.

    `frappe._dict` returns None for a missing key instead of raising, so a
    caller that forgot to load `period_year` used to make every staleness
    check quietly answer "not stale". That is how a guard stays broken for
    months without anybody noticing.
    """
    return (int(summary.get("period_year") or 0),
            int(summary.get("period_month") or 0))


def _stale_hours(summary):
    """Return (live, stored, what) when the summary is stale, else None.

    A summary is stale when the shift table no longer produces the same
    number of worked hours the summary recorded. The tolerance is half an
    hour, which absorbs rounding in the stored Float columns.

    The POLICY-CREDITED hours are checked too. The worked hours can be
    unchanged while the split between real work and credited work moves, and
    the split decides the overtime: the overtime baseline already assumes a
    full assigned shift on every working day, so a credit that moves into the
    overtime pool would be paid twice.

    `what` names the figure that moved, so the message says which one.
    """
    year, month = _summary_period(summary)
    if not year or not month:
        return None

    from datetime import date

    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

    live = frappe.db.sql(
        """SELECT COALESCE(SUM(worked_seconds), 0),
                  COALESCE(SUM(credited_seconds), 0)
           FROM `tabKG Employee Attendance Shift`
           WHERE employee = %s AND shift_date >= %s AND shift_date < %s
             AND status IN ('Paired', 'Manual')""",
        (summary.employee, start, end),
    )
    live_hours = float(live[0][0] or 0) / 3600.0
    stored_hours = float(summary.get("total_hours") or 0)

    if abs(live_hours - stored_hours) > 0.51:
        return live_hours, stored_hours, "worked hours"

    live_credited = float(live[0][1] or 0) / 3600.0
    stored_credited = float(summary.get("credited_hours") or 0)
    if abs(live_credited - stored_credited) > 0.01:
        return live_credited, stored_credited, "policy-credited hours"

    return None


def _stale_pay_inputs(summary, std_map=None, std_default=None):
    """Return a reason string when the summary's PAY INPUTS are out of date.

    The Monthly Attendance Summary stores three figures that are DERIVED from
    the Employee record at build time:

        rate_of_wages   the employee's wage - the divisor of the overtime rate
        standard_hours  Employee.working_hours - the overtime threshold
        ot_amount       ot_hours * (rate_of_wages / (wd * standard_hours))

    If the Employee's wage or working_hours is edited AFTER the summary was
    built, those stored figures no longer describe the employee. The slip
    takes its overtime from the STORED ot_amount, so the slip is built on the
    old wage and the employee is underpaid (or overpaid) without anybody
    noticing. The hours-only staleness check could not see this: the shift
    table was perfectly consistent, the money was not.

    Real case (November 2026, found 2026-12-10): three employees entered their
    wage and working_hours at 09:57 on 10 Dec; the November summary had been
    built at 16:15 on 9 Dec. Their stored ot_amount was Rs 0 and their
    standard_hours was 8 instead of 12. Rs 19,675 of overtime, gone.

    Returns None when the summary is current, otherwise a short reason.
    """
    year, month = _summary_period(summary)
    if not year or not month:
        return None

    from datetime import date

    from kreativ_attendance.attendance.payroll_math import compute_overtime_amount
    from kreativ_attendance.attendance.summary import (
        get_rate_of_wages,
        get_standard_hours_map,
    )

    if std_map is None:
        std_map, std_default = get_standard_hours_map()

    period_start = date(year, month, 1)
    period_end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    on_date = frappe.utils.add_days(period_end, -1)

    live_std, live_source = std_map.get(
        summary.employee, (std_default, "Settings default")
    )
    stored_std = float(summary.get("standard_hours") or 0)
    if abs(stored_std - float(live_std)) > 0.001:
        return ("standard hours changed from {0:g} to {1:g} ({2})".format(
            stored_std, float(live_std), live_source))

    live_rate = float(get_rate_of_wages(summary.employee, on_date) or 0)
    stored_rate = float(summary.get("rate_of_wages") or 0)
    if abs(stored_rate - live_rate) > 0.01:
        return "rate of wages changed from Rs {0:,.0f} to Rs {1:,.0f}".format(
            stored_rate, live_rate)

    live_ot = compute_overtime_amount(
        float(summary.get("ot_hours") or 0), live_rate,
        float(summary.get("wd") or 0), float(live_std),
    )
    stored_ot = float(summary.get("ot_amount") or 0)
    if abs(live_ot - stored_ot) > 1:
        return "overtime amount is Rs {0:,.0f} but should be Rs {1:,.0f}".format(
            stored_ot, live_ot)

    return None


def _stale_calendar(summary):
    """Return a reason string when the summary's CALENDAR is out of date.

    The Monthly Attendance Summary stores the WD/WO/PH breakdown it was built
    with. Those numbers come from the employee's Holiday List, so editing the
    list after the summary was built leaves every Pay Days figure in the
    summary describing a month that no longer exists.

    Real case (November 2026, found 2026-12-11): 'Guru Nanak Jayanti' was
    removed from 'KG 2026 Friday' after the November summaries were built.
    November went from 6 public holidays to 5 and WD from 20 to 21, and 34
    employees' Pay Days dropped by a day each (about Rs 38,500 of gross).
    The hours check could not see it - the shift table did not change - and
    the pay-input check could not see it either - the wage did not change.
    Only the calendar changed.

    Returns None when the summary is current, otherwise a short reason.
    """
    year, month = _summary_period(summary)
    if not year or not month:
        return None

    from kreativ_attendance.attendance.calendar_util import calendar_for_employee

    try:
        cal = calendar_for_employee(summary.employee, year, month, use_cache=False)
    except Exception:
        frappe.log_error(
            title="KG Attendance: could not check a summary row against the "
                  "holiday calendar",
            message=frappe.get_traceback(),
        )
        return "the holiday calendar could not be checked"

    stored_list = summary.get("holiday_list")
    live_list = cal.get("holiday_list")
    if stored_list != live_list:
        return "holiday list changed from {0!r} to {1!r}".format(
            stored_list, live_list)

    # Report EVERY difference, not just the first one: a holiday that was
    # removed changes PH and WD together, and the reader needs to see both.
    diffs = []
    for field in ("ph", "wo", "wd"):
        stored = float(summary.get(field) or 0)
        live = float(cal.get(field) or 0)
        if abs(stored - live) > 0.001:
            diffs.append("{0} {1:g} -> {2:g}".format(field.upper(), stored, live))
    if diffs:
        return "the holiday calendar changed ({0})".format(", ".join(diffs))
    return None


def _stale_calendar_map(summaries):
    """{employee: reason} for every summary whose holiday calendar moved.

    A row that CANNOT be checked is reported as a problem rather than
    skipped - a guard that quietly passes the rows it failed to look at is
    not a guard.
    """
    out = {}
    for s in summaries:
        year, month = _summary_period(s)
        if not year or not month:
            out[s.employee] = "the summary row has no period, so it cannot be checked"
            continue
        try:
            reason = _stale_calendar(s)
        except Exception:
            frappe.log_error(
                title="KG Attendance: could not check a summary row against the "
                      "holiday calendar",
                message=frappe.get_traceback(),
            )
            out[s.employee] = "the summary row could not be checked against the holiday list"
            continue
        if reason:
            out[s.employee] = reason
    return out


def _stale_pay_input_map(summaries):
    """{employee: reason} for every summary whose pay inputs are out of date.

    The standard-hours map is loaded once for the whole batch, not once per
    employee - the readiness check runs on every screen refresh.

    A row that CANNOT be checked is reported as a problem rather than
    skipped. A guard that quietly passes the rows it failed to look at is
    not a guard.
    """
    from kreativ_attendance.attendance.summary import get_standard_hours_map

    std_map, std_default = get_standard_hours_map()
    out = {}
    for s in summaries:
        year, month = _summary_period(s)
        if not year or not month:
            out[s.employee] = "the summary row has no period, so it cannot be checked"
            continue
        try:
            reason = _stale_pay_inputs(s, std_map, std_default)
        except Exception:
            frappe.log_error(
                title="KG Attendance: could not check a summary row for stale pay inputs",
                message=frappe.get_traceback(),
            )
            out[s.employee] = "the summary row could not be checked against the employee record"
            continue
        if reason:
            out[s.employee] = reason
    return out

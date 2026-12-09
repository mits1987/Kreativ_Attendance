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
Three checks refuse to let a wrong payslip through:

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
"""
import frappe

try:
    from hrms.payroll.doctype.salary_slip.salary_slip import SalarySlip
except ImportError:  # pragma: no cover - older layouts
    from erpnext.payroll.doctype.salary_slip.salary_slip import SalarySlip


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

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------

    def _kg_guard_stale(self, summary):
        """Refuse a payslip built from a summary that no longer matches the shifts."""
        stale = _stale_hours(summary)
        if stale is None:
            return
        live_hours, stored_hours = stale
        frappe.throw(
            "The Monthly Attendance Summary for {0} / {1} is out of date: it "
            "records {2} hours but the shift table now holds {3} hours.\n\n"
            "Rebuild the month (Attendance Month Console -> Recalculate, then "
            "Build Pay Days) and review it again before running payroll. "
            "A payslip must not be built from stale attendance figures."
            .format(summary.employee, summary.period,
                    round(stored_hours, 2), round(live_hours, 2)),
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


def _stale_hours(summary):
    """Return (live_hours, stored_hours) when the summary is stale, else None.

    A summary is stale when the shift table no longer produces the same
    number of worked hours the summary recorded. The tolerance is half an
    hour, which absorbs rounding in the stored Float columns.
    """
    year = int(summary.period_year or 0)
    month = int(summary.period_month or 0)
    if not year or not month:
        return None

    from datetime import date

    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

    live = frappe.db.sql(
        """SELECT COALESCE(SUM(worked_seconds), 0) FROM `tabKG Employee Attendance Shift`
           WHERE employee = %s AND shift_date >= %s AND shift_date < %s
             AND status IN ('Paired', 'Manual')""",
        (summary.employee, start, end),
    )
    live_hours = float(live[0][0] or 0) / 3600.0
    stored_hours = float(summary.total_hours or 0)

    if abs(live_hours - stored_hours) > 0.51:
        return live_hours, stored_hours
    return None

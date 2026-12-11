# Copyright (c) 2026, kreativ-gravures
# License: MIT
"""Controller for KG Monthly Attendance Summary.

This is the payroll handoff artifact: one row per employee per month carrying
the three numbers payroll needs (PD, WO, PH) plus the overtime figure.

HR may override wd / wo / ph / standard_hours / total_hours / pd by hand; the
derived fields (required_hours, effective_wo, pay_days, ot_hours, ot_amount)
are always recomputed from whatever is in the editable fields, so a manual
correction can never leave the row internally inconsistent.

Two rules are enforced here rather than only in the builder, because every
save goes through validate():

  * Pay Days honours the absent-deduction rule. WO is reduced by one paid
    weekly off for every `absent_days_per_deduction` absent days. The rule
    used to be computed by summary.build_month() and then silently thrown
    away by this controller, which rebuilt pay_days from the raw WO — a
    setting that did nothing.
  * PD and overtime both come from the RAW worked hours, and PD is capped at
    WD. Capping each shift at the standard day length would throw away 2-4
    hours of real attendance on every routine 9-12 hour day.
  * Overtime is measured against the hours actually worked. The credited
    hours (a festival day paid as a full assigned shift) are policy, not
    work: the overtime baseline already assumes a full assigned shift on
    every working day, so counting the credit again would pay for the same
    hours twice.
"""
import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime


class KGMonthlyAttendanceSummary(Document):
    def validate(self):
        self._set_period()
        self._guard_locked()
        self._guard_pd_after_lock()
        self._recompute()
        self._stamp_review()

    def _set_period(self):
        if self.period_month:
            self.period = f"{int(self.period_year)}-{int(self.period_month):02d}"

    def _guard_locked(self):
        """A Locked row is payroll-final and may only change its notes."""
        if self.is_new() or self.status == "Locked":
            return
        previous = self.get_doc_before_save()
        if previous and previous.status == "Locked":
            frappe.throw(
                "This summary is Locked because payroll has been finalised for "
                f"{self.period}. Set the status back to Reviewed only with a note "
                "explaining why."
            )

    def _guard_pd_after_lock(self):
        """PD may not change once payroll has locked this employee-month.

        A Salary Slip locks the employee's SHIFTS, but a Draft summary row
        stayed editable, so PD could be changed after the slip was issued.
        The slip and the summary would then disagree, and the next rebuild
        would silently move the pay. There is no way to undo a submitted
        payslip, so the edit is refused here instead.
        """
        if self.is_new() or not self.employee:
            return
        previous = self.get_doc_before_save()
        if not previous:
            return
        if frappe.utils.cint(previous.pd) == frappe.utils.cint(self.pd):
            return

        locked = frappe.db.exists(
            "KG Employee Shift Lock",
            {
                "employee": self.employee,
                "period_year": int(self.period_year or 0),
                "period_month": int(self.period_month or 0),
                "unlocked_at": ["is", "not set"],
            },
        )
        if locked:
            frappe.throw(
                f"Present Days cannot be changed for {self.employee} in "
                f"{self.period}: payroll has already been finalised for this "
                "employee-month (a KG Employee Shift Lock is active). Unlock "
                "the period first if the correction is genuinely needed."
            )

    def _recompute(self):
        from kreativ_attendance.attendance.payroll_math import (
            compute_attendance,
            compute_overtime_amount,
            compute_pay_days,
        )

        wd = float(self.wd or 0)
        std = float(self.standard_hours or 0)
        total = float(self.total_hours or 0)
        credited = float(self.credited_hours or 0)

        # PD and overtime both come from the RAW worked hours.
        #
        # An earlier version measured PD on hours capped at the standard day
        # length, on the theory that a merged 24h session is one day of
        # presence rather than three. That is wrong for this workforce: the
        # shifts are routinely 9, 10, 11 and 12 hours against an 8 or 9 hour
        # standard, so capping each shift threw away 2-4 hours of real
        # attendance EVERY day. It cost one employee 5.5 present days a month.
        #
        # PD is also capped at WD, which keeps the rule self-consistent: if
        # PD reached WD the month was fully attended, so the only thing left
        # to pay for is the overtime. PD below WD means days were missed, and
        # a missed day is never also an overtime day.
        #
        # OVERTIME is measured against the hours actually worked. The
        # credited hours (a festival day paid as a full assigned shift) are
        # POLICY, not work: the baseline `wd * standard_hours` already
        # assumes a full assigned shift on every working day, so the credit
        # brings the employee UP TO that baseline. Counting it again as
        # overtime would pay for the same hours twice - it gave 12 employees
        # Rs 6,253 of pure overtime out of thin air the first time the
        # festival rule ran.
        derived = compute_attendance(
            total_hours=total, standard_hours=std, wd=wd,
            ot_base_hours=total - credited,
        )
        self.required_hours = derived["required_hours"]

        # PD is editable: only recompute it when HR has not overridden it.
        if self.flags.recompute_pd or self.pd in (None, ""):
            self.pd = derived["pd"]

        self.ot_hours = derived["ot_hours"]

        # Pay Days honours the absent-deduction rule: WO is reduced by one
        # paid weekly off for every `absent_days_per_deduction` absent days.
        # `effective_wo` is written by summary.build_month(); recompute it
        # here too so a hand-edited WD/WO still produces a coherent row.
        self.effective_wo = self._effective_wo(wd)
        self.pay_days = compute_pay_days(self.pd, self.effective_wo, self.ph)
        self.ot_amount = compute_overtime_amount(
            self.ot_hours, self.rate_of_wages, wd, std
        )

        if self.pay_days > float(self.days_in_month or 0) > 0:
            frappe.msgprint(
                f"Pay Days ({self.pay_days}) exceeds Days in Month "
                f"({self.days_in_month}). Check WD / WO / PH.",
                indicator="orange", alert=True,
            )

    def _effective_wo(self, wd: float) -> float:
        """WO after the absent-deduction rule.

        For every N absent days (N = KG Attendance Settings
        `absent_days_per_deduction`), one PAID weekly off is removed from the
        pay days, capped at the number of weekly offs available.
        """
        wo = float(self.wo or 0)
        from kreativ_attendance.attendance import settings as kg_settings

        if not kg_settings.absent_deduction_enabled():
            return wo
        ratio = kg_settings.absent_deduction_ratio()
        if not ratio or ratio <= 0:
            return wo
        absent_days = max(0.0, float(wd or 0) - float(self.pd or 0))
        deduction = min(absent_days // ratio, wo)
        return wo - deduction

    def _stamp_review(self):
        if self.status in ("Reviewed", "Locked") and not self.reviewed_at:
            self.reviewed_at = now_datetime()
            self.reviewed_by = frappe.session.user

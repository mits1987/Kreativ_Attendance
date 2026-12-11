"""Tests for the full-day credit (a festival day is paid as a full shift)."""
import unittest

from kreativ_attendance.attendance.full_pay import (
    credit_note,
    credit_shift,
    is_policy_device,
    POLICY_DEVICE_ID,
)
from kreativ_attendance.attendance.payroll_math import compute_attendance


class TestCreditShift(unittest.TestCase):
    def test_a_normal_day_is_not_credited(self):
        worked, natural, overtime, credited = credit_shift(
            8 * 3600, 9 * 3600, full_pay=False)
        self.assertEqual(worked, 8 * 3600)
        self.assertEqual(natural, 8 * 3600)
        self.assertEqual(overtime, 0)
        self.assertFalse(credited)

    def test_a_short_shift_on_a_full_pay_day_is_credited_to_the_assigned_length(self):
        worked, natural, overtime, credited = credit_shift(
            6 * 3600, 9 * 3600, full_pay=True)
        self.assertEqual(worked, 9 * 3600)
        self.assertEqual(natural, 6 * 3600)
        self.assertEqual(overtime, 0)
        self.assertTrue(credited)

    def test_a_missing_punch_credited_to_the_assigned_length(self):
        # Zero hours - the punch was missing altogether.
        worked, natural, overtime, credited = credit_shift(
            0, 12 * 3600, full_pay=True)
        self.assertEqual(worked, 12 * 3600)
        self.assertEqual(natural, 0)
        self.assertEqual(overtime, 0)
        self.assertTrue(credited)

    def test_the_credit_is_a_floor_never_a_cap(self):
        # A genuine long night shift keeps its real hours.
        worked, natural, overtime, credited = credit_shift(
            23 * 3600, 9 * 3600, full_pay=True)
        self.assertEqual(worked, 23 * 3600)
        self.assertEqual(natural, 23 * 3600)
        self.assertEqual(overtime, 14 * 3600)
        self.assertFalse(credited)

    def test_a_shift_exactly_at_the_assigned_length_is_untouched(self):
        worked, natural, overtime, credited = credit_shift(
            9 * 3600, 9 * 3600, full_pay=True)
        self.assertEqual(worked, 9 * 3600)
        self.assertEqual(natural, 9 * 3600)
        self.assertEqual(overtime, 0)
        self.assertFalse(credited)

    def test_a_credit_never_creates_overtime(self):
        # Crediting to exactly the assigned length leaves no room for OT.
        worked, natural, overtime, credited = credit_shift(
            7 * 3600, 12 * 3600, full_pay=True)
        self.assertEqual(worked, 12 * 3600)
        self.assertEqual(natural, 7 * 3600)
        self.assertEqual(overtime, 0)
        self.assertTrue(credited)

    def test_without_a_standard_length_nothing_is_credited(self):
        worked, natural, overtime, credited = credit_shift(
            6 * 3600, 0, full_pay=True)
        self.assertEqual(worked, 6 * 3600)
        self.assertEqual(natural, 6 * 3600)
        self.assertEqual(overtime, 6 * 3600)
        self.assertFalse(credited)

    def test_the_note_names_the_assigned_and_the_actual_hours(self):
        note = credit_note(6 * 3600, 9 * 3600)
        self.assertIn("9h", note)
        self.assertIn("6.00h", note)


class TestPolicyPunch(unittest.TestCase):
    """A punch created by policy is not device truth - it records no work."""

    def test_a_policy_pair_is_entirely_credit(self):
        worked, natural, overtime, credited = credit_shift(
            9 * 3600, 9 * 3600, full_pay=True, policy_punch=True)
        self.assertEqual(worked, 9 * 3600)
        self.assertEqual(natural, 0)
        self.assertEqual(overtime, 0)
        self.assertTrue(credited)

    def test_a_policy_pair_creates_no_overtime_even_beyond_the_assigned_length(self):
        worked, natural, overtime, credited = credit_shift(
            12 * 3600, 9 * 3600, full_pay=False, policy_punch=True)
        self.assertEqual(worked, 9 * 3600)
        self.assertEqual(natural, 0)
        self.assertEqual(overtime, 0)
        self.assertTrue(credited)

    def test_the_policy_device_is_recognised(self):
        self.assertTrue(is_policy_device(POLICY_DEVICE_ID))
        self.assertTrue(is_policy_device("  " + POLICY_DEVICE_ID + "  "))
        self.assertFalse(is_policy_device("Kreativ Gravures (ZKTeco-32346)"))
        self.assertFalse(is_policy_device("WhatsApp"))
        self.assertFalse(is_policy_device(None))
        self.assertFalse(is_policy_device(""))


class TestOvertimeExcludesPolicyHours(unittest.TestCase):
    """The monthly overtime baseline already assumes a full assigned shift on
    every working day. Credited festival hours bring the employee UP TO that
    baseline, so they must never be paid a second time as overtime."""

    def test_the_credit_does_not_create_overtime_for_a_full_attendance_employee(self):
        # 21 working days x 9h = 189h required. The employee worked 191.92h,
        # so 2.92h of REAL overtime. The festival credit adds 13.83h - those
        # hours are inside the baseline and must not become overtime.
        total = 205.75
        credited = 13.83
        res = compute_attendance(total, 9, 21, ot_base_hours=total - credited)
        self.assertEqual(res["ot_hours"], 2.92)
        self.assertEqual(res["pd"], 21)

    def test_the_credit_still_raises_the_pay_days_of_a_short_attendance_employee(self):
        # 120h worked, 18h of it credited on the two festival days.
        total = 120.0
        credited = 18.0
        res = compute_attendance(total, 9, 21, ot_base_hours=total - credited)
        # 120/9 = 13.33 present days, rounded to the nearest half.
        self.assertEqual(res["pd"], 13.5)
        self.assertEqual(res["ot_hours"], 0)

    def test_without_the_policy_hours_nothing_changes(self):
        # A normal month: the OT pool is the total.
        res = compute_attendance(205.75, 9, 21)
        self.assertEqual(res["ot_hours"], 16.75)

    def test_the_invariant_holds_ot_implies_full_attendance(self):
        # ot_hours > 0 still implies pd == wd, even with credited hours.
        res = compute_attendance(210.0, 9, 21, ot_base_hours=195.0)
        self.assertGreater(res["ot_hours"], 0)
        self.assertEqual(res["pd"], 21)

    def test_a_month_without_policy_hours_is_unchanged(self):
        res = compute_attendance(200.0, 9, 21, ot_base_hours=200.0)
        self.assertEqual(res["ot_hours"], 11.0)


class TestFullPayDatesParsing(unittest.TestCase):
    """The setting is a comma-separated list of ISO dates."""

    def _parse(self, raw):
        out = set()
        for part in str(raw or "").replace(";", ",").replace("\n", ",").split(","):
            part = part.strip()
            if part:
                out.add(part)
        return out

    def test_two_dates(self):
        self.assertEqual(
            self._parse("2026-11-07, 2026-11-14"),
            {"2026-11-07", "2026-11-14"},
        )

    def test_an_empty_setting_means_no_full_pay_dates(self):
        self.assertEqual(self._parse(""), set())
        self.assertEqual(self._parse(None), set())

    def test_spaces_and_newlines_are_tolerated(self):
        self.assertEqual(
            self._parse("2026-11-07,\n 2026-11-14 ;2026-12-25"),
            {"2026-11-07", "2026-11-14", "2026-12-25"},
        )

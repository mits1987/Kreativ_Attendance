"""Tests for the summary staleness guards.

The guards exist because a Monthly Attendance Summary stores figures that
are DERIVED from the Employee record at build time: the rate of wages, the
standard hours and the overtime amount derived from them. Edit the
Employee afterwards and the stored money no longer describes the employee.

The subtle part, and the reason these tests exist: `frappe._dict` returns
None for a missing key instead of raising. A guard that reads a field the
caller did not load therefore answers "not stale" for EVERY row - silently.
The guard looks perfect and checks nothing.

Every test uses a synthetic employee so that the LIVE employee record is
the settings default, and each test moves exactly ONE stored figure. If
two checks could fire at once the test would only prove that the first
one fires.
"""
import unittest

import frappe

from kreativ_attendance.attendance.payroll_math import compute_overtime_amount
from kreativ_attendance.attendance.salary_slip_override import (
    _stale_pay_input_map,
    _stale_pay_inputs,
    _summary_period,
)
from kreativ_attendance.attendance.summary import get_standard_hours_map

# An employee id that does not exist. The live record therefore contributes
# nothing: the standard hours fall back to the settings default and the
# rate of wages is 0.
NOBODY = "HR-EMP-NOT-A-REAL-EMPLOYEE"


def live_defaults():
    """(standard_hours, rate_of_wages) for the synthetic employee."""
    std_map, std_default = get_standard_hours_map()
    std, _source = std_map.get(NOBODY, (std_default, "Settings default"))
    return float(std), 0.0


def current_summary(**kwargs):
    """A summary row that MATCHES the live employee record exactly."""
    std, rate = live_defaults()
    base = {
        "employee": NOBODY,
        "period_year": 2026,
        "period_month": 11,
        "standard_hours": std,
        "rate_of_wages": rate,
        "ot_hours": 10.0,
        "ot_amount": 0.0,
        "wd": 20.0,
    }
    base.update(kwargs)
    return frappe._dict(base)


class TestSummaryPeriod(unittest.TestCase):
    def test_reads_the_period(self):
        assert _summary_period(current_summary()) == (2026, 11)

    def test_missing_period_is_zero_not_an_exception(self):
        """`frappe._dict` answers None for a missing key, not AttributeError."""
        s = frappe._dict({"employee": NOBODY})
        assert _summary_period(s) == (0, 0)

    def test_a_row_without_a_period_cannot_be_checked(self):
        s = frappe._dict({"employee": NOBODY, "standard_hours": 8.0,
                          "rate_of_wages": 15000.0, "ot_hours": 10.0,
                          "ot_amount": 937.0, "wd": 20.0})
        assert _stale_pay_inputs(s) is None


class TestStalePayInputs(unittest.TestCase):
    """The checks compare the summary against the LIVE Employee record."""

    def test_a_current_row_is_not_stale(self):
        assert _stale_pay_inputs(current_summary()) is None

    def test_standard_hours_change_is_caught(self):
        """The real November case: working_hours 8 -> 12 after the build."""
        std, _rate = live_defaults()
        s = current_summary(standard_hours=8.0)
        reason = _stale_pay_inputs(s)
        assert reason is not None
        assert "standard hours changed from 8 to {0:g}".format(std) in reason

    def test_rate_of_wages_change_is_caught(self):
        """The other real case: the wage was entered after the month was built."""
        s = current_summary(rate_of_wages=15000.0)
        reason = _stale_pay_inputs(s)
        assert reason is not None
        assert "rate of wages changed from Rs 15,000 to Rs 0" in reason

    def test_ot_amount_that_does_not_match_is_caught(self):
        """The wage and the hours are right but the stored money is not."""
        s = current_summary(ot_amount=937.0)
        reason = _stale_pay_inputs(s)
        assert reason is not None
        assert "overtime amount" in reason

    def test_ot_amount_that_matches_is_not_stale(self):
        """The stored overtime must equal the recomputed overtime."""
        std, rate = live_defaults()
        ot_hours, wd = 10.0, 20.0
        amount = compute_overtime_amount(ot_hours, rate, wd, std)
        s = current_summary(ot_hours=ot_hours, wd=wd, ot_amount=amount)
        assert _stale_pay_inputs(s) is None


class TestStalePayInputMap(unittest.TestCase):
    """The map is what readiness() reports - a row it cannot check is a
    problem, not something to skip quietly."""

    def test_a_row_without_a_period_is_reported_not_skipped(self):
        s = frappe._dict({"employee": NOBODY})
        out = _stale_pay_input_map([s])
        assert NOBODY in out
        assert "no period" in out[NOBODY]

    def test_a_current_row_is_not_listed(self):
        out = _stale_pay_input_map([current_summary()])
        assert NOBODY not in out

    def test_a_stale_row_is_listed_with_its_reason(self):
        s = current_summary(rate_of_wages=15000.0)
        out = _stale_pay_input_map([s])
        assert NOBODY in out
        assert "rate of wages changed" in out[NOBODY]

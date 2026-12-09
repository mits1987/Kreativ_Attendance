"""Tests for the calendar: WD / WO / PH, and the tenure trim.

The tenure trim is the rule that stops a mid-month joiner being charged a
full month of absences. It is pure arithmetic over the employee's joining and
relieving dates, so it can be tested without a database.
"""
import unittest
from datetime import date
from unittest.mock import patch


class TestCalendar(unittest.TestCase):

    def test_calendar_for_list_counts_wo_and_ph(self):
        import frappe
        from kreativ_attendance.attendance.calendar_util import calendar_for_list

        rows = [
            {"holiday_date": date(2026, 11, 6), "weekly_off": 1},
            {"holiday_date": date(2026, 11, 8), "weekly_off": 0},
            {"holiday_date": date(2026, 11, 13), "weekly_off": 1},
            {"holiday_date": date(2026, 11, 24), "weekly_off": 0},
        ]
        with patch.object(frappe, "get_all", return_value=rows):
            cal = calendar_for_list("KG 2026 Friday", 2026, 11)
        assert cal["days_in_month"] == 30
        assert cal["wo"] == 2.0
        assert cal["ph"] == 2.0
        assert cal["wd"] == 26.0

    def test_tenure_trim_ignores_days_before_joining(self):
        """An employee who joined on the 21st of a 30-day month cannot be absent
        on the 1st to the 20th."""
        from kreativ_attendance.attendance.calendar_util import trim_to_tenure

        import frappe
        base = {"days_in_month": 30, "wd": 20.0, "wo": 4.0, "ph": 6.0,
                "holiday_list": "KG 2026 Friday"}
        emp = frappe._dict({"date_of_joining": date(2026, 11, 21), "relieving_date": None})
        # Tenure 21-30 Nov: 1 weekly off (Fri 27), 1 public holiday (24th).
        holidays = [{"holiday_date": date(2026, 11, 24), "weekly_off": 0},
                    {"holiday_date": date(2026, 11, 27), "weekly_off": 1}]

        with patch.object(frappe.db, "get_value", return_value=emp):
            with patch.object(frappe, "get_all", return_value=holidays):
                out = trim_to_tenure(base, "HR-EMP-131", 2026, 11)

        assert out["wd"] == 8.0
        assert out["wo"] == 1.0
        assert out["ph"] == 1.0
        # The proration divisor stays the calendar month, never the tenure.
        assert out["days_in_month"] == 30
        assert out["outside_tenure"] is False

    def test_tenure_trim_for_an_employee_outside_the_month(self):
        from kreativ_attendance.attendance.calendar_util import trim_to_tenure

        import frappe
        base = {"days_in_month": 30, "wd": 20.0, "wo": 4.0, "ph": 6.0,
                "holiday_list": "KG 2026 Friday"}
        emp = frappe._dict({"date_of_joining": date(2026, 12, 1), "relieving_date": None})

        with patch.object(frappe.db, "get_value", return_value=emp):
            with patch.object(frappe, "get_all", return_value=[]):
                out = trim_to_tenure(base, "HR-EMP-NEW", 2026, 11)

        assert out["wd"] == 0.0
        assert out["wo"] == 0.0
        assert out["ph"] == 0.0
        assert out["outside_tenure"] is True

    def test_tenure_trim_for_a_relieved_employee(self):
        """Days after the relieving date are not working days either."""
        from kreativ_attendance.attendance.calendar_util import trim_to_tenure

        import frappe
        base = {"days_in_month": 30, "wd": 20.0, "wo": 4.0, "ph": 6.0,
                "holiday_list": "KG 2026 Friday"}
        emp = frappe._dict({"date_of_joining": date(2020, 1, 1), "relieving_date": date(2026, 11, 15)})
        holidays = [{"holiday_date": date(2026, 11, 6), "weekly_off": 1},
                    {"holiday_date": date(2026, 11, 8), "weekly_off": 0},
                    {"holiday_date": date(2026, 11, 13), "weekly_off": 1}]

        with patch.object(frappe.db, "get_value", return_value=emp):
            with patch.object(frappe, "get_all", return_value=holidays):
                out = trim_to_tenure(base, "HR-EMP-LEFT", 2026, 11)

        # 1-15 Nov = 15 days, of which 2 weekly offs and 1 public holiday.
        assert out["wd"] == 12.0
        assert out["wo"] == 2.0
        assert out["ph"] == 1.0
        assert out["days_in_month"] == 30
        # The relieving date itself is the last day employed.
        assert out["tenure_end"] == date(2026, 11, 15)

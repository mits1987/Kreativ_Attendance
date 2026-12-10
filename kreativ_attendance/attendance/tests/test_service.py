"""Tests for the Frappe-side service: how the pure pairing logic interacts with DB.

We test by mocking `frappe` and the DB cursor so the test runs in plain Python.
The actual production code under test is recalc.py.
"""
import unittest
from datetime import datetime
from unittest.mock import patch, MagicMock

from kreativ_attendance.attendance.service import (
    build_standard_hours_map,
    default_standard_seconds,
    _map_anomaly_reason,
)


class TestService(unittest.TestCase):

    def test_anomaly_reason_keeps_the_punch_direction(self):
        """An unpaired OUT is a missing CHECK-IN, not a missing check-out.

        A night-shift worker who forgot to punch IN was being told to add
        a checkout - which would invent work that never happened, and hide
        the fact that those hours are missing from the payroll.
        """
        assert _map_anomaly_reason("unpaired_current_OUT") == "missing_checkin"
        assert _map_anomaly_reason("unpaired_final_OUT") == "missing_checkin"
        assert _map_anomaly_reason("unpaired_current_IN") == "missing_checkout"
        assert _map_anomaly_reason("unpaired_final_IN") == "missing_checkout"

    def test_anomaly_reason_keeps_the_other_reasons(self):
        assert _map_anomaly_reason("break_punch_orig") == "break_punch"
        assert _map_anomaly_reason("break_punch_next") == "break_punch"
        assert _map_anomaly_reason("previous_month_carryover") == "previous_month_carryover"
        assert _map_anomaly_reason("") == ""

    def test_build_standard_hours_map_defaults_empty(self):
        """If no Employee Standard Hours records exist, return empty map."""
        import frappe
        with patch.object(frappe.db, "get_all", return_value=[]):
            with patch.object(frappe, "get_all", return_value=[]):
                result = build_standard_hours_map()
        self.assertEqual(result, {})

    def test_build_standard_hours_map_reads_records(self):
        """Standard hours per employee should be loaded correctly.

        Standard hours live on Employee.working_hours — the Employee Standard
        Hours master was retired, and the Employee record is now the single
        source of truth.
        """
        import frappe
        fake_rows = [
            {"name": "HR-EMP-1", "working_hours": 9.0},
            {"name": "HR-EMP-42", "working_hours": 8.5},
        ]
        with patch.object(frappe.db, "get_all") as mock_db_get_all:
            mock_db_get_all.return_value = fake_rows
            result = build_standard_hours_map()
        self.assertEqual(result["HR-EMP-1"], 9.0 * 3600)
        self.assertEqual(result["HR-EMP-42"], 8.5 * 3600)

    def test_default_seconds_helper(self):
        # The fallback is the KG Attendance Settings default, not a constant
        # in code — so it is patched here rather than hard-coded.
        with patch(
            "kreativ_attendance.attendance.settings.default_standard_hours",
            return_value=8.0,
        ):
            self.assertEqual(default_standard_seconds({}, "X"), 8 * 3600)
            self.assertEqual(default_standard_seconds({"X": None}, "X"), 8 * 3600)
            self.assertEqual(default_standard_seconds({"X": 7 * 3600}, "X"), 7 * 3600)
            # different employee does not inherit X's value
            self.assertEqual(default_standard_seconds({"X": 7 * 3600}, "Y"), 8 * 3600)

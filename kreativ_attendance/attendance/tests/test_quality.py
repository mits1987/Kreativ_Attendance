"""Tests for the payroll quality gate (quality.py)."""
import unittest


class TestQuality(unittest.TestCase):

    def test_format_issues_empty(self):
        from kreativ_attendance.attendance.quality import format_issues
        out = format_issues({
            "anomalies": [], "long_sessions": [], "break_punches": [],
            "missing_standard_hours": [],
        })
        assert out == "No issues."

    def test_format_issues_lists_everything(self):
        from kreativ_attendance.attendance.quality import format_issues
        out = format_issues({
            "anomalies": [{"employee": "HR-1", "employee_name": "Dablu",
                           "shift_date": "2026-06-14", "status": "Missing Check-Out",
                           "anomaly_reason": "missing_checkout", "name": "S1"}],
            "long_sessions": [{"employee": "HR-2", "employee_name": "Shivam",
                               "shift_date": "2026-06-09", "worked_hours": "20:26",
                               "worked_seconds": 73560, "name": "S2"}],
            "break_punches": [{"employee": "HR-3", "time": "2026-06-05 18:01:00",
                               "punch_state_raw": "2", "name": "C1"}],
            "missing_standard_hours": ["HR-9"],
            "long_session_threshold_hours": 13,
        })
        assert "Dablu" in out and "Missing Check-Out" in out
        assert "Shivam" in out and "20:26" in out
        assert "HR-3" in out and "raw state 2" in out
        assert "HR-9" in out

    def test_default_threshold_is_13h(self):
        import frappe
        from kreativ_attendance.attendance.quality import long_session_seconds
        # If site has no override, default must be 13h = 46800s (the old
        # Excel script's yellow-row threshold).
        if not frappe.conf.get("kreativ_long_session_hours"):
            assert long_session_seconds() == 13 * 3600

    def test_get_month_issues_runs(self):
        """Smoke: the scanner runs against the live schema without error and
        returns all expected keys."""
        from kreativ_attendance.attendance.quality import get_month_issues
        issues = get_month_issues(2026, 6)
        for key in ("anomalies", "long_sessions", "break_punches",
                    "missing_standard_hours", "blocking", "period"):
            assert key in issues
        assert issues["period"] == "2026-06"

    def test_open_shift_in_progress_is_not_blocking(self):
        """An employee who punched IN and has not punched OUT yet is still at
        work. That must be information, never a blocker.

        Before this rule, every person still on the floor on the day the
        console was opened produced a red anomaly and held up the month close.
        """
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from kreativ_attendance.attendance.quality import _split_open_shifts

        now = datetime(2026, 12, 9, 14, 0, 0)
        fresh = {
            "name": "S1", "employee": "HR-1", "employee_name": "Still Working",
            "shift_date": "2026-12-09", "status": "Missing Check-Out",
            "anomaly_reason": "missing_checkout",
            "check_in": now - timedelta(hours=5), "check_out": None,
        }
        stale = {
            "name": "S2", "employee": "HR-2", "employee_name": "Forgot To Punch Out",
            "shift_date": "2026-12-03", "status": "Missing Check-Out",
            "anomaly_reason": "missing_checkout",
            "check_in": now - timedelta(days=6), "check_out": None,
        }
        orphan_out = {
            "name": "S3", "employee": "HR-3", "employee_name": "Orphan Out",
            "shift_date": "2026-12-08", "status": "Anomaly",
            "anomaly_reason": "missing_checkout",
            "check_in": None, "check_out": now - timedelta(days=1),
        }

        with patch("kreativ_attendance.attendance.quality.now_datetime", return_value=now):
            with patch(
                "kreativ_attendance.attendance.settings.get",
                return_value=36.0,
            ):
                open_shifts, blocking = _split_open_shifts([fresh, stale, orphan_out])

        assert [s["name"] for s in open_shifts] == ["S1"]
        assert sorted(b["name"] for b in blocking) == ["S2", "S3"]

    def test_open_shift_grace_of_zero_blocks_everything(self):
        """With the grace set to 0 there is no grace: every open shift blocks."""
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from kreativ_attendance.attendance.quality import _split_open_shifts

        now = datetime(2026, 12, 9, 14, 0, 0)
        fresh = {
            "name": "S1", "employee": "HR-1", "shift_date": "2026-12-09",
            "status": "Missing Check-Out", "anomaly_reason": "missing_checkout",
            "check_in": now - timedelta(minutes=5), "check_out": None,
        }
        with patch("kreativ_attendance.attendance.quality.now_datetime", return_value=now):
            with patch(
                "kreativ_attendance.attendance.settings.get",
                return_value=0.0,
            ):
                open_shifts, blocking = _split_open_shifts([fresh])
        assert open_shifts == []
        assert [b["name"] for b in blocking] == ["S1"]

    def test_punch_state_map_direction(self):
        """Break/OT states must preserve direction, never all collapse to IN."""
        from kreativ_attendance.attendance.zkteco_sync import PUNCH_STATE_TO_LOG_TYPE
        assert PUNCH_STATE_TO_LOG_TYPE["0"] == "IN"
        assert PUNCH_STATE_TO_LOG_TYPE["1"] == "OUT"
        assert PUNCH_STATE_TO_LOG_TYPE["2"] == "OUT"   # Break Out
        assert PUNCH_STATE_TO_LOG_TYPE["3"] == "IN"    # Break In
        assert PUNCH_STATE_TO_LOG_TYPE["5"] == "OUT"   # Overtime Out

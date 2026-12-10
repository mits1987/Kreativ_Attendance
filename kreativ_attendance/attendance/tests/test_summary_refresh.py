"""Tests for the summary refresh that follows a shift rebuild.

WHY THESE TESTS EXIST
---------------------
On 2026-12-10 the December summary rows were silently zeroed out for EVERY
employee by the per-checkin refresh path. The cause was two lines of code:

    build_month(year, month, employee=X)      # one employee
    ...
    ghosts = _clear_ghost_rows(year, month, set(hours_map))

`hours_map` holds only employee X when the build is scoped to one employee,
so the ghost sweep decided that the other 38 employees had "no shifts" and
zeroed their hours, their Pay Days and their anomaly counts. The device sync
runs every five minutes, so this happened within minutes of the fix landing.

The sweep is a whole-month operation and must only run on a whole-month
build. These tests pin that down.
"""
import unittest
from unittest.mock import MagicMock, patch

import frappe

from kreativ_attendance.attendance import summary as summary_mod


def _fake_aggregate(employees):
    """aggregate_hours() stand-in: {employee: {hours, shifts, anomalies}}."""
    return {
        emp: {
            "total_hours": 9.0 * 20,
            "capped_hours": 9.0 * 20,
            "shift_count": 20,
            "anomaly_count": 0,
        }
        for emp in employees
    }


class TestSummaryGhostSweep(unittest.TestCase):
    """The ghost sweep must never run on a single-employee build."""

    def _run_build(self, employee):
        employees = ["HR-EMP-1", "HR-EMP-2"]
        hours_map = _fake_aggregate(
            [employee] if employee else employees
        )

        fake_doc = MagicMock()
        fake_doc.save.side_effect = lambda *a, **k: None

        with patch.object(summary_mod, "aggregate_hours", return_value=hours_map), \
             patch.object(summary_mod, "get_standard_hours_map",
                          return_value=({}, 8 * 3600)), \
             patch.object(summary_mod, "get_rate_of_wages", return_value=100.0), \
             patch.object(summary_mod, "calendar_for_employee",
                          return_value={"days_in_month": 30, "wd": 20.0, "wo": 4.0,
                                        "ph": 2.0, "holiday_list": "KG"}), \
             patch.object(summary_mod, "kg_settings") as kg, \
             patch.object(frappe.db, "get_value", return_value=None), \
             patch.object(frappe, "get_doc", return_value=fake_doc), \
             patch.object(summary_mod, "_clear_ghost_rows",
                          return_value=[]) as ghost_sweep:
            kg.absent_deduction_enabled.return_value = False
            kg.absent_deduction_ratio.return_value = 0
            result = summary_mod.build_month(2026, 11, employee=employee)
        return result, ghost_sweep

    def test_single_employee_build_does_not_sweep_the_month(self):
        """A build scoped to one employee must not touch anybody else."""
        result, ghost_sweep = self._run_build("HR-EMP-1")

        self.assertEqual(
            ghost_sweep.call_count, 0,
            "build_month(employee=...) ran the whole-month ghost sweep — "
            "that zeroes every other employee's Pay Days",
        )
        # exactly one employee's row was written (created or updated)
        self.assertEqual(result["updated"] + result["created"], 1)
        self.assertEqual(result["ghost_rows_cleared"], [])

    def test_whole_month_build_does_sweep(self):
        """A whole-month build still cleans up rows whose shifts are gone."""
        result, ghost_sweep = self._run_build(None)

        self.assertEqual(ghost_sweep.call_count, 1)
        self.assertEqual(result["employees"], 2)


class TestSummarySaveRetry(unittest.TestCase):
    """A concurrent writer must not lose the refresh."""

    def test_save_retries_after_a_timestamp_mismatch(self):
        doc = MagicMock()
        doc.save.side_effect = [
            frappe.TimestampMismatchError("moved under us"),
            None,
        ]

        summary_mod._save_summary(doc, {"total_hours": 12.0})

        self.assertEqual(doc.save.call_count, 2)
        doc.reload.assert_called_once()

    def test_save_reapplies_the_values_after_a_reload(self):
        """`reload()` throws the pending update away — the values must be
        written again, or the retry would save the OLD figures."""
        doc = MagicMock()
        doc.save.side_effect = [
            frappe.TimestampMismatchError("moved under us"),
            None,
        ]

        summary_mod._save_summary(doc, {"total_hours": 12.0})

        # update() is called once per attempt: before the first save and
        # again after the reload.
        self.assertEqual(doc.update.call_count, 2)
        doc.update.assert_called_with({"total_hours": 12.0})

    def test_save_gives_up_after_the_last_attempt(self):
        doc = MagicMock()
        doc.save.side_effect = frappe.TimestampMismatchError("moved under us")

        with self.assertRaises(frappe.TimestampMismatchError):
            summary_mod._save_summary(doc, {"total_hours": 12.0}, attempts=3)

        self.assertEqual(doc.save.call_count, 3)

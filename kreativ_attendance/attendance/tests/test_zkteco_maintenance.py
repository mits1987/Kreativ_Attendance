"""Tests for the device-ledger divergence classifier.

This is the logic that decides whether a check-in row may be DELETED. The
old rule deleted any row that disagreed with the device, which destroyed
117 genuine punches whose time had been edited. A genuine punch whose
device version is not held anywhere else must be restored, never deleted.
"""
import unittest

from kreativ_attendance.attendance.zkteco_maintenance import classify_divergent_rows


CODE_TO_EMP = {"106": "HR-EMP-106", "128": "HR-EMP-128"}


def row(name, employee, time):
    return {"name": name, "employee": employee, "time": time}


class TestClassifyDivergentRows(unittest.TestCase):
    def test_matching_row_is_not_reported(self):
        rows = {"32381": [row("A", "HR-EMP-106", "2026-11-14 14:02:12")]}
        ledger = {"32381": ("106", "2026-11-14 14:02:12")}
        fabricated, restored, unresolved = classify_divergent_rows(rows, ledger, CODE_TO_EMP)
        assert fabricated == []
        assert restored == []
        assert unresolved == []

    def test_fabricated_duplicate_is_deleted(self):
        """The device's version is ALSO in the table, so the shifted copy is
        an extra that carries no information."""
        rows = {"32381": [
            row("A", "HR-EMP-106", "2026-11-14 14:02:12"),   # the device's row
            row("B", "HR-EMP-106", "2026-11-14 18:02:12"),   # the invented copy
        ]}
        ledger = {"32381": ("106", "2026-11-14 14:02:12")}
        fabricated, restored, unresolved = classify_divergent_rows(rows, ledger, CODE_TO_EMP)
        assert [f["name"] for f in fabricated] == ["B"]
        assert restored == []
        assert unresolved == []

    def test_overwritten_genuine_row_is_restored_not_deleted(self):
        """The device's version is NOT in the table - this row IS the real
        punch with an edited time. It must be restored, never deleted."""
        rows = {"32381": [row("A", "HR-EMP-106", "2026-11-14 18:02:12")]}
        ledger = {"32381": ("106", "2026-11-14 14:02:12")}
        fabricated, restored, unresolved = classify_divergent_rows(rows, ledger, CODE_TO_EMP)
        assert fabricated == []
        assert [r["name"] for r in restored] == ["A"]
        assert restored[0]["device_time"] == "2026-11-14 14:02:12"
        assert unresolved == []

    def test_row_attributed_to_another_employee_is_unresolved(self):
        """The device says this punch belongs to someone else and we do not
        hold their row. Neither delete nor rewrite."""
        rows = {"32381": [row("A", "HR-EMP-128", "2026-11-14 14:02:12")]}
        ledger = {"32381": ("106", "2026-11-14 14:02:12")}
        fabricated, restored, unresolved = classify_divergent_rows(rows, ledger, CODE_TO_EMP)
        assert fabricated == []
        assert restored == []
        assert [u["name"] for u in unresolved] == ["A"]

    def test_unknown_transaction_is_ignored(self):
        """A transaction id the device no longer knows is not our business."""
        rows = {"99999": [row("A", "HR-EMP-106", "2026-11-14 18:02:12")]}
        ledger = {}
        fabricated, restored, unresolved = classify_divergent_rows(rows, ledger, CODE_TO_EMP)
        assert fabricated == []
        assert restored == []
        assert unresolved == []

    def test_a_genuine_row_is_never_lost_to_a_duplicate(self):
        """The end-to-end guarantee: across a mixed table, the set of rows
        that survive always contains the device's version of every
        transaction."""
        rows = {
            "1": [row("T1", "HR-EMP-106", "2026-11-01 08:00:00"),
                  row("T2", "HR-EMP-106", "2026-11-01 13:30:00")],   # duplicate
            "2": [row("T3", "HR-EMP-128", "2026-11-02 19:00:00")],    # overwritten
            "3": [row("T4", "HR-EMP-106", "2026-11-03 08:00:00")],    # exact
        }
        ledger = {
            "1": ("106", "2026-11-01 08:00:00"),
            "2": ("128", "2026-11-02 08:00:00"),
            "3": ("106", "2026-11-03 08:00:00"),
        }
        fabricated, restored, unresolved = classify_divergent_rows(rows, ledger, CODE_TO_EMP)

        deleted = {f["name"] for f in fabricated}
        restored_names = {r["name"] for r in restored}
        surviving = {r["name"] for tx in rows.values() for r in tx} - deleted

        # The device's version of every transaction survives.
        assert "T1" in surviving
        assert "T3" in surviving
        assert "T4" in surviving
        # The overwritten punch is restored, not deleted.
        assert "T3" in restored_names
        assert "T3" not in deleted
        # Only the invented copy is deleted.
        assert deleted == {"T2"}

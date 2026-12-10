"""Tests for the device-ledger reconciliation.

The classification is pure, so these run without a device or a site.
"""
import unittest
from datetime import datetime, timedelta

from kreativ_attendance.attendance.zkteco_reconcile import (
    classify_punches,
    _log_type,
    _tx_id,
)


def tx(tx_id, punch_time, state="0", emp_code="8"):
    return {
        "id": tx_id,
        "emp_code": emp_code,
        "punch_time": punch_time,
        "punch_state": state,
        "upload_time": punch_time,
        "terminal_alias": "Kreativ Gravures",
    }


def row(name, employee, time, log_type):
    return {"name": name, "employee": employee, "time": time, "log_type": log_type}


class TestClassifyPunches(unittest.TestCase):
    def test_in_sync_when_id_and_time_match(self):
        t = tx("100", "2026-12-07 09:20:10")
        result = classify_punches(
            [t],
            rows_by_tx={"100": [row("C1", "HR-EMP-8", datetime(2026, 12, 7, 9, 20, 10), "IN")]},
            rows_by_emp={},
            employee_by_code={"8": "HR-EMP-8"},
        )
        assert result["in_sync"] == ["100"]
        assert result["missing"] == []
        assert result["time_edits"] == []

    def test_time_edit_is_reported_not_treated_as_missing(self):
        """The device re-serves a transaction with an edited time.

        The id is present, so this is NOT a missing punch - inserting it
        would duplicate the punch the employee already has.
        """
        t = tx("101", "2026-11-14 14:02:12", state="1")
        result = classify_punches(
            [t],
            rows_by_tx={"101": [row("C2", "HR-EMP-106", datetime(2026, 11, 14, 18, 2, 12), "OUT")]},
            rows_by_emp={},
            employee_by_code={"106": "HR-EMP-106"},
        )
        assert len(result["time_edits"]) == 1
        edit = result["time_edits"][0]
        assert edit["tx_id"] == "101"
        assert edit["employee"] == "HR-EMP-106"
        assert edit["device_time"] == datetime(2026, 11, 14, 14, 2, 12)
        assert edit["frappe_times"] == [datetime(2026, 11, 14, 18, 2, 12)]
        assert result["missing"] == []
        assert result["in_sync"] == []

    def test_absent_id_is_missing(self):
        t = tx("102", "2026-11-26 18:28:52")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={},
            employee_by_code={"8": "HR-EMP-8"},
        )
        assert len(result["missing"]) == 1
        assert result["missing"][0]["tx_id"] == "102"
        assert result["missing"][0]["employee"] == "HR-EMP-8"
        assert result["missing"][0]["log_type"] == "IN"

    def test_timestamp_shadow_is_not_missing(self):
        """The id is absent but the punch is already there under a mangled id.

        Inserting it would duplicate a punch the employee already has.
        """
        t = tx("103", "2026-12-08 08:04:49", state="1", emp_code="131")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-131": [row("C3", "HR-EMP-131", datetime(2026, 12, 8, 8, 4, 45), "OUT")],
            },
            employee_by_code={"131": "HR-EMP-131"},
        )
        assert result["missing"] == []
        assert len(result["shadows"]) == 1
        assert result["shadows"][0]["tx_id"] == "103"
        assert result["shadows"][0]["shadow_name"] == "C3"

    def test_shadow_needs_the_same_direction(self):
        """An IN close to an existing OUT is a different punch, not a shadow."""
        t = tx("104", "2026-12-08 08:04:49", state="0", emp_code="131")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-131": [row("C4", "HR-EMP-131", datetime(2026, 12, 8, 8, 4, 45), "OUT")],
            },
            employee_by_code={"131": "HR-EMP-131"},
        )
        assert len(result["missing"]) == 1

    def test_shadow_tolerance_is_bounded(self):
        """Ten minutes away is a different punch, not a shadow."""
        t = tx("105", "2026-12-08 08:14:49", state="1", emp_code="131")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-131": [row("C5", "HR-EMP-131", datetime(2026, 12, 8, 8, 4, 45), "OUT")],
            },
            employee_by_code={"131": "HR-EMP-131"},
        )
        assert len(result["missing"]) == 1

    def test_unknown_employee_is_reported_not_inserted(self):
        t = tx("106", "2026-12-08 09:00:00", emp_code="999")
        result = classify_punches(
            [t], rows_by_tx={}, rows_by_emp={}, employee_by_code={},
        )
        assert result["missing"] == []
        assert len(result["unknown_employee"]) == 1
        assert result["unknown_employee"][0]["emp_code"] == "999"

    def test_transaction_without_id_is_ignored(self):
        t = tx(None, "2026-12-08 09:00:00")
        result = classify_punches(
            [t], rows_by_tx={}, rows_by_emp={}, employee_by_code={"8": "HR-EMP-8"},
        )
        assert result["in_sync"] == []
        assert result["missing"] == []
        assert result["unknown_employee"] == []

    def test_real_30_day_audit_shape(self):
        """The audit that motivated this: 1444 punches, 3 missing, 2 edits."""
        transactions = [
            tx("1", "2026-12-07 09:20:10"),
            tx("2", "2026-11-14 14:02:12", state="1", emp_code="106"),
            tx("3", "2026-11-26 18:28:52"),
        ]
        result = classify_punches(
            transactions,
            rows_by_tx={
                "1": [row("C1", "HR-EMP-8", datetime(2026, 12, 7, 9, 20, 10), "IN")],
                "2": [row("C2", "HR-EMP-106", datetime(2026, 11, 14, 18, 2, 12), "OUT")],
            },
            rows_by_emp={},
            employee_by_code={"8": "HR-EMP-8", "106": "HR-EMP-106"},
        )
        assert result["in_sync"] == ["1"]
        assert len(result["time_edits"]) == 1
        assert len(result["missing"]) == 1
        assert result["missing"][0]["tx_id"] == "3"


class TestHelpers(unittest.TestCase):
    def test_tx_id_is_a_string(self):
        assert _tx_id({"id": 32976}) == "32976"
        assert _tx_id({"id": "32976"}) == "32976"
        assert _tx_id({}) == ""

    def test_log_type_mapping(self):
        assert _log_type({"punch_state": "0"}) == "IN"
        assert _log_type({"punch_state": "1"}) == "OUT"
        assert _log_type({"punch_state": 0}) == "IN"
        assert _log_type({"punch_state": 1}) == "OUT"
        assert _log_type({"punch_state": "2"}) == "OUT"
        assert _log_type({"punch_state": "3"}) == "IN"

    def test_unknown_state_defaults_to_in(self):
        """Same fallback the sync uses - never lose a punch."""
        assert _log_type({"punch_state": "9"}) == "IN"
        assert _log_type({}) == "IN"

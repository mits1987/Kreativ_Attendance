"""Tests for the device-ledger reconciliation.

The classification is pure, so these run without a device or a site.
"""
import unittest
from datetime import datetime, timedelta

from kreativ_attendance.attendance.zkteco_reconcile import (
    classify_days,
    classify_directions,
    classify_punches,
    _disputed_days,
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


def row(name, employee, time, log_type, device_id="Kreativ Gravures (ZKTeco-999)"):
    return {
        "name": name,
        "employee": employee,
        "time": time,
        "log_type": log_type,
        "device_id": device_id,
    }


def manual_row(name, employee, time, log_type, device_id="WhatsApp"):
    return row(name, employee, time, log_type, device_id=device_id)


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

    # ------------------------------------------------------------------
    # The same physical event, reported twice
    #
    # A punch reported through WhatsApp/ESS carries the time the MESSAGE
    # arrived, not the time the employee punched. The device records the
    # same event a couple of minutes later (25s - 3m20s on the November
    # ledger). The device transaction then has no id in Frappe, and
    # inserting it pairs the SAME shift twice - the hours double.
    # ------------------------------------------------------------------

    def test_manual_twin_a_few_minutes_away_is_a_shadow(self):
        """HR-EMP-122, 2026-11-02: device IN 08:59:47, WhatsApp IN 09:03:05."""
        t = tx("32058", "2026-11-02 08:59:47", state="0", emp_code="122")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-122": [
                    manual_row("M1", "HR-EMP-122", datetime(2026, 11, 2, 9, 3, 5), "IN"),
                ],
            },
            employee_by_code={"122": "HR-EMP-122"},
        )
        assert result["missing"] == []
        assert len(result["shadows"]) == 1
        assert result["shadows"][0]["tx_id"] == "32058"
        assert result["shadows"][0]["shadow_name"] == "M1"

    def test_a_very_late_manual_report_is_reported_not_inserted(self):
        """HR-EMP-3, 2026-11-01: device OUT 18:17:28, WhatsApp "Out" 23:21:57.

        The bare "Out" message arrived five hours after the terminal punch.
        Inserting the device punch would pair the same shift twice.
        """
        t = tx("32028", "2026-11-01 18:17:28", state="1", emp_code="3")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-3": [
                    manual_row("M2", "HR-EMP-3", datetime(2026, 11, 1, 9, 19, 57), "IN"),
                    manual_row("M3", "HR-EMP-3", datetime(2026, 11, 1, 23, 21, 57), "OUT"),
                ],
            },
            employee_by_code={"3": "HR-EMP-3"},
        )
        assert result["missing"] == []
        assert len(result["manual_duplicates"]) == 1
        dup = result["manual_duplicates"][0]
        assert dup["tx_id"] == "32028"
        assert dup["manual_name"] == "M3"
        assert dup["device_time"] == datetime(2026, 11, 1, 18, 17, 28)

    def test_a_punch_between_them_means_two_different_events(self):
        """An OUT in between proves the device punch is a separate event.

        The employee worked a morning and an evening shift: the manual OUT
        belongs to the morning, the device IN starts the evening. The device
        punch must be inserted - suppressing it would lose a real punch.
        """
        t = tx("32060", "2026-11-02 18:00:00", state="0", emp_code="122")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-122": [
                    manual_row("M4", "HR-EMP-122", datetime(2026, 11, 2, 9, 3, 5), "IN"),
                    row("D1", "HR-EMP-122", datetime(2026, 11, 2, 17, 55, 0), "OUT"),
                    manual_row("M5", "HR-EMP-122", datetime(2026, 11, 2, 16, 0, 0), "OUT"),
                ],
            },
            employee_by_code={"122": "HR-EMP-122"},
        )
        assert len(result["missing"]) == 1
        assert result["missing"][0]["tx_id"] == "32060"
        assert result["manual_duplicates"] == []

    def test_a_manual_row_far_away_is_still_missing(self):
        """Eight hours away, with a punch in between: a different event."""
        t = tx("32061", "2026-11-02 18:00:00", state="0", emp_code="122")
        result = classify_punches(
            [t],
            rows_by_tx={},
            rows_by_emp={
                "HR-EMP-122": [
                    manual_row("M6", "HR-EMP-122", datetime(2026, 11, 2, 9, 3, 5), "IN"),
                    row("D2", "HR-EMP-122", datetime(2026, 11, 2, 12, 0, 0), "OUT"),
                ],
            },
            employee_by_code={"122": "HR-EMP-122"},
        )
        assert len(result["missing"]) == 1
        assert result["manual_duplicates"] == []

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

    def test_extra_row_under_a_matching_id_is_not_hidden(self):
        """The blind spot this device exposes.

        The device re-points ONE transaction id at the IN and then the OUT of
        the same employee-day. So an id can match our IN while our OUT under
        the same id is a punch the device's current view does not describe.
        Calling that "in sync" is how a lost OUT punch hides - on 2026-11-14
        the device stopped listing the OUT for four employees and still
        listed their IN under the same id.
        """
        t = tx("32362", "2026-11-14 10:06:12", state="0", emp_code="21")
        result = classify_punches(
            [t],
            rows_by_tx={
                "32362": [
                    row("IN-ROW", "HR-EMP-21", datetime(2026, 11, 14, 10, 6, 12), "IN"),
                    row("OUT-ROW", "HR-EMP-21", datetime(2026, 11, 14, 18, 10, 51), "OUT"),
                ],
            },
            rows_by_emp={},
            employee_by_code={"21": "HR-EMP-21"},
        )
        assert result["in_sync"] == ["32362"]
        assert result["time_edits"] == []
        assert len(result["extra_rows"]) == 1
        extra = result["extra_rows"][0]
        assert extra["name"] == "OUT-ROW"
        assert extra["employee"] == "HR-EMP-21"
        assert extra["time"] == datetime(2026, 11, 14, 18, 10, 51)
        assert extra["log_type"] == "OUT"
        assert extra["device_time"] == datetime(2026, 11, 14, 10, 6, 12)
        assert extra["tx_id"] == "32362"

    def test_a_clean_id_reports_no_extra_rows(self):
        t = tx("1", "2026-12-07 09:20:10")
        result = classify_punches(
            [t],
            rows_by_tx={"1": [row("C1", "HR-EMP-8", datetime(2026, 12, 7, 9, 20, 10), "IN")]},
            rows_by_emp={},
            employee_by_code={"8": "HR-EMP-8"},
        )
        assert result["extra_rows"] == []

    def test_time_edit_carries_both_directions(self):
        """A disagreement must show which way each side points.

        The device's view is not automatically the correction: this device
        re-points one id between the IN and the OUT of a day, so the
        direction is what tells a human which punch moved.
        """
        t = tx("32381", "2026-11-14 14:02:12", state="1", emp_code="106")
        result = classify_punches(
            [t],
            rows_by_tx={"32381": [row("C2", "HR-EMP-106", datetime(2026, 11, 14, 18, 2, 12), "OUT")]},
            rows_by_emp={},
            employee_by_code={"106": "HR-EMP-106"},
        )
        edit = result["time_edits"][0]
        assert edit["device_state"] == "1"
        assert edit["frappe_log_types"] == ["OUT"]
        assert result["extra_rows"] == []


class TestDisputedDays(unittest.TestCase):
    def test_only_real_disputes_are_reported(self):
        verdicts = [
            {"employee": "HR-EMP-21", "date": "2026-11-14", "verdict": "ours_extra"},
            {"employee": "HR-EMP-106", "date": "2026-11-14", "verdict": "different_times"},
            {"employee": "HR-EMP-8", "date": "2026-12-07", "verdict": "agree"},
            {"employee": "HR-EMP-9", "date": "2026-12-06", "verdict": "device_silent"},
        ]
        days = _disputed_days(verdicts)
        assert len(days) == 2
        assert days[0]["employee"] == "HR-EMP-21"
        assert days[0]["verdict"] == "ours_extra"
        assert days[1]["employee"] == "HR-EMP-106"
        assert days[1]["verdict"] == "different_times"

    def test_no_disagreement_is_no_days(self):
        assert _disputed_days([]) == []

    def test_a_clean_window_has_no_disputes(self):
        verdicts = [{"employee": "HR-EMP-8", "date": "2026-12-07", "verdict": "agree"}]
        assert _disputed_days(verdicts) == []


class TestClassifyDays(unittest.TestCase):
    """The employee-day is the only sound unit of comparison.

    The device re-points one transaction id at the IN and the OUT of a day,
    so comparing per transaction cannot say whether the device's view is
    missing a punch or merely re-pointing one.
    """

    def _rows(self, employee, entries):
        return {employee: [row(n, employee, t, lt) for n, t, lt in entries]}

    def test_agree_when_both_sides_hold_the_same_times(self):
        t = tx("1", "2026-11-14 10:06:12", state="0", emp_code="21")
        result = classify_days(
            [t],
            self._rows("HR-EMP-21", [("C1", datetime(2026, 11, 14, 10, 6, 12), "IN")]),
            {"21": "HR-EMP-21"},
        )
        assert len(result) == 1
        assert result[0]["verdict"] == "agree"

    def test_ours_extra_when_the_device_view_is_incomplete(self):
        """The device lists the IN but not the OUT.

        Following the device here would DELETE a real OUT punch and cost the
        employee a shift - so this must never be treated as a correction.
        """
        t = tx("32362", "2026-11-14 10:06:12", state="0", emp_code="21")
        result = classify_days(
            [t],
            self._rows("HR-EMP-21", [
                ("C1", datetime(2026, 11, 14, 10, 6, 12), "IN"),
                ("C2", datetime(2026, 11, 14, 18, 10, 51), "OUT"),
            ]),
            {"21": "HR-EMP-21"},
        )
        assert result[0]["verdict"] == "ours_extra"
        assert result[0]["our_only"] == ["2026-11-14 18:10:51"]
        assert result[0]["device_only"] == []

    def test_different_times_when_both_sides_hold_the_same_punches(self):
        """Same number of punches, different clock times - a human decision."""
        transactions = [
            tx("32350", "2026-11-14 08:02:07", state="0", emp_code="106"),
            tx("32381", "2026-11-14 14:02:12", state="1", emp_code="106"),
        ]
        result = classify_days(
            transactions,
            self._rows("HR-EMP-106", [
                ("C1", datetime(2026, 11, 14, 8, 2, 7), "IN"),
                ("C2", datetime(2026, 11, 14, 18, 2, 12), "OUT"),
            ]),
            {"106": "HR-EMP-106"},
        )
        assert result[0]["verdict"] == "different_times"
        assert result[0]["device_only"] == ["2026-11-14 14:02:12"]
        assert result[0]["our_only"] == ["2026-11-14 18:02:12"]

    def test_device_extra_when_the_device_has_a_punch_we_lack(self):
        """The device has an OUT we do not have - this is the insert case."""
        transactions = [
            tx("1", "2026-11-26 08:00:00", state="0", emp_code="8"),
            tx("2", "2026-11-26 18:28:52", state="1", emp_code="8"),
        ]
        result = classify_days(
            transactions,
            self._rows("HR-EMP-8", [("C1", datetime(2026, 11, 26, 8, 0, 0), "IN")]),
            {"8": "HR-EMP-8"},
        )
        assert result[0]["verdict"] == "device_extra"
        assert result[0]["device_only"] == ["2026-11-26 18:28:52"]
        assert result[0]["our_only"] == []

    def test_device_silent_is_not_a_dispute(self):
        """The device said nothing about that day - its ledger view is
        incomplete, so this is a gap in the device's report, not a conflict.
        It must be visible but must not be counted as a disagreement.
        """
        result = classify_days(
            [],
            self._rows("HR-EMP-8", [("C1", datetime(2026, 11, 26, 8, 0, 0), "IN")]),
            {"8": "HR-EMP-8"},
        )
        assert result[0]["verdict"] == "device_silent"
        assert _disputed_days(result) == []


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


class TestClassifyDirections(unittest.TestCase):
    """The direction check the reconciler used to be missing.

    The reconciler compared TIMES by transaction id and never looked at
    DIRECTION, so a hand-edit that flipped a punch from OUT to IN was
    invisible to it. 54 such rows exist in the live data; one of them turned
    HR-EMP-123's 2026-11-03 IN into an OUT and manufactured a 2-minute
    "shift" out of a 10-hour working day.
    """

    def test_same_direction_is_not_a_mismatch(self):
        t = tx("100", "2026-12-07 09:20:10", state="0")
        result = classify_directions(
            [t],
            rows_by_tx={"100": [row("C1", "HR-EMP-8", datetime(2026, 12, 7, 9, 20, 10), "IN")]},
        )
        assert result == []

    def test_flipped_direction_is_reported(self):
        t = tx("101", "2026-11-03 09:07:59", state="0")
        result = classify_directions(
            [t],
            rows_by_tx={"101": [row("C2", "HR-EMP-123", datetime(2026, 11, 3, 9, 7, 59), "OUT")]},
        )
        assert len(result) == 1
        m = result[0]
        assert m["tx_id"] == "101"
        assert m["name"] == "C2"
        assert m["employee"] == "HR-EMP-123"
        assert m["frappe_log_type"] == "OUT"
        assert m["device_log_type"] == "IN"
        assert m["device_state"] == "0"

    def test_row_whose_time_is_not_the_device_punch_is_skipped(self):
        """The device re-points one id at the IN and the OUT of a day.

        Comparing directions against a transaction that describes a
        different physical punch would be meaningless.
        """
        t = tx("102", "2026-11-14 14:02:12", state="1")
        result = classify_directions(
            [t],
            rows_by_tx={"102": [row("C3", "HR-EMP-106", datetime(2026, 11, 14, 18, 2, 12), "IN")]},
        )
        assert result == []

    def test_transaction_id_not_in_our_rows_is_skipped(self):
        t = tx("103", "2026-11-20 10:00:00", state="1")
        result = classify_directions([t], rows_by_tx={})
        assert result == []

    def test_break_and_overtime_states_map_to_a_direction(self):
        """state 2 = Break Out, state 3 = Break In - still a direction."""
        t = tx("104", "2026-11-20 10:00:00", state="3")
        result = classify_directions(
            [t],
            rows_by_tx={"104": [row("C4", "HR-EMP-9", datetime(2026, 11, 20, 10, 0, 0), "OUT")]},
        )
        assert len(result) == 1
        assert result[0]["device_log_type"] == "IN"

    def test_multiple_rows_under_one_id_are_each_checked(self):
        t = tx("105", "2026-11-21 09:00:00", state="0")
        result = classify_directions(
            [t],
            rows_by_tx={
                "105": [
                    row("C5", "HR-EMP-21", datetime(2026, 11, 21, 9, 0, 0), "IN"),
                    row("C6", "HR-EMP-21", datetime(2026, 11, 21, 18, 0, 0), "OUT"),
                ]
            },
        )
        # only the row whose time matches the device transaction is compared
        assert result == []

"""Tests for attendance pairing logic."""
import unittest
from datetime import datetime
from kreativ_attendance.attendance.pairing import (
    pair_checkins,
    seconds_from_hours,
    format_hhmm,
)


def t(h, m=0):
    return datetime(2026, 5, 1, h, m)


def ci(h, m=0, name=None, raw=None):
    return {"time": t(h, m), "log_type": "IN", "log_type_raw": raw or "Check In", "checkin_name": name}


def co(h, m=0, name=None, raw=None):
    return {"time": t(h, m), "log_type": "OUT", "log_type_raw": raw or "Check Out", "checkin_name": name}


class TestPairing(unittest.TestCase):
    def test_simple_pair(self):
        ck = [ci(9), co(18)]
        paired, anomalies = pair_checkins(ck, standard_seconds=8 * 3600, period_year=2026, period_month=5)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 9 * 3600
        assert paired[0]["overtime_seconds"] == 1 * 3600
        assert anomalies == []

    def test_two_pairs_same_day(self):
        ck = [ci(9), co(13), ci(14), co(18)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 2
        assert paired[0]["total_seconds"] == 4 * 3600
        assert paired[1]["total_seconds"] == 4 * 3600
        assert sum(p["total_seconds"] for p in paired) == 8 * 3600
        assert sum(p["overtime_seconds"] for p in paired) == 0

    def test_first_record_out_skipped_as_carryover(self):
        ck = [co(2), ci(9), co(18)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 9 * 3600
        assert any(a["reason"] == "previous_month_carryover" for a in anomalies)

    def test_overnight_shift(self):
        ck = [ci(22), {"time": datetime(2026, 5, 2, 6, 0), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": None}]
        paired, _ = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 8 * 3600
        assert paired[0]["shift_date"] == datetime(2026, 5, 1).date()

    def test_only_check_in_unpaired(self):
        ck = [ci(9)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired == []
        assert any("unpaired" in a["reason"] for a in anomalies)

    def test_seconds_from_hours_string_hhmm(self):
        assert seconds_from_hours("8:30") == 8 * 3600 + 30 * 60

    def test_seconds_from_hours_decimal(self):
        assert seconds_from_hours(8.5) == 8 * 3600 + 30 * 60
        assert seconds_from_hours(8) == 8 * 3600

    def test_default_8h_no_ot_when_worked_8h(self):
        ck = [ci(9), co(17)]
        paired, _ = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired[0]["overtime_seconds"] == 0

    def test_default_8h_ot_when_worked_10h(self):
        ck = [ci(9), co(19)]
        paired, _ = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired[0]["overtime_seconds"] == 2 * 3600

    def test_format_hhmm(self):
        assert format_hhmm(9 * 3600) == "9:00"
        assert format_hhmm(9 * 3600 + 30 * 60) == "9:30"
        assert format_hhmm(0) == "0:00"

    def test_period_filter_excludes_other_months(self):
        apr_in = {"time": datetime(2026, 4, 30, 22, 0), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": None}
        may_out = {"time": datetime(2026, 5, 1, 6, 0), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": None}
        ck = [apr_in, may_out]
        paired, _ = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired == []

    # ------------------------------------------------------------------
    # Repeated IN punches ("first punch in -> next punch out")
    #
    # An employee who punches IN twice in a row was in the building from the
    # FIRST punch. The old code dropped the first IN as an anomaly and paired
    # only the SECOND IN with the OUT, which lost the hours worked between the
    # two punches and raised a false "missing checkout" anomaly.
    # ------------------------------------------------------------------

    def test_repeated_in_pairs_from_the_first_in(self):
        """IN, IN, OUT -> one shift from the FIRST IN to the OUT."""
        ck = [ci(9), ci(14), co(18)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 9 * 3600
        assert paired[0]["check_in_time"] == datetime(2026, 5, 1, 9, 0)
        assert paired[0]["check_out_time"] == datetime(2026, 5, 1, 18, 0)
        # No anomaly — the day had a complete IN/OUT pair.
        assert anomalies == []

    def test_repeated_in_real_world_case(self):
        """2026-12-07, HR-EMP-8: IN 09:20:10, IN 14:53:58, OUT 18:33:32.

        Old behaviour credited 3:39 (14:53:58 -> 18:33:32) and raised a
        false missing-checkout anomaly. It must credit 9:13 and no anomaly.
        """
        ck = [
            {"time": datetime(2026, 12, 7, 9, 20, 10), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": None},
            {"time": datetime(2026, 12, 7, 14, 53, 58), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": None},
            {"time": datetime(2026, 12, 7, 18, 33, 32), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": None},
        ]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 12)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 9 * 3600 + 13 * 60 + 22
        assert format_hhmm(paired[0]["total_seconds"]) == "9:13"
        assert paired[0]["overtime_seconds"] == 3600 + 13 * 60 + 22
        assert anomalies == []

    def test_three_ins_then_out_pairs_from_the_first(self):
        ck = [ci(8), ci(10), ci(12), co(18)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 10 * 3600
        assert paired[0]["check_in_time"] == datetime(2026, 5, 1, 8, 0)
        assert anomalies == []

    def test_repeated_in_without_out_leaves_only_the_last_in_unpaired(self):
        """IN, IN with no OUT -> one anomaly (the LAST IN), not two."""
        ck = [ci(9), ci(14)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired == []
        assert len(anomalies) == 1
        assert anomalies[0]["reason"] == "unpaired_final_in"
        assert anomalies[0]["time"] == datetime(2026, 5, 1, 14, 0)

    def test_repeated_in_then_normal_second_shift(self):
        """IN, IN, OUT, IN, OUT -> first shift runs from the first IN."""
        ck = [ci(9), ci(10), co(12), ci(14), co(18)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 2
        assert paired[0]["total_seconds"] == 3 * 3600
        assert paired[0]["check_in_time"] == datetime(2026, 5, 1, 9, 0)
        assert paired[1]["total_seconds"] == 4 * 3600
        assert paired[1]["check_in_time"] == datetime(2026, 5, 1, 14, 0)
        assert anomalies == []

    def test_break_punch_inside_a_run_of_ins_is_not_paired_across(self):
        """A break punch inside the IN run must block the wide pairing."""
        ck = [
            ci(9),
            {"time": datetime(2026, 5, 1, 10, 0), "log_type": "IN", "log_type_raw": "Break In", "checkin_name": None},
            co(18),
        ]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired == []
        assert any(a["reason"] == "break_punch_next" for a in anomalies)
        assert any(a["reason"] == "break_punch_orig" for a in anomalies)

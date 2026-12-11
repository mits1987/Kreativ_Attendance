"""Tests for attendance pairing logic."""
import unittest
from datetime import datetime
from kreativ_attendance.attendance.pairing import (
    pair_checkins,
    seconds_from_hours,
    format_hhmm,
    classify_leading_out,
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

    def test_first_record_out_is_not_silently_a_carryover(self):
        """A leading OUT inside the month is an ORPHAN, not a carryover.

        The employee punched OUT and never punched IN, so the hours of that
        shift are missing from the payroll. The old rule called every leading
        OUT a "previous_month_carryover" and treated it as informational,
        which hid the missing shift from the blocking quality gate.
        """
        ck = [co(2), ci(9), co(18)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 9 * 3600
        assert any(a["reason"] == "unpaired_current_OUT" for a in anomalies)
        assert not any(a["reason"] == "previous_month_carryover" for a in anomalies)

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

    def test_repeated_in_without_out_reports_the_first_in(self):
        """IN, IN with no OUT -> one anomaly, and it is the FIRST IN.

        The employee arrived at the first punch and never left. Reporting the
        LAST IN would say "you turned up at 14:00 and never punched out",
        which is wrong - they were there from 09:00.
        """
        ck = [ci(9), ci(14)]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert paired == []
        assert len(anomalies) == 1
        assert anomalies[0]["reason"] == "unpaired_current_IN"
        assert anomalies[0]["time"] == datetime(2026, 5, 1, 9, 0)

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

    def test_pairing_does_not_mutate_the_caller_list(self):
        """The carryover rule pops the first record - the caller's list must
        survive, so the same punches can be paired again (old rule vs new)."""
        ck = [co(2), ci(9), co(18)]
        first, _ = pair_checkins(ck, 8 * 3600, 2026, 5)
        second, _ = pair_checkins(ck, 8 * 3600, 2026, 5)
        assert len(ck) == 3
        assert len(first) == len(second) == 1


class TestLeadingOutClassification(unittest.TestCase):
    """The FIRST-RECORD-OUT rule - a leading OUT is only a carryover when the
    fetch window can still hold the IN that opened the shift.

    `recalculate_period` fetches punches from period_start - 2 days and the
    longest shift allowed is 30h. A leading OUT can therefore only close a
    shift that began before the window if it is before
    `window_start + 30h` - which, for a 48h window, is before the month even
    starts. Every leading OUT that lands INSIDE the month is an orphan: an
    employee who punched OUT and never punched IN, with the hours of that
    shift missing from the payroll.
    """

    WINDOW_START = datetime(2026, 10, 30)      # Nov 1 - 2 days
    CARRYOVER_BOUND = datetime(2026, 10, 31, 6)  # window_start + 30h
    MAX_SHIFT = 30 * 3600

    def _leading_out(self, out_time):
        return {"time": out_time, "log_type": "OUT",
                "log_type_raw": "Check Out", "checkin_name": "x"}

    def test_out_before_the_bound_can_be_a_carryover(self):
        """An OUT early in the window may close a shift from before it."""
        paired, anomalies = pair_checkins(
            [self._leading_out(datetime(2026, 10, 30, 12, 0))],
            8 * 3600, 2026, 11,
            max_shift_seconds=self.MAX_SHIFT,
            window_start=self.WINDOW_START,
        )
        assert paired == []
        assert anomalies[0]["reason"] == "previous_month_carryover"

    def test_out_after_the_bound_is_an_orphan(self):
        paired, anomalies = pair_checkins(
            [self._leading_out(datetime(2026, 11, 1, 18, 33, 19))],
            8 * 3600, 2026, 11,
            max_shift_seconds=self.MAX_SHIFT,
            window_start=self.WINDOW_START,
        )
        assert paired == []
        assert anomalies[0]["reason"] == "unpaired_current_OUT"

    def test_every_real_november_orphan_is_now_flagged(self):
        """The five November 2026 rows that were labelled 'carryover'.

        HR-EMP-84 (Nov 1), 106 (Nov 2), 131 (Nov 23), 133 (Nov 25),
        134 (Nov 28). The device ledger holds the OUT and no IN on any of
        those days, so the shift really is missing from the payroll.
        """
        real = [
            ("HR-EMP-84", datetime(2026, 11, 1, 18, 33, 19)),
            ("HR-EMP-106", datetime(2026, 11, 2, 8, 10, 30)),
            ("HR-EMP-131", datetime(2026, 11, 23, 19, 59, 40)),
            ("HR-EMP-133", datetime(2026, 11, 25, 17, 53, 26)),
            ("HR-EMP-134", datetime(2026, 11, 28, 18, 51, 50)),
        ]
        for emp, out_time in real:
            _, anomalies = pair_checkins(
                [self._leading_out(out_time)],
                8 * 3600, 2026, 11,
                max_shift_seconds=self.MAX_SHIFT,
                window_start=self.WINDOW_START,
            )
            assert anomalies[0]["reason"] == "unpaired_current_OUT", emp

    def test_a_leading_out_is_still_skipped_from_pairing(self):
        """The classification changes the LABEL only - the pairing itself is
        unchanged, so no shift is invented and no punch is double counted."""
        ck = [
            self._leading_out(datetime(2026, 11, 1, 18, 33, 19)),
            {"time": datetime(2026, 11, 3, 9, 8, 8), "log_type": "IN",
             "log_type_raw": "Check In", "checkin_name": "y"},
            {"time": datetime(2026, 11, 3, 18, 5, 0), "log_type": "OUT",
             "log_type_raw": "Check Out", "checkin_name": "z"},
        ]
        paired, anomalies = pair_checkins(
            ck, 8 * 3600, 2026, 11,
            max_shift_seconds=self.MAX_SHIFT,
            window_start=self.WINDOW_START,
        )
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 8 * 3600 + 56 * 60 + 52
        assert len(anomalies) == 1
        assert anomalies[0]["reason"] == "unpaired_current_OUT"

    def test_classify_leading_out_without_a_window_uses_the_period(self):
        """Without a window the period test applies: an OUT inside the month
        cannot be the tail of a shift from before the month."""
        assert classify_leading_out(
            datetime(2026, 11, 1, 18, 33), 2026, 11
        ) == "unpaired_current_OUT"
        assert classify_leading_out(
            datetime(2026, 10, 31, 18, 33), 2026, 11
        ) == "previous_month_carryover"


class TestMaxShiftLength(unittest.TestCase):
    """An IN is never paired with an OUT more than 30 hours later.

    Without this rule a single missing punch pairs an IN with an OUT from
    days later and the employee is paid for a 515-hour "shift".
    """

    def test_thirty_hour_shift_is_accepted(self):
        """30h is the longest shift the company runs, so it must be allowed."""
        ck = [
            {"time": datetime(2026, 11, 1, 20, 0), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "a"},
            {"time": datetime(2026, 11, 3, 2, 0), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": "b"},
        ]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 11)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 30 * 3600
        assert anomalies == []

    def test_thirty_one_hour_shift_is_refused(self):
        ck = [
            {"time": datetime(2026, 11, 1, 20, 0), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "a"},
            {"time": datetime(2026, 11, 3, 3, 0), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": "b"},
        ]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 11)
        assert paired == []
        assert len(anomalies) == 2
        # The IN has no OUT (the shift is missing its exit punch)...
        assert anomalies[0]["reason"] == "unpaired_current_IN"
        assert anomalies[0]["checkin_name"] == "a"
        # ...and the OUT has no IN.
        assert anomalies[1]["reason"].endswith("_out")
        assert anomalies[1]["checkin_name"] == "b"

    def test_genuine_24h_night_shift_survives(self):
        """The night workers punch in at 20:00 and out at 08:00 next day.
        That is 24 hours and it is real work."""
        ck = [
            {"time": datetime(2026, 11, 1, 19, 58), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "a"},
            {"time": datetime(2026, 11, 2, 19, 55), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": "b"},
        ]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 11)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 23 * 3600 + 57 * 60
        assert anomalies == []

    def test_real_515_hour_case_is_refused(self):
        """2026-11-07, HR-EMP-110: IN 08:17:15, IN 2026-11-28 07:57:27,
        OUT 2026-11-28 20:08:35.

        The old code paired the FIRST IN with the OUT and credited a
        515-hour shift. The truth is a missing check-out on Nov 7 and a
        normal 12h shift on Nov 28.
        """
        ck = [
            {"time": datetime(2026, 11, 7, 8, 17, 15), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "a"},
            {"time": datetime(2026, 11, 28, 7, 57, 27), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "b"},
            {"time": datetime(2026, 11, 28, 20, 8, 35), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": "c"},
        ]
        paired, anomalies = pair_checkins(ck, 8 * 3600, 2026, 11)
        assert len(paired) == 1
        assert paired[0]["check_in_name"] == "b"
        assert paired[0]["check_out_name"] == "c"
        assert paired[0]["total_seconds"] == 12 * 3600 + 11 * 60 + 8
        assert len(anomalies) == 1
        assert anomalies[0]["reason"] == "unpaired_current_IN"
        assert anomalies[0]["checkin_name"] == "a"

    def test_cap_can_be_raised_by_the_caller(self):
        """The ceiling is a setting, not a hard-coded rule."""
        ck = [
            {"time": datetime(2026, 11, 1, 20, 0), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "a"},
            {"time": datetime(2026, 11, 3, 3, 0), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": "b"},
        ]
        paired, _ = pair_checkins(ck, 8 * 3600, 2026, 11, max_shift_seconds=40 * 3600)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 31 * 3600

    def test_no_cap_keeps_every_pair(self):
        """max_shift_seconds=0 disables the rule entirely."""
        ck = [
            {"time": datetime(2026, 11, 1, 20, 0), "log_type": "IN", "log_type_raw": "Check In", "checkin_name": "a"},
            {"time": datetime(2026, 11, 3, 3, 0), "log_type": "OUT", "log_type_raw": "Check Out", "checkin_name": "b"},
        ]
        paired, _ = pair_checkins(ck, 8 * 3600, 2026, 11, max_shift_seconds=0)
        assert len(paired) == 1
        assert paired[0]["total_seconds"] == 31 * 3600

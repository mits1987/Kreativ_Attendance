"""Tests for the approved missing-punch credits.

A case says: this employee worked this shift, one of the two punches was
never recorded, so the shift is credited with the assigned shift hours.
"""
import unittest

from kreativ_attendance.attendance.full_pay import (
    credit_note,
    is_policy_device,
    policy_kind,
    MISSING_PUNCH_DEVICE_ID,
    POLICY_DEVICE_ID,
)
from kreativ_attendance.attendance.missing_punch import (
    case_key,
    cases_for_period,
    format_cases,
    known_direction,
    normalize_case,
    parse_cases,
    synthetic_time,
)


class TestParseCases(unittest.TestCase):
    def test_an_empty_registry_is_not_an_error(self):
        self.assertEqual(parse_cases(""), [])
        self.assertEqual(parse_cases(None), [])
        self.assertEqual(parse_cases("   "), [])

    def test_a_json_array_is_parsed(self):
        cases = parse_cases(
            '[{"employee": "HR-EMP-84", "known": "2026-11-01 18:33:19",'
            ' "direction": "IN", "hours": 9}]'
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["employee"], "HR-EMP-84")
        self.assertEqual(cases[0]["direction"], "IN")
        self.assertEqual(cases[0]["hours"], 9.0)

    def test_an_object_with_a_cases_key_is_parsed(self):
        cases = parse_cases(
            '{"cases": [{"employee": "HR-EMP-1", "known": "2026-11-01 18:33:19",'
            ' "direction": "OUT", "hours": 12}]}'
        )
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["direction"], "OUT")

    def test_malformed_json_is_reported_not_ignored(self):
        with self.assertRaises(ValueError):
            parse_cases("[{not json}]")

    def test_a_registry_that_is_not_a_list_is_reported(self):
        with self.assertRaises(ValueError):
            parse_cases('"just a string"')

    def test_a_case_without_an_employee_is_reported(self):
        with self.assertRaises(ValueError):
            parse_cases('[{"known": "2026-11-01 18:33:19", "direction": "IN", "hours": 9}]')

    def test_a_case_with_a_bad_direction_is_reported(self):
        with self.assertRaises(ValueError):
            parse_cases('[{"employee": "HR-EMP-1", "known": "2026-11-01 18:33:19",'
                        ' "direction": "SIDEWAYS", "hours": 9}]')

    def test_a_case_without_hours_is_reported(self):
        with self.assertRaises(ValueError):
            parse_cases('[{"employee": "HR-EMP-1", "known": "2026-11-01 18:33:19",'
                        ' "direction": "IN", "hours": 0}]')

    def test_a_case_without_a_known_punch_is_reported(self):
        with self.assertRaises(ValueError):
            parse_cases('[{"employee": "HR-EMP-1", "direction": "IN", "hours": 9}]')


class TestSyntheticTime(unittest.TestCase):
    def _case(self, direction, hours):
        return normalize_case({
            "employee": "HR-EMP-84",
            "known": "2026-11-01 18:33:19",
            "direction": direction,
            "hours": hours,
        })

    def test_a_missing_in_sits_before_the_known_out(self):
        case = self._case("IN", 9)
        self.assertEqual(
            synthetic_time(case).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-11-01 09:33:19",
        )

    def test_a_missing_out_sits_after_the_known_in(self):
        case = self._case("OUT", 12)
        self.assertEqual(
            synthetic_time(case).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-11-02 06:33:19",
        )

    def test_the_known_punch_points_the_other_way(self):
        self.assertEqual(known_direction(self._case("IN", 9)), "OUT")
        self.assertEqual(known_direction(self._case("OUT", 12)), "IN")

    def test_a_missing_in_can_reach_into_the_previous_day(self):
        # A night worker who punched OUT at 08:10 and never punched IN: the
        # missing IN belongs to the previous evening.
        case = normalize_case({
            "employee": "HR-EMP-106",
            "known": "2026-11-02 08:10:30",
            "direction": "IN",
            "hours": 12,
        })
        self.assertEqual(
            synthetic_time(case).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-11-01 20:10:30",
        )


class TestCaseIdentity(unittest.TestCase):
    def test_the_same_case_always_has_the_same_key(self):
        raw = ('[{"employee": "HR-EMP-84", "known": "2026-11-01 18:33:19",'
               ' "direction": "IN", "hours": 9}]')
        first = case_key(parse_cases(raw)[0])
        second = case_key(parse_cases(raw)[0])
        self.assertEqual(first, second)

    def test_a_different_day_is_a_different_case(self):
        a = normalize_case({"employee": "HR-EMP-84", "known": "2026-11-01 18:33:19",
                            "direction": "IN", "hours": 9})
        b = normalize_case({"employee": "HR-EMP-84", "known": "2026-11-06 17:44:11",
                            "direction": "IN", "hours": 9})
        self.assertNotEqual(case_key(a), case_key(b))


class TestPeriod(unittest.TestCase):
    def _cases(self):
        return parse_cases(
            '[{"employee": "A", "known": "2026-11-01 18:33:19", "direction": "IN", "hours": 9},'
            ' {"employee": "B", "known": "2026-12-01 08:00:00", "direction": "OUT", "hours": 12}]'
        )

    def test_only_the_cases_of_the_period_are_returned(self):
        cases = cases_for_period(self._cases(), 2026, 11)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["employee"], "A")

    def test_a_period_with_no_cases_returns_nothing(self):
        self.assertEqual(cases_for_period(self._cases(), 2026, 10), [])


class TestFormatCases(unittest.TestCase):
    def test_the_registry_round_trips(self):
        raw = ('[{"employee": "HR-EMP-84", "date": "2026-11-01",'
               ' "known": "2026-11-01 18:33:19", "direction": "IN", "hours": 9,'
               ' "reason": "the device never recorded the entry punch"}]')
        cases = parse_cases(raw)
        again = parse_cases(format_cases(cases))
        self.assertEqual(case_key(cases[0]), case_key(again[0]))
        self.assertEqual(again[0]["reason"], "the device never recorded the entry punch")


class TestPolicyDevice(unittest.TestCase):
    def test_both_policy_devices_are_recognised(self):
        self.assertTrue(is_policy_device(POLICY_DEVICE_ID))
        self.assertTrue(is_policy_device(MISSING_PUNCH_DEVICE_ID))

    def test_the_kind_says_which_policy_it_was(self):
        self.assertEqual(policy_kind(POLICY_DEVICE_ID), "festival")
        self.assertEqual(policy_kind(MISSING_PUNCH_DEVICE_ID), "missing_punch")
        self.assertIsNone(policy_kind("Kreativ Gravures (ZKTeco-32346)"))
        self.assertIsNone(policy_kind("WhatsApp"))
        self.assertIsNone(policy_kind(None))


class TestCreditNote(unittest.TestCase):
    def test_the_missing_punch_note_says_why(self):
        note = credit_note(0, 9 * 3600, "missing_punch")
        self.assertIn("never recorded", note)
        self.assertIn("9h", note)

    def test_the_festival_note_stays_the_festival_note(self):
        note = credit_note(6 * 3600, 9 * 3600, "festival")
        self.assertIn("festival day", note)
        self.assertIn("6.00h", note)

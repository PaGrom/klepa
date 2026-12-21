"""Stage 4a: when a reminder comes, in the family's zone, across months, leap years and clock changes."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from klepa_core.recurrence import (
    Rule,
    in_quiet_hours,
    next_date,
    next_occurrence,
    occurrence_for,
    occurrences,
    place,
    quiet_end,
    smallest_gap,
)

ZONE = ZoneInfo("Europe/Belgrade")
QUIET = (time(23), time(8))


def local(*args):
    return datetime(*args, tzinfo=ZONE)


def days(rule, start=date(2026, 12, 4), until=None, at=time(9)):
    found = occurrences(rule, start, at, ZONE, local(2026, 12, 1), until or local(2027, 2, 28, 23, 59))
    return [moment.date().isoformat() for moment in found]


@pytest.mark.parametrize(
    ("rule", "first"),
    [
        (Rule("daily"), ["2026-12-04", "2026-12-05", "2026-12-06"]),
        (Rule("weekly", weekdays=(0, 2, 4)), ["2026-12-04", "2026-12-07", "2026-12-09", "2026-12-11"]),
        (Rule("days", every=2), ["2026-12-04", "2026-12-06", "2026-12-08"]),
        (Rule("months", every=2), ["2026-12-04", "2027-02-04"]),
        (Rule("weeks", every=2), ["2026-12-04", "2026-12-18", "2027-01-01"]),
    ],
)
def test_each_rule_gives_its_occurrences(rule, first):
    assert days(rule)[: len(first)] == first


def test_a_yearly_29_february_falls_on_28_february_in_other_years():
    rule = Rule("yearly", day=29, month=2)
    found = occurrences(rule, date(2028, 2, 29), time(9), ZONE, local(2028, 1, 1), local(2030, 12, 31))
    assert [moment.date().isoformat() for moment in found] == ["2028-02-29", "2029-02-28", "2030-02-28"]


def test_a_monthly_day_31_is_the_last_day_of_a_shorter_month():
    """#591: a bill on the 31st is due in February too; a reminder that skips a month without a word is a lost one."""
    found = days(Rule("monthly", day=31), until=local(2027, 5, 1))
    assert found == ["2026-12-31", "2027-01-31", "2027-02-28", "2027-03-31", "2027-04-30"]


def test_a_monthly_rule_from_the_last_day_of_a_short_month_comes_back_to_its_own_day():
    assert next_date("2027-01-30", "monthly", date(2027, 1, 30)) == date(2027, 2, 28)
    assert next_date("2027-01-30", "monthly", date(2027, 2, 28)) == date(2027, 3, 30)


def test_dst_moves_a_skipped_time_forward_and_fires_a_repeated_one_once():
    spring = occurrences(Rule("once"), date(2027, 3, 28), time(2, 30), ZONE, local(2027, 3, 27), local(2027, 3, 29))
    assert [(moment.hour, moment.minute) for moment in spring] == [(3, 30)]
    autumn = occurrences(Rule("daily"), date(2027, 10, 30), time(2, 30), ZONE, local(2027, 10, 30), local(2027, 11, 1))
    assert [moment.isoformat() for moment in autumn] == [
        "2027-10-30T02:30:00+02:00",
        "2027-10-31T02:30:00+02:00",
    ]


def test_a_once_rule_has_no_next_after_it_passed():
    rule = Rule("once")
    assert next_occurrence(rule, date(2026, 12, 4), time(9), ZONE, local(2026, 12, 3)) == local(2026, 12, 4, 9)
    assert next_occurrence(rule, date(2026, 12, 4), time(9), ZONE, local(2026, 12, 4, 9)) is None


def test_quiet_hours_across_midnight():
    assert in_quiet_hours(local(2026, 12, 4, 23, 30), QUIET, ZONE)
    assert in_quiet_hours(local(2026, 12, 5, 7, 59), QUIET, ZONE)
    assert not in_quiet_hours(local(2026, 12, 5, 8, 0), QUIET, ZONE)
    assert not in_quiet_hours(local(2026, 12, 5, 22, 59), QUIET, ZONE)
    assert quiet_end(local(2026, 12, 4, 23, 30), QUIET, ZONE) == local(2026, 12, 5, 8)
    assert quiet_end(local(2026, 12, 5, 3, 0), QUIET, ZONE) == local(2026, 12, 5, 8)


@pytest.mark.parametrize(
    "spec",
    [
        {"kind": "days", "every": 0},
        {"kind": "weekly", "weekdays": [7]},
        {"kind": "monthly", "day": 32},
        {"kind": "yearly", "day": 1, "month": 13},
        {"kind": "hourly"},
        {"kind": "weekly"},
    ],
)
def test_a_rule_out_of_range_is_refused(spec):
    with pytest.raises(ValueError, match=r"\w"):
        Rule.parse(spec)


def test_a_rule_survives_its_json():
    rule = Rule.parse({"kind": "weekly", "weekdays": [4, 0, 2], "every": 1})
    assert Rule.from_json(rule.to_json()) == rule == Rule("weekly", weekdays=(0, 2, 4))


# ---- a lead before each occurrence (#265) ----------------------------------------------------------------------------
def fired(rule, start, lead, first, last, at=time(9)):
    after = place(first, time(0), ZONE)
    until = place(last, time(23, 59), ZONE)
    return [moment.date() for moment in occurrences(rule, start, at, ZONE, after, until, lead=lead)]


def test_a_lead_fires_that_many_days_before_each_occurrence_across_month_ends():
    got = fired(Rule("monthly", day=1), date(2028, 1, 30), 2, date(2028, 1, 1), date(2028, 4, 30))
    assert got == [date(2028, 1, 30), date(2028, 2, 28), date(2028, 3, 30), date(2028, 4, 29)]


def test_a_monthly_31st_with_a_lead_comes_before_each_months_last_day():
    got = fired(Rule("monthly", day=31), date(2027, 1, 29), 2, date(2027, 1, 1), date(2027, 5, 31))
    assert got == [date(2027, 1, 29), date(2027, 2, 26), date(2027, 3, 29), date(2027, 4, 28), date(2027, 5, 29)]


def test_a_lead_firing_on_a_clock_change_day_keeps_its_local_time():
    after, until = place(date(2027, 3, 1), time(0), ZONE), place(date(2027, 3, 31), time(0), ZONE)
    (moment,) = occurrences(Rule("monthly", day=30), date(2027, 3, 28), time(9), ZONE, after, until, lead=2)
    assert (moment.date(), moment.time(), moment.utcoffset().total_seconds()) == (date(2027, 3, 28), time(9), 7200)


def test_next_occurrence_with_a_lead_is_the_next_occurrences_firing():
    rule = Rule("weekly", weekdays=(3,))
    found = next_occurrence(rule, date(2027, 1, 12), time(9), ZONE, local(2027, 1, 13, 10), lead=2)
    assert found == local(2027, 1, 19, 9)


def test_occurrence_for_is_the_first_rule_date_on_or_after_the_day():
    rule = Rule("monthly", day=1)
    assert occurrence_for(rule, date(2027, 1, 30), 2, date(2027, 1, 30)) == date(2027, 2, 1)
    assert occurrence_for(rule, date(2027, 1, 30), 2, date(2027, 2, 1)) == date(2027, 2, 1)
    assert occurrence_for(Rule("once"), date(2027, 3, 4), 1, date(2027, 3, 4)) == date(2027, 3, 5)


@pytest.mark.parametrize(
    ("rule", "start", "gap"),
    [
        (Rule("daily"), date(2027, 1, 1), 1),
        (Rule("weekly", weekdays=(0, 1)), date(2027, 1, 4), 1),
        (Rule("weekly", weekdays=(3,)), date(2027, 1, 7), 7),
        (Rule("weeks", every=2), date(2027, 1, 7), 14),
        (Rule("days", every=3), date(2027, 1, 7), 3),
        (Rule("monthly", day=1), date(2027, 1, 1), 28),
        (Rule("months", every=1), date(2027, 1, 31), 28),
        (Rule("yearly", day=1, month=3), date(2027, 3, 1), 365),
        (Rule("once"), date(2027, 1, 1), None),
    ],
)
def test_smallest_gap(rule, start, gap):
    assert smallest_gap(rule, start) == gap


@pytest.mark.parametrize(
    ("spec", "start", "words"),
    [
        ({"kind": "once"}, date(2027, 3, 1), "once"),
        ({"kind": "daily"}, date(2027, 3, 1), "daily"),
        ({"kind": "days", "every": 1}, date(2027, 3, 1), "daily"),
        ({"kind": "days", "every": 60}, date(2027, 3, 1), "every 60 days"),
        ({"kind": "weekly", "weekdays": [0, 3]}, date(2027, 3, 1), "weekly on Monday, Thursday"),
        ({"kind": "weekly", "every": 2, "weekdays": [4]}, date(2027, 3, 1), "every 2 weeks on Friday"),
        ({"kind": "weeks", "every": 3}, date(2027, 3, 1), "every 3 weeks on Monday"),
        ({"kind": "monthly", "day": 11}, date(2027, 3, 1), "monthly on day 11"),
        ({"kind": "months", "every": 3}, date(2027, 3, 15), "every 3 months on day 15"),
        ({"kind": "yearly", "day": 3, "month": 9}, date(2027, 3, 1), "yearly on 3 September"),
        ({"kind": "weeks", "every": 1}, date(2027, 3, 1), "weekly on Monday"),
        ({"kind": "months", "every": 1}, date(2027, 3, 15), "monthly on day 15"),
    ],
)
def test_a_rule_says_itself_in_words(spec, start, words):
    assert Rule.parse(spec).words(start) == words

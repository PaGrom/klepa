"""Stage 4a: when a reminder comes, in the family's zone, across months, leap years and clock changes."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from klepa_core.recurrence import Rule, in_quiet_hours, next_occurrence, occurrences, quiet_end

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


def test_a_monthly_day_31_skips_months_without_it():
    found = days(Rule("monthly", day=31), until=local(2027, 5, 1))
    assert found == ["2026-12-31", "2027-01-31", "2027-03-31"]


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

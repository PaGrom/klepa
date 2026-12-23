"""What only shows when a thing opened again (#828), several people (#825), "right now" (#800) and a new repeat meet."""

from datetime import timedelta

import pytest

from helpers import OWNER
from test_both_are_reminded import BOTH, HOURLY, MINE, THEIRS, TUESDAY, came, planned, press
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, loose  # noqa: F401  (box is a fixture)

DAILY = {"repeat": {"kind": "daily"}}
WEDNESDAY = TUESDAY + timedelta(days=1)
THURSDAY = TUESDAY + timedelta(days=2)
EVENING = {"time": "18:00"}


def said(answers):
    return [(one["status"], one.get("for")) for one in answers["reminders"]]


def test_the_next_day_ends_one_from_before_the_repeat(box):  # noqa: F811
    """Two messages came every hour, one for each day, and `done` ended only one of them."""
    planned(box, [THEIRS | HOURLY, THEIRS | HOURLY | EVENING])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1"} | DAILY)
    _, before = came(box, WEDNESDAY.replace(hour=18, minute=5))
    assert came(box, WEDNESDAY.replace(hour=21, minute=30))[1] == before + 3
    call(box, "done", {"id": "i1", "date": "2027-01-20"})
    _, before = came(box, WEDNESDAY.replace(hour=22, minute=0))
    assert came(box, THURSDAY.replace(hour=17, minute=55))[1] == before


@pytest.mark.parametrize("way", ["press", "done"])
def test_nobody_is_reminded_on_of_a_day_before_the_repeat(box, way):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY | EVENING])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1"} | DAILY)
    came(box, WEDNESDAY.replace(hour=18, minute=30))
    if way == "press":
        press(box, "member")
    else:
        call(box, "done", {"id": "i1", "date": "2027-01-20"})
    before = came(box, WEDNESDAY.replace(hour=18, minute=35))
    assert came(box, THURSDAY.replace(hour=17, minute=55)) == before


def test_a_day_opened_again_after_the_next_came_does_not_come_beside_it(box):  # noqa: F811
    planned(box, [THEIRS | HOURLY, THEIRS | HOURLY | EVENING])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1"} | DAILY)
    came(box, TUESDAY.replace(hour=20))
    call(box, "done", {"id": "i1", "date": "2027-01-19"})
    came(box, WEDNESDAY.replace(hour=18, minute=5))
    call(box, "done", {"id": "i1", "date": "2027-01-19", "undo": True})
    _, before = came(box, WEDNESDAY.replace(hour=18, minute=10))
    assert came(box, WEDNESDAY.replace(hour=21, minute=30))[1] == before + 3


def test_one_that_goes_on_is_seen_and_so_stays_in_a_new_set(box):  # noqa: F811
    """Only what was still to come its first time was shown: named "beside those that stay", the set lost the person
    who was being reminded every hour, and nobody was told."""
    planned(box, [MINE | HOURLY, THEIRS | HOURLY | {"time": "17:00"}])
    came(box, TUESDAY.replace(hour=9, minute=30))
    [thing] = loose(box)
    assert [(one["for"], one["next"]["time"]) for one in thing["reminders"]] == [
        (["Owner"], "10:00"),
        (["Member"], "17:00"),
    ]


def test_who_is_left_without_a_reminder_is_said(box):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY | {"time": "17:00"}])
    came(box, TUESDAY.replace(hour=9, minute=30))
    answers = call(box, "plan", {"id": "i1", "remind": [THEIRS | HOURLY | EVENING]})
    assert ("taken off", ["Owner"]) in said(answers)
    assert ("taken off", ["Member"]) not in said(answers)


@pytest.mark.parametrize("way", ["done", "drop"])
def test_what_was_over_is_not_brought_back_by_an_undo(box, way):  # noqa: F811
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    press(box, "owner")
    turn(box, OWNER, "run-2", "and Member at 12", 11)
    both = [MINE | HOURLY, THEIRS | HOURLY | {"time": "12:00"}]
    answers = call(box, "plan", {"id": "i1", "remind": both}, run_id="run-2")
    assert [status for status, _ in said(answers)] == ["ended", "set"]
    came(box, TUESDAY.replace(hour=10 if way == "drop" else 12, minute=30))
    call(box, way, {"id": "i1"}, run_id="run-2")
    call(box, way, {"id": "i1", "undo": True}, run_id="run-2")
    mine, theirs = came(box, TUESDAY.replace(hour=16))
    assert mine == 1
    assert theirs >= 3


def test_one_that_goes_on_under_a_new_repeat_is_not_called_ended(box):  # noqa: F811
    planned(box, [BOTH | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    answers = call(box, "plan", {"id": "i1"} | DAILY)
    [one] = answers["reminders"]
    assert (one["status"], one["when"]["time"]) == ("comes again", "10:00")
    assert "does not repeat" in one["say"]
    assert "no reminder now" not in answers["say"]
    assert came(box, TUESDAY.replace(hour=11, minute=30)) == (3, 3)


def test_made_daily_with_the_same_set_today_goes_on_until_done(box):  # noqa: F811
    planned(box, [BOTH | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    answers = call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY]} | DAILY)
    assert [status for status, _ in said(answers)] == ["set", "comes again"]
    before = came(box, TUESDAY.replace(hour=11, minute=30))
    assert before == (3, 3)
    press(box, "member")
    assert came(box, WEDNESDAY.replace(hour=8, minute=55)) == before
    assert came(box, WEDNESDAY.replace(hour=10, minute=30)) == (5, 5)


def test_made_daily_with_another_time_the_old_one_goes(box):  # noqa: F811
    planned(box, [BOTH | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY | EVENING]} | DAILY)
    assert came(box, TUESDAY.replace(hour=17, minute=55)) == (1, 1)


def test_moved_away_what_still_came_today_is_said_to_stop(box):  # noqa: F811
    planned(box, [BOTH | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    monthly = {"repeat": {"kind": "monthly", "day": 19}, "date": "2027-02-19"}
    answers = call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY]} | monthly)
    assert ("taken off", ["Owner", "Member"]) in said(answers)
    assert came(box, TUESDAY.replace(hour=17, minute=55)) == (1, 1)

"""What only shows when a thing opened again (#828), several people (#825), "right now" (#800) and a new repeat meet."""

from datetime import timedelta

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_both_are_reminded import BOTH, HOURLY, MINE, THEIRS, TUESDAY, came, planned, press
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import WAITS, a_letter
from test_one_message import press as press_set
from test_plan_tools import box, loose, texts  # noqa: F401  (box is a fixture)

DAILY = {"repeat": {"kind": "daily"}}
WEDNESDAY = TUESDAY + timedelta(days=1)
THURSDAY = TUESDAY + timedelta(days=2)
EVENING = {"time": "18:00"}
MONTHLY = {"repeat": {"kind": "monthly", "day": 19}}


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
    assert ("stopped", ["Owner", "Member"]) in said(answers)
    assert came(box, TUESDAY.replace(hour=17, minute=55)) == (1, 1)


def test_adding_a_person_to_the_set_as_shown_doubles_nobody(box):  # noqa: F811
    """The old one and its daily twin were shown side by side; named so, the twin was set twice, for good."""
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY]} | DAILY)
    [thing] = loose(box)
    assert [one["next"]["days_from_today"] for one in thing["reminders"]] == [1]
    assert [(one["for"], one["next"]["time"]) for one in thing["still_coming"]["now"]] == [(["Owner"], "10:00")]
    shown = [MINE | {"time": one["time"], "comes_again": one["comes_again"]} for one in thing["reminders"]]
    call(box, "plan", {"id": "i1", "remind": [*shown, *shown, THEIRS | HOURLY | EVENING]})
    assert came(box, TUESDAY.replace(hour=11, minute=30)) == (3, 0)  # today's goes on
    mine, _ = came(box, WEDNESDAY.replace(hour=8, minute=55))
    assert came(box, WEDNESDAY.replace(hour=9, minute=30))[0] == mine + 1


@pytest.mark.parametrize("left", [[], [THEIRS | HOURLY | EVENING]])
def test_todays_goes_with_the_person_it_was_for(box, left):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY | EVENING])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY, THEIRS | HOURLY | EVENING]} | DAILY)
    answers = call(box, "plan", {"id": "i1", "remind": left})
    assert [status for status, _ in said(answers)].count("taken off") == (1 if left else 0)
    assert came(box, WEDNESDAY.replace(hour=12))[0] == 1


def test_one_that_goes_on_can_be_named_as_shown(box):  # noqa: F811
    """At a time Core chose it was refused, "that time has passed"; and until done was read back as three times."""
    planned(box, [MINE | HOURLY | {"part": "morning"}])
    came(box, TUESDAY.replace(hour=11, minute=30))
    [one] = loose(box)[0]["reminders"]
    assert one["comes_again"] == HOURLY["comes_again"]
    shown = MINE | {"time": one["time"], "comes_again": one["comes_again"]}
    before, _ = came(box, TUESDAY.replace(hour=11, minute=35))
    answers = call(box, "plan", {"id": "i1", "remind": [shown, THEIRS | HOURLY | EVENING]})
    assert [status for status, _ in said(answers)] == ["set"]
    assert came(box, TUESDAY.replace(hour=17, minute=55))[0] >= before + 5


def test_the_next_day_marked_done_ends_the_one_before_the_repeat(box):  # noqa: F811
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY, THEIRS | HOURLY | EVENING]} | DAILY)
    came(box, WEDNESDAY.replace(hour=8, minute=30))
    call(box, "done", {"id": "i1", "date": "2027-01-20", "hours": "all"})
    mine, _ = came(box, WEDNESDAY.replace(hour=18, minute=10))
    assert came(box, THURSDAY.replace(hour=8, minute=55))[0] == mine


@pytest.mark.parametrize("way", ["done", "drop"])
def test_opened_by_another_what_was_over_stays_over(box, way):  # noqa: F811
    """The one still to come opened the thing, not the new one: an undo brought the ticked one back."""
    set_so = [MINE | HOURLY, THEIRS | HOURLY | EVENING]
    planned(box, set_so)
    came(box, TUESDAY.replace(hour=9, minute=30))
    press(box, "owner")
    turn(box, OWNER, "run-2", "and Member at 12", 11)
    call(box, "plan", {"id": "i1", "remind": [*set_so, THEIRS | HOURLY | {"time": "12:00"}]}, run_id="run-2")
    came(box, TUESDAY.replace(hour=12, minute=30))
    call(box, way, {"id": "i1"}, run_id="run-2")
    call(box, way, {"id": "i1", "undo": True}, run_id="run-2")
    assert came(box, TUESDAY.replace(hour=22))[0] == 1


@pytest.mark.parametrize("again", [{}, MONTHLY])
def test_the_offer_of_a_monthly_one_can_be_taken(box, again):  # noqa: F811
    """On their yes it was refused: today's time had passed."""
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1"} | MONTHLY)
    answers = call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY]} | again)["reminders"]
    assert [(one["status"], one["when"]["date"]) for one in answers] == [
        ("set", "2027-02-19"),
        ("comes again", "2027-01-19"),
    ]
    assert came(box, TUESDAY.replace(hour=11, minute=30))[0] == 3


def test_the_next_months_early_one_named_anew_still_comes_soon(box):  # noqa: F811
    """Only the day it was told of is left out, not every later one."""
    early = MINE | {"days_before": 1, "time": "10:00"}
    planned(box, [early])
    came(box, TUESDAY - timedelta(hours=13))
    call(box, "plan", {"id": "i1"} | MONTHLY)
    came(box, TUESDAY.replace(month=2, day=18, hour=10, minute=30), step=60)
    [one] = call(box, "plan", {"id": "i1", "remind": [early]})["reminders"]
    assert (one["status"], one["when"]["date"]) == ("set", "2027-02-18")


def test_one_dropped_beside_another_of_theirs_is_not_said_to_leave_them_without(box):  # noqa: F811
    planned(box, [THEIRS | HOURLY, THEIRS | HOURLY | EVENING])
    came(box, TUESDAY.replace(hour=9, minute=30))
    answers = call(box, "plan", {"id": "i1", "remind": [THEIRS | HOURLY | EVENING]} | DAILY)
    assert [one for one in said(answers) if one[0] in ("stopped", "taken off")] == [("stopped", ["Member"])]


def test_a_person_is_said_to_be_left_without_once(box):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY | EVENING])
    came(box, TUESDAY.replace(hour=9, minute=30))
    weekly = {"repeat": {"kind": "weekly", "weekdays": ["tue"]}}
    call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY, THEIRS | HOURLY | EVENING]} | weekly)
    answers = call(box, "plan", {"id": "i1", "remind": [THEIRS | HOURLY | EVENING]})
    assert [one for one in said(answers) if one[0] in ("stopped", "taken off")] == [("taken off", ["Owner"])]


@pytest.mark.parametrize(
    ("was", "named", "goes_on"),
    [
        (MINE, MINE | HOURLY, ["Owner"]),
        (BOTH | HOURLY, MINE | HOURLY, ["Owner", "Member"]),
        (MINE | HOURLY, MINE | {"comes_again": {"every": "hour", "times": 5}}, ["Owner"]),
    ],
)
def test_made_monthly_in_other_words_todays_goes_on(box, was, named, goes_on):  # noqa: F811
    """The new one began with the next month, and the old one of today stopped, with no word of it."""
    planned(box, [was])
    came(box, TUESDAY.replace(hour=9, minute=30))
    answers = call(box, "plan", {"id": "i1", "remind": [named]} | MONTHLY)["reminders"]
    assert [one["when"]["date"] for one in answers if one["status"] == "set"] == ["2027-02-19"]
    assert "taken off" not in str(answers)
    assert "stopped" not in str(answers)
    mine, theirs = came(box, TUESDAY.replace(hour=11, minute=30))
    assert (mine, theirs) == (3, 3 if "Member" in goes_on else 0)


@pytest.mark.parametrize("times", [None, 4])
def test_the_new_repeat_of_the_message_holds_for_todays_too(box, times):  # noqa: F811
    """ "Monthly, until I pay": today's too; "monthly, four times at the most": today's hourly one ends as well."""
    counted = {"comes_again": {"every": "hour", "times": 4}}
    was, named = (MINE | counted, MINE | HOURLY) if times is None else (MINE | HOURLY, MINE | counted)
    planned(box, [was])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [named]} | MONTHLY)
    assert came(box, TUESDAY.replace(hour=20, minute=30))[0] == (12 if times is None else 5)


def test_a_person_added_beside_one_shown_apart_stops_nothing(box):  # noqa: F811
    """The view says never to name it in the set; the set without it took it off."""
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1"} | DAILY)
    answers = call(box, "plan", {"id": "i1", "remind": [THEIRS | HOURLY | EVENING]})
    assert ("comes again", ["Owner"]) in said(answers)
    assert came(box, TUESDAY.replace(hour=11, minute=30)) == (3, 0)


def test_another_time_for_the_daily_one_ends_todays_old_time(box):  # noqa: F811
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY]} | DAILY)
    answers = call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY | EVENING]})
    assert ("stopped", ["Owner"]) in said(answers)
    assert came(box, TUESDAY.replace(hour=17, minute=55)) == (1, 0)
    assert came(box, TUESDAY.replace(hour=18, minute=5)) == (2, 0)


def test_a_yes_that_says_nothing_of_how_leaves_todays_as_it_was(box):  # noqa: F811
    """The default of three times was taken for their wish: five had come, so today's ended."""
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=14, minute=30))
    [offer] = call(box, "plan", {"id": "i1"} | MONTHLY)["reminders"]
    was = {"days_before": 0, "time": "09:00", "for": ["Owner"]} | HOURLY
    assert offer["was"] == was
    [apart] = loose(box)[0]["still_coming"]["now"]
    assert apart["was"] == was
    call(box, "plan", {"id": "i1", "remind": [MINE]})
    before, _ = came(box, TUESDAY.replace(hour=14, minute=35))
    assert came(box, TUESDAY.replace(hour=20, minute=30))[0] == before + 6


@pytest.mark.parametrize("pressed", [True, False])
@pytest.mark.parametrize("cadence", [HOURLY, {"comes_again": {"every": "hour", "times": 1}}])
def test_a_repeat_that_waits_for_the_press_leaves_todays(box, pressed, cadence):  # noqa: F811
    planned(box, [THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    params = {"id": "i1", "text": "pay the big school", "remind": [THEIRS | cadence]} | MONTHLY
    assert WAITS in [one["status"] for one in call(box, "plan", params, run_id="run-3")["reminders"]]
    came(box, TUESDAY.replace(hour=11, minute=45))
    if pressed:
        press_set(box)
    assert came(box, TUESDAY.replace(hour=14, minute=30)) == (0, 6)


def test_the_author_hears_that_todays_was_changed(box):  # noqa: F811
    planned(box, [THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    turn(box, MEMBER, "run-9", "monthly, twice at the most", 30)
    twice = {"comes_again": {"every": "hour", "times": 2}}
    call(box, "plan", {"id": "i1", "remind": [MINE | twice]} | MONTHLY, run_id="run-9")
    assert [chat for chat, _ in texts(box[0].conn, "reminder_c")] == [OWNER]


WEEKLY = {"repeat": {"kind": "weekly", "weekdays": ["tue"]}}


@pytest.mark.parametrize("who", [MINE, THEIRS])
def test_the_early_one_of_the_next_day_leaves_an_open_day_alone(box, who):  # noqa: F811
    """Another day of the thing is another thing to do: this week's is not done by hearing of the next."""
    early = who | {"days_before": 6, "time": "10:30", "comes_again": {"every": "hour", "times": 2}}
    planned(box, [MINE | HOURLY, early], **WEEKLY)
    before = came(box, WEDNESDAY.replace(hour=10, minute=20))
    after = came(box, WEDNESDAY.replace(hour=14, minute=20))
    news = (after[0] - before[0], after[1] - before[1])
    assert news == ((7, 0) if who is MINE else (4, 3))


def test_moved_to_a_time_that_passed_the_earlier_one_goes_on_at_once(box):  # noqa: F811
    """Its next time is next week's: nothing to wait for today."""
    planned(box, [MINE | HOURLY | {"days_before": 1, "time": "19:00"}, MINE | HOURLY], **WEEKLY)
    before, _ = came(box, TUESDAY.replace(hour=10, minute=20))
    call(box, "plan", {"id": "i1", "time": "08:30"})
    assert came(box, TUESDAY.replace(hour=14, minute=20))[0] >= before + 3


def test_who_was_not_told_today_is_asked_about_today(box):  # noqa: F811
    planned(box, [MINE | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    with pytest.raises(ToolRefused, match="has passed"):
        call(box, "plan", {"id": "i1", "remind": [THEIRS | HOURLY]} | MONTHLY)


def test_an_early_one_taken_into_the_repeat_as_shown_stays_early(box):  # noqa: F811
    """The offer did not say that it came the day before: named so, it came on the day itself every month."""
    early = BOTH | HOURLY | {"days_before": 1, "time": "10:00"}
    planned(box, [early, THEIRS | HOURLY | {"days_before": 1, "time": "10:30"}])
    came(box, TUESDAY - timedelta(hours=13))
    answers = call(box, "plan", {"id": "i1"} | MONTHLY)["reminders"]
    [offer] = [one["was"] for one in answers if one.get("reminder") == 1 and "was" in one]
    assert offer["for"] == ["Owner", "Member"]  # also who hears of it from another just now
    named = offer | {"for": "both"}
    answers = call(box, "plan", {"id": "i1", "remind": [named]})["reminders"]
    assert [one["when"]["date"] for one in answers if one["status"] == "set"] == ["2027-02-18"]

"""A reminder asked for of a thing that is over comes: one added opens the thing again, as a move does."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import TODAY, WAITS, a_letter, press, sent
from test_plan_tools import at, box, remind, rows  # noqa: F401  (box is a fixture)
from test_tools import store

NOW = TODAY | {"time": "now"}
SIX = {"id": "i1", "remind": [{"for": "member", "time": "18:00"}]}


def over(box, how, who="member"):  # noqa: F811
    """Told at 9:00 and over since: told once, or ticked; the person writes again at 9:30."""
    turn(box, OWNER, "run-1", "tell Member now", 10)
    remind(box, NOW | {"for": who} | ({"until_done": False} if how == "told once" else {}))
    assert len(sent(box)) == 1
    if how == "ticked":
        call(box, "done", {"id": "i1"})
    assert state(box) == "done"
    turn(box, OWNER, "run-2", "and remind Member of it at 18:00", 11)
    at(box, 2027, 1, 15, 9, 30)


def state(box):  # noqa: F811
    return rows(box[0].conn, "SELECT state FROM item")[0][0]


@pytest.mark.parametrize("how", ["told once", "ticked"])
def test_one_added_comes(box, how):  # noqa: F811
    over(box, how)
    assert call(box, "plan", SIX, run_id="run-2")["reminders"][0]["status"] == "set"
    assert state(box) == "open"
    at(box, 2027, 1, 15, 17, 55)
    assert len(sent(box, 0)) == 1  # nothing of what was over comes again with it
    at(box, 2027, 1, 15, 18, 0)
    assert len(sent(box)) == 2


@pytest.mark.parametrize("how", ["told once", "ticked"])
def test_one_added_by_a_press_comes(box, how):  # noqa: F811
    over(box, how, "me")
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    assert WAITS in [one["status"] for one in call(box, "plan", SIX, run_id="run-3")["reminders"]]
    assert state(box) == "done"  # nothing is open for a question nobody answered
    press(box)
    at(box, 2027, 1, 15, 18, 0)
    assert [chat for chat, _ in sent(box, 0) if chat == MEMBER] == [MEMBER]


def test_one_that_comes_again_is_to_do_again(box):  # noqa: F811
    over(box, "told once")
    hourly = {"for": "member", "comes_again": {"every": "hour", "until_done": True}}
    call(box, "plan", {"id": "i1", "todo": True, "remind": [hourly]}, run_id="run-2")
    assert state(box) == "open"
    at(box, 2027, 1, 15, 10, 31)
    assert len(sent(box)) == 2
    assert call(box, "done", {"id": "i1"}, run_id="run-2")["status"] == "done"
    at(box, 2027, 1, 15, 12, 0)
    assert len(sent(box)) == 2


def test_a_change_that_brings_nothing_leaves_it_over(box):  # noqa: F811
    over(box, "told once")
    call(box, "plan", {"id": "i1", "kind": "task"}, run_id="run-2")
    assert state(box) == "done"


def test_a_repeats_day_already_done_stays_done(box):  # noqa: F811
    turn(box, OWNER, "run-1", "vitamins every day", 10)
    call(box, "plan", {"text": "vitamins", "date": "2027-01-15", "time": "09:10", "repeat": {"kind": "daily"},
                       "remind": [{"for": "member"}]})  # fmt: skip
    at(box, 2027, 1, 15, 9, 10)
    call(box, "done", {"id": "i1"})
    before = len(sent(box))
    also = [{"for": "member"}, {"for": "member", "time": "18:00"}]
    call(box, "plan", {"id": "i1", "remind": also})
    at(box, 2027, 1, 15, 18, 5)
    assert len(sent(box)) == before
    at(box, 2027, 1, 16, 18, 5)
    assert len(sent(box, 0)) > before


def ticked_early(box, who="me", **more):  # noqa: F811
    """To be told at 18:00, and marked done at 9:30."""
    turn(box, OWNER, "run-1", "remind me at 18:00", 10)
    remind(box, TODAY | {"time": "18:00", "for": who} | more)
    turn(box, OWNER, "run-2", "done. And remind me again", 11)
    at(box, 2027, 1, 15, 9, 30)
    call(box, "done", {"id": "i1"}, run_id="run-2")


def told(box, *moment):  # noqa: F811
    """How many went out by then."""
    at(box, 2027, 1, 15, *moment)
    return len(sent(box, 0))


def test_one_named_again_beside_the_one_added_is_said_to_come(box):  # noqa: F811
    """It was called ended, and came."""
    ticked_early(box)
    both = [{"for": "me", "time": "18:00"}, {"for": "me", "time": "20:00"}]
    answers = call(box, "plan", {"id": "i1", "remind": both}, run_id="run-2")["reminders"]
    assert sorted((one["status"], one["when"]["time"]) for one in answers) == [("kept", "18:00"), ("set", "20:00")]
    assert told(box, 18, 0) == 1


def test_one_added_alone_takes_the_place_of_the_old(box):  # noqa: F811
    ticked_early(box)
    call(box, "plan", {"id": "i1", "remind": [{"for": "me", "time": "20:00"}]}, run_id="run-2")
    assert told(box, 19, 0) == 0
    assert told(box, 20, 0) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"remind": [{"for": "me", "time": "18:00"}]},
        {"remind": [{"for": "me", "time": "18:00", "comes_again": {"every": "day", "until_done": True}}]},
        {"todo": True},
    ],
)
def test_its_own_reminder_asked_for_again_comes(box, change):  # noqa: F811
    ticked_early(box, **({"until_done": False} if "todo" in change else {}))
    [answer] = call(box, "plan", {"id": "i1"} | change, run_id="run-2")["reminders"]
    assert answer["status"] in ("kept", "changed")
    assert told(box, 18, 0) == 1


def test_a_press_brings_back_only_what_it_was_for(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me at 18:00", 10)
    remind(box, TODAY | {"time": "18:00", "for": "me"})
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    both = [{"for": "me", "time": "18:00"}, {"for": "member", "time": "20:00"}]
    call(box, "plan", {"id": "i1", "remind": both}, run_id="run-3")
    call(box, "done", {"id": "i1"}, run_id="run-3")
    press(box)
    before = told(box, 17, 0)
    assert told(box, 19, 30) == before
    assert told(box, 20, 0) == before + 1


def test_a_press_after_the_thing_was_dropped_says_so(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me at 18:00", 10)
    remind(box, TODAY | {"time": "18:00", "for": "me"})
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    assert WAITS in [one["status"] for one in call(box, "plan", SIX, run_id="run-3")["reminders"]]
    call(box, "drop", {"id": "i1"}, run_id="run-3")
    press(box)
    [text] = [
        str(row[0])
        for row in rows(box[0].conn, "SELECT payload FROM outbound WHERE idempotency_key LIKE 'reminder_not_set:%'")
    ]
    assert "dropped" in text
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(0,)]


@pytest.mark.parametrize(
    ("repeat", "comes"), [({"kind": "daily"}, "2027-01-16"), ({"kind": "weekly", "weekdays": ["fri"]}, "2027-01-22")]
)
def test_one_more_of_a_repeat_done_today_says_its_next_day(box, repeat, comes):  # noqa: F811
    turn(box, OWNER, "run-1", "vitamins", 10)
    vitamins = {"text": "vitamins", "date": "2027-01-15", "time": "09:10", "repeat": repeat}
    call(box, "plan", vitamins | {"remind": [{"for": "member"}]})
    at(box, 2027, 1, 15, 9, 10)
    call(box, "done", {"id": "i1"})
    also = [{"for": "member"}, {"for": "member", "time": "18:00"}]
    answers = call(box, "plan", {"id": "i1", "remind": also})["reminders"]
    [added] = [one for one in answers if one["status"] == "set"]
    assert (added["when"]["date"], added["when"]["time"]) == (comes, "18:00")
    assert "then" not in added


def test_dropped_and_brought_back_it_is_as_it_was_before_the_drop(box):  # noqa: F811
    """The mark of the day it was first done on made it done again."""
    ticked_early(box)
    call(box, "plan", {"id": "i1", "date": "2027-01-16", "remind": [{"for": "me", "time": "18:00"}]}, run_id="run-2")
    call(box, "drop", {"id": "i1"}, run_id="run-2")
    call(box, "drop", {"id": "i1", "undo": True}, run_id="run-2")
    assert state(box) == "open"
    at(box, 2027, 1, 16, 18, 0)
    assert len(sent(box, 0)) == 1


def test_one_with_a_lead_opens_the_things_own_day(box):  # noqa: F811
    turn(box, OWNER, "run-1", "the trip on the 20th", 10)
    trip = {"text": "the trip", "date": "2027-01-20", "remind": [{"for": "me"}]}
    call(box, "plan", trip)
    call(box, "done", {"id": "i1"})
    assert rows(box[0].conn, "SELECT occurrence FROM item_done") == [("2027-01-20",)]
    call(box, "plan", {"id": "i1", "remind": [{"for": "me", "days_before": 2, "time": "18:00"}]})
    assert rows(box[0].conn, "SELECT occurrence FROM item_done") == []
    at(box, 2027, 1, 18, 18, 0)
    assert len(sent(box, 0)) == 1


def test_a_document_opens_nothing_and_is_told_so(fb):  # noqa: F811
    ticked_early(fb)
    store(fb[0].conn, "r1", "owner", "letter.pdf")
    filing_run(fb[0].conn, "r1")
    with pytest.raises(ToolRefused, match="is over"):
        fcall(fb, "plan", {"id": "i1", "remind": [{"for": "me", "days_before": 0, "part": "evening"}]})
    assert state(fb) == "done"

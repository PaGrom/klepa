"""A reminder asked for of a thing that is over comes: one added opens the thing again, as a move does."""

import pytest

from helpers import MEMBER, OWNER
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import TODAY, WAITS, a_letter, sent
from test_plan_tools import at, box, remind, rows  # noqa: F401  (box is a fixture)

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
    button = box[0].conn.execute("SELECT * FROM button_action ORDER BY rowid DESC").fetchone()
    assert box[0].reminders.pressed(button, "owner")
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

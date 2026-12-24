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


def test_a_monthly_things_paid_months_stay_paid_when_it_moves(box):  # noqa: F811
    """It began as a one-off whose early reminder had come: moved with the thing, that one made it a one-off again and
    took the marks of every month away."""
    turn(box, OWNER, "run-1", "the rent on the 16th", 10)
    call(box, "plan", {"text": "pay the rent", "date": "2027-01-16", "remind": [{"for": "me"}]})
    call(box, "plan", {"id": "i1", "remind": [{"for": "me"}, {"for": "me", "days_before": 1}]})
    at(box, 2027, 1, 15, 19, 0)
    assert len(sent(box, 60)) == 1
    call(box, "plan", {"id": "i1", "repeat": {"kind": "monthly", "day": 16}})
    call(box, "done", {"id": "i1", "date": "2027-01-16"})
    paid = rows(box[0].conn, "SELECT occurrence FROM item_done ORDER BY occurrence")
    assert len(paid) == 1
    call(box, "plan", {"id": "i1", "date": "2027-01-18"})
    assert rows(box[0].conn, "SELECT occurrence FROM item_done ORDER BY occurrence") == paid
    [(rule,)] = rows(box[0].conn, "SELECT rule FROM item")
    assert "monthly" in rule


def test_one_with_no_day_left_is_said_to_be_over_and_goes_on_with_a_later_end(box):  # noqa: F811
    turn(box, OWNER, "run-1", "vitamins until today", 10)
    vitamins = {"text": "vitamins", "date": "2027-01-15", "time": "10:00", "until": "2027-01-15"}
    call(box, "plan", vitamins | {"repeat": {"kind": "daily"}, "remind": [{"for": "me"}]})
    call(box, "done", {"id": "i1"})
    answers = call(box, "plan", {"id": "i1", "text": "vitamin D", "remind": [{"for": "me", "time": "18:00"}]})
    assert [one["status"] for one in answers["reminders"]] == ["ended"]
    assert told(box, 18, 5) == 0
    call(box, "plan", {"id": "i1", "until": "2027-01-20"})
    at(box, 2027, 1, 16, 18, 0)
    assert len(sent(box, 0)) == 1


def test_one_that_waits_for_the_press_keeps_what_it_replaces(box):  # noqa: F811
    """The answer says that it stays until the press."""
    turn(box, OWNER, "run-1", "remind Member at 18:00", 10)
    remind(box, TODAY | {"time": "18:00", "for": "member"})
    call(box, "done", {"id": "i1"})
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    entries = [{"for": "member", "time": "19:00"}, {"for": "me", "time": "20:00"}]
    big = {"id": "i1", "text": "order a big dinner", "remind": entries}  # another text needs the press
    answers = call(box, "plan", big, run_id="run-3")["reminders"]
    assert [one["status"] for one in answers if "stays as it was" in str(one.get("say"))] == [WAITS]
    assert told(box, 18, 0) == 1


def test_a_new_time_says_of_each_reminder_that_comes_again(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me at 18:00 of the call at 17:00", 10)
    call(box, "plan", {"text": "the call", "date": "2027-01-16", "time": "17:00",
                       "remind": [{"for": "me", "days_before": 1, "time": "16:00"}, {"for": "me"}]})  # fmt: skip
    call(box, "done", {"id": "i1"})
    answers = call(box, "plan", {"id": "i1", "time": "19:00"})["reminders"]
    assert sorted((one["status"], one["when"]["time"]) for one in answers) == [("kept", "16:00"), ("moved", "19:00")]


def test_a_document_does_not_make_a_thing_that_is_over_to_do(fb):  # noqa: F811
    over(fb, "told once")
    store(fb[0].conn, "r1", "owner", "letter.pdf")
    filing_run(fb[0].conn, "r1")
    with pytest.raises(ToolRefused, match="is over"):
        fcall(fb, "plan", {"id": "i1", "todo": True})


def rent(box, **again):  # noqa: F811
    """Due on the 16th, told of the day before, which has come at 10:00."""
    turn(box, OWNER, "run-1", "the rent on the 16th", 10)
    early = {"for": "me", "days_before": 1, "time": "10:00"} | again
    call(box, "plan", {"text": "pay the rent", "date": "2027-01-16", "remind": [early, {"for": "me"} | again]})
    at(box, 2027, 1, 15, 10, 0)
    assert len(sent(box, 60)) == 1
    at(box, 2027, 1, 15, 10, 30)
    return [early, {"for": "me"} | again]


MONTHLY = {"repeat": {"kind": "monthly", "day": 16}}


@pytest.mark.parametrize("first", [{}, MONTHLY])
def test_the_day_before_named_again_comes_every_month(box, first):  # noqa: F811
    """Once told as a one-off, it was called ended however often it was asked for."""
    both = rent(box)
    if not first:
        call(box, "plan", {"id": "i1"} | MONTHLY)
    call(box, "plan", {"id": "i1", "remind": both} | first)
    call(box, "done", {"id": "i1", "date": "2027-01-16"})
    before = len(sent(box))
    at(box, 2027, 2, 15, 10, 0)
    assert len(sent(box, 0)) == before + 1


def test_made_monthly_the_one_that_came_is_said_not_to_repeat(box):  # noqa: F811
    rent(box)
    answers = call(box, "plan", {"id": "i1"} | MONTHLY)["reminders"]
    assert [(one["status"], "offer" in str(one.get("say"))) for one in answers] == [
        ("moved", False),
        ("comes again", True),
    ]


def test_moved_a_monthly_thing_ends_what_came_before_it_repeated(box):  # noqa: F811
    """It stood for a day the thing no longer has, so no done ended it: it came every hour for days."""
    rent(box, comes_again={"every": "hour", "until_done": True})
    call(box, "plan", {"id": "i1"} | MONTHLY)
    call(box, "plan", {"id": "i1", "date": "2027-01-18"})
    before = len(sent(box))
    assert told(box, 20, 0) == before
    at(box, 2027, 1, 17, 12, 0)
    assert len(sent(box)) == before


def test_a_press_with_no_day_left_sets_and_takes_nothing(box):  # noqa: F811
    turn(box, OWNER, "run-1", "vitamins until today", 10)
    vitamins = {"text": "vitamins", "date": "2027-01-15", "time": "18:00", "until": "2027-01-15"}
    call(box, "plan", vitamins | {"repeat": {"kind": "daily"}, "remind": [{"for": "me"}]})
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    also = [{"for": "me"}, {"for": "member"}]
    assert WAITS in [
        one["status"] for one in call(box, "plan", {"id": "i1", "remind": also}, run_id="run-3")["reminders"]
    ]
    before = rows(box[0].conn, "SELECT id, state FROM reminder")
    call(box, "done", {"id": "i1"}, run_id="run-3")
    press(box)
    assert rows(box[0].conn, "SELECT id, state FROM reminder") == before


def test_of_a_thing_that_stays_over_nothing_is_said_to_stay(box):  # noqa: F811
    ticked_early(box, "member")
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    big = {"id": "i1", "text": "order a big dinner", "remind": [{"for": "member", "time": "19:00"}]}
    answers = call(box, "plan", big, run_id="run-3")["reminders"]
    assert state(box) == "done"
    assert "stays as it was" not in str(answers)


@pytest.mark.parametrize("text", [{}, {"text": "pay the big rent"}])
def test_after_a_letter_the_set_named_anew_loses_no_one_their_reminder(box, text):  # noqa: F811
    """The old one was cancelled at once and the new one waited for a press."""
    hourly = {"for": "member", "comes_again": {"every": "hour", "until_done": True}}
    turn(box, OWNER, "run-1", "remind Member of the rent on the 16th", 10)
    early, own = hourly | {"days_before": 1, "time": "10:00"}, hourly | {"time": "10:00"}
    call(box, "plan", {"text": "pay the rent", "date": "2027-01-16", "remind": [early, own]})
    at(box, 2027, 1, 15, 10, 0)
    assert len(sent(box, 60)) == 1
    call(box, "plan", {"id": "i1"} | MONTHLY)
    turn(box, OWNER, "run-3", "what does the letter say? And the day before at 12:00", 12)
    a_letter(box)
    both = [early | {"time": "12:00"}, own]
    answers = call(box, "plan", {"id": "i1", "remind": both} | text, run_id="run-3")["reminders"]
    assert (WAITS in [one["status"] for one in answers]) is bool(text)  # another text needs the press
    before = len(sent(box))
    at(box, 2027, 1, 15, 12, 5)
    assert len(sent(box)) > before


def weekly_class(box):  # noqa: F811
    turn(box, OWNER, "run-1", "the class on the 16th", 10)
    both = [{"for": "me", "days_before": 1, "time": "10:00"}, {"for": "me", "time": "10:00"}]
    call(box, "plan", {"text": "the class", "date": "2027-01-16", "todo": False, "remind": both})
    at(box, 2027, 1, 15, 10, 0)
    assert len(sent(box, 60)) == 1
    return both, {"repeat": {"kind": "weekly", "weekdays": ["sat"]}}


@pytest.mark.parametrize("off", [True, False])
def test_what_came_before_the_repeat_is_not_woken_by_todo(box, off):  # noqa: F811
    _, weekly = weekly_class(box)
    call(box, "plan", {"id": "i1"} | weekly)
    if off:
        call(box, "plan", {"id": "i1", "remind": []})
    call(box, "plan", {"id": "i1", "todo": True})
    before = len(sent(box))
    assert told(box, 15, 0) == before


def test_one_set_anew_is_not_offered_at_the_next_repeat(box):  # noqa: F811
    both, weekly = weekly_class(box)
    call(box, "plan", {"id": "i1", "remind": both} | weekly)
    answers = call(box, "plan", {"id": "i1", "repeat": {"kind": "weekly", "every": 2, "weekdays": ["sat"]}})
    assert "ended" not in [one["status"] for one in answers["reminders"]]


def test_a_repeat_with_no_reminders_asked_for_offers_none(box):  # noqa: F811
    _, weekly = weekly_class(box)
    assert "offer" not in str(call(box, "plan", {"id": "i1", "remind": []} | weekly))


def test_made_a_bill_what_came_before_goes_too(box):  # noqa: F811
    rent(box, comes_again={"every": "hour", "until_done": True})
    call(box, "plan", {"id": "i1", "kind": "due", "nudge": True} | MONTHLY)
    assert rows(box[0].conn, "SELECT DISTINCT state FROM reminder") == [("cancelled",)]


def test_what_waits_to_be_replaced_is_not_woken_either(box):  # noqa: F811
    """Told once, it came every hour while its replacement waited for the press."""
    turn(box, OWNER, "run-1", "the class on the 16th, tell Member", 10)
    once = {"for": "member", "days_before": 1, "time": "10:00"}
    call(box, "plan", {"text": "the class", "date": "2027-01-16", "todo": False, "remind": [once]})
    at(box, 2027, 1, 15, 10, 0)
    assert len(sent(box, 60)) == 1
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    anew = {"text": "pay for the class", "todo": True, "remind": [once | {"time": "20:00"}]} | MONTHLY
    answers = call(box, "plan", {"id": "i1"} | anew, run_id="run-3")["reminders"]
    assert WAITS in [one["status"] for one in answers]
    assert told(box, 15, 0) == 1

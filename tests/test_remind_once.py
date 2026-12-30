"""#1240: a to-do's reminder that comes once. `times` of `comes_again` counts the repeats after the first time, so 0 is
once; what is told once is still to do until somebody says that it is done."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.asked import marked
from klepa_core.host.tools import ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import sent
from test_plan_tools import BILL, at, box, loose, owner, remind, rows  # noqa: F401  (box is a fixture)
from test_until_done import button, messages

ONCE = {"times": 0}
PAY = {"text": "pay the club", "date": "2027-01-16", "time": "10:00", "comes_again": ONCE}


def state(box):  # noqa: F811
    return rows(box[0].conn, "SELECT state, todo FROM item")[0]


def kept(box):  # noqa: F811
    return rows(box[0].conn, "SELECT until_done, again_every, again_times FROM reminder WHERE state <> 'cancelled'")


def came(box, *moments):  # noqa: F811
    for moment in moments:
        at(box, 2027, 1, *moment)
        sent(box)
    return len(sent(box, 0))


# ---- set, shown and changed --------------------------------------------------------------------------------------
@pytest.mark.parametrize("again", [ONCE, {"every": "day", "times": 0}])
def test_it_comes_once(box, again):  # noqa: F811
    owner(box)
    answer = remind(box, PAY | {"comes_again": again})
    assert (answer["status"], answer["comes_again"]) == ("set", ONCE)
    assert came(box, (16, 10, 0)) == 1
    assert came(box, (16, 11, 1), (16, 12, 1), (17, 10, 1), (18, 10, 1)) == 1


def test_it_is_still_to_do_after_it_came(box):  # noqa: F811
    """A one-off told once was over with its reminder, so an unpaid thing would have been marked done."""
    owner(box)
    remind(box, PAY)
    came(box, (16, 10, 0))
    assert state(box) == ("open", 1)
    [shown] = loose(box)
    assert shown["waits_done"] == "2027-01-16"
    assert call(box, "done", {"id": "i1"})["status"] == "done"
    assert state(box) == ("done", 1)


def test_one_missed_while_the_mac_was_off_is_still_to_do(box):  # noqa: F811
    owner(box)
    remind(box, PAY)
    assert came(box, (19, 10, 0)) == 0
    assert state(box) == ("open", 1)


def test_its_message_has_the_buttons(box):  # noqa: F811
    owner(box)
    remind(box, PAY)
    came(box, (16, 10, 0))
    [(key, _, _, buttons)] = messages(box[0].conn)
    assert len(buttons) == 2
    assert box[0].reminders.marked(button(box[0].conn, key, "reminder_done:"), "owner")
    assert state(box) == ("done", 1)


def test_put_off_it_comes_that_once_more(box):  # noqa: F811
    owner(box)
    remind(box, PAY)
    came(box, (16, 10, 0))
    [(key, *_)] = messages(box[0].conn)
    assert box[0].reminders.marked(button(box[0].conn, key, "reminder_later:"), "owner")
    assert came(box, (16, 11, 1), (16, 12, 2), (17, 10, 1)) == 2


def test_what_is_shown_can_be_passed_again(box):  # noqa: F811
    """Shown as nothing, it was read as the default: hourly, three times."""
    owner(box)
    remind(box, PAY)
    [shown] = loose(box)[0]["reminders"]
    assert shown["comes_again"] == ONCE
    before = kept(box)
    entry = {name: shown[name] for name in ("days_before", "time", "comes_again")}
    assert call(box, "plan", {"id": "i1", "remind": [entry]})["reminders"] == []
    assert kept(box) == before


def test_one_that_is_set_changes_to_once(box):  # noqa: F811
    owner(box)
    remind(box, PAY | {"comes_again": {"every": "day", "times": 2}})
    [changed] = call(box, "plan", {"id": "i1", "remind": [{"comes_again": ONCE}]})["reminders"]
    assert (changed["status"], changed["comes_again"]) == ("changed", ONCE)
    assert came(box, (16, 10, 0), (17, 10, 1)) == 1
    assert state(box) == ("open", 1)


def test_one_that_came_changes_to_once_and_comes_no_more(box):  # noqa: F811
    owner(box)
    remind(box, PAY | {"comes_again": {"every": "hour"}})
    came(box, (16, 10, 0))
    [changed] = call(box, "plan", {"id": "i1", "remind": [{"comes_again": ONCE}]})["reminders"]
    assert changed["applies"] == "now: it comes no more"
    assert came(box, (16, 11, 1)) == 1
    assert state(box) == ("open", 1)


def test_something_that_just_happens_takes_it_too(box):  # noqa: F811
    """It is told once anyway: what was asked for is what comes."""
    owner(box)
    answer = remind(box, PAY | {"until_done": False})
    assert (answer["status"], answer["comes_again"]) == ("set", None)
    assert came(box, (16, 10, 0)) == 1
    assert state(box) == ("done", 0)


def test_right_now_and_once(box):  # noqa: F811
    turn(box, OWNER, "run-1", "tell me now", 10)
    remind(box, {"text": "pay the club", "date": "2027-01-15", "time": "now", "comes_again": ONCE})
    assert len(sent(box)) == 1
    assert came(box, (15, 10, 1), (15, 11, 2)) == 1
    assert state(box) == ("open", 1)


def test_one_extra_beside_one_that_waits_has_no_buttons_of_its_own(box):  # noqa: F811
    """#866: as before, the other one asks whether it is done."""
    owner(box)
    call(box, "plan", {"text": "pay the club", "date": "2027-01-16",
                       "remind": [{"time": "10:00", "comes_again": ONCE}, {"time": "15:00"}]})  # fmt: skip
    came(box, (16, 10, 0))
    assert [buttons for *_, buttons in messages(box[0].conn)] == [[]]


def test_one_beside_another_that_still_comes_again_has_no_buttons(box):  # noqa: F811
    """The first has come and is over as a reminder, but it asks again within the hour."""
    owner(box)
    call(box, "plan", {"text": "pay the club", "date": "2027-01-16",
                       "remind": [{"time": "10:00"}, {"time": "10:30", "comes_again": ONCE}]})  # fmt: skip
    came(box, (16, 10, 0), (16, 10, 30))
    assert [len(buttons) for *_, buttons in messages(box[0].conn)] == [2, 0]


def test_one_whose_other_reminder_has_come_its_last_time_has_the_buttons(box):  # noqa: F811
    """Nothing else asks any more, and the buttons of the first are a week old."""
    owner(box)
    before, once = {"time": "10:00", "days_before": 7}, {"time": "10:00", "comes_again": ONCE}
    call(box, "plan", {"text": "pay the club", "date": "2027-01-23", "remind": [before, once]})
    came(box, (16, 10, 0), (16, 11, 1), (16, 12, 2), (16, 13, 3), (23, 10, 0))
    assert [len(buttons) for *_, buttons in messages(box[0].conn)][-1] == 2


@pytest.mark.parametrize("repeat", [{}, {"repeat": {"kind": "daily"}}])
def test_one_for_somebody_whom_nothing_else_asks_has_the_buttons(box, repeat):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me until it is paid, and Member once", 10)
    until_done = {"every": "hour", "until_done": True}
    call(box, "plan", {"text": "pay the club", "date": "2027-01-16", "remind": [
        {"time": "10:00", "for": "me", "comes_again": until_done},
        {"time": "10:00", "for": "member", "comes_again": ONCE}]} | repeat)  # fmt: skip
    came(box, (16, 10, 0))
    assert sorted((chat, len(buttons)) for _, chat, _, buttons in messages(box[0].conn)) == [(OWNER, 2), (MEMBER, 2)]


def test_right_now_and_once_then_moved_is_once_at_its_new_time(box):  # noqa: F811
    turn(box, OWNER, "run-1", "tell me now", 10)
    remind(box, {"text": "pay the club", "date": "2027-01-15", "time": "now", "comes_again": ONCE})
    assert len(sent(box)) == 1
    [moved] = call(box, "plan", {"id": "i1", "date": "2027-01-18", "time": "10:00"})["reminders"]
    assert moved["comes_again"] == ONCE
    assert came(box, (18, 10, 0), (18, 11, 1), (18, 12, 2)) == 2


def test_right_now_then_moved_and_made_a_to_do_comes_as_a_to_do_does(box):  # noqa: F811
    """What just happens is told once: that was no word about how a to-do comes."""
    turn(box, OWNER, "run-1", "tell me now", 10)
    remind(box, {"text": "pay the club", "date": "2027-01-15", "time": "now", "until_done": False, "kind": "event"})
    assert len(sent(box)) == 1
    [moved] = call(box, "plan", {"id": "i1", "date": "2027-01-18", "time": "10:00", "todo": True})["reminders"]
    assert moved["comes_again"] == {"every": "hour", "times": 3}


def test_right_now_and_once_of_a_thing_with_reminders_of_its_own(box):  # noqa: F811
    """`times` 0 is no wish for one that comes again: that would be the thing itself, changed, and nothing sent."""
    turn(box, OWNER, "run-1", "remind me of the plants tomorrow", 10)
    plants = {"text": "water the plants", "date": "2027-01-16", "time": "18:00"}
    call(box, "plan", plants | {"todo": True, "remind": [{}]})
    turn(box, OWNER, "run-2", "remind me of the plants now, once", 11)
    call(box, "plan", {"text": "water the plants", "date": "2027-01-15", "todo": True,
                       "remind": [{"time": "now", "comes_again": ONCE}]}, run_id="run-2")  # fmt: skip
    assert len(sent(box)) == 1
    assert came(box, (15, 11, 2), (15, 12, 3)) == 1


# ---- how often it comes, said ------------------------------------------------------------------------------------
def test_the_answer_says_how_often_it_comes_in_all(box):  # noqa: F811
    """Klepa set one repeat and said that there was none."""
    owner(box)
    one = remind(box, PAY | {"comes_again": {"every": "day", "times": 1}})
    assert one["repeats"] == "1 after the first time, 2 times in all, unless done before"
    [changed] = call(box, "plan", {"id": "i1", "remind": [{"comes_again": {"every": "day", "times": 4}}]})["reminders"]
    assert changed["repeats"] == "4 after the first time, 5 times in all, unless done before"
    for again in (ONCE, {"until_done": True}, None):
        assert "repeats" not in remind(box, PAY | {"text": f"pay {again}", "comes_again": again})


def test_a_number_that_was_passed_is_not_closed_unseen(box):  # noqa: F811
    """The words written with the call may say it wrongly, so the model reads the answer first (#789)."""
    owner(box)
    for again, plain in ((ONCE, True), ({"every": "hour", "times": 1}, False)):
        asked = {"text": f"pay {again}", "date": "2027-01-16", "time": "10:00", "remind": [{"comes_again": again}]}
        answer = marked("plan", asked, call(box, "plan", asked))
        assert ("as_asked" in str(answer)) is plain


@pytest.mark.parametrize("times", [-1, True, "0", 1.5])
def test_a_refusal_says_what_the_number_counts(box, times):  # noqa: F811
    owner(box)
    says = r"times counts the repeats after the first time: 0 is once, until_done: true has no end"
    with pytest.raises(ToolRefused, match=says):
        remind(box, PAY | {"comes_again": {"times": times}})


def test_once_and_until_done_is_refused(box):  # noqa: F811
    owner(box)
    with pytest.raises(ToolRefused, match="not both"):
        remind(box, PAY | {"comes_again": {"times": 0, "until_done": True}})


# ---- the whole of it: a bill with a morning line -----------------------------------------------------------------
THIRTEENTH = {"id": "i1", "nudge": False, "remind": [{"days_before": 1, "time": "10:00", "comes_again": ONCE}]}


def a_bill(box):  # noqa: F811
    owner(box)
    call(box, "plan", BILL | {"nudge": True})
    turn(box, OWNER, "run-2", "remind me once on the 19th if I have not said it is paid, not every morning", 11)
    return call(box, "plan", THIRTEENTH, run_id="run-2")


def test_a_bill_is_reminded_of_once_and_not_each_morning_in_one_call(box):  # noqa: F811
    answer = a_bill(box)
    [made] = answer["reminders"]
    assert (made["status"], made["when"]["date"], made["comes_again"]) == ("set", "2027-01-19", ONCE)
    assert rows(box[0].conn, "SELECT nudge, state FROM item") == [(0, "open")]
    assert came(box, (19, 10, 0), (19, 11, 1), (20, 10, 1), (21, 10, 1)) == 1
    assert loose(box, "run-2")[0]["waits_done"] == "2027-01-20"
    assert call(box, "done", {"id": "i1"}, run_id="run-2")["occurrence"] == "2027-01-20"
    at(box, 2027, 2, 19, 10, 0)
    assert len(sent(box)) == 2  # the next month's


def test_a_bill_that_is_paid_before_is_not_reminded_of(box):  # noqa: F811
    a_bill(box)
    call(box, "done", {"id": "i1", "date": "2027-01-20"}, run_id="run-2")
    assert came(box, (19, 10, 0), (20, 10, 0)) == 0


def test_a_bill_with_its_morning_line_still_takes_no_reminders(box):  # noqa: F811
    owner(box)
    call(box, "plan", BILL | {"nudge": True})
    for more in ({}, {"nudge": True}):
        with pytest.raises(ToolRefused, match=r"reminded every morning until paid; .* nudge: false with remind"):
            call(box, "plan", {"id": "i1", "remind": [{}]} | more)

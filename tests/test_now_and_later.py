"""#866: "now and once more today at 20:00" is about one thing. The model plans the second time as a new thing of the
same words; it is one more reminder of the thing that is there, as when it is planned by the thing's id."""

import json

import pytest

from helpers import MEMBER, OWNER
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_now_once_more import HOURLY, items, kept
from test_one_message import TODAY, WAITS, press, sent
from test_own_words_no_press import DAILY, STEERED, TOMORROW, UNDATED, a_thing, pending
from test_plan_tools import at, box, loose, remind, rows  # noqa: F401  (box is a fixture)

SAID = "Remind her about dinner now and once more today at 20:00"
EIGHT = {"for": "member", "time": "20:00"}
AT_EIGHT = {"text": "order dinner", "date": "2027-01-15", "time": "20:00", "todo": False, "remind": [EIGHT]}
BOTH = {"text": "order dinner", "date": "2027-01-15", "remind": [{"for": "member", "time": "now"}, EIGHT]}


def plan(box, params=AT_EIGHT, run_id="run-2", **more):  # noqa: F811
    return call(box, "plan", params | more, run_id=run_id)


def leads(box):  # noqa: F811
    return rows(
        box[0].conn,
        "SELECT item_id, days_before, at_time, until_done FROM reminder WHERE state = 'active' ORDER BY id",
    )


# ---- the shape the model used ------------------------------------------------------------------------------------
def test_as_the_model_planned_it(box):  # noqa: F811
    a_thing(box, SAID, TOMORROW)
    assert remind(box, UNDATED, run_id="run-2")["status"] == "set"
    answer = plan(box)
    assert (answer["status"], answer["id"]) == ("planned", "i1")
    assert [one["status"] for one in answer["reminders"]] == ["set"]
    assert "stay as they were" in answer["say"]
    assert pending(box) == 0
    assert len(sent(box)) == 1
    assert leads(box) == [(1, 0, "10:00", 1), (1, 1, "20:00", 0)]  # told once, as the call has it
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]
    assert items(box) == [(1, "open"), (2, "done")]
    at(box, 2027, 1, 15, 20, 0)
    assert [chat for chat, _ in sent(box, 1)] == [MEMBER, MEMBER]
    assert items(box)[0] == (1, "open")
    at(box, 2027, 1, 16, 10, 0)
    assert len(sent(box, 1)) == 3


def test_of_an_event(box):  # noqa: F811
    """As the thing was on the test install."""
    a_thing(box, SAID, TOMORROW | {"todo": False})
    remind(box, UNDATED | {"todo": False}, run_id="run-2")
    assert plan(box)["id"] == "i1"
    at(box, 2027, 1, 15, 20, 0)
    assert len(sent(box, 1)) == 2  # the now's own seconds are over too
    assert items(box)[0] == (1, "open")


def test_both_in_one_call(box):  # noqa: F811
    a_thing(box, SAID, TOMORROW)
    answer = plan(box, BOTH)
    assert (answer["status"], answer["id"]) == ("planned", "i1")
    assert [one["status"] for one in answer["reminders"]] == ["set", "set"]
    assert pending(box) == 0
    assert len(sent(box)) == 1
    assert [one[:3] for one in leads(box)] == [(1, 0, "10:00"), (1, 1, "20:00")]
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]


@pytest.mark.parametrize("params", [AT_EIGHT, BOTH])
def test_of_a_thing_of_today(box, params):  # noqa: F811
    """It asked whether to change the time, though they had said "once more"."""
    a_thing(box, SAID)
    if params is AT_EIGHT:
        remind(box, UNDATED, run_id="run-2")
    answer = plan(box, params)
    assert (answer["status"], answer["id"]) == ("planned", "i1")
    assert pending(box) == 0
    assert len(sent(box)) == 1
    assert kept(box) == [(1, "17:00"), (1, "20:00")]


@pytest.mark.parametrize("todo", [{}, {"todo": True}])
@pytest.mark.parametrize("day", ["2027-01-15", "2027-01-16"])
def test_once_more_is_once(box, day, todo):  # noqa: F811
    """It came every hour, and once more the next morning; a to-do nobody marked done stays one."""
    a_thing(box, SAID, TODAY | {"date": day, "time": "10:00"})
    remind(box, UNDATED, run_id="run-2")
    plan(box, AT_EIGHT | todo)
    for hour, minute in ((19, 30), (20, 0), (21, 1), (22, 2), (32, 1)):  # the last is 8:01 the next morning
        at(box, 2027, 1, 15 + hour // 24, hour % 24, minute)
        sent(box, 0)
    came = "SELECT f.repeats, f.next_repeat_at FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
    assert rows(box[0].conn, came + "WHERE r.at_time = '20:00'") == [(0, None)]
    assert items(box)[0] == (1, "open")


def test_once_more_beside_one_that_comes_every_hour(box):  # noqa: F811
    """One message at that hour, and it goes on coming every hour (#871)."""
    a_thing(box, SAID, TODAY | {"time": "17:00"} | HOURLY)
    remind(box, UNDATED, run_id="run-2")
    plan(box)
    assert len(sent(box)) == 1
    for hour, count in ((17, 2), (18, 3), (19, 4), (20, 5), (21, 6), (22, 7)):
        at(box, 2027, 1, 15, hour, 1)
        assert len(sent(box, 0)) == count
    call(box, "done", {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 16, 9, 0)
    assert len(sent(box, 0)) == 7


def test_once_more_between_its_own_repeats_ends_none_of_them(box):  # noqa: F811
    """The to-do fell silent after it, open as it was."""
    a_thing(box, SAID, TODAY | {"time": "17:00"})
    remind(box, UNDATED, run_id="run-2")
    plan(box, AT_EIGHT | {"time": "18:30", "remind": [EIGHT | {"time": "18:30"}]})
    assert len(sent(box)) == 1
    for hour, minute, count in ((17, 1, 2), (18, 1, 3), (18, 31, 4), (19, 1, 5), (20, 1, 6), (21, 1, 6), (22, 1, 6)):
        at(box, 2027, 1, 15, hour, minute)
        assert len(sent(box, 0)) == count


def test_once_more_at_the_hour_of_a_repeat_is_one_message(box):  # noqa: F811
    """The repeat gives way, and none of the three is lost."""
    a_thing(box, SAID, TODAY | {"time": "17:00"})
    remind(box, UNDATED, run_id="run-2")
    plan(box, AT_EIGHT | {"time": "18:00", "remind": [EIGHT | {"time": "18:00"}]})
    assert len(sent(box)) == 1
    for hour, count in ((17, 2), (18, 3), (19, 4), (20, 5), (21, 6), (22, 6)):
        at(box, 2027, 1, 15, hour, 1)
        assert len(sent(box, 0)) == count


SPAN = TODAY | {"time": "17:00", "until": "2027-01-20", "todo": False}


@pytest.mark.parametrize(("thing", "day"), [(SPAN, 17), (TODAY | {"time": "17:00"} | DAILY, 15)])
@pytest.mark.parametrize("before", [True, False])
def test_both_in_one_call_beside_what_keeps_its_own_times(box, thing, day, before):  # noqa: F811
    """One "now" for each message, and once more is once here too."""
    a_thing(box, SAID, thing)
    at(box, 2027, 1, day, 9, 30)
    had = len(sent(box, 0))
    if before:
        remind(box, UNDATED, run_id="run-2")
    plan(box, BOTH | {"date": f"2027-01-{day}"})
    assert pending(box) == 0
    assert len(sent(box)) == had + 1
    new = "SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'reminder:%'"
    for hour in (10, 11, 12, 13):
        at(box, 2027, 1, day, hour, 31)
        assert len(sent(box, 0)) == had + 1
    count = box[0].conn.execute(new).fetchone()[0]
    assert plan(box, BOTH | {"date": f"2027-01-{day}"})["status"] == "already there"
    assert box[0].conn.execute(new).fetchone()[0] == count
    at(box, 2027, 1, day, 20, 0)
    sent(box, 0)
    assert [state for ident, state in items(box) if ident != 1 and state == "open"] == []


def test_a_to_do_whose_reminders_are_all_told_once_is_still_to_do_after_the_last(box):  # noqa: F811
    """#1240: it asks once, and it is over when somebody says so."""
    a_thing(box, SAID, TODAY | {"time": "17:00"})
    box[0].conn.execute("UPDATE reminder SET until_done = 0")
    at(box, 2027, 1, 15, 17, 0)
    sent(box, 0)
    assert items(box)[0] == (1, "open")


def test_once_more_said_to_come_every_hour(box):  # noqa: F811
    a_thing(box, "remind her now, and from 20:00 every hour until it is done", TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    plan(box, AT_EIGHT | {"todo": True, "remind": [EIGHT | HOURLY]})
    assert (1, 1, "20:00", 1) in leads(box)


def test_of_days_that_have_begun_it_is_its_own_with_no_press(box):  # noqa: F811
    """A reminder comes on the first day of a thing of several, or before it."""
    a_thing(box, SAID, TODAY | {"time": "17:00", "until": "2027-01-20", "todo": False})
    at(box, 2027, 1, 17, 9, 30)
    assert remind(box, UNDATED, run_id="run-2")["id"] == "i1"
    answer = plan(box, date="2027-01-17")
    assert answer["reminders"][0]["status"] == "set"
    assert pending(box) == 0


def test_of_a_day_between_now_and_the_things(box):  # noqa: F811
    a_thing(box, "remind her now and once more on Sunday", TOMORROW | {"date": "2027-01-19"})
    remind(box, UNDATED, run_id="run-2")
    assert plan(box, date="2027-01-17")["id"] == "i1"
    assert (1, 2, "20:00", 0) in leads(box)


def test_for_the_person_alone(box):  # noqa: F811
    a_thing(box, "remind me now and once more at 20:00", TOMORROW | {"for": "me"})
    remind(box, UNDATED | {"for": "me"}, run_id="run-2")
    assert plan(box, remind=[{"time": "20:00"}])["id"] == "i1"
    assert len(loose(box, "run-2")) == 1


def test_after_a_now_that_every_hour_was_said_of(box):  # noqa: F811
    """That one was planned by the thing's id."""
    a_thing(box, "remind her now, every hour until it is done, and once more at 20:00", TOMORROW)
    entries = [{"for": "member", "time": "now", "days_before": 1} | HOURLY, {"for": "member", "time": "10:00"}]
    call(box, "plan", {"id": "i1", "remind": entries}, run_id="run-2")
    assert plan(box)["id"] == "i1"
    assert pending(box) == 0


# ---- made twice, and the limit -----------------------------------------------------------------------------------
@pytest.mark.parametrize("params", [AT_EIGHT, BOTH])
def test_called_twice_it_is_one(box, params):  # noqa: F811
    a_thing(box, SAID, TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    plan(box, params)
    answer = plan(box, params)
    assert (answer["status"], answer["id"]) == ("already there", "i1")
    assert "Ask nothing" in answer["say"]
    assert len(sent(box)) == 1
    assert kept(box) == [(1, "10:00"), (1, "20:00")]


def test_a_time_the_thing_has_already(box):  # noqa: F811
    a_thing(box, SAID, TODAY | {"time": "20:00"})
    assert plan(box, BOTH)["status"] == "planned"
    assert len(sent(box)) == 1
    assert kept(box) == [(1, "20:00")]


def test_the_fourth_waits(box):  # noqa: F811
    a_thing(box, SAID, TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    said = [plan(box, time=time, remind=[EIGHT | {"time": time}])["reminders"][0]["status"]
            for time in ("12:00", "13:00", "14:00")]  # fmt: skip
    assert said == ["set", "set", WAITS]
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]
    press(box)
    assert (1, 1, "14:00", 0) in leads(box)


# ---- whose words -------------------------------------------------------------------------------------------------
def test_one_nobody_asked_for_waits_and_belongs_to_the_thing(box):  # noqa: F811
    a_thing(box, STEERED, TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    assert plan(box)["reminders"][0]["status"] == WAITS
    assert plan(box)["status"] == "already there"  # one question
    assert pending(box) == 2
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]
    assert sent(box) == []


def test_at_night_it_asks_and_the_yes_sets_it(box):  # noqa: F811
    a_thing(box, "remind her now and once more at 23:30", TOMORROW)
    late = {"time": "23:30", "remind": [EIGHT | {"time": "23:30"}]}
    remind(box, UNDATED, run_id="run-2")
    assert plan(box, **late)["status"] == "not_set"
    turn(box, OWNER, "run-3", "yes", 13)
    late["remind"][0]["night"] = True
    answer = plan(box, run_id="run-3", **late)
    assert (answer["id"], answer["reminders"][0]["status"]) == ("i1", "set")
    assert (1, "23:30") in kept(box)


def test_both_in_one_call_at_night_send_nothing_before_the_yes(box):  # noqa: F811
    """The call is made again as it was after the yes: a now sent before would come twice."""
    a_thing(box, "remind her now and once more at 23:30", TOMORROW)
    late = json.loads(json.dumps(BOTH).replace("20:00", "23:30"))
    assert plan(box, late)["status"] == "not_set"
    assert sent(box) == []


# ---- what is a thing of its own ----------------------------------------------------------------------------------
def test_in_another_message_the_same_words_with_a_day_are_a_new_thing(box):  # noqa: F811
    a_thing(box, "remind her now", TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    turn(box, OWNER, "run-3", "Remind Member today at 20:00 to order dinner", 13)
    assert plan(box, run_id="run-3")["id"] not in ("i1", "i2")


def test_with_no_now_in_the_message_neither(box):  # noqa: F811
    a_thing(box, "Remind Member today at 20:00 to order dinner", TOMORROW)
    assert plan(box)["id"] == "i2"


@pytest.mark.parametrize(
    "other",
    [
        {"text": "order dinner 2"}, {"date": "2027-01-18"}, {"again": True}, {"private": True},
        {"remind": [EIGHT | {"for": "me"}]},
        {"repeat": {"kind": "daily"}},
    ],
)  # fmt: skip
def test_what_says_something_else_is_not_it(box, other):  # noqa: F811
    a_thing(box, SAID, TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    before = leads(box)
    assert plan(box, **other).get("id") != "i1"
    assert [one for one in leads(box) if one[0] == 1] == [one for one in before if one[0] == 1]


def test_a_thing_made_by_this_very_message_keeps_its_two(box):  # noqa: F811
    """#645: two times of a new thing are two things."""
    turn(box, OWNER, "run-1", "remind Member to order dinner now and at 20:00", 10)
    remind(box, UNDATED)
    assert plan(box, run_id="run-1")["id"] == "i2"


# ---- a thing that repeats ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("params", [AT_EIGHT, BOTH])
@pytest.mark.parametrize("day", ["2027-01-15", "2027-01-16"])
def test_beside_a_repeat_the_extra_time_is_its_own_with_no_press(box, params, day):  # noqa: F811
    """An extra time of a repeat is an item of its own, as plan says: the repeat's own times stay as they are."""
    a_thing(box, SAID, TODAY | {"date": day, "time": "17:00"} | DAILY)
    if params is AT_EIGHT:
        remind(box, UNDATED, run_id="run-2")
    answer = plan(box, params)
    assert answer["status"] == "planned"
    assert answer["id"] != "i1"
    assert pending(box) == 0
    assert plan(box, params)["status"] == "already there"
    assert len(sent(box)) == 1
    assert [time for _, time in kept(box)] == ["17:00", "20:00"]
    assert rows(box[0].conn, "SELECT json_extract(rule, '$.kind') FROM reminder WHERE at_time = '20:00'") == [("once",)]

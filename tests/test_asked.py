"""#789: which changes were done exactly as asked, so that the words the model wrote with them may go out. Judged on
what the tools really answer; a change with anything to tell has no mark, and the model answers after it."""

import json
import re
from datetime import datetime
from pathlib import Path

import pytest

import klepa_core.host as host
from helpers import MEMBER, OWNER
from klepa_core.host.asked import CHECKS, MARK, SAID, marked
from klepa_core.host.instruction import ANSWER_NOW
from klepa_core.host.matter_tools import MEANT, SAID_DONE_ITEM
from klepa_core.host.tools import TOOLS, ToolRefused
from klepa_core.modules.budget import ANSWER_NOW_TOOL_TOKENS, tokens
from test_memory_tools import PERMIT, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box, owner, waiting  # noqa: F401  (box is a fixture)

DAY = {"text": "Go to the dentist", "date": "2027-01-16", "todo": False}  # tomorrow
AT_NOON = {"days_before": 1, "time": "12:00"}


def asked(stand, tool, params):
    answer = call(stand, tool, params)
    return MARK in marked(tool, params | {"_klepa": {}}, answer), answer


@pytest.mark.parametrize(
    "params",
    [
        DAY | {"time": "15:00", "remind": [AT_NOON]},
        DAY | {"time": "15:00", "remind": [{"days_before": 0}, AT_NOON | {"for": "me"}]},  # at its own time
        DAY | {"remind": [{"time": "09:00"}]},
        DAY
        | {
            "date": "2027-01-15",
            "todo": True,
            "remind": [{"time": "12:00", "comes_again": {"times": 0}}],
        },
        DAY | {"repeat": {"kind": "weekly", "weekdays": ["sat"]}, "until": "2027-02-27", "remind": [{"time": "10:00"}]},
        # a later day of this week, its weekday held against the date before the change (#902)
        DAY | {"date": "Sun 2027-01-17", "time": "15:00", "remind": [AT_NOON, {}]},
        DAY | {"date": "2027-01-21 Thursday", "remind": [{"time": "10:00"}]},
    ],
)
def test_a_new_thing_reminded_at_the_named_day_and_time_is_as_asked(box, params):  # noqa: F811
    owner(box)
    done, answer = asked(box, "plan", params)
    assert done, answer


@pytest.mark.parametrize(
    "params",
    [
        DAY | {"time": "15:00"},  # no reminder was made: "I will remind you" would be false
        DAY | {"remind": [{}]},  # Core chose the hour
        DAY | {"remind": [{"part": "evening"}]},
        # how often that is in all stands in the answer: one repeat was told as none (#1240)
        DAY | {"todo": True, "remind": [{"time": "12:00", "comes_again": {"every": "day", "times": 1}}]},
        DAY | {"date": "2027-01-15", "todo": True, "remind": [{"time": "now"}]},
        DAY | {"remind": [AT_NOON | {"for": "both"}]},  # somebody else is told
        DAY | {"private": True, "remind": [AT_NOON]},  # who sees it is to be said
        DAY | {"remind": [{"time": "23:30"}]},  # quiet hours: not set, and asked
        DAY | {"date": "2027-01-17", "remind": [AT_NOON]},  # a later day: "on Sunday" is right only if Core says so
        DAY | {"date": "Fri 2027-01-22", "remind": [{"time": "10:00"}]},  # "on Friday" is today as well
        DAY | {"date": "Sat 2027-01-23", "remind": [{"time": "10:00"}]},  # and "on Saturday" is tomorrow
        # which weekday its reminder is on is the model's reckoning again
        DAY | {"date": "Wed 2027-01-20", "remind": [{"days_before": 2, "time": "12:00"}]},
        # its first day is not the one the words may name
        DAY | {"repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{"time": "10:00"}]},
    ],
)
def test_a_new_thing_with_anything_to_tell_is_not(box, params):  # noqa: F811
    owner(box)
    done, answer = asked(box, "plan", params)
    assert not done, answer


def test_a_time_in_the_night_is_as_asked_once_the_person_answered_the_question_about_it(box):  # noqa: F811
    """The press says "at night all the same", and the answer to it says no more than that."""
    turn(box, OWNER, "run-1", "switch the boiler off tomorrow at 23:30", 10)
    late = DAY | {"text": "Switch the boiler off", "remind": [{"time": "23:30"}]}
    assert not asked(box, "plan", late)[0]
    turn(box, OWNER, "run-2", "yes, at night", 11)
    at_night = late | {"remind": [{"time": "23:30", "night": True}]}
    answer = call(box, "plan", at_night, run_id="run-2")
    assert MARK in marked("plan", at_night, answer), answer
    # one that nobody asked about is refused, whatever the call says; and another hour than the one named is told
    with pytest.raises(ToolRefused):
        call(box, "plan", at_night | {"text": "Look at the oven", "remind": [{"time": "02:00", "night": True}]},
             run_id="run-2")  # fmt: skip
    moved = answer["reminders"][0] | {"when": answer["reminders"][0]["when"] | {"time": "23:35"}}
    assert MARK not in marked("plan", at_night, answer | {"reminders": [moved]})


def test_a_thing_there_already_or_changed_is_not(box):  # noqa: F811
    owner(box)
    params = DAY | {"time": "15:00", "remind": [AT_NOON]}
    item = call(box, "plan", params)["id"]
    assert not asked(box, "plan", params)[0]
    assert not asked(box, "plan", {"id": item, "time": "16:00"})[0]
    call(box, "matter", {"title": "Teeth"})
    assert not asked(box, "plan", params | {"text": "Buy a brush", "matter": "m1"})[0]


def test_done_is_as_asked_for_the_day_named_or_the_one_that_came(box):  # noqa: F811
    owner(box)
    weekly = {"text": "Pay the rent", "date": "2027-01-20", "repeat": {"kind": "weekly", "weekdays": ["wed"]}}
    item = call(box, "plan", weekly)["id"]
    assert not asked(box, "done", {"id": item})[0]  # which day was Core's choice
    call(box, "done", {"id": item, "undo": True})
    assert asked(box, "done", {"id": item, "date": "2027-01-20"})[0]
    assert not asked(box, "done", {"id": item, "date": "2027-01-20"})[0]  # done already
    assert not asked(box, "done", {"id": item, "undo": True})[0]
    waiting(box[0].conn)
    [came] = [one["id"] for one in call(box, "matters", {})["loose"] if one["text"] == "pay the house bill"]
    done, answer = asked(box, "done", {"id": came})
    assert done, answer


def test_done_of_a_thing_with_one_day_needs_no_day_named(box):  # noqa: F811
    owner(box)
    item = call(box, "plan", {"text": "Renew the insurance", "date": "2027-01-20"})["id"]
    done, answer = asked(box, "done", {"id": item})
    assert done, answer
    told = marked("done", {"id": item}, answer)
    assert (MEANT in answer, MEANT in told, told["say"]) == (True, False, SAID)  # between Core's parts alone
    assert not asked(box, "done", {"id": item, "undo": True})[0]
    undated = call(box, "plan", {"text": "Call the plumber"})["id"]
    assert asked(box, "done", {"id": undated})[0]


@pytest.mark.parametrize(
    ("came", "sure"), [("2027-01-15T07:00:00+00:00", True), ("2027-01-13T07:00:00+00:00", False), (None, False)]
)
def test_done_of_a_repeat_is_as_asked_when_the_reminder_of_that_day_has_just_come(box, came, sure):  # noqa: F811
    """Its next day waits as well: whoever says "done" soon after a reminder means the day it was for."""
    owner(box)
    conn = box[0].conn
    daily = {"text": "Water the plants", "date": "2027-01-15", "repeat": {"kind": "daily"}, "remind": [{}]}
    item = call(box, "plan", daily)["id"]
    if came is not None:
        reminder = conn.execute("SELECT id FROM reminder").fetchone()[0]
        conn.execute(
            "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, item_occurrence) "
            "VALUES (?, 1, ?, ?, 'sent', 1, '2027-01-15')",
            (reminder, came, datetime.fromisoformat(came).timestamp()),
        )
    params = {"id": item}
    answer = call(box, "done", params)
    assert "next_open" in answer
    told = marked("done", params, answer)
    assert (MARK in told) is sure, answer
    if sure:
        assert told["say"] == SAID
    call(box, "done", {"id": item, "date": "2027-01-15", "undo": True})


RENT = {"text": "Pay the rent", "nudge": True}


@pytest.mark.parametrize(
    ("day", "late", "sure"),
    [
        (15, [], True),  # due today, the next one in a month, whose period is there too
        (17, [], True),  # in two days: asked for already
        (18, [], False),  # Klepa has not asked for it yet: which one was paid is not sure
        (10, ["2027-01-10"], True),  # late
        (10, ["2026-12-10", "2027-01-10"], False),  # two are late, and the oldest was closed: the other is to be named
        (20, ["2026-12-20"], False),  # the next is nearer than the late one
    ],
)
def test_paid_is_as_asked_when_one_period_alone_is_asked_for(box, day, late, sure):  # noqa: F811
    owner(box)
    bill = RENT | {"date": f"2027-01-{day}", "repeat": {"kind": "monthly", "day": day}}
    item = call(box, "plan", bill)["id"]
    for due_on in late:
        call(box, "plan", {"id": item, "period": {"due_on": due_on, "new": True}})
    done, answer = asked(box, "done", {"id": item})
    assert "closed" in answer
    assert done is sure, answer
    if sure:
        assert marked("done", {"id": item}, answer)["say"] == SAID


@pytest.mark.parametrize("second", ["2027-01-16", "2027-01-18", "2027-01-26"])
def test_paid_is_not_sure_while_a_second_bill_of_the_month_is_open(box, second):  # noqa: F811
    """#750: either may be the one that was paid, and the one left open is to be named."""
    owner(box)
    bill = RENT | {"date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}}
    item = call(box, "plan", bill)["id"]
    call(box, "plan", {"id": item, "period": {"due_on": second, "new": True}})
    done, answer = asked(box, "done", {"id": item})
    assert len(answer["open"]) == 2
    assert not done, answer
    assert asked(box, "done", {"id": item})[0] is False  # they may only say it again


def test_paid_of_a_weekly_bill_is_never_sure(box):  # noqa: F811
    owner(box)
    bill = RENT | {"date": "2027-01-15", "repeat": {"kind": "weekly", "weekdays": ["fri"]}}
    assert not asked(box, "done", {"id": call(box, "plan", bill)["id"]})[0]


def test_a_bill_that_repeats_no_more_has_its_late_periods_still(box):  # noqa: F811
    owner(box)
    bill = RENT | {"date": "2027-01-10", "repeat": {"kind": "monthly", "day": 10}}
    item = call(box, "plan", bill)["id"]
    for due_on in ("2026-12-10", "2027-01-10"):
        call(box, "plan", {"id": item, "period": {"due_on": due_on, "new": True}})
    call(box, "plan", {"id": item, "repeat": {"kind": "once"}})
    done, answer = asked(box, "done", {"id": item})
    assert answer["open"]
    assert not done, answer


def test_a_look_that_breaks_after_the_change_only_loses_the_mark(box, monkeypatch):  # noqa: F811
    """A tool that failed is called again, and would close the next period."""
    owner(box)

    def broken(*_):
        raise ValueError("a bug")

    monkeypatch.setattr("klepa_core.host.matter_tools._only_one_meant", broken)
    item = call(box, "plan", {"text": "Renew the insurance", "date": "2027-01-20"})["id"]
    done, answer = asked(box, "done", {"id": item})
    assert (answer["status"], done) == ("done", False)


def test_a_period_named_is_as_asked_and_a_receipt_alone_names_none(box):  # noqa: F811
    owner(box)
    bill = RENT | {"date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}}
    item = call(box, "plan", bill)["id"]
    [row] = [one["rows"][0]["row"] for one in call(box, "matters", {})["loose"]]
    assert asked(box, "done", {"id": item, "row": row})[0]
    assert not asked(box, "done", {"id": item, "row": row})[0]  # done already
    paid = {"status": "done", "id": "i1", "text": "x", "occurrence": "2027-01-15", "came": "2027-01-15",
            "say": SAID_DONE_ITEM}  # fmt: skip
    assert CHECKS["done"]({"id": "i1", "row": "p1", "evidence": "ev1"}, paid)
    assert not CHECKS["done"]({"id": "i1", "evidence": "ev1"}, paid)
    assert not CHECKS["done"]({"id": "i1"}, paid | {MEANT: True, "older_open": "2027-01-08"})


def test_a_day_of_a_repeat_is_as_asked_when_no_other_waits(box):  # noqa: F811
    owner(box)
    daily = {"text": "Water the plants", "date": "2027-01-15", "repeat": {"kind": "daily"}}
    item = call(box, "plan", daily)["id"]
    assert not asked(box, "done", {"id": item})[0]
    assert asked(box, "done", {"id": item, "date": "2027-01-16"})[0]
    last = {"status": "done", "id": "i1", "text": "x", "occurrence": "2027-01-15", "came": "2027-01-15"}
    assert CHECKS["done"]({"id": "i1"}, last | {"say": SAID_DONE_ITEM})
    assert not CHECKS["done"]({"id": "i1"}, last | {"say": SAID_DONE_ITEM, "next_open": "2027-01-16"})


def test_drop_is_as_asked_unless_more_of_its_course_is_there(box):  # noqa: F811
    owner(box)
    item = call(box, "plan", DAY)["id"]
    assert asked(box, "drop", {"id": item})[0]
    assert not asked(box, "drop", {"id": item, "undo": True})[0]
    daily = {"date": "2027-01-16", "until": "2027-01-30", "repeat": {"kind": "daily"}, "todo": False}
    first = call(box, "plan", daily | {"text": "Pills, morning", "time": "09:00"})["id"]
    call(box, "plan", daily | {"text": "Pills, evening", "time": "20:00"})
    turn(box, OWNER, "run-2", "the pills are over", 11)
    answer = call(box, "drop", {"id": first}, run_id="run-2")
    assert "course" in answer
    assert MARK not in marked("drop", {"id": first}, answer)


def test_a_things_change_is_as_asked_only_when_nobody_else_sees_it(box):  # noqa: F811
    owner(box)
    assert not asked(box, "matter", {"title": "Trip"})[0]
    assert not asked(box, "matter", {"id": "m1", "notes": "by train"})[0]
    assert not asked(box, "matter", {"title": "A gift", "private": True})[0]
    assert asked(box, "matter", {"id": "m2", "notes": "a book"})[0]


def test_a_fact_is_as_asked_when_it_is_new_and_nothing_is_to_be_said(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", "my permit is valid until 07.11.2026, remember", 10)
    assert asked(mem, "remember", PERMIT)[0]
    assert not asked(mem, "remember", PERMIT)[0]  # known already
    turn(mem, MEMBER, "run-2", "my permit is valid until 07.11.2026, remember", 11)
    alone = call(mem, "remember", PERMIT | {"private": True}, run_id="run-2")
    assert "say" in alone
    assert MARK not in marked("remember", PERMIT, alone)


def test_no_look_and_nothing_unknown_is_ever_as_asked(box):  # noqa: F811
    owner(box)
    assert set(CHECKS) <= {tool.name for tool in TOOLS}
    for look in ("recall", "matters", "search"):
        assert not asked(box, look, {})[0]
    assert marked("forget", {}, {"status": "hidden"}) == {"status": "hidden"}
    assert marked("offer_answers", {}, {"status": "taken back"}) == {"status": "taken back"}
    assert marked("get", {}, "text") == "text"


def test_the_answer_a_replay_is_given_again_has_the_same_mark(box):  # noqa: F811
    """The first run's words were lost on their way: the replay's go out the same, and nothing is made twice."""
    owner(box)
    params = DAY | {"remind": [AT_NOON]}
    first = call(box, "plan", params)
    box[0].conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT 'replay-1', boot_id, chat_id, sender_id, prompt_built_at + 9, host_message_id, "
        "registered_at + 9, expires_at + 9 FROM host_run WHERE run_id = 'run-1'"
    )
    again = call(box, "plan", params, run_id="replay-1")
    assert again == first
    assert MARK in marked("plan", params, again)


def test_what_is_as_asked_no_longer_tells_the_model_to_confirm_it(box):  # noqa: F811
    """The answer may have left with the change: a later turn that reads "confirm it" under it would say it again. The
    rest keeps its own words, the buttons' answer too, which says how to take them back."""
    owner(box)
    _, plan = asked(box, "plan", DAY | {"remind": [AT_NOON]})
    told = marked("plan", DAY | {"remind": [AT_NOON]}, plan)
    assert told == {MARK: True} | plan | {"say": SAID}
    assert "Confirm it" in plan["say"]  # as it is kept for a replay, whose mark is found anew
    dropped = {"status": "dropped", "id": "i1", "say": SAID_DONE_ITEM}
    assert marked("drop", {"id": "i1"}, dropped)["say"] == SAID
    offered = {"status": "offered", "say": "[] for none"}
    assert marked("offer_answers", {}, offered) == {MARK: True} | offered
    assert "say" not in marked("learn_habit", {}, {"status": "learned"})
    unmarked = plan | {"asked_by": "Anna"}
    assert marked("plan", DAY | {"remind": [AT_NOON]}, unmarked) == unmarked


def test_the_plugin_knows_which_tools_may_bear_the_mark():
    """It says that an answer could have gone with a change only of a step of these alone."""
    source = (Path(host.__file__).parent / "openclaw/adapter/index.ts").read_text()
    listed = re.search(r"export const CHANGES = new Set\(\[(.*?)\]\)", source, re.S)
    assert listed is not None
    assert set(re.findall(r'"(\w+)"', listed[1])) == set(CHECKS)


def test_a_change_made_twice_in_a_turn_is_made_once_and_bears_no_second_mark(box):  # noqa: F811
    """A model that takes the hint for "do it again, with the answer"."""
    owner(box)
    params = DAY | {"remind": [AT_NOON]}
    assert asked(box, "plan", params)[0]
    assert not asked(box, "plan", params)[0]
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1
    assert box[0].conn.execute("SELECT COUNT(*) FROM reminder WHERE state = 'active'").fetchone()[0] == 1


def test_the_mark_is_cores_alone_and_a_check_that_breaks_gives_none(monkeypatch):
    assert marked("module", {}, {MARK: True, "x": 1}) == {"x": 1}
    assert marked("plan", {}, {MARK: True, "status": "not_set"}) == {"status": "not_set"}

    def broken(_, answer):
        raise KeyError("a bug")

    monkeypatch.setattr("klepa_core.host.asked.CHECKS", {"drop": broken})
    assert marked("drop", {"id": "i1"}, {"status": "dropped"}) == {"status": "dropped"}  # it is dropped all the same


def test_what_the_tool_tells_of_itself_is_counted_in_the_budget():
    source = (Path(host.__file__).parent / "openclaw/adapter/index.ts").read_text()
    said = re.search(
        r"export const ANSWER_NOW_TOOL = \{.*?  description:\n(.*?),\n  parameters: (.*?),\n\};", source, re.S
    )
    assert said is not None
    description = "".join(re.findall(r'"([^"]*)"', said[1]))
    assert description.startswith("Your whole answer, in the same step as the changes or buttons")
    assert description.endswith("Promise only what they hold.")
    parameters = json.loads(re.sub(r",(\s*[}\]])", r"\1", re.sub(r"(\w+):", r'"\1":', said[2])))
    assert list(parameters["properties"]) == ["text"]
    spec = {"name": ANSWER_NOW, "description": description, "inputSchema": parameters}
    assert tokens(json.dumps(spec)) <= ANSWER_NOW_TOOL_TOKENS

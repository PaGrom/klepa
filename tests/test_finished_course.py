"""#781, met by the owner: "thanks, but I have finished it" about a course of several times a day took its reminders off
and left its items, one for each time. Asked what there was today, Klepa named them all, and asked whether to remove
them. What is over goes at once, all of it, and a list never names as still to come what was taken off."""

from datetime import date

import pytest

from helpers import MEMBER, OWNER
from klepa_core.events import EventLog
from klepa_core.host.tools import ToolRefused
from klepa_core.week import Week
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import ZONE, at, box, rows  # noqa: F401  (box is a fixture)

DAILY = {"kind": "daily"}
TIMES = ("10:00", "14:00", "18:00", "22:00")


def course(box, *texts, run_id="run-0", **more):  # noqa: F811
    """One item for each time of the day, as the model sets a course."""
    texts = texts or ("Take the eye drops",) * len(TIMES)
    params = {"date": "2027-01-15", "until": "2027-01-20", "repeat": DAILY, "remind": [{}], "again": True} | more
    return [
        call(box, "plan", params | {"text": text, "time": time}, run_id=run_id)["id"]
        for text, time in zip(texts, TIMES, strict=False)
    ]


@pytest.fixture
def drops(box):  # noqa: F811
    turn(box, OWNER, "run-0", "remind me of the eye drops four times a day until the 20th", 9)
    return box, course(box)


def said(box, words, **how):  # noqa: F811
    turn(box, OWNER, "run-1", words, 10, **how)


def drop(box, item):  # noqa: F811
    return call(box, "drop", {"id": item})


# ---- all of a course goes at once --------------------------------------------------------------------------------
@pytest.mark.parametrize("words", ["Thanks, but I have finished it", "stop it", "I cancelled it"])
def test_a_course_that_is_over_goes_in_one_turn(drops, words):
    box, ids = drops  # noqa: F811
    said(box, words)
    first = drop(box, ids[0])
    assert [other["id"] for other in first["course"]] == ids[1:]
    assert "without asking" in first["say"]
    assert [drop(box, item)["status"] for item in ids[1:]] == ["dropped"] * 3
    assert rows(box[0].conn, "SELECT DISTINCT state FROM item") == [("cancelled",)]
    assert rows(box[0].conn, "SELECT DISTINCT state FROM reminder") == [("cancelled",)]


def test_the_last_one_names_no_more(drops):
    box, ids = drops  # noqa: F811
    said(box, "I have finished it")
    answers = [drop(box, item) for item in ids]
    assert "course" not in answers[-1]


def test_six_times_a_day_go_too(box):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops", 9)
    more = {"date": "2027-01-15", "until": "2027-01-20", "repeat": DAILY, "remind": [{}], "again": True}
    ids = [call(box, "plan", more | {"text": "Take the eye drops", "time": f"{hour}:00"}, run_id="run-0")["id"]
           for hour in range(10, 22, 2)]  # fmt: skip
    said(box, "I have finished it")
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 6


@pytest.mark.parametrize("texts", [("Eye drops, morning", "Eye drops, evening"), ("EYE DROPS!", "eye drops")])
def test_its_times_may_be_named_each_its_way(box, texts):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops", 9)
    ids = course(box, *texts)
    said(box, "I have finished it")
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 2


def test_items_of_one_thing_with_the_same_days_go_together(box):  # noqa: F811
    turn(box, OWNER, "run-0", "the treatment", 9)
    thing = call(box, "matter", {"title": "Treatment"}, run_id="run-0")["id"]
    ids = course(box, "Wash the wound", "New bandage", matter=thing)
    said(box, "I have finished it")
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 2


@pytest.mark.parametrize(
    "other",
    [
        {"text": "Water the plants"},  # another thing
        {"until": "2027-01-25"},  # another course of the same, with another end
        {"repeat": {"kind": "weekly", "weekdays": ["fri"]}},
        {"repeat": None, "until": None},  # once
    ],
)
def test_what_is_no_part_of_it_still_goes_one_by_one(box, other):  # noqa: F811
    """The owner's rule of 2026-12-04 stays: one removal per message but for what the person named."""
    turn(box, OWNER, "run-0", "the eye drops", 9)
    [drops_] = course(box, "Take the eye drops")
    params = {"text": "Take the eye drops", "time": "12:00", "date": "2027-01-15", "until": "2027-01-20",
              "repeat": DAILY, "remind": [{}], "again": True} | other  # fmt: skip
    kept = call(box, "plan", {k: v for k, v in params.items() if v is not None}, run_id="run-0")["id"]
    said(box, "cancel all my reminders")
    assert "course" not in drop(box, drops_)
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, kept)


def test_what_somebody_else_set_is_no_part_of_it(drops):
    box, ids = drops  # noqa: F811
    turn(box, MEMBER, "run-m", "remind us both of the drops", 20)
    [theirs] = course(box, "Take the eye drops", run_id="run-m", remind=[{"for": "both"}])
    said(box, "I have finished it")
    assert theirs not in [other["id"] for other in drop(box, ids[0])["course"]]
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, theirs)


def test_a_forwarded_text_ends_no_course(drops):
    box, ids = drops  # noqa: F811
    said(box, "I have finished it", forwarded=True)
    drop(box, ids[0])
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, ids[1])


# ---- its reminders taken off: said to the model, and no list names it ------------------------------------------------
def test_taking_the_reminders_off_says_that_the_thing_is_still_there(drops):
    box, ids = drops  # noqa: F811
    said(box, "I have finished it")
    answer = call(box, "plan", {"id": ids[0], "remind": []})
    assert "still there" in answer["say"]
    assert "drop" in answer["say"]
    assert [other["id"] for other in answer["course"]] == ids[1:]
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 4


def test_so_it_says_only_of_what_repeats(box):  # noqa: F811
    turn(box, OWNER, "run-0", "the dentist", 9)
    item = call(box, "plan", {"text": "dentist", "date": "2027-01-20", "remind": [{}]}, run_id="run-0")["id"]
    said(box, "no reminder for it")
    assert "still there" not in call(box, "plan", {"id": item, "remind": []})["say"]


def week_of(box):  # noqa: F811
    summaries = Week.__new__(Week)  # only what `items` reads
    summaries.conn, summaries.zone = box[0].conn, ZONE
    summaries.events = EventLog(box[0].conn)
    return [item.text for item in summaries.items("owner", date(2027, 1, 15), date(2027, 1, 21), left=True)]


def test_no_list_names_it_as_still_to_come(drops):
    box, ids = drops  # noqa: F811
    assert len(week_of(box)) == 4
    said(box, "no more reminders for the drops")
    for item in ids:
        call(box, "plan", {"id": item, "remind": []})
    assert week_of(box) == []
    shown = call(box, "matters", {})["loose"]
    assert [item["id"] for item in shown] == ids  # it is there still, to be found, brought back or dropped
    assert all(item["next"] is None and "taken off" in item["off"] for item in shown)


def test_with_a_reminder_again_it_is_named_again(drops):
    box, ids = drops  # noqa: F811
    said(box, "no reminder at ten, sorry, do remind me")
    call(box, "plan", {"id": ids[0], "remind": []})
    call(box, "plan", {"id": ids[0], "remind": [{}]})
    assert len(week_of(box)) == 4


@pytest.mark.parametrize(
    "params",
    [
        {"repeat": DAILY},  # it never had one
        {"repeat": {"kind": "monthly", "day": 18}, "remind": [{}]},  # a payment of a day of the month is still due
        {"repeat": DAILY, "remind": [{}], "todo": False, "kind": "event"},  # what happens anyway
    ],
)
def test_what_comes_all_the_same_stays_on_the_list(box, params):  # noqa: F811
    turn(box, OWNER, "run-0", "keep this", 9)
    item = call(box, "plan", {"text": "Pay the club", "date": "2027-01-18"} | params, run_id="run-0")["id"]
    said(box, "no reminders for it")
    if "remind" in params:
        call(box, "plan", {"id": item, "remind": []})
    assert week_of(box)
    assert "off" not in call(box, "matters", {})["loose"][0]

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
from test_one_message import WAITS, a_letter
from test_plan_tools import ZONE, at, box, rows  # noqa: F401  (box is a fixture)

DAILY = {"kind": "daily"}
TIMES = ("10:00", "14:00", "18:00", "22:00")


def course(box, *texts, run_id="run-0", **more):  # noqa: F811
    """One item for each time of the day, as the model sets a course."""
    texts = texts or ("Take the eye drops",) * len(TIMES)
    params = {"date": "2027-01-15", "until": "2027-01-20", "repeat": DAILY, "remind": [{}], "again": True} | more
    params = {name: value for name, value in params.items() if value is not None}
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


@pytest.mark.parametrize(
    "texts",
    [
        ("Eye drops, morning", "Eye drops, evening"),
        ("EYE DROPS!", "eye drops"),
        ("Eye drops 10:00", "Eye drops 14:00"),
        ("Eye drops at bedtime", "Eye drops in the morning"),
    ],
)
def test_its_times_may_be_named_each_its_way(box, texts):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops", 9)
    ids = course(box, *texts)
    said(box, "I have finished it")
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 2


@pytest.mark.parametrize("until", ["2027-01-20", None])
@pytest.mark.parametrize("thing", [True, False])
@pytest.mark.parametrize(
    "texts",
    [
        ("Take antibiotic pills", "Take blood pressure pills"),
        ("Antibiotic before breakfast", "Heart medicine before breakfast"),
        ("Antibiotic", "Insulin"),
        ("Vitamin A", "Vitamin D"),
        ("Vitamin B6", "Vitamin B12"),
        ("Omega 3", "Omega 6"),
        ("Eye drops", "Drops, tablets"),
        ("Clean the kitchen", "Clean the cat's box"),
        ("Every day", "In the evening"),
        ("Drops for the eye \U0001f441", "Drops for the eye \U0001f442"),
    ],
)
def test_two_things_of_the_same_days_are_not_one_course(box, texts, thing, until):  # noqa: F811
    """The review of #806: a medicine still wanted went along with one that was over."""
    turn(box, OWNER, "run-0", "remind me of both", 9)
    more = {"matter": call(box, "matter", {"title": "Health"}, run_id="run-0")["id"]} if thing else {}
    ids = course(box, *texts, until=until, **more)
    said(box, "I have finished it, thanks")
    assert "course" not in drop(box, ids[0])
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, ids[1])


def test_the_same_medicine_of_somebody_else_stays(box):  # noqa: F811
    """One person sets both, and the texts are the same: only the recipients tell them apart."""
    turn(box, OWNER, "run-0", "the eye drops, for me and for Member", 9)
    mine = course(box, "Take the eye drops", "Take the eye drops")
    theirs = course(box, "Take the eye drops", remind=[{"for": "member"}])
    said(box, "Thanks, but I have finished it")
    first = drop(box, mine[0])
    assert first["course"] == [{"id": mine[1], "text": "Take the eye drops", "time": "14:00", "for": ["Owner"]}]
    assert drop(box, mine[1])["status"] == "dropped"
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, theirs[0])


def test_nor_what_somebody_else_set_for_the_same_people(box):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops for us both", 9)
    [mine] = course(box, "Take the eye drops", remind=[{"for": "both"}])
    turn(box, MEMBER, "run-m", "the eye drops for us both", 20)
    [theirs] = course(box, "Take the eye drops", run_id="run-m", remind=[{"for": "both"}])
    said(box, "I have finished it")
    assert "course" not in drop(box, mine)
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, theirs)


def test_nor_two_things_done_once(box):  # noqa: F811
    turn(box, OWNER, "run-0", "buy milk today and tomorrow", 9)
    once = {"text": "Buy milk", "remind": [{}], "again": True}
    ids = [call(box, "plan", once | {"date": day}, run_id="run-0")["id"] for day in ("2027-01-16", "2027-01-17")]
    said(box, "stop it")
    assert "course" not in drop(box, ids[0])
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, ids[1])


def test_nor_one_that_is_in_another_thing(box):  # noqa: F811
    turn(box, OWNER, "run-0", "feed the cat, ours and the neighbours'", 9)
    thing = call(box, "matter", {"title": "The neighbours' cat"}, run_id="run-0")["id"]
    [ours], [other] = course(box, "Feed the cat"), course(box, "Feed the cat", matter=thing)
    said(box, "stop it")
    assert "course" not in drop(box, ours)
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, other)


def test_morning_and_evening_pills_for_good_are_two_things(box):  # noqa: F811
    """With no last day the part of the day may be what tells two medicines apart; the clock time never is."""
    turn(box, OWNER, "run-0", "my pills, every day", 9)
    ids = course(box, "Morning pills", "Evening pills", until=None)
    same = course(box, "Take the iron", "Take the iron", until=None)
    said(box, "I have finished it")
    assert "course" not in drop(box, ids[0])
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, ids[1])
    turn(box, OWNER, "run-2", "and the other one too", 11)
    assert [call(box, "drop", {"id": item}, run_id="run-2")["status"] for item in same] == ["dropped"] * 2


@pytest.mark.parametrize("off_first", [True, False])
def test_whom_it_reminded_long_ago_does_not_count(box, off_first):  # noqa: F811
    """The review of #806: a dropped item was compared with everybody it had ever reminded."""
    turn(box, OWNER, "run-0", "the eye drops for Member", 9)
    [mine] = course(box, "Take the eye drops", remind=[{"for": "member"}])
    [both] = course(box, "Take the eye drops", remind=[{"for": "both"}])
    turn(box, OWNER, "run-m", "the first one is for me, not for Member", 10)
    call(box, "plan", {"id": mine, "remind": [{}]}, run_id="run-m")
    turn(box, OWNER, "run-1", "I have finished it", 11)
    if off_first:
        call(box, "plan", {"id": mine, "remind": []})
    assert "course" not in drop(box, mine)
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, both)


@pytest.mark.parametrize("off_first", [True, False])
def test_one_that_was_for_both_before_goes_whole(box, off_first):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops for us both", 9)
    ids = course(box, remind=[{"for": "both"}])
    turn(box, OWNER, "run-m", "only for me", 10)
    for item in ids:
        call(box, "plan", {"id": item, "remind": [{}]}, run_id="run-m")
    turn(box, OWNER, "run-1", "I have finished it", 11)
    if off_first:
        call(box, "plan", {"id": ids[0], "remind": []})
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 4


def test_nor_does_whom_it_reminded_earlier_in_the_same_turn(box):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops for Member; no, that one is mine", 9)
    [mine] = course(box, "Take the eye drops", remind=[{"for": "member"}])
    call(box, "plan", {"id": mine, "remind": [{}]}, run_id="run-0")
    [both] = course(box, "Take the eye drops", remind=[{"for": "both"}])
    said(box, "I have finished it")
    assert "course" not in drop(box, mine)
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, both)


def test_a_run_taken_up_again_ends_the_rest(drops):
    """OpenClaw may start the same run anew in the middle of a course."""
    box, ids = drops  # noqa: F811
    said(box, "I have finished it")
    drop(box, ids[0])
    drop(box, ids[1])
    box[0].conn.execute("UPDATE host_run SET prompt_built_at = prompt_built_at + 5 WHERE run_id = 'run-1'")
    assert [drop(box, item)["status"] for item in ids] == ["dropped"] * 4


def test_what_went_in_another_turn_opens_no_course(drops):
    box, ids = drops  # noqa: F811
    said(box, "not the ten o'clock one")
    drop(box, ids[0])
    turn(box, OWNER, "run-2", "cancel the dentist", 11)
    dentist = call(box, "plan", {"text": "dentist", "date": "2027-01-19", "remind": [{}]}, run_id="run-2")["id"]
    call(box, "drop", {"id": dentist}, run_id="run-2")
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": ids[1]}, run_id="run-2")


def test_one_brought_back_in_the_same_turn_opens_none(drops):
    box, ids = drops  # noqa: F811
    said(box, "stop the second one")
    drop(box, ids[0])
    call(box, "drop", {"id": ids[0], "undo": True})
    with pytest.raises(ToolRefused, match="One removal per message"):
        drop(box, ids[1])


def test_a_course_leaves_room_for_what_is_named_beside_it(box):  # noqa: F811
    turn(box, OWNER, "run-0", "the eye drops, and the dentist", 9)
    more = {"date": "2027-01-15", "until": "2027-01-20", "repeat": DAILY, "remind": [{}], "again": True}
    ids = [call(box, "plan", more | {"text": "Take the eye drops", "time": f"{hour}:00"}, run_id="run-0")["id"]
           for hour in range(10, 22, 2)]  # fmt: skip
    dentist = call(box, "plan", {"text": "dentist", "date": "2027-01-19", "remind": [{}]}, run_id="run-0")["id"]
    said(box, "I have finished the drops, and cancel the dentist")
    assert [drop(box, item)["status"] for item in [*ids, dentist]] == ["dropped"] * 7


def test_brought_back_after_its_reminders_went_first_it_says_they_are_off(drops):
    """Taken off with plan, then dropped: the undo brings the thing back and none of its reminders."""
    box, ids = drops  # noqa: F811
    said(box, "I have finished it")
    call(box, "plan", {"id": ids[0], "remind": []})
    drop(box, ids[0])
    drop(box, ids[1])
    turn(box, OWNER, "run-2", "oh no, bring it back", 11)
    back = call(box, "drop", {"id": ids[0], "undo": True}, run_id="run-2")
    assert back["status"] == "restored"
    assert "next" not in back
    assert "reminders are still off" in back["say"]
    assert "still off" not in call(box, "drop", {"id": ids[1], "undo": True}, run_id="run-2")["say"]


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
    summaries.conn, summaries.zone, summaries.clock = box[0].conn, ZONE, box[0].clock
    summaries.events = EventLog(box[0].conn)
    summaries.members = box[0].reminders.members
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


def test_after_its_last_time_a_changed_one_is_still_named(box):  # noqa: F811
    """A changed time leaves a cancelled reminder behind; the one that came its last time is done, not taken off."""
    turn(box, OWNER, "run-0", "the gym kit on Saturdays, remind me the evening before", 9)
    weekly = {"kind": "weekly", "weekdays": ["sat"]}
    params = {"text": "Bring the gym kit", "date": "2027-01-16", "until": "2027-01-16", "time": "16:00"}
    before = {"days_before": 1, "time": "18:00"}
    item = call(box, "plan", params | {"repeat": weekly, "remind": [before]}, run_id="run-0")["id"]
    call(box, "plan", {"id": item, "remind": [before | {"time": "19:00"}]}, run_id="run-0")
    at(box, 2027, 1, 15, 19, 1)
    box[0].reminders.step()
    assert set(rows(box[0].conn, "SELECT state FROM reminder")) == {("cancelled",), ("done",)}
    assert week_of(box) == ["Bring the gym kit"]
    turn(box, OWNER, "run-1", "what is there?", 10)
    assert "off" not in call(box, "matters", {})["loose"][0]


@pytest.mark.parametrize("more", [{"repeat": {"kind": "weekly", "weekdays": ["mon"]}}, {"kind": "task"}])
def test_nor_is_a_weekly_one_or_a_task(box, more):  # noqa: F811
    turn(box, OWNER, "run-0", "remind me of the gym", 9)
    params = {"text": "Gym", "date": "2027-01-18", "repeat": DAILY, "remind": [{}]} | more
    item = call(box, "plan", params, run_id="run-0")["id"]
    assert week_of(box)
    said(box, "no reminders for it")
    call(box, "plan", {"id": item, "remind": []})
    assert week_of(box) == []


def test_one_that_waits_for_a_button_is_not_called_taken_off(box):  # noqa: F811
    turn(box, OWNER, "run-0", "remind me of the drops", 9)
    [item] = course(box, "Take the eye drops")
    said(box, "not me, someone else")
    a_letter(box)
    asked = call(box, "plan", {"id": item, "remind": []}) and call(
        box, "plan", {"id": item, "remind": [{"for": "member"}]}
    )
    assert asked["reminders"][0]["status"] == WAITS
    shown = call(box, "matters", {})["loose"][0]
    assert shown["waits_for_button"]
    assert "off" not in shown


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

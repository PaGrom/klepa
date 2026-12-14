"""The plan tool (matters PR 2/4): an item, its date and its reminders, with every check `remind` made."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_reminder_tools import PERMIT_FACT, PERMIT_SAID, box  # noqa: F401  (box is a fixture)
from test_tools import read_as, store

# NOW is Friday 2027-01-15 09:00 in Berlin; quiet hours 23:00-08:00


def owner(box):  # noqa: F811
    turn(box, OWNER, "run-1", "plans", 10)


def rows(conn, sql, *args):
    return [tuple(row) for row in conn.execute(sql, args).fetchall()]


def test_plan_makes_a_matter_item_with_a_reminder_the_evening_before(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Trip to Belgrade"})
    answer = call(box, "plan", {"matter": "m1", "text": "flight to Belgrade", "date": "2027-03-05", "time": "07:40",
                                "todo": False, "remind": [{"days_before": 1, "part": "evening"}]})  # fmt: skip
    assert (answer["status"], answer["id"], answer["matter"]) == ("planned", "i1", "m1")
    assert answer["reminders"][0]["status"] == "set"
    assert answer["reminders"][0]["when"]["date"] == "2027-03-04"
    conn = box[0].conn
    assert rows(conn, "SELECT matter_id, on_date, at_time, todo FROM item") == [(1, "2027-03-05", "07:40", 0)]
    assert rows(conn, "SELECT start_date, at_time, until_done, days_before FROM reminder") == [
        ("2027-03-04", "19:00", 0, 1)
    ]


def test_a_lone_reminder_needs_no_matter(box):  # noqa: F811
    owner(box)
    answer = call(box, "plan", {"text": "call the landlord", "date": "2027-01-21", "time": "09:00", "remind": [{}]})
    assert answer["matter"] is None
    conn = box[0].conn
    assert rows(conn, "SELECT matter_id, todo FROM item") == [(None, 1)]
    assert rows(conn, "SELECT start_date, at_time, until_done, days_before FROM reminder") == [
        ("2027-01-21", "09:00", 1, 0)
    ]


def test_the_same_thing_again_is_already_there(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "call the landlord", "date": "2027-01-21", "remind": [{}]})
    again = call(box, "plan", {"text": "Call the landlord!", "date": "2027-01-21", "remind": [{}]})
    assert (again["status"], again["id"]) == ("already there", "i1")
    assert call(box, "plan", {"text": "call the landlord", "date": "2027-01-21", "again": True})["id"] == "i2"


def test_comes_again_on_something_that_just_happens_is_refused(box):  # noqa: F811
    owner(box)
    with pytest.raises(ToolRefused, match="todo"):
        call(box, "plan", {"text": "concert", "date": "2027-02-01", "todo": False,
                           "remind": [{"comes_again": {"every": "day"}}]})  # fmt: skip
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 0


def test_a_repeat_reminds_on_its_own_days_only(box):  # noqa: F811
    owner(box)
    with pytest.raises(ToolRefused, match="days_before"):
        call(box, "plan", {"text": "pay rent", "date": "2027-02-01", "repeat": {"kind": "monthly", "day": 1},
                           "remind": [{"days_before": 1}]})  # fmt: skip


def test_an_undated_todo_takes_no_reminder(box):  # noqa: F811
    owner(box)
    with pytest.raises(ToolRefused, match="a reminder needs the item's date"):
        call(box, "plan", {"text": "fix the shelf", "remind": [{}]})
    assert call(box, "plan", {"text": "fix the shelf"})["status"] == "planned"
    assert rows(box[0].conn, "SELECT on_date, todo FROM item") == [(None, 1)]


def test_until_is_the_span_end(box):  # noqa: F811
    owner(box)
    with pytest.raises(ToolRefused, match="until"):
        call(box, "plan", {"text": "holiday", "date": "2027-07-10", "until": "2027-07-01"})
    call(box, "plan", {"text": "holiday", "date": "2027-07-01", "until": "2027-07-10", "todo": False})
    assert rows(box[0].conn, "SELECT on_date, end_date FROM item") == [("2027-07-01", "2027-07-10")]


def test_plan_id_moves_the_item_and_every_reminder_keeps_its_lead(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-03-05", "time": "10:00",
                       "remind": [{"days_before": 1}, {"days_before": 7}]})  # fmt: skip
    answer = call(box, "plan", {"id": "i1", "date": "2027-03-12"})
    assert answer["status"] == "changed"
    conn = box[0].conn
    assert rows(conn, "SELECT on_date FROM item") == [("2027-03-12",)]
    assert rows(conn, "SELECT days_before, start_date, at_time FROM reminder ORDER BY id") == [
        (1, "2027-03-11", "10:00"),
        (7, "2027-03-05", "10:00"),
    ]


def test_plan_id_into_the_night_changes_nothing_until_the_answer(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-03-05", "time": "10:00", "remind": [{"days_before": 1}]})
    answer = call(box, "plan", {"id": "i1", "date": "2027-03-12", "remind": [{"days_before": 1},
                                                                            {"time": "23:30"}]})  # fmt: skip
    assert (answer["status"], answer["reason"]) == ("not_set", "quiet hours")
    conn = box[0].conn
    assert rows(conn, "SELECT on_date FROM item") == [("2027-03-05",)]
    assert rows(conn, "SELECT state, start_date FROM reminder") == [("active", "2027-03-04")]


def test_plan_id_with_remind_replaces_the_set(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-02-20", "time": "10:00",
                       "remind": [{"days_before": 1}, {"days_before": 3}]})  # fmt: skip
    call(box, "plan", {"id": "i1", "remind": [{"days_before": 1}, {"days_before": 0}]})
    conn = box[0].conn
    assert rows(conn, "SELECT id, days_before, state FROM reminder ORDER BY id") == [
        (1, 1, "active"),
        (2, 3, "cancelled"),
        (3, 0, "active"),
    ]
    assert rows(conn, "SELECT state FROM item") == [("open",)]
    call(box, "plan", {"id": "i1", "remind": []})
    assert rows(conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(0,)]
    assert rows(conn, "SELECT state FROM item") == [("open",)]


def test_a_changed_cadence_applies_in_place(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-02-20", "remind": [{}]})
    answer = call(box, "plan", {"id": "i1", "remind": [{"comes_again": {"every": "day", "times": 5}}]})
    conn = box[0].conn
    assert rows(conn, "SELECT id, state, again_every, again_times FROM reminder") == [(1, "active", "day", 5)]
    assert answer["reminders"][0]["applies"] == "from its next time"


def test_plan_for_another_after_a_record_waits_for_the_press_on_the_item(box):  # noqa: F811
    owner(box)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    answer = call(box, "plan", {"text": "pay", "date": "2027-01-22", "time": "18:00", "remind": [{"for": "member"}]})
    assert answer["reminders"][0]["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)
    button = box[0].conn.execute("SELECT * FROM button_action").fetchone()
    assert box[0].reminders.pressed(button, "owner")
    assert rows(box[0].conn, "SELECT item_id, recipients FROM reminder") == [(1, '["member"]')]
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1


def test_another_member_cannot_change_a_loose_item_set_for_themselves(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "my pills", "date": "2027-01-20", "remind": [{}]})
    turn(box, MEMBER, "run-2", "plans", 20)
    with pytest.raises(ToolRefused, match="no such item"):
        call(box, "plan", {"id": "i1", "date": "2027-01-21"}, run_id="run-2")


def test_a_fact_with_no_date_given_puts_the_item_on_the_facts_date(box):  # noqa: F811
    turn(box, OWNER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT)["fact"]
    call(box, "plan", {"text": "renew the permit", "fact": fact, "remind": [{"days_before": 30}]})
    conn = box[0].conn
    assert rows(conn, "SELECT on_date, fact_key FROM item") == [("2027-11-07", fact.removeprefix("fact:"))]
    assert rows(conn, "SELECT start_date FROM reminder") == [("2027-10-08",)]

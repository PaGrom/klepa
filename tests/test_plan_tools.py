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


# ---- done and drop (task 4) ------------------------------------------------------------------------------------------
from datetime import datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from klepa_core import matters  # noqa: E402
from klepa_core.recurrence import Rule  # noqa: E402
from test_reminder_tools import waiting, with_buttons  # noqa: E402
from test_tools import NOW  # noqa: E402

ZONE = ZoneInfo("Europe/Berlin")


def at(box, *moment):  # noqa: F811
    """Reminders' clock to a local moment (the tools' turn clock stays at NOW)."""
    stamp = datetime(*moment, tzinfo=ZONE).timestamp()
    box[0].reminders.clock = lambda: stamp


def item_of(conn, reminder):
    return conn.execute("SELECT item_id FROM reminder WHERE id = ?", (reminder,)).fetchone()[0]


def test_done_closes_a_one_off_and_its_reminders_stop(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-01-20", "time": "10:00", "remind": [{}]})
    answer = call(box, "done", {"id": "i1"})
    assert (answer["status"], answer["text"], answer["occurrence"]) == ("done", "pay the bill", "2027-01-20")
    conn = box[0].conn
    assert rows(conn, "SELECT state FROM item") == [("done",)]
    assert rows(conn, "SELECT done_by FROM item_done") == [("klepa:owner",)]
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0


def test_a_monthly_bill_paid_early_closes_the_next_occurrence(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "time": "10:00",
                       "repeat": {"kind": "monthly", "day": 20}, "remind": [{}]})  # fmt: skip
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-01-20"
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0
    at(box, 2027, 2, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1


def test_done_on_a_repeat_picks_the_latest_open_occurrence_on_or_before_today(box):  # noqa: F811
    owner(box)
    conn = box[0].conn
    matters.new_item(conn, space_id="shared", created_by="owner", text="water the plants",
                     on_date=datetime(2026, 12, 10).date(), rule=Rule.parse({"kind": "monthly", "day": 10}),
                     todo=True, now=NOW - 40 * 86400)  # fmt: skip
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-01-10"
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-02-10"


def test_an_occurrence_before_the_item_existed_never_counts(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-10", "repeat": {"kind": "monthly", "day": 10}})
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-02-10"
    call(box, "plan", {"text": "renew the card", "date": "2027-03-10", "repeat": {"kind": "monthly", "day": 10}})
    with pytest.raises(ToolRefused, match="nothing of it waits"):
        call(box, "done", {"id": "i2"})


def test_done_with_a_date_that_is_not_one_of_its_days_is_refused(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-02-10", "repeat": {"kind": "monthly", "day": 10}})
    with pytest.raises(ToolRefused, match="not one of its days"):
        call(box, "done", {"id": "i1", "date": "2027-02-11"})
    assert call(box, "done", {"id": "i1", "date": "2027-02-10"})["occurrence"] == "2027-02-10"


def test_klepa_marks_a_thing_done_when_the_person_shows_it(box):  # noqa: F811
    conn = box[0].conn
    reminder, firing = waiting(conn)
    with_buttons(box, firing)
    owner(box)
    answer = call(box, "done", {"id": f"i{item_of(conn, reminder)}"})
    assert (answer["status"], answer["came"]) == ("done", "2027-01-10T09:00:00+01:00")
    assert rows(conn, "SELECT done_by, done_at FROM item_done") == [("klepa:owner", NOW)]
    assert rows(conn, "SELECT next_repeat_at FROM reminder_firing WHERE id = ?", firing) == [(None,)]
    unused = "SELECT COUNT(*) FROM button_action WHERE action LIKE ? AND used_at IS NULL"
    assert conn.execute(unused, (f"%:{firing}",)).fetchone()[0] == 0
    with pytest.raises(ToolRefused, match="nothing of it waits"):
        call(box, "done", {"id": f"i{item_of(conn, reminder)}"})


def test_undo_opens_only_klepas_mark_and_it_comes_again_in_an_hour(box):  # noqa: F811
    conn = box[0].conn
    reminder, firing = waiting(conn)
    item = f"i{item_of(conn, reminder)}"
    owner(box)
    call(box, "done", {"id": item})
    assert call(box, "done", {"id": item, "undo": True})["status"] == "open"
    assert rows(conn, "SELECT COUNT(*) FROM item_done") == [(0,)]
    assert rows(conn, "SELECT state FROM item") == [("open",)]
    assert rows(conn, "SELECT next_repeat_at FROM reminder_firing WHERE id = ?", firing) == [(NOW + 3600,)]
    matters.close(conn, item_of(conn, reminder), "2027-01-10", "member", 5.0)
    with pytest.raises(ToolRefused, match="a person marked it done"):
        call(box, "done", {"id": item, "undo": True})


def test_the_one_who_set_it_for_another_marks_it_done(box):  # noqa: F811
    conn = box[0].conn
    reminder, _ = waiting(conn, recipients=("member",))
    owner(box)
    assert call(box, "done", {"id": f"i{item_of(conn, reminder)}"})["status"] == "done"


def test_drop_cancels_the_item_and_its_reminders_and_the_author_is_told(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "House bills"})
    call(box, "plan", {"matter": "m1", "text": "pay the bill", "date": "2027-02-20", "time": "10:00",
                       "remind": [{"days_before": 1}, {}]})  # fmt: skip
    turn(box, MEMBER, "run-2", "drop it", 20)
    assert call(box, "drop", {"id": "i1"}, run_id="run-2")["status"] == "dropped"
    conn = box[0].conn
    assert rows(conn, "SELECT state FROM item") == [("cancelled",)]
    assert rows(conn, "SELECT state, dropped FROM reminder ORDER BY id") == [("cancelled", 1), ("cancelled", 1)]
    told = "SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'reminder_cancelled:%'"
    assert conn.execute(told).fetchone()[0] == 1


def test_drop_undo_restores_only_what_the_drop_took(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-02-20", "time": "10:00",
                       "remind": [{"days_before": 1}, {"days_before": 3}]})  # fmt: skip
    call(box, "plan", {"id": "i1", "remind": [{"days_before": 1}]})
    call(box, "drop", {"id": "i1"})
    answer = call(box, "drop", {"id": "i1", "undo": True})
    assert answer["status"] == "restored"
    conn = box[0].conn
    assert rows(conn, "SELECT state FROM item") == [("open",)]
    assert rows(conn, "SELECT days_before, state, dropped FROM reminder ORDER BY id") == [
        (1, "active", 0),
        (3, "cancelled", 0),
    ]


def test_drop_is_one_removal_a_turn(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-02-20"})
    call(box, "plan", {"text": "call the bank", "date": "2027-02-21"})
    call(box, "drop", {"id": "i1"})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": "i2"})

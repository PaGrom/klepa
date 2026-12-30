"""The plan, done and drop tools (matters PR 2/4): an item, its date and its reminders, with every check the retired
remind, move_reminder, cancel_reminder, comes_again and mark_done made (their tests are ported here)."""

import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, item_for
from klepa_core import first_time, matters
from klepa_core.events import EventLog
from klepa_core.host.tools import TOOLS, ToolRefused
from klepa_core.periods import Keeper
from klepa_core.recurrence import Rule
from klepa_core.reminders import ReminderRefused, Reminders, skip_through
from test_memory_tools import call, mem, module_said, turn  # noqa: F401  (mem is a fixture)
from test_tools import NOW, read_as, store

ZONE = ZoneInfo("Europe/Berlin")  # NOW is Friday 2027-01-15 09:00 there; quiet hours 23:00-08:00


@pytest.fixture
def box(mem, core_db):  # noqa: F811
    cfg = core_db[0]
    tools = mem[0]
    members = {member.person_id: member for member in cfg.members}
    tools.reminders = Reminders(
        tools.conn, tools.outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, EventLog(tools.conn),
        clock=lambda: NOW,
    )  # fmt: skip
    return mem


def texts(conn, prefix):
    found = conn.execute(
        "SELECT chat_id, payload FROM outbound WHERE idempotency_key LIKE ? ORDER BY id", (f"{prefix}%",)
    ).fetchall()
    return [(row["chat_id"], json.loads(row["payload"])["text"]) for row in found]


def remind(box, params, run_id="run-1"):
    """The retired remind, through plan: an item and one reminder on its day. Its entry's answer, with the item's id
    and the plan's say; any other answer (not set, already there) as it came."""
    params = dict(params)
    entry = {key: params.pop(key) for key in ("for", "comes_again", "night") if key in params}
    if "until_done" in params:
        params["todo"] = params.pop("until_done")
    answer = call(box, "plan", params | {"remind": [entry]}, run_id=run_id)
    if answer["status"] != "planned":
        return answer
    return {"say": answer["say"], **answer["reminders"][0], "id": answer["id"]}


def loose(box, run_id="run-1"):
    return call(box, "matters", {}, run_id=run_id)["loose"]


PERMIT_SAID = "my residence permit is valid until 07.11.2027"
PERMIT_FACT = {
    "statement": "the residence permit is valid until 2027-11-07",
    "quote": "valid until 07.11.2027",
    "about": "residence permit",
    "about_type": "document",
    "field": "date",
    "what": "expiry",
    "value": "2027-11-07",
}


def waiting(conn, text="pay the house bill", *, recipients=("owner",), state="done", until_done=1):
    """A once-only that fired on 2027-01-10 and nobody marked done: its buttons still wait in the person's chat."""
    reminder = conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done) VALUES ('shared', 'owner', ?, ?, ?, '2027-01-10', "
        "'09:00', 0, 0, ?, 1, 1, NULL, ?)",
        (json.dumps(list(recipients)), text, json.dumps({"kind": "once", "every": 1, "weekdays": [], "day": None,
                                                         "month": None}), state, until_done),
    ).lastrowid  # fmt: skip
    item_for(conn, reminder)
    firing = conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats, "
        "item_occurrence) VALUES (?, 1, '2027-01-10T09:00:00+01:00', 1799568000.0, 'sent', 1, 3, '2027-01-10')",
        (reminder,),
    ).lastrowid
    return reminder, firing


def with_buttons(box, firing):
    """The last repeat's message in the owner's chat, its two buttons still working."""
    key = f"reminder:{firing}:owner:3"
    box[0].outbox.enqueue_text(key, OWNER, "pay the house bill")
    for action in ("reminder_done:", "reminder_later:"):
        box[0].conn.execute(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
            (f"{action}{firing}", f"{action}{firing}", OWNER, key, NOW + 3600),
        )


def owner(box):
    turn(box, OWNER, "run-1", "plans", 10)


def rows(conn, sql, *args):
    return [tuple(row) for row in conn.execute(sql, args).fetchall()]


def test_plan_makes_a_matter_item_with_a_reminder_the_evening_before(box):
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


def test_a_lone_reminder_needs_no_matter(box):
    owner(box)
    answer = call(box, "plan", {"text": "call the landlord", "date": "2027-01-21", "time": "09:00", "remind": [{}]})
    assert answer["matter"] is None
    conn = box[0].conn
    assert rows(conn, "SELECT matter_id, todo FROM item") == [(None, 1)]
    assert rows(conn, "SELECT start_date, at_time, until_done, days_before FROM reminder") == [
        ("2027-01-21", "09:00", 1, 0)
    ]


def test_the_same_thing_again_is_already_there(box):
    owner(box)
    call(box, "plan", {"text": "call the landlord", "date": "2027-01-21", "remind": [{}]})
    again = call(box, "plan", {"text": "Call the landlord!", "date": "2027-01-21", "remind": [{}]})
    assert (again["status"], again["id"]) == ("already there", "i1")
    assert call(box, "plan", {"text": "call the landlord", "date": "2027-01-21", "again": True})["id"] == "i2"


def test_comes_again_on_something_that_just_happens_is_refused(box):
    owner(box)
    with pytest.raises(ToolRefused, match="todo"):
        call(box, "plan", {"text": "concert", "date": "2027-02-01", "todo": False,
                           "remind": [{"comes_again": {"every": "day"}}]})  # fmt: skip
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("repeat", "lead", "says"),
    [
        ({"kind": "monthly", "day": 1}, 28, "0 to 27"),
        ({"kind": "daily"}, 1, "0 only"),
        ({"kind": "weekly", "weekdays": ["mon", "tue"]}, 1, "0 only"),
    ],
)
def test_a_lead_not_below_the_smallest_gap_is_refused(box, repeat, lead, says):
    owner(box)
    with pytest.raises(ToolRefused, match=says):
        call(box, "plan", {"text": "pay rent", "date": "2027-02-01", "repeat": repeat,
                           "remind": [{"days_before": lead}]})  # fmt: skip


def test_an_undated_todo_takes_no_reminder(box):
    owner(box)
    with pytest.raises(ToolRefused, match="a reminder needs the item's date"):
        call(box, "plan", {"text": "fix the shelf", "remind": [{}]})
    assert call(box, "plan", {"text": "fix the shelf"})["status"] == "planned"
    assert rows(box[0].conn, "SELECT on_date, todo FROM item") == [(None, 1)]


def test_until_is_the_span_end(box):
    owner(box)
    with pytest.raises(ToolRefused, match="until"):
        call(box, "plan", {"text": "holiday", "date": "2027-07-10", "until": "2027-07-01"})
    call(box, "plan", {"text": "holiday", "date": "2027-07-01", "until": "2027-07-10", "todo": False})
    assert rows(box[0].conn, "SELECT on_date, end_date FROM item") == [("2027-07-01", "2027-07-10")]


def test_plan_id_moves_the_item_and_every_reminder_keeps_its_lead(box):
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


def test_plan_id_into_the_night_changes_nothing_until_the_answer(box):
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-03-05", "time": "10:00", "remind": [{"days_before": 1}]})
    answer = call(box, "plan", {"id": "i1", "date": "2027-03-12", "remind": [{"days_before": 1},
                                                                            {"time": "23:30"}]})  # fmt: skip
    assert (answer["status"], answer["reason"]) == ("not_set", "quiet hours")
    conn = box[0].conn
    assert rows(conn, "SELECT on_date FROM item") == [("2027-03-05",)]
    assert rows(conn, "SELECT state, start_date FROM reminder") == [("active", "2027-03-04")]


def test_plan_id_with_remind_replaces_the_set(box):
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


def test_a_changed_cadence_applies_in_place(box):
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-02-20", "remind": [{}]})
    answer = call(box, "plan", {"id": "i1", "remind": [{"comes_again": {"every": "day", "times": 5}}]})
    conn = box[0].conn
    assert rows(conn, "SELECT id, state, again_every, again_times FROM reminder") == [(1, "active", "day", 5)]
    assert answer["reminders"][0]["applies"] == "from its next time"


def test_plan_for_another_after_a_record_waits_for_the_press_on_the_item(box):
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


def for_both_after_a_letter(box, remind, *, before=({},)):
    """An item with the owner's own reminders (or, with no `before`, the one there is), then, after a record, a change
    of who gets them; Core's buttons."""
    if before is not None:
        owner(box)
        call(box, "plan", {"text": "birthday", "date": "2027-02-20", "time": "10:00", "remind": list(before)})
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    answer = call(box, "plan", {"id": "i1", "remind": remind})
    box[0].reminders.say_unsaid(older_than=0)
    return answer, box[0].conn.execute("SELECT * FROM button_action ORDER BY rowid").fetchall()


STATES = "SELECT id, days_before, recipients, state FROM reminder ORDER BY id"


def test_a_reminder_stays_until_the_button_of_its_replacement_is_pressed(box):
    """#612: the old one was cancelled at once, so a button nobody pressed left the item with no reminder."""
    answer, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    asked = answer["reminders"][0]
    assert asked["status"] == "waits_for_the_persons_button"
    assert "the reminder it replaces stays" in asked["say"]
    conn = box[0].conn
    assert rows(conn, STATES) == [(1, 0, '["owner"]', "active")]
    assert box[0].reminders.pressed(buttons[0], "owner")
    assert rows(conn, STATES) == [(1, 0, '["owner"]', "cancelled"), (2, 0, '["owner", "member"]', "active")]


def test_a_replacement_refused_at_the_press_leaves_the_old_reminder(box):
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    conn = box[0].conn
    conn.execute("UPDATE pending_reminder SET payload = json_set(payload, '$.start', '2027-01-14')")
    assert box[0].reminders.pressed(buttons[0], "owner")
    assert rows(conn, STATES) == [(1, 0, '["owner"]', "active")]


def test_each_button_replaces_the_reminder_of_its_own_day(box):
    _, buttons = for_both_after_a_letter(
        box, [{"for": "both"}, {"days_before": 1, "for": "both"}], before=({"days_before": 1}, {})
    )
    conn = box[0].conn
    assert box[0].reminders.pressed(buttons[0], "owner")  # the one on the day itself
    assert rows(conn, "SELECT days_before, recipients FROM reminder WHERE state = 'active' ORDER BY id") == [
        (1, '["owner"]'),
        (0, '["owner", "member"]'),
    ]


def test_a_reminder_with_no_replacement_waiting_goes_at_once(box):
    """Two of the owner's own, one for both wanted: the button's stays, the other was taken off by the person."""
    for_both_after_a_letter(box, [{"for": "both"}], before=({"days_before": 3}, {}))
    assert rows(box[0].conn, STATES) == [(1, 3, '["owner"]', "cancelled"), (2, 0, '["owner"]', "active")]


def test_a_reminder_set_at_once_takes_the_place_of_its_own_day(box):
    """The new one of the same day needs no button, so the old one goes; the other day's waits for its button."""
    for_both_after_a_letter(
        box, [{"time": "12:00"}, {"days_before": 1, "for": "both"}], before=({}, {"days_before": 1})
    )
    assert rows(box[0].conn, STATES) == [
        (1, 0, '["owner"]', "cancelled"),
        (2, 1, '["owner"]', "active"),
        (3, 0, '["owner"]', "active"),
    ]


def test_two_reminders_made_one_for_both_stay_until_the_press(box):
    """The review's I1: the owner's and the member's own, asked to be one for both, each stay until the button."""
    owner(box)
    call(box, "plan", {"text": "birthday", "date": "2027-02-20", "time": "10:00",
                       "remind": [{}, {"for": "member"}]})  # fmt: skip
    conn = box[0].conn
    conn.execute("UPDATE reminder SET created_by = 'member' WHERE id = 2")
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}], before=None)
    assert rows(conn, STATES) == [(1, 0, '["owner"]', "active"), (2, 0, '["member"]', "active")]
    assert box[0].reminders.pressed(buttons[0], "owner")
    assert rows(conn, "SELECT recipients FROM reminder WHERE state = 'active'") == [('["owner", "member"]',)]


def test_a_reminder_set_at_once_never_takes_the_one_a_button_waits_to_replace(box):
    """The review's I2: whatever the order the model lists them in."""
    for_both_after_a_letter(box, [{"time": "12:00"}, {"for": "both"}])
    assert rows(box[0].conn, "SELECT id, at_time, state FROM reminder ORDER BY id") == [
        (1, "10:00", "active"),
        (2, "12:00", "active"),
    ]


def test_a_reminder_whose_people_are_served_at_once_does_not_wait_for_anothers_button(box):
    """The re-review's A: "me at 12, the other one at 10": the owner is never reminded at both."""
    for_both_after_a_letter(box, [{"time": "12:00"}, {"for": "member"}])
    assert rows(box[0].conn, "SELECT id, at_time, state FROM reminder ORDER BY id") == [
        (1, "10:00", "cancelled"),
        (2, "12:00", "active"),
    ]


def test_each_button_of_one_day_replaces_the_reminder_of_its_own_time(box):
    _, buttons = for_both_after_a_letter(
        box, [{"time": "18:00", "for": "both"}, {"for": "both"}], before=({}, {"time": "18:00"})
    )
    assert box[0].reminders.pressed(buttons[0], "owner")
    assert rows(box[0].conn, "SELECT at_time, recipients FROM reminder WHERE state = 'active' ORDER BY id") == [
        ("10:00", '["owner"]'),
        ("18:00", '["owner", "member"]'),
    ]


def test_a_press_sets_and_cancels_together_or_not_at_all(box, monkeypatch):
    """The review's I3: a failure while the old one goes leaves the old one alone, never both."""
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])

    def broken(*_args):
        raise RuntimeError("cut")

    monkeypatch.setattr(box[0].reminders, "_cancelled", broken)
    with pytest.raises(RuntimeError):
        box[0].reminders.pressed(buttons[0], "owner")
    assert rows(box[0].conn, STATES) == [(1, 0, '["owner"]', "active")]


def test_a_press_after_the_old_reminder_was_cancelled_still_sets_the_new_one(box):
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    box[0].reminders.cancel("owner", 1, item_too=False)
    assert box[0].reminders.pressed(buttons[0], "owner")
    assert rows(box[0].conn, STATES) == [(1, 0, '["owner"]', "cancelled"), (2, 0, '["owner", "member"]', "active")]


def test_a_kept_reminder_follows_a_new_date_and_what_the_item_is(box):
    """The review's 9: the item becomes an appointment, so the kept one comes once, with no buttons."""
    owner(box)
    call(box, "plan", {"text": "birthday", "date": "2027-02-20", "time": "10:00", "remind": [{}]})
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    call(box, "plan", {"id": "i1", "date": "2027-02-21", "todo": False, "remind": [{"for": "both"}]})
    assert rows(box[0].conn, "SELECT start_date, until_done, state FROM reminder") == [("2027-02-21", 0, "active")]


def test_a_new_set_of_reminders_drops_every_button_still_waiting(box):
    """The review's 6: remind names the whole set, so what an earlier call asked is off."""
    _, buttons = for_both_after_a_letter(box, [{}, {"days_before": 1, "for": "both"}])
    call(box, "plan", {"id": "i1", "remind": [{}]})
    assert not box[0].reminders.pressed(buttons[0], "owner")
    assert rows(box[0].conn, STATES) == [(1, 0, '["owner"]', "active")]


def test_another_repeat_drops_a_button_that_would_set_the_old_one(box):
    owner(box)
    call(box, "plan", {"text": "gym", "date": "2027-01-18", "time": "18:00", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{}]})  # fmt: skip
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}], before=None)
    call(box, "plan", {"id": "i1", "repeat": {"kind": "weekly", "weekdays": ["fri"]}})
    assert not box[0].reminders.pressed(buttons[0], "owner")
    [(state, rule)] = rows(box[0].conn, "SELECT state, rule FROM reminder")
    assert (state, json.loads(rule)["weekdays"]) == ("active", [4])


def test_a_new_date_puts_the_waiting_button_off_and_says_so(box):
    """#614: the press would set the reminder on the old date, and cancel the one that moved rightly."""
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    answer = call(box, "plan", {"id": "i1", "date": "2027-02-21"})
    [off] = [entry for entry in answer["reminders"] if entry["status"] == "button_off"]
    assert (off["days_before"], off["time"], off["for"]) == (0, "10:00", ["Owner", "Member"])
    assert "remind" in off["say"]
    assert not box[0].reminders.pressed(buttons[0], "owner")
    assert rows(box[0].conn, "SELECT start_date, recipients, state FROM reminder") == [
        ("2027-02-21", '["owner"]', "active")
    ]


def test_a_new_time_puts_the_waiting_button_off_too(box):
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    call(box, "plan", {"id": "i1", "time": "15:00"})
    assert not box[0].reminders.pressed(buttons[0], "owner")


@pytest.mark.parametrize("change", [
    {"date": "2027-02-22", "remind": [{}]},
    {"repeat": {"kind": "monthly", "day": 20}},
])  # fmt: skip
def test_another_persons_change_puts_the_waiting_button_off_and_says_whose_it_was(box, change):
    """The review of #614, I1: the owner's button stayed, and its press set the reminder on the old day."""
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    call(box, "matter", {"title": "Family"})  # a thing both see
    box[0].conn.execute("UPDATE item SET matter_id = 1")
    turn(box, MEMBER, "run-2", "move it", 20)
    answer = call(box, "plan", {"id": "i1", **change}, run_id="run-2")
    [off] = [entry for entry in answer["reminders"] if entry["status"] == "button_off"]
    assert off["asked_by"] == "Owner"
    assert box[0].reminders.waiting(1) == []
    assert not box[0].reminders.pressed(buttons[0], "owner")


def test_another_repeat_says_that_the_waiting_button_is_off(box):
    """The review of #614, I2: the button greyed, and the model said only that the item changed."""
    for_both_after_a_letter(box, [{"for": "both"}])
    answer = call(box, "plan", {"id": "i1", "repeat": {"kind": "monthly", "day": 20}})
    assert [entry["for"] for entry in answer["reminders"] if entry["status"] == "button_off"] == [["Owner", "Member"]]


def test_a_question_still_queued_never_goes_once_it_is_off(box):
    for_both_after_a_letter(box, [{"for": "both"}])
    call(box, "plan", {"id": "i1", "date": "2027-02-21"})
    states = rows(box[0].conn, "SELECT state, last_error FROM outbound WHERE idempotency_key LIKE 'reminder_ask:%'")
    assert states == [("FAILED", "withdrawn")]


def test_a_question_a_restart_lost_does_not_wait(box):
    owner(box)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    call(box, "plan", {"text": "pay", "date": "2027-01-22", "time": "10:00", "remind": [{"for": "member"}]})
    assert len(box[0].reminders.waiting(1)) == 1
    box[0].reminders._unsaid.clear()  # Core started again before it was said
    assert box[0].reminders.waiting(1) == []


def test_a_new_name_goes_into_the_reminder_that_waits_for_its_button(box):
    """In a turn whose own words name the other person; else a document may have given it (the review of #805)."""
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    turn(box, OWNER, "run-name", "Call the one for Member and me Anna's birthday", 90)
    answer = call(box, "plan", {"id": "i1", "text": "Anna's birthday"}, run_id="run-name")
    assert not [entry for entry in answer["reminders"] if entry["status"] == "button_off"]
    assert box[0].reminders.pressed(buttons[0], "owner")
    assert rows(box[0].conn, "SELECT text FROM reminder WHERE state = 'active'") == [("Anna's birthday",)]


def test_a_change_that_leaves_the_days_leaves_the_waiting_button(box):
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    call(box, "plan", {"id": "i1", "date": "2027-02-20", "in_summary": False})
    assert box[0].reminders.pressed(buttons[0], "owner")


def test_a_button_put_off_is_greyed_on_its_message(box):
    """#614: it looked alive, and a press said that it no longer works."""
    for_both_after_a_letter(box, [{"for": "both"}])
    conn = box[0].conn
    conn.execute(
        "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 77 WHERE idempotency_key LIKE 'reminder_ask:%'"
    )
    call(box, "plan", {"id": "i1", "date": "2027-02-21"})
    [(payload,)] = rows(conn, "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup'")
    edit = json.loads(payload)
    assert edit["message_id"] == 77
    assert "disabled" in edit["reply_markup"]["inline_keyboard"][0][0]


def test_matters_shows_a_reminder_that_waits_for_its_button(box):
    """#614: in a later turn the model could not say that a button still waits."""
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    [item] = [i for i in call(box, "matters", {})["loose"] if i["id"] == "i1"]
    assert item["waits_for_button"] == [{"days_before": 0, "time": "10:00", "for": ["Owner", "Member"]}]
    assert box[0].reminders.pressed(buttons[0], "owner")
    [item] = [i for i in call(box, "matters", {})["loose"] if i["id"] == "i1"]
    assert "waits_for_button" not in item


def test_a_question_dropped_before_it_was_said_is_never_said(box):
    owner(box)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    call(box, "plan", {"text": "pay", "date": "2027-01-22", "time": "10:00", "remind": [{"for": "member"}]})
    call(box, "plan", {"id": "i1", "remind": [{"time": "12:00", "for": "member"}]})
    box[0].reminders.say_unsaid(older_than=0)
    assert len(texts(box[0].conn, "reminder_ask:")) == 1


def test_a_replacement_asked_again_takes_the_first_buttons_place(box):
    """The same change asked twice: one button sets it, the other does nothing, so nobody is reminded twice."""
    _, buttons = for_both_after_a_letter(box, [{"for": "both"}])
    call(box, "plan", {"id": "i1", "remind": [{"time": "12:00", "for": "both"}]})
    box[0].reminders.say_unsaid(older_than=0)
    last = box[0].conn.execute("SELECT * FROM button_action ORDER BY rowid DESC").fetchone()
    assert not box[0].reminders.pressed(buttons[0], "owner")
    assert box[0].reminders.pressed(last, "owner")
    assert rows(box[0].conn, "SELECT at_time, recipients FROM reminder WHERE state = 'active'") == [
        ("12:00", '["owner", "member"]')
    ]


def test_another_member_cannot_change_a_loose_item_set_for_themselves(box):
    owner(box)
    call(box, "plan", {"text": "my pills", "date": "2027-01-20", "remind": [{}]})
    turn(box, MEMBER, "run-2", "plans", 20)
    with pytest.raises(ToolRefused, match="no such item"):
        call(box, "plan", {"id": "i1", "date": "2027-01-21"}, run_id="run-2")


def test_a_fact_with_no_date_given_puts_the_item_on_the_facts_date(box):
    turn(box, OWNER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT)["fact"]
    call(box, "plan", {"text": "renew the permit", "fact": fact, "remind": [{"days_before": 30}]})
    conn = box[0].conn
    assert rows(conn, "SELECT on_date, fact_key FROM item") == [("2027-11-07", fact.removeprefix("fact:"))]
    assert rows(conn, "SELECT start_date FROM reminder") == [("2027-10-08",)]


# ---- done and drop (task 4) ------------------------------------------------------------------------------------------


def at(box, *moment):
    """Reminders' clock to a local moment (the tools' turn clock stays at NOW)."""
    stamp = datetime(*moment, tzinfo=ZONE).timestamp()
    box[0].reminders.clock = lambda: stamp


def item_of(conn, reminder):
    return conn.execute("SELECT item_id FROM reminder WHERE id = ?", (reminder,)).fetchone()[0]


def test_done_closes_a_one_off_and_its_reminders_stop(box):
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-01-20", "time": "10:00", "remind": [{}]})
    answer = call(box, "done", {"id": "i1"})
    assert (answer["status"], answer["text"], answer["occurrence"]) == ("done", "pay the bill", "2027-01-20")
    conn = box[0].conn
    assert rows(conn, "SELECT state FROM item") == [("done",)]
    assert rows(conn, "SELECT done_by FROM item_done") == [("klepa:owner",)]
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0


def test_a_monthly_bill_paid_early_closes_the_next_occurrence(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "time": "10:00",
                       "repeat": {"kind": "monthly", "day": 20}, "remind": [{}]})  # fmt: skip
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-01-20"
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0
    at(box, 2027, 2, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1


def test_done_on_a_repeat_picks_the_latest_open_occurrence_on_or_before_today(box):
    owner(box)
    conn = box[0].conn
    matters.new_item(conn, space_id="shared", created_by="owner", text="water the plants",
                     on_date=datetime(2026, 12, 10).date(), rule=Rule.parse({"kind": "monthly", "day": 10}),
                     todo=True, now=NOW - 40 * 86400)  # fmt: skip
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-01-10"
    again = call(box, "done", {"id": "i1"})  # #958: said again, it closes no other
    assert (again["status"], again["occurrence"], again["next"]) == ("already done", "2027-01-10", "2027-02-10")
    assert call(box, "done", {"id": "i1", "date": "2027-02-10"})["occurrence"] == "2027-02-10"


def test_an_occurrence_before_the_item_existed_never_counts(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-10", "repeat": {"kind": "monthly", "day": 10}})
    assert call(box, "done", {"id": "i1"})["occurrence"] == "2027-02-10"
    call(box, "plan", {"text": "renew the card", "date": "2027-03-10", "repeat": {"kind": "monthly", "day": 10}})
    with pytest.raises(ToolRefused, match="nothing of it waits"):
        call(box, "done", {"id": "i2"})


def test_done_with_a_date_that_is_not_one_of_its_days_is_refused(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-02-10", "repeat": {"kind": "monthly", "day": 10}})
    with pytest.raises(ToolRefused, match="not one of its days"):
        call(box, "done", {"id": "i1", "date": "2027-02-11"})
    assert call(box, "done", {"id": "i1", "date": "2027-02-10"})["occurrence"] == "2027-02-10"


def test_klepa_marks_a_thing_done_when_the_person_shows_it(box):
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


def test_undo_opens_only_klepas_mark_and_it_comes_again_in_an_hour(box):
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


def test_the_one_who_set_it_for_another_marks_it_done(box):
    conn = box[0].conn
    reminder, _ = waiting(conn, recipients=("member",))
    owner(box)
    assert call(box, "done", {"id": f"i{item_of(conn, reminder)}"})["status"] == "done"


def test_drop_cancels_the_item_and_its_reminders_and_the_author_is_told(box):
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


def test_drop_undo_restores_only_what_the_drop_took(box):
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


def test_drop_is_one_removal_a_turn(box):
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-02-20"})
    call(box, "plan", {"text": "call the bank", "date": "2027-02-21"})
    call(box, "drop", {"id": "i1"})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": "i2"})


# ---- ported from the retired remind, move_reminder, cancel_reminder and comes_again (stage 4a, #200, #217) ---
def test_a_part_of_the_day_and_a_bare_date_get_the_owners_times(box):
    turn(box, OWNER, "run-1", "remind me tomorrow evening", 10)
    remind(box, {"text": "call mum", "date": "2027-01-16", "part": "evening"})
    remind(box, {"text": "pills", "date": "2027-01-17"})
    assert rows(box[0].conn, "SELECT at_time, exact FROM reminder ORDER BY id") == [("19:00", 0), ("09:00", 0)]


def test_a_repeated_reminder_for_another_member_by_name(box):
    turn(box, OWNER, "run-1", "remind Member every monday", 10)
    remind(box, {"text": "trash", "date": "2027-01-18", "time": "19:00", "for": "member",
                 "repeat": {"kind": "weekly", "weekdays": ["mon"]}})  # fmt: skip
    row = box[0].conn.execute("SELECT recipients, rule FROM reminder").fetchone()
    assert json.loads(row["recipients"]) == ["member"]
    assert json.loads(row["rule"])["weekdays"] == [0]


def test_a_time_core_cannot_keep_is_refused_with_why(box):
    turn(box, OWNER, "run-1", "remind me", 10)
    with pytest.raises(ToolRefused, match="passed"):
        remind(box, {"text": "x", "date": "2027-01-14", "time": "10:00"})
    with pytest.raises(ToolRefused, match="no such member"):
        remind(box, {"text": "x", "date": "2027-01-15", "time": "10:00", "for": "Nobody"})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(0,)]


def after_a_letter(box, said="what does this letter say?"):
    """The session was given a record, and the person's own words name nobody (#786): a reminder for another person
    then waits for the creator's press."""
    turn(box, OWNER, "run-1", said, 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})


def test_after_a_record_a_reminder_for_another_waits_for_the_button(box):
    after_a_letter(box)
    answer = remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    assert answer["status"] == "waits_for_the_persons_button"
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    box[0].reminders.say_unsaid(older_than=0)
    [(chat, text)] = texts(conn, "reminder_ask:")
    assert chat == OWNER
    assert "pay" in text
    assert conn.execute("SELECT action FROM button_action").fetchone()[0].startswith("remind:")


def web_said(box, *, person="owner", refused=None):
    box[0].conn.execute(
        "INSERT INTO web_search_log(person_id, at, day, run_id, tool_call_id, query, refused) "
        "VALUES (?, ?, '2027-01-15', 'run-1', 'a', 'q', ?)",
        (person, NOW, refused),
    )


@pytest.mark.parametrize("source", ["read", "query", "web"])
def test_after_outside_text_a_reminder_for_another_waits_for_the_button(box, tmp_path, source):
    """#794: anybody can write a letter or a web page, and it may say "remind Member now"."""
    turn(box, OWNER, "run-1", "what is new?", 10)
    if source == "web":
        web_said(box)
    else:
        module_said(box, tmp_path, source)
    asked = {"text": "pay account Y", "date": "2027-01-15", "time": "18:00"}
    assert remind(box, asked | {"for": "member"})["status"] == "waits_for_the_persons_button"
    conn = box[0].conn
    assert rows(conn, "SELECT COUNT(*) FROM reminder") == [(0,)]
    box[0].reminders.say_unsaid(older_than=0)
    assert [chat for chat, _ in texts(conn, "")] == [OWNER]  # nothing goes to the other person


STRANGERS = ["read", "page"]  # what a mail says, and what a page says


@pytest.mark.parametrize("brings", STRANGERS)
@pytest.mark.parametrize("tool", ["done", "drop"])
def test_a_mail_or_a_page_closes_and_removes_nothing(box, tmp_path, brings, tool):
    """#635: a letter may say "your bill is paid". What it says is told; a message of the person's own closes it."""
    turn(box, OWNER, "run-1", "remind me to pay for gas", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    conn = box[0].conn
    [(item,)] = rows(conn, "SELECT id FROM item")
    store(conn, "ev-1", "owner", "receipt.pdf")
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, brings, run="run-2")
    more = [{}, {"evidence": "ev-1"}] if tool == "done" else [{}]
    for params in more:
        with pytest.raises(ToolRefused, match="read their mail, a page or the like"):
            call(box, tool, {"id": f"i{item}"} | params, run_id="run-2")
    assert rows(conn, "SELECT state FROM item") == [("open",)]
    turn(box, OWNER, "run-3", "yes, it is", 30)
    call(box, tool, {"id": f"i{item}"}, run_id="run-3")
    assert rows(conn, "SELECT state FROM item") != [("open",)]
    turn(box, OWNER, "run-4", "take that back, and what is new in my mail?", 40)
    module_said(box, tmp_path, brings, run="run-4")
    call(box, tool, {"id": f"i{item}", "undo": True}, run_id="run-4")  # an undo opens what the person had
    assert rows(conn, "SELECT state FROM item") == [("open",)]


@pytest.mark.parametrize("brings", STRANGERS)
def test_a_mail_or_a_page_silences_nothing(box, tmp_path, brings):
    """The review of #635: a bill whose reminders a letter had taken off would stay open and say nothing."""
    turn(box, OWNER, "run-1", "remind me of gas and of the rent", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    call(box, "matter", {"title": "House bills"})
    rent = {"text": "pay the rent", "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}, "nudge": True}
    call(box, "plan", rent)
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, brings, run="run-2")
    taken_off = [("plan", {"id": "i1", "remind": []}), ("plan", {"id": "i2", "nudge": False})]
    for tool, params in (*taken_off, ("matter", {"id": "m1", "close": True})):
        with pytest.raises(ToolRefused, match="read their mail, a page or the like"):
            call(box, tool, params, run_id="run-2")
    call(box, "plan", {"id": "i1", "date": "2027-01-22", "nudge": False}, run_id="run-2")  # it moves, and still reminds
    call(box, "plan", {"text": "look at the letter", "date": "2027-01-23"}, run_id="run-2")
    call(box, "plan", {"id": "i3", "date": "2027-01-24", "remind": []}, run_id="run-2")  # it had none to take off
    conn = box[0].conn
    assert rows(conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(1,)]
    turn(box, OWNER, "run-3", "take them off", 30)
    for tool, params in taken_off:
        call(box, tool, params, run_id="run-3")
    assert rows(conn, "SELECT nudge FROM item") == [(0,), (0,), (0,)]


MOVED = "name the old day and the new one of each"


@pytest.mark.parametrize("brings", STRANGERS)
def test_days_moved_after_a_mail_or_a_page_are_named_old_and_new(box, tmp_path, brings):
    """#1054: an item on a far day is open and silent, and an honest move looks the same: so the person hears both."""
    turn(box, OWNER, "run-1", "remind me of gas", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, brings, run="run-2")
    moved = call(box, "plan", {"id": "i1", "date": "2028-01-22"}, run_id="run-2")
    assert moved["days_moved"] == {
        "date": {"was": "2027-01-20", "now": "2028-01-22"},
        "reminders of Owner": {"was": ["2027-01-20"], "now": ["2028-01-22"]},
    }
    assert MOVED in moved["say"]
    same = call(box, "plan", {"id": "i1", "text": "pay for gas, contract 17", "time": "19:00"}, run_id="run-2")
    assert "days_moved" not in same
    assert MOVED not in same["say"]
    turn(box, OWNER, "run-3", "no, on the 21st", 30)
    own = call(box, "plan", {"id": "i1", "date": "2027-01-21"}, run_id="run-3")
    assert "days_moved" not in own
    assert MOVED not in own["say"]


@pytest.mark.parametrize(
    ("change", "moved"),
    [
        ({"until": "2027-01-21"}, {"until": {"was": "2027-03-01", "now": "2027-01-21"}}),
        (
            {"remind": [{"days_before": 0, "time": "18:00"}]},  # the near one goes, the last one stays
            {"reminders of Owner": {"was": ["2027-01-18", "2027-01-20"], "now": ["2027-01-20"]}},
        ),
    ],
)
def test_a_shorter_course_and_a_reminder_less_are_named_too(box, tmp_path, change, moved):
    turn(box, OWNER, "run-1", "the pills", 10)
    first = {"text": "the visit", "date": "2027-01-20", "until": "2027-03-01"}
    call(box, "plan", first | {"remind": [{"days_before": 2, "time": "18:00"}, {"days_before": 0, "time": "18:00"}]})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    answer = call(box, "plan", {"id": "i1"} | change, run_id="run-2")
    assert answer["days_moved"] == moved


def test_another_repeat_after_a_mail_is_named_too(box, tmp_path):
    turn(box, OWNER, "run-1", "the rent", 10)
    call(box, "plan", {"text": "the rent", "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    yearly = {"id": "i1", "repeat": {"kind": "yearly", "month": 1, "day": 25}}
    answer = call(box, "plan", yearly, run_id="run-2")
    assert set(answer["days_moved"]) == {"repeat"}
    assert answer["days_moved"]["repeat"]["was"]["kind"] == "monthly"
    assert answer["days_moved"]["repeat"]["now"]["kind"] == "yearly"
    assert MOVED in answer["say"]


def test_a_date_given_after_a_mail_is_no_new_repeat(box, tmp_path):
    turn(box, OWNER, "run-1", "the plumber, some day", 10)
    call(box, "plan", {"text": "the plumber"})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    answer = call(box, "plan", {"id": "i1", "date": "2027-01-22"}, run_id="run-2")
    assert answer["days_moved"] == {"date": {"was": None, "now": "2027-01-22"}}


def test_a_wrong_id_after_a_mail_is_refused_as_ever(box, tmp_path):
    turn(box, OWNER, "run-1", "what is new in my mail?", 10)
    module_said(box, tmp_path, "read")
    with pytest.raises(ToolRefused):
        call(box, "plan", {"id": "i99", "date": "2027-01-22"})


def test_a_bills_own_day_moved_after_a_mail_is_named(box, tmp_path):
    turn(box, OWNER, "run-1", "the rent", 10)
    rent = {"text": "pay the rent", "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}, "nudge": True}
    call(box, "plan", rent)
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    month = {"cycle": "2027-01-25", "due_on": "2027-02-05"}
    answer = call(box, "plan", {"id": "i1", "period": month}, run_id="run-2")
    days = answer["days_moved"]["to be paid by"]
    assert "2027-01-25" in days["was"] and "2027-02-05" not in days["was"]  # noqa: PT018
    assert "2027-02-05" in days["now"] and "2027-01-25" not in days["now"]  # noqa: PT018
    assert MOVED in answer["say"]


@pytest.mark.parametrize("quiet", [{"in_summary": False}, {"todo": False}])
def test_a_mail_makes_an_item_no_quieter(box, tmp_path, quiet):
    turn(box, OWNER, "run-1", "remind me of gas", 10)
    first = {"text": "pay for gas", "date": "2027-01-20", "todo": True, "in_summary": True}
    call(box, "plan", first | {"remind": [{"time": "18:00"}]})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    with pytest.raises(ToolRefused, match="read their mail, a page or the like"):
        call(box, "plan", {"id": "i1"} | quiet, run_id="run-2")
    turn(box, OWNER, "run-3", "yes", 30)
    call(box, "plan", {"id": "i1"} | quiet, run_id="run-3")
    turn(box, OWNER, "run-4", "and my mail?", 40)
    module_said(box, tmp_path, "read", run="run-4")
    call(box, "plan", {"id": "i1"} | quiet, run_id="run-4")  # it is so already


@pytest.mark.parametrize("less", [{"every": "hour", "times": 1}, {"times": 0}])  # once, too (#1240)
def test_a_reminder_that_comes_again_less_after_a_mail_is_named(box, tmp_path, less):
    turn(box, OWNER, "run-1", "remind me of gas until I pay", 10)
    until_done = {"every": "hour", "until_done": True}
    gas = {"text": "pay for gas", "date": "2027-01-20", "remind": [{"time": "18:00", "comes_again": until_done}]}
    call(box, "plan", gas)
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    once = {"id": "i1", "remind": [{"time": "18:00", "comes_again": less}]}
    assert call(box, "plan", once, run_id="run-2")["days_moved"] == {
        "how it comes again for Owner": {"was": [until_done], "now": [less]}
    }


def test_one_of_two_alike_that_comes_again_less_is_named_too(box, tmp_path):
    turn(box, OWNER, "run-1", "remind me of gas twice, until I pay", 10)
    again = {"every": "hour", "until_done": True}
    first, second = {"time": "10:00", "comes_again": again}, {"time": "18:00", "comes_again": again}
    call(box, "plan", {"text": "pay for gas", "date": "2027-01-20", "remind": [first, second]})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")
    less = second | {"comes_again": {"every": "hour", "times": 1}}
    moved = call(box, "plan", {"id": "i1", "remind": [first, less]}, run_id="run-2")["days_moved"]
    assert list(moved) == ["how it comes again for Owner"]


def test_one_more_reminder_after_a_mail_moves_nothing(box, tmp_path):
    turn(box, OWNER, "run-1", "remind me of gas", 10)
    call(box, "plan", {"text": "pay for gas", "date": "2027-01-20", "remind": [{"time": "18:00"}]})
    turn(box, OWNER, "run-2", "my mail? and remind me of gas a day before too", 20)
    module_said(box, tmp_path, "read", run="run-2")
    both = [{"time": "18:00"}, {"time": "18:00", "days_before": 1}]
    assert "days_moved" not in call(box, "plan", {"id": "i1", "remind": both}, run_id="run-2")


def test_days_moved_before_a_refusal_are_named_with_it(box, tmp_path, monkeypatch):
    turn(box, OWNER, "run-1", "remind me of gas", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")

    def refused(*_, **__):
        raise ReminderRefused("not now")

    monkeypatch.setattr(box[0].reminders, "move", refused)
    with pytest.raises(ToolRefused, match=r"not now.*2027-01-20.*2029-01-22"):
        call(box, "plan", {"id": "i1", "date": "2029-01-22"}, run_id="run-2")


def notes_of(conn):
    return rows(conn, "SELECT title, notes FROM matter")[0]


@pytest.mark.parametrize("brings", STRANGERS)
def test_a_mail_or_a_page_takes_no_line_out_of_a_list(box, tmp_path, brings):
    """A letter may ask for a list without some of its lines: notes are written whole. More may be added."""
    turn(box, OWNER, "run-1", "keep my ideas", 10)
    old = "- oak shelf\n- https://shop.example/a?id=1-\n- milk\n- rye milk\n- maps.example/Ab shop.example?p=Q"
    call(box, "matter", {"title": "Ideas", "notes": old})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    call(box, "matter", {"id": "m1", "notes": old + "\n- a lamp"}, run_id="run-2")
    old += "\n- a lamp"
    module_said(box, tmp_path, brings, run="run-2")
    conn = box[0].conn
    for worse in (
        "",
        "- oak shelf",
        old.replace("oak shelf", "pine shelf"),
        old.replace("milk", "milkshake"),
        old.replace("id=1", "id=2"),
        old.replace("shop.example", "shop-example"),
        old.replace("- milk", "- \u2705 milk"),
        old.replace("- milk", "- [x] milk"),
        old.replace("- milk", "- \u2612 milk"),
        old.replace("- milk", "- \u274c milk"),
        old.replace("- milk\n", ""),  # "rye milk" is a line of its own
        old.replace("id=1-", "id=1"),
        old.replace("/Ab", "/ab"),
        old.replace("?p=Q", "?p=q"),
        old.replace("- milk", "- ~~milk~~"),
    ):
        with pytest.raises(ToolRefused, match="stays as it is"):
            call(box, "matter", {"id": "m1", "notes": worse}, run_id="run-2")
    with pytest.raises(ToolRefused, match="stays as it is"):
        call(box, "matter", {"id": "m1", "title": "Junk"}, run_id="run-2")
    assert notes_of(conn) == ("Ideas", old)
    more = "Ideas:\n* Oak shelf\n* A white chair (https://shop.example/a?id=1-).\n"
    more += "* Rye milk\n* milk\n* maps.example/Ab, shop.example?p=Q\n* a lamp\n* the hotel, 4 May"
    call(box, "matter", {"id": "m1", "title": "Ideas for home", "notes": more}, run_id="run-2")
    assert notes_of(conn) == ("Ideas for home", more)
    turn(box, OWNER, "run-3", "take the milk out", 30)
    call(box, "matter", {"id": "m1", "notes": "* Oak shelf"}, run_id="run-3")
    assert notes_of(conn) == ("Ideas for home", "* Oak shelf")


@pytest.mark.parametrize("brings", STRANGERS)
def test_a_full_list_after_a_mail_or_a_page_takes_an_item(box, tmp_path, brings):
    turn(box, OWNER, "run-1", "keep my ideas", 10)
    call(box, "matter", {"title": "Ideas", "notes": "a " * 498 + "b"})
    turn(box, OWNER, "run-2", "put the hotel of that mail there", 20)
    module_said(box, tmp_path, brings, run="run-2")
    with pytest.raises(ToolRefused, match="plan with matter"):
        call(box, "matter", {"id": "m1", "notes": "a " * 498 + "b\nthe hotel"}, run_id="run-2")
    call(box, "plan", {"text": "the hotel", "matter": "m1"}, run_id="run-2")
    with pytest.raises(ToolRefused, match="keep them short"):  # a new one has no place for an item yet
        call(box, "matter", {"title": "Hotels", "notes": "a " * 501}, run_id="run-2")
    assert rows(box[0].conn, "SELECT text, matter_id FROM item") == [("the hotel", 1)]


@pytest.mark.parametrize("brings", STRANGERS)
def test_a_mail_or_a_page_leaves_the_words_of_an_item(box, tmp_path, brings):
    turn(box, OWNER, "run-1", "remind me to pay for gas", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, brings, run="run-2")
    conn = box[0].conn
    with pytest.raises(ToolRefused, match="stays as it is"):
        call(box, "plan", {"id": "i1", "text": "pay for water"}, run_id="run-2")
    call(box, "plan", {"id": "i1", "text": "Pay for gas, contract 17", "date": "2027-01-22"}, run_id="run-2")
    assert rows(conn, "SELECT text, on_date FROM item") == [("Pay for gas, contract 17", "2027-01-22")]
    turn(box, OWNER, "run-3", "no, call it water", 30)
    call(box, "plan", {"id": "i1", "text": "pay for water"}, run_id="run-3")
    assert rows(conn, "SELECT text FROM item") == [("pay for water",)]


@pytest.mark.parametrize("brings", STRANGERS)
def test_a_mail_or_a_page_forgets_nothing_and_turns_no_summary_off(box, tmp_path, brings):
    turn(box, OWNER, "run-1", "the gas contract is 17", 10)
    fact = call(box, "remember", {"statement": "The gas contract is 17", "quote": "the gas contract is 17"})["fact"]
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, brings, run="run-2")
    for tool, params in (("forget", {"item": fact}), ("week_summary", {"mode": "off"})):
        with pytest.raises(ToolRefused, match="read their mail, a page or the like"):
            call(box, tool, params, run_id="run-2")
    turn(box, OWNER, "run-3", "forget it", 30)
    call(box, "forget", {"item": fact}, run_id="run-3")
    turn(box, OWNER, "run-4", "bring it back, and what is new in my mail?", 40)
    module_said(box, tmp_path, brings, run="run-4")
    assert call(box, "forget", {"item": fact, "undo": True}, run_id="run-4")["status"] == "restored"


def test_what_ran_before_a_page_was_read_is_taken_and_a_look_without_words_bars_nothing(box, tmp_path):
    """ "Bought the milk, and here is a link": the order of the calls decides, not the turn."""
    turn(box, OWNER, "run-1", "milk and bread", 10)
    for text in ("milk", "bread"):
        call(box, "plan", {"text": text})
    turn(box, OWNER, "run-2", "bought the milk, and here is a link", 20)
    module_said(box, tmp_path, "page", run="run-2", size=0)  # it did not open
    call(box, "done", {"id": "i1"}, run_id="run-2")
    module_said(box, tmp_path, "page", run="run-2")
    with pytest.raises(ToolRefused, match="a page or the like"):
        call(box, "done", {"id": "i2"}, run_id="run-2")
    assert rows(box[0].conn, "SELECT state FROM item") == [("done",), ("open",)]


def test_the_weather_and_an_unread_mailbox_close_what_the_person_says(box, tmp_path):
    turn(box, OWNER, "run-1", "remind me to pay for gas", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    turn(box, OWNER, "run-2", "gas is paid, and what is the weather?", 20)
    module_said(box, tmp_path, "query", run="run-2")
    module_said(box, tmp_path, "read", run="run-2", outcome="failed", size=0)
    [(item,)] = rows(box[0].conn, "SELECT id FROM item")
    call(box, "done", {"id": f"i{item}"}, run_id="run-2")
    assert rows(box[0].conn, "SELECT state FROM item") == [("done",)]


@pytest.mark.parametrize(("said", "waits"), [("what is new in my mail?", True), ("and remind her now too", False)])
def test_one_more_of_ones_own_reminder_after_a_mail_needs_ones_own_words(box, tmp_path, said, waits):
    """#832 beside #794: "remind her now too" counts in the person's message, never in a letter."""
    asked = {"text": "take the pills", "date": "2027-01-15", "time": "18:00", "for": "member"}
    turn(box, OWNER, "run-1", "remind Member to take the pills", 10)
    first = remind(box, asked)
    turn(box, OWNER, "run-2", said, 20)
    module_said(box, tmp_path, "read", run="run-2")
    both = [{"for": "member"}, {"for": "member", "time": "now"}]
    call(box, "plan", {"id": first["id"], "remind": both}, run_id="run-2")
    conn = box[0].conn
    assert rows(conn, "SELECT COUNT(*) FROM pending_reminder") == [(int(waits),)]
    assert rows(conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(1 if waits else 2,)]


def test_outside_text_that_never_came_asks_for_no_button(box, tmp_path):
    turn(box, OWNER, "run-1", "remind Member to pay", 10)
    module_said(box, tmp_path, "read", outcome="failed", size=0)
    module_said(box, tmp_path, "read", person="member")
    web_said(box, refused="digits")
    asked = {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"}
    assert remind(box, asked)["status"] != "waits_for_the_persons_button"


def test_only_the_creators_press_sets_it(box):
    after_a_letter(box)
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    box[0].reminders.say_unsaid(older_than=0)  # no answer came: the question went alone
    conn = box[0].conn
    button = conn.execute("SELECT * FROM button_action").fetchone()
    reminders = box[0].reminders
    assert not reminders.pressed(button, "member")
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    assert reminders.pressed(button, "owner")
    assert not reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")  # once
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 1


def test_the_list_shows_only_the_persons_own_and_those_for_them(box):
    turn(box, OWNER, "run-1", "remind", 10)
    remind(box, {"text": "mine", "date": "2027-01-15", "time": "18:00"})
    turn(box, MEMBER, "run-2", "remind", 20)
    remind(box, {"text": "theirs", "date": "2027-01-15", "time": "18:00"}, run_id="run-2")
    assert [item["text"] for item in loose(box)] == ["mine"]


def test_a_forwarded_message_counts_as_external_for_the_button(box):
    """The final review's I6: a forwarded text is someone else's words, as a document is."""
    turn(box, OWNER, "run-1", "remind Member tomorrow to pay account X", 10, forwarded=True)
    answer = remind(box, {"text": "pay", "date": "2027-01-16", "time": "09:00", "for": "member"})
    assert answer["status"] == "waits_for_the_persons_button"


def test_the_ask_is_checked_before_it_is_sent(box):
    """The final review's I5: what Core would refuse at the press is refused at once."""
    after_a_letter(box)
    with pytest.raises(ToolRefused, match="passed"):
        remind(box, {"text": "pay", "date": "2027-01-14", "time": "10:00", "for": "member"})
    assert box[0].conn.execute("SELECT COUNT(*) FROM pending_reminder").fetchone()[0] == 0


def test_a_press_too_late_says_it_could_not_set_it(box):
    """The final review's I5: a refusal at the press is told, not silent."""
    after_a_letter(box)
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    box[0].reminders.say_unsaid(older_than=0)
    conn = box[0].conn
    conn.execute("UPDATE pending_reminder SET payload = json_set(payload, '$.start', '2027-01-14')")
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    assert [text for _, text in texts(conn, "reminder_not_set:")] == [
        "Couldn't set the reminder: that time has passed."
    ]


def plan_spec():
    [plan] = [tool for tool in TOOLS if tool.name == "plan"]
    return plan


def test_the_reminders_text_is_asked_as_the_whole_message_at_the_field_itself():
    """The owner's re-check (2026-12-04): the model wrote a bare title, with the rule in the tool's description; the
    rule sits on the field the model fills."""
    described = plan_spec().spec()["inputSchema"]["properties"]["text"]["description"]
    assert "as an action" in described
    assert "Reminder: <text>" in described


def test_remind_sets_a_reminder_and_the_model_says_so_in_its_own_words(box):
    """The owner's re-check (2026-12-04): the model confirms in its own words, with the moment Core gives it."""
    turn(box, OWNER, "run-1", "remind us at 18:30 to pay", 10)
    answer = remind(box, {"text": "pay the bill", "date": "2027-01-15", "time": "18:30", "for": "both"})
    assert answer["status"] == "set"
    assert answer["when"] == {"date": "2027-01-15", "weekday": "Friday", "time": "18:30", "days_from_today": 0}
    assert answer["for"] == ["Owner", "Member"]
    assert "own words" in answer["say"]
    reminders = box[0].reminders
    reminders.say_unsaid(older_than=0)
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0
    row = conn.execute("SELECT recipients, exact, created_by FROM reminder").fetchone()
    assert (json.loads(row["recipients"]), row["exact"], row["created_by"]) == (["owner", "member"], 1, "owner")


def test_cancel_and_move_are_told_by_the_model(box):
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "dentist", "date": "2027-01-20", "time": "10:00"})["id"]
    moved = call(box, "plan", {"id": item, "date": "2027-01-21", "time": "11:00"})
    assert moved["status"] == "changed"
    assert moved["reminders"][0]["status"] == "moved"
    assert moved["reminders"][0]["when"] == {
        "date": "2027-01-21", "weekday": "Thursday", "time": "11:00", "days_from_today": 6,
    }  # fmt: skip
    assert box[0].conn.execute("SELECT start_date, at_time FROM reminder").fetchone()[:] == ("2027-01-21", "11:00")
    assert call(box, "drop", {"id": item})["status"] == "dropped"
    assert loose(box) == []
    box[0].reminders.say_unsaid(older_than=0)
    assert box[0].conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0


def test_moving_to_a_date_alone_keeps_the_time(box):
    """The final review's I4: only a date keeps the time."""
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "dentist", "date": "2027-01-20", "time": "10:00"})["id"]
    for day in ("2027-01-21", "2027-01-22", "2027-01-21"):
        assert call(box, "plan", {"id": item, "date": day})["reminders"][0]["when"]["time"] == "10:00"
    assert box[0].conn.execute("SELECT at_time FROM reminder").fetchone()[0] == "10:00"


def test_the_same_thing_asked_again_is_offered_as_a_change(box):
    """The owner's test (2026-12-04): the flowers were set for 9:00, the same was asked for later, and the model set a
    second one ("why twice?"). The same thing for the same people is not made again: the model offers to change it."""
    turn(box, OWNER, "run-1", "remind me tomorrow at 9 to water the flowers", 10)
    first = remind(box, {"text": "water the flowers 🌱", "date": "2027-01-16", "time": "09:00"})
    turn(box, OWNER, "run-2", "remind me tomorrow at 20:00 to water the flowers", 11)
    asked = {"text": "Water the flowers", "date": "2027-01-16", "time": "20:00"}
    answer = remind(box, asked, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("already there", first["id"])
    assert answer["item"]["reminders"][0]["time"] == "09:00"
    assert "plan with its id" in answer["say"]
    assert "quiet_hours" not in answer
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 1
    assert remind(box, asked | {"again": True}, run_id="run-2")["status"] == "set"  # both, in their words
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 2


def test_the_same_thing_for_someone_else_or_after_a_drop_is_new(box):
    turn(box, OWNER, "run-1", "remind", 10)
    first = remind(box, {"text": "pills", "date": "2027-01-16", "time": "09:00"})
    assert remind(box, {"text": "pills", "date": "2027-01-16", "time": "10:00", "for": "member"})["status"] == "set"
    call(box, "drop", {"id": first["id"]})
    assert remind(box, {"text": "pills", "date": "2027-01-16", "time": "11:00"})["status"] == "set"


def test_the_same_thing_moved_into_the_night_is_asked_in_one_question(box):
    """Moving to a time in quiet hours is asked together with the change: one answer of the person's allows both."""
    turn(box, OWNER, "run-1", "remind me tomorrow at 9", 10)
    first = remind(box, {"text": "water the flowers", "date": "2027-01-16", "time": "09:00"})
    turn(box, OWNER, "run-2", "remind me tomorrow at 23:30", 11)
    answer = remind(box, {"text": "water the flowers", "date": "2027-01-16", "time": "23:30"}, run_id="run-2")
    assert (answer["status"], answer["quiet_hours"]) == ("already there", True)
    turn(box, OWNER, "run-3", "yes, move it", 12)
    moved = call(box, "plan", {"id": first["id"], "date": "2027-01-16", "time": "23:30", "night": True},
                 run_id="run-3")  # fmt: skip
    assert moved["reminders"][0]["status"] == "moved"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_a_time_in_quiet_hours_is_asked_in_words_and_not_set(box):
    """The owner's re-check (2026-12-04): the model asks in its own words, and nothing is set or sent."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    answer = remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    assert (answer["status"], answer["reason"]) == ("not_set", "quiet hours")
    assert "ask the person" in answer["say"]
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 0
    box[0].reminders.say_unsaid(older_than=0)
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM button_action").fetchone()[0] == 0


def test_the_night_is_set_only_after_the_persons_answer(box):
    """The model never allows the night alone (the owner's test, 2026-12-04)."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    asked = {"text": "tea", "date": "2027-01-15", "time": "23:30"}
    remind(box, asked)
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, asked | {"night": True})  # the same turn: the person has not answered
    turn(box, OWNER, "run-2", "yes, at night", 11)
    assert remind(box, asked | {"night": True}, run_id="run-2")["status"] == "set"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_one_yes_sets_every_night_time_asked_in_one_question(box):
    """#571 (the family, 2026-12-20): several night times asked in one turn; the person's one yes sets each of them,
    whatever order the model calls them in, and a call it got wrong on the way does not undo the others."""
    turn(box, OWNER, "run-1", "remind me tonight at 23:00 and every morning at 07:00", 10)
    times = (("2027-01-15", "23:00"), ("2027-01-15", "23:30"), ("2027-01-16", "06:00"))
    for day, at in times:
        assert remind(box, {"text": f"pill {at}", "date": day, "time": at})["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes, all of them", 11)
    with pytest.raises(ToolRefused, match="ask the person"):  # never asked about: no yes for it
        remind(box, {"text": "pill", "date": "2027-01-16", "time": "02:00", "night": True}, run_id="run-2")
    for day, at in reversed(times):
        answer = remind(box, {"text": f"pill {at}", "date": day, "time": at, "night": True}, run_id="run-2")
        assert answer["status"] == "set", at
    rows = box[0].conn.execute("SELECT at_time, night_ok FROM reminder ORDER BY at_time").fetchall()
    assert [tuple(row) for row in rows] == [("06:00", 1), ("23:00", 1), ("23:30", 1)]


def test_one_yes_sets_the_same_thing_at_two_night_times_asked_together(box):
    """#578, the acceptance on a real chat (2026-12-22): one thing at two night times, planned in two calls. The first
    call made it; the second met "already there", which asked about the night anew and so undid the yes given."""
    turn(box, OWNER, "run-1", "check the oven every day at 06:30 and at 23:30", 10)
    times = ("06:30", "23:30")
    for at in times:
        answer = remind(box, {"text": "check the oven", "date": "2027-01-16", "time": at})
        assert answer["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes, both", 11)
    first, second = ({"text": "check the oven", "date": "2027-01-16", "time": at, "night": True} for at in times)
    assert remind(box, first, run_id="run-2")["status"] == "set"
    assert remind(box, second, run_id="run-2")["status"] == "set"  # answered for both: nothing more to ask
    answer = remind(box, second, run_id="run-2")  # the same call again: its yes is used up, nothing made twice
    assert answer["status"] == "already there"
    rows = box[0].conn.execute("SELECT at_time, night_ok FROM reminder ORDER BY at_time").fetchall()
    assert [tuple(row) for row in rows] == [("06:30", 1), ("23:30", 1)]


def test_a_yes_to_moving_a_thing_into_the_night_is_kept_and_makes_no_second_one(box):
    """The thing was there before this turn: their yes was to a change. A call with no id makes no second one and does
    not undo the yes."""
    turn(box, OWNER, "run-1", "check the oven at 22:30", 10)
    first = remind(box, {"text": "check the oven", "date": "2027-01-16", "time": "22:30"})
    night = {"text": "check the oven", "date": "2027-01-16", "time": "23:30"}
    turn(box, OWNER, "run-2", "check the oven at 23:30", 11)
    assert remind(box, night, run_id="run-2")["quiet_hours"] is True
    turn(box, OWNER, "run-3", "yes, move it", 12)
    answer = remind(box, night | {"night": True}, run_id="run-3")
    assert answer["status"] == "already there"
    assert "quiet_hours" not in answer
    assert "plan with its id" in answer["say"]
    moved = call(box, "plan", {"id": first["id"], "time": "23:30", "night": True}, run_id="run-3")
    assert moved["reminders"][0]["status"] == "moved"
    rows = box[0].conn.execute("SELECT at_time, night_ok FROM reminder WHERE state = 'active'").fetchall()
    assert [tuple(row) for row in rows] == [("23:30", 1)]


def test_one_call_with_an_answered_and_an_unasked_night_time_asks_about_the_other(box):
    turn(box, OWNER, "run-1", "check the oven at 23:30", 10)
    remind(box, {"text": "check the oven", "date": "2027-01-16", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    both = {"text": "check the oven", "date": "2027-01-16",
            "remind": [{"time": "23:30", "night": True}, {"time": "06:30", "night": True}]}  # fmt: skip
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "plan", both, run_id="run-2")
    turn(box, OWNER, "run-3", "yes, that too", 12)
    assert call(box, "plan", both, run_id="run-3")["status"] == "planned"  # the first yes stands


def test_a_reminder_is_offered_for_what_no_filing_adds(box):
    """#641: a filing adds bills and what is due within a year (`served.FILED` says so with the file); anything
    further off is still offered."""
    from klepa_core.host.instruction import filing_instruction
    from klepa_core.host.matter_tools import PLAN_TOOL
    from klepa_core.host.served import FILED

    assert "a permit a month before" in PLAN_TOOL.description
    assert "within a year" in filing_instruction("English")
    assert "within a year" in FILED


def test_the_same_thing_at_a_night_time_not_asked_about_is_still_asked(box):
    """A yes to one night time stands for that one only; night: true on another one does not allow it."""
    turn(box, OWNER, "run-1", "check the oven at 23:30", 10)
    asked = {"text": "check the oven", "date": "2027-01-16", "time": "23:30"}
    remind(box, asked)
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, asked | {"night": True}, run_id="run-2")["status"] == "set"
    other = asked | {"time": "06:30", "night": True}
    with pytest.raises(ToolRefused, match="ask the person"):  # a second thing beside the first, not a change (#645)
        remind(box, other, run_id="run-2")
    turn(box, OWNER, "run-3", "yes, that too", 12)
    assert remind(box, other, run_id="run-3")["status"] == "set"
    assert times_of(box) == ["06:30", "23:30"]


def test_a_yes_allows_each_night_time_once(box):
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    asked = {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True}
    assert remind(box, asked, run_id="run-2")["status"] == "set"
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, asked | {"text": "coffee"}, run_id="run-2")


def test_a_night_asked_again_later_needs_an_answer_after_the_new_question(box):
    """Review of #572, I1: a moment asked again in a later message is allowed only by an answer after that question,
    never by the model in the same turn."""
    asked = {"text": "door", "date": "2027-01-15", "time": "23:30"}
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    remind(box, asked)
    turn(box, OWNER, "run-2", "no, forget it", 11)
    turn(box, OWNER, "run-3", "actually remind me to lock the door at 23:30", 12)
    remind(box, asked, run_id="run-3")
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, asked | {"night": True}, run_id="run-3")


def test_one_yes_sets_several_night_times_of_one_call(box):
    """Review of #572, I2: one plan call with two night times asks about both; one yes sets both."""
    turn(box, OWNER, "run-1", "remind me at 23:30 and at 23:50", 10)
    two = {"text": "pill", "date": "2027-01-15", "remind": [{"time": "23:30"}, {"time": "23:50"}]}
    answer = call(box, "plan", two)
    assert answer["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    night = two | {"remind": [{"time": "23:30", "night": True}, {"time": "23:50", "night": True}]}
    assert call(box, "plan", night, run_id="run-2")["status"] == "planned"
    rows = box[0].conn.execute("SELECT at_time, night_ok FROM reminder ORDER BY at_time").fetchall()
    assert [tuple(row) for row in rows] == [("23:30", 1), ("23:50", 1)]


def test_two_night_times_minutes_apart_are_each_allowed_in_any_order(box):
    """Review of #572, M3: 23:00 and 23:03 asked; the yes sets 23:03 first, then 23:00."""
    turn(box, OWNER, "run-1", "remind me at 23:00 and 23:03", 10)
    for at in ("23:00", "23:03"):
        remind(box, {"text": f"pill {at}", "date": "2027-01-15", "time": at})
    turn(box, OWNER, "run-2", "yes", 11)
    for at in ("23:03", "23:00"):
        answer = remind(box, {"text": f"pill {at}", "date": "2027-01-15", "time": at, "night": True}, run_id="run-2")
        assert answer["status"] == "set", at


def test_one_asked_night_time_allows_one_time_in_a_call(box):
    """Re-review of #572, N2: only 23:30 was asked; a call with 23:30 and 23:33 does not let one answer allow both."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    remind(box, {"text": "pill", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    both = {"text": "pill", "date": "2027-01-15", "remind": [{"time": "23:30", "night": True},
                                                              {"time": "23:33", "night": True}]}  # fmt: skip
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "plan", both, run_id="run-2")
    assert box[0].conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0


def test_a_night_asked_a_minute_ahead_still_holds_after_its_moment(box):
    """Re-review of #572, N3: "in a minute" asked; the answer comes once that minute has passed, and another night
    question asked first in that turn does not drop the asked moment while its few minutes last."""
    reminders = box[0].reminders
    clock = [NOW]
    reminders.clock = lambda: clock[0]
    asked = datetime.fromtimestamp(NOW + 60, ZONE)
    reminders.night_question(OWNER, 1, asked, 10)
    clock[0] = NOW + 120
    reminders.night_question(OWNER, 1, asked + timedelta(hours=14), 11)  # another question first in the yes turn
    assert reminders.night_match(OWNER, 1, asked + timedelta(minutes=2), 12) == asked.isoformat()


def test_the_same_thing_moved_to_two_night_times_is_asked_about_both(box):
    """Re-review of #572, N1: a thing already there, planned again at two night times: one question about both, and
    one yes changes it."""
    turn(box, OWNER, "run-1", "remind me of the pill at noon and one", 10)
    day = {"text": "pill", "date": "2027-01-15", "remind": [{"time": "12:00"}, {"time": "13:00"}]}
    item = call(box, "plan", day)["id"]
    night = {"text": "pill", "date": "2027-01-15", "remind": [{"time": "23:30"}, {"time": "23:50"}]}
    turn(box, OWNER, "run-2", "remind me of the pill at 23:30 and 23:50", 11)
    assert call(box, "plan", night, run_id="run-2")["quiet_hours"] is True
    turn(box, OWNER, "run-3", "yes, at night", 12)
    moved = {"id": item, "remind": [{"time": "23:30", "night": True}, {"time": "23:50", "night": True}]}
    assert call(box, "plan", moved, run_id="run-3")["status"] == "changed"


def test_two_reminders_at_the_same_night_time_are_allowed_by_one_yes(box):
    """Re-review of #572: two entries at one asked moment (for two people) share its answer; never a loop."""
    turn(box, OWNER, "run-1", "remind us both at 23:30", 10)
    both = {"text": "pill", "date": "2027-01-15", "remind": [{"time": "23:30", "for": "me"},
                                                              {"time": "23:30", "for": "member"}]}  # fmt: skip
    assert call(box, "plan", both)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    night = both | {"remind": [entry | {"night": True} for entry in both["remind"]]}
    assert call(box, "plan", night, run_id="run-2")["status"] == "planned"
    assert box[0].conn.execute("SELECT COUNT(*) FROM reminder WHERE night_ok = 1").fetchone()[0] == 2


def test_a_thing_moved_to_the_night_with_a_new_reminder_at_that_time_takes_one_yes(box):
    """Re-review of #572: a moved reminder and a new one at the same night time share one answer."""
    turn(box, OWNER, "run-1", "remind me of the pill at noon and one", 10)
    day = {"text": "pill", "date": "2027-01-15", "time": "12:00", "remind": [{"time": "12:00"}, {"time": "13:00"}]}
    item = call(box, "plan", day)["id"]
    turn(box, OWNER, "run-2", "move it to 23:30, and remind me at 23:30 and 23:50", 11)
    moved = {"id": item, "time": "23:30", "remind": [{"time": "23:30"}, {"time": "23:50"}]}
    assert call(box, "plan", moved, run_id="run-2")["status"] == "not_set"
    turn(box, OWNER, "run-3", "yes", 12)
    night = moved | {"night": True, "remind": [{"time": "23:30", "night": True}, {"time": "23:50", "night": True}]}
    assert call(box, "plan", night, run_id="run-3")["status"] == "changed"


def test_a_night_time_listed_before_the_one_asked_is_asked_then_set_by_the_next_yes(box):
    """Third re-review of #572: only 23:30 asked; a call listing 23:33 before 23:30 asks about 23:33, and the next
    yes sets both; never a loop."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    remind(box, {"text": "pill", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes, and at 23:33 too", 11)
    both = {"text": "pill", "date": "2027-01-15", "remind": [{"time": "23:33", "night": True},
                                                              {"time": "23:30", "night": True}]}  # fmt: skip
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "plan", both, run_id="run-2")
    turn(box, OWNER, "run-3", "yes", 12)
    assert call(box, "plan", both, run_id="run-3")["status"] == "planned"


def test_a_night_asked_before_core_restarts_is_still_answered_after(box):
    """#576 (the family, 2026-12-20): Core asked about two night times, an upgrade restarted it, and the person's yes
    came after; the questions are kept in the database, so the yes sets both."""
    turn(box, OWNER, "run-1", "remind me at 23:00 and 23:30", 10)
    for at in ("23:00", "23:30"):
        remind(box, {"text": f"pill {at}", "date": "2027-01-15", "time": at})
    old = box[0].reminders
    box[0].reminders = Reminders(
        old.conn, old.outbox, old.locale, old.members, ZONE, (time(23), time(8)), True, EventLog(old.conn),
        clock=lambda: NOW,
    )  # fmt: skip
    turn(box, OWNER, "run-2", "yes", 11)
    for at in ("23:30", "23:00"):
        answer = remind(box, {"text": f"pill {at}", "date": "2027-01-15", "time": at, "night": True}, run_id="run-2")
        assert answer["status"] == "set", at
    with pytest.raises(ToolRefused, match="ask the person"):  # each once, after the restart too
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:00", "night": True}, run_id="run-2")


def test_a_night_question_nobody_answered_for_a_day_allows_nothing(box):
    """Review of #579, M3: a question nobody answered (a "no" is never seen) is gone a day later, so a yes months on
    allows nothing; the model asks again."""
    reminders = box[0].reminders
    clock = [NOW]
    reminders.clock = lambda: clock[0]
    later = datetime.fromtimestamp(NOW, ZONE).replace(month=3, hour=23, minute=30)
    reminders.night_question(OWNER, 1, later, 10)
    clock[0] = NOW + 25 * 3600
    assert reminders.night_match(OWNER, 1, later, 11) is None
    reminders.night_question(OWNER, 1, later.replace(month=4), 12)  # the next question clears it (#579 re-review)
    moments = [row[0] for row in reminders.conn.execute("SELECT moment FROM night_question")]
    assert moments == [later.replace(month=4).isoformat()]


def test_the_model_cannot_allow_a_night_nobody_was_asked_about(box):
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True})
    remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    with pytest.raises(ToolRefused, match="ask the person"):  # the answer was about 23:30, not 23:45
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:45", "night": True}, run_id="run-2")
    turn(box, MEMBER, "run-3", "yes", 12)
    with pytest.raises(ToolRefused, match="ask the person"):  # another person's answer allows nothing
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True}, run_id="run-3")


def test_a_night_asked_before_core_asks_is_asked_again_and_nothing_failed(box):
    """The rehearsal (2026-12-17, the owner kept the rule strict): the model asked about the night before any call;
    the person's yes allows nothing, and Core tells the model it only has to ask now, never that it failed."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    turn(box, OWNER, "run-2", "yes, at night", 11)
    with pytest.raises(ToolRefused, match="nothing failed") as refused:
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True}, run_id="run-2")
    assert "ask the person" in str(refused.value)
    turn(box, OWNER, "run-3", "yes", 12)
    assert (
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True}, run_id="run-3")["status"]
        == "set"
    )


def test_the_plan_tool_says_to_call_before_asking_about_the_night():
    plan = next(tool for tool in TOOLS if tool.name == "plan")
    assert "Quiet hours: ask after not_set" in plan.description


def test_every_night_text_asks_all_of_a_turns_night_times_in_one_question():
    """#578 (the family, 2026-12-20): two night times refused in one turn were asked about one by one, with a second
    set of buttons after the first yes; each night text says one question for all of them, and a yes for each."""
    from klepa_core.host.matter_tools import ASK_NIGHT, NIGHT_UNASKED, SAME_AT_NIGHT

    plan = next(tool for tool in TOOLS if tool.name == "plan")
    for text in (ASK_NIGHT, NIGHT_UNASKED, plan.description, SAME_AT_NIGHT):
        assert "every night time not set in this turn" in text
    for text in (ASK_NIGHT, NIGHT_UNASKED):
        assert "never one after another" in text
        assert "each call that was not set again as it was" in text  # one call stays one call (review of #579, I1)
    assert "never that someone else must answer" in NIGHT_UNASKED


def test_a_yes_holds_while_the_model_recounts_in_a_minute(box):
    """The rehearsal (2026-12-17): "in a minute" late at night, the model counts the time again in each turn, so the
    moment it calls with after the person's yes is a minute or two after the one it asked about."""
    turn(box, OWNER, "run-1", "remind me in a minute", 10)
    remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:14"})
    turn(box, OWNER, "run-2", "yes, at night", 11)
    later = {"text": "tea", "date": "2027-01-15", "time": "23:16", "night": True}
    assert remind(box, later, run_id="run-2")["status"] == "set"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:16", 1)


def test_a_yes_does_not_hold_for_an_earlier_time(box):
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, {"text": "tea", "date": "2027-01-15", "time": "23:28", "night": True}, run_id="run-2")


def test_moving_into_the_night_is_asked_too(box):
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "tea", "date": "2027-01-15", "time": "20:00"})["id"]
    asked = {"id": item, "date": "2027-01-15", "time": "23:30"}
    assert call(box, "plan", asked)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes, at night", 11)
    assert call(box, "plan", asked | {"night": True}, run_id="run-2")["reminders"][0]["status"] == "moved"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_a_press_greys_the_questions_button_and_says_it_is_set(box):
    """The press greys and ticks the button, as every button of Core's does (#183), and the question says it is set."""
    after_a_letter(box)
    answer = remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    assert "never say it is set" in answer["say"]
    conn = box[0].conn
    box[0].reminders.say_now(OWNER, 10, 501)
    conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 555")
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    row = conn.execute("SELECT method, payload FROM outbound ORDER BY id DESC").fetchone()
    payload = json.loads(row["payload"])
    assert (row["method"], payload["message_id"]) == ("editMessageText", 555)
    assert payload["text"] == "Done, it is set: 15.01 18:00, Member."
    assert payload["reply_markup"] == {"inline_keyboard": [[{"text": "✓ Set it", "disabled": {}, "style": "success"}]]}


def test_a_dropped_item_can_be_brought_back(box):
    """The owner (2026-12-04): every removal can be undone."""
    turn(box, OWNER, "run-1", "cancel the dentist", 10)
    item = remind(box, {"text": "dentist", "date": "2027-01-20", "time": "10:00"})["id"]
    call(box, "drop", {"id": item})
    back = call(box, "drop", {"id": item, "undo": True})
    assert (back["status"], back["next"]["date"], back["next"]["time"]) == ("restored", "2027-01-20", "10:00")
    assert [found["id"] for found in loose(box)] == [item]


def test_one_whose_time_has_passed_is_not_brought_back(box):
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "tea", "date": "2027-01-15", "time": "12:00"})["id"]
    call(box, "drop", {"id": item})
    box[0].reminders.clock = lambda: NOW + 6 * 3600  # 15:00 there
    back = call(box, "drop", {"id": item, "undo": True})
    assert back["passed"] == [1]
    assert "set it anew" in back["say"]
    assert rows(box[0].conn, "SELECT state FROM reminder") == [("cancelled",)]


def test_the_author_is_told_when_someone_else_drops_or_brings_back(box):
    """The owner (2026-12-04): a reminder set for another, cancelled by them, tells its author."""
    turn(box, OWNER, "run-1", "remind Member", 10)
    item = remind(box, {"text": "trash", "date": "2027-01-20", "time": "19:00", "for": "member"})["id"]
    turn(box, MEMBER, "run-2", "cancel it", 20)
    call(box, "drop", {"id": item}, run_id="run-2")
    turn(box, MEMBER, "run-3", "no, bring it back", 21)
    call(box, "drop", {"id": item, "undo": True}, run_id="run-3")
    assert texts(box[0].conn, "reminder_") == [
        (OWNER, "Member cancelled your reminder: trash"),
        (OWNER, "Member brought back your reminder: trash"),
    ]


def test_the_author_is_not_told_about_their_own_drop(box):
    turn(box, OWNER, "run-1", "remind Member", 10)
    item = remind(box, {"text": "trash", "date": "2027-01-20", "time": "19:00", "for": "member"})["id"]
    call(box, "drop", {"id": item})
    assert texts(box[0].conn, "reminder_") == []


def test_a_reminder_without_repeats_when_the_persons_habit_says_so(box):
    """Stage 4b (the owner, 2026-12-04): repeats are on unless the person's reminding habit says otherwise."""
    turn(box, OWNER, "run-1", "do not repeat small things", 10)
    habit = call(box, "learn_habit", {"kind": "reminding", "value": "do not repeat small things",
                                      "quote": "do not repeat small things"})  # fmt: skip
    assert habit["status"] == "learned"
    remind(box, {"text": "tea", "date": "2027-01-15", "time": "18:00", "until_done": False})
    remind(box, {"text": "pay the fine", "date": "2027-01-15", "time": "19:00"})
    assert rows(box[0].conn, "SELECT text, until_done FROM reminder ORDER BY id") == [("tea", 0), ("pay the fine", 1)]


def test_a_reminder_set_for_a_fact_is_bound_to_its_version(box):
    turn(box, OWNER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT)["fact"]
    remind(box, {"text": "renew the permit", "date": "2027-10-07", "fact": fact})
    row = box[0].conn.execute("SELECT fact_key, fact_version FROM item").fetchone()
    assert (row["fact_key"], row["fact_version"]) == (fact.removeprefix("fact:"), 1)


def test_a_fact_the_person_cannot_see_is_refused(box):
    turn(box, MEMBER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT | {"private": True}, run_id="run-1")["fact"]
    turn(box, OWNER, "run-2", "remind me", 11)
    with pytest.raises(ToolRefused, match="no such fact"):
        remind(box, {"text": "renew", "date": "2027-10-07", "fact": fact}, run_id="run-2")
    assert box[0].conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0


def test_a_reminder_for_both_after_a_record_keeps_its_fact_through_the_button(box):
    turn(box, OWNER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT)["fact"]
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Valid until 07.11.2027.")
    call(box, "get", {"id": "ev-letter"})
    answer = remind(box, {"text": "renew", "date": "2027-10-07", "for": "both", "fact": fact})
    assert answer["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)
    button = box[0].conn.execute("SELECT * FROM button_action").fetchone()
    assert box[0].reminders.pressed(button, "owner")
    row = box[0].conn.execute("SELECT fact_key, fact_version FROM item").fetchone()
    assert (row["fact_key"], row["fact_version"]) == (fact.removeprefix("fact:"), 1)
    assert rows(box[0].conn, "SELECT item_id FROM reminder") == [(1,)]


def test_a_thing_without_a_time_of_its_own_is_asked_by_day():
    """The owner (2026-12-09): "remind me" about checking a bank account is a when, not an at what time."""
    fields = plan_spec().spec()["inputSchema"]["properties"]
    assert "has a time of its own" in fields["time"]["description"]
    assert "never ask for an hour" in fields["date"]["description"]
    assert "Tonight / Tomorrow / At the weekend" in fields["date"]["description"]


def again_of(conn):
    return rows(conn, "SELECT until_done, again_every, again_times FROM reminder ORDER BY id")


def test_remind_takes_how_it_comes_again(box):
    """The owner, 2026-12-11: a thing that is not urgent comes once a day until one of us answers."""
    turn(box, OWNER, "run-1", "remind me to give the dog its pill", 10)
    answer = remind(box, {"text": "dog pill", "date": "2027-01-16",
                          "comes_again": {"every": "day", "until_done": True}})  # fmt: skip
    assert answer["comes_again"] == {"every": "day", "until_done": True}
    remind(box, {"text": "oven", "date": "2027-01-15", "time": "18:00", "comes_again": {"every": "hour", "times": 2}})
    remind(box, {"text": "bins", "date": "2027-01-15", "time": "19:00"})
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "20:00", "comes_again": {"every": "day"}})
    # no times: three, as without comes_again; until done only when said (the review of #200)
    assert again_of(box[0].conn) == [(1, "day", None), (1, "hour", 2), (1, "hour", 3), (1, "day", 3)]


def test_a_way_of_coming_again_that_makes_no_sense_is_refused(box):
    turn(box, OWNER, "run-1", "remind me", 10)
    with pytest.raises(ToolRefused, match="every"):
        remind(box, {"text": "x", "date": "2027-01-16", "comes_again": {"every": "weekly"}})
    with pytest.raises(ToolRefused, match="times"):
        remind(box, {"text": "x", "date": "2027-01-16", "comes_again": {"every": "day", "times": -1}})
    with pytest.raises(ToolRefused, match="times"):
        remind(box, {"text": "x", "date": "2027-01-16", "comes_again": {"every": "day", "times": True}})


def test_how_a_set_reminder_comes_again_changes_and_the_answer_says_so(box):
    """'The same for the bank ones': Klepa changes reminders already set, and says only what Core changed."""
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "bank", "date": "2027-01-20", "time": "10:00"})["id"]
    assert loose(box)[0]["reminders"][0]["comes_again"] == {"every": "hour", "times": 3}
    answer = call(box, "plan", {"id": item, "remind": [{"comes_again": {"every": "day", "until_done": True}}]})
    [changed] = answer["reminders"]
    assert changed["status"] == "changed"
    assert changed["comes_again"] == {"every": "day", "until_done": True}
    assert changed["applies"] == "from its next time"  # nothing of it came yet: no promise of a repeat now
    assert loose(box)[0]["reminders"][0]["comes_again"] == {"every": "day", "until_done": True}
    assert call(box, "plan", {"id": item, "todo": False})["reminders"][0]["comes_again"] is None
    assert again_of(box[0].conn)[0][0] == 0


def test_another_persons_reminder_is_not_theirs_to_change(box):
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "mine", "date": "2027-01-20", "time": "10:00"})["id"]
    turn(box, MEMBER, "run-2", "make it daily", 20)
    with pytest.raises(ToolRefused, match="no such item"):
        call(box, "plan", {"id": item, "remind": [{"comes_again": {"every": "day"}}]}, run_id="run-2")


def test_the_button_for_another_keeps_how_it_comes_again(box):
    after_a_letter(box)
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member",
                 "comes_again": {"every": "day", "times": "until_done"}})  # fmt: skip
    box[0].reminders.say_unsaid(older_than=0)
    conn = box[0].conn
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert again_of(conn) == [(1, "day", None)]


def test_the_model_is_told_to_follow_the_habit_and_ask_when_unclear():
    """The owner, 2026-12-11: Klepa must ask when it is unclear; that is what learning is for."""
    tools = {tool.name: tool for tool in TOOLS}
    described = json.dumps(tools["plan"].properties)
    assert "reminding habit" in described
    assert "ask once" in described
    assert "learn_habit" in described
    assert "how often and how long" in tools["learn_habit"].description


def test_a_change_says_when_an_occurrence_waiting_comes_again(box):
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "bank", "date": "2027-01-15", "time": "09:30"})["id"]
    reminders = box[0].reminders
    reminders.clock = lambda: NOW + 3600  # 10:00: it came at 09:30
    reminders.fire_due()
    [listed] = loose(box)
    [goes_on] = listed["reminders"]  # came, not done: it still comes
    assert (goes_on["next"]["time"], listed["waits_done"]) == ("11:00", "2027-01-15")
    answer = call(box, "plan", {"id": item, "remind": [{"comes_again": {"every": "day", "until_done": True}}]})
    assert answer["reminders"][0]["applies"] == "now: the last one comes again"


def test_times_left_empty_is_three_and_both_at_once_is_refused(box):
    """Re-review of #200: until done only when said; times and until_done together are a contradiction."""
    turn(box, OWNER, "run-1", "remind", 10)
    remind(box, {"text": "a", "date": "2027-01-16", "comes_again": {"every": "day", "times": None}})
    assert again_of(box[0].conn) == [(1, "day", 3)]
    both = {"every": "day", "times": 5, "until_done": True}
    with pytest.raises(ToolRefused, match="not both"):
        remind(box, {"text": "b", "date": "2027-01-16", "comes_again": both})
    with pytest.raises(ToolRefused, match="not both"):
        call(box, "plan", {"id": "i1", "remind": [{"comes_again": both}]})


def test_not_to_do_on_a_repeating_occurrence_answers_that_it_stopped(box):
    turn(box, OWNER, "run-1", "remind", 10)
    item = remind(box, {"text": "bank", "date": "2027-01-15", "time": "09:30"})["id"]
    box[0].reminders.clock = lambda: NOW + 3600
    box[0].reminders.fire_due()
    assert call(box, "plan", {"id": item, "todo": False})["reminders"][0]["applies"] == "now: it comes no more"


def at_local(box, hour, minute=0):
    box[0].reminders.clock = lambda: NOW + (hour - 9) * 3600 + minute * 60  # NOW is 09:00 local, a Friday


def timing(box):
    return rows(
        box[0].conn,
        "SELECT json_extract(rule, '$.kind'), at_time, exact, night_ok, next_due, first_at FROM reminder ORDER BY id",
    )


def local(hour, minute=0, days=0):
    return NOW + days * 86400 + (hour - 9) * 3600 + minute * 60


def test_today_whose_time_passed_comes_at_the_next_part_of_the_day(box):
    """The owner, 2026-12-11: "today" means today. The day's 09:00 passed at 10:00: it comes at 13:00, never refused."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 10)
    assert remind(box, {"text": "call the vet", "date": "2027-01-15"})["status"] == "set"
    assert timing(box) == [("once", "13:00", 0, 0, local(13), None)]


def test_today_late_in_the_evening_comes_before_the_quiet_hours(box):
    """Every part of the day passed: within half an hour, on the quarter, but before the quiet hours begin."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 21, 13)
    remind(box, {"text": "lock the door", "date": "2027-01-15"})
    at_local(box, 22, 50)
    remind(box, {"text": "feed the fish", "date": "2027-01-15"})
    assert timing(box) == [("once", "21:45", 0, 0, local(21, 45), None), ("once", "22:55", 0, 0, local(22, 55), None)]


def test_today_in_the_quiet_hours_asks_about_the_night_as_ever(box):
    """The review's I2: Core never allows the night by itself; asked in the quiet hours, the usual question comes."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 23, 20)
    answer = remind(box, {"text": "lock the door", "date": "2027-01-15"})
    assert (answer["status"], answer["reason"]) == ("not_set", "quiet hours")
    assert timing(box) == []


def test_today_in_the_quiet_hours_is_set_on_the_persons_yes(box):
    """The review's C1 and I1: the yes sets the very moment asked about, though the clock moved on past midnight."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 23, 50)
    answer = remind(box, {"text": "lock the door", "date": "2027-01-15"})
    assert "date and time from when" in answer["say"]
    asked = answer["when"]
    assert (asked["date"], asked["time"]) == ("2027-01-16", "00:30")
    turn(box, OWNER, "run-2", "yes, at night", 11)
    at_local(box, 24, 5)  # 00:05, the next day
    again = {"text": "lock the door", "date": asked["date"], "time": asked["time"], "night": True}
    assert remind(box, again, run_id="run-2")["status"] == "set"
    assert [row[1:4] for row in timing(box)] == [("00:30", 1, 1)]


def test_a_monthly_thing_first_today_comes_today_and_then_monthly_at_its_time(box):
    """Seen live, 2026-12-11: "today" at 21:13 for a monthly pill: its first time today within half an hour, then
    the month's repeats at their own time (the review's I1, I5)."""
    turn(box, OWNER, "run-1", "remind me to give the cat its pill, today, every month", 10)
    at_local(box, 21, 13)
    monthly = {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}}
    answer = remind(box, monthly | {"comes_again": {"every": "day", "until_done": True}})
    assert answer["status"] == "set"
    assert (answer["when"]["date"], answer["when"]["time"]) == ("2027-01-15", "21:45")
    assert (answer["then"]["date"], answer["then"]["time"]) == ("2027-02-15", "09:00")
    assert timing(box) == [("monthly", "09:00", 0, 0, local(21, 45), local(21, 45))]
    again = remind(box, monthly)
    assert (again["status"], again["id"]) == ("already there", answer["id"])  # one reminder: asked again, the same
    at_local(box, 21, 45)
    assert box[0].reminders.fire_due() == 1
    assert timing(box)[0][4] == local(9, days=31)  # then the 15th of February at 09:00


def test_a_monthly_thing_said_with_a_part_of_the_day_comes_today_too(box):
    """Seen live, 2026-12-11 22:56: a part of the day says when in the day, never that today is skipped."""
    turn(box, OWNER, "run-1", "remind me to give the cat its pill every month", 10)
    at_local(box, 21, 13)
    remind(box, {"text": "cat pill", "date": "2027-01-15", "part": "evening", "repeat": {"kind": "monthly", "day": 15}})
    assert timing(box) == [("monthly", "19:00", 0, 0, local(21, 45), local(21, 45))]


def test_just_before_the_quiet_hours_today_comes_in_a_minute(box):
    """Seen live: at 22:56, five minutes before the quiet hours, the first-today was dropped; it comes in a minute."""
    turn(box, OWNER, "run-1", "remind me today and every month", 10)
    at_local(box, 22, 56)
    remind(box, {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})
    remind(box, {"text": "lock the door", "date": "2027-01-15"})
    assert timing(box) == [("monthly", "09:00", 0, 0, local(22, 57), local(22, 57)),
                           ("once", "22:57", 0, 0, local(22, 57), None)]  # fmt: skip


def test_in_the_last_minute_before_the_quiet_hours(box):
    """The review's I1 (sixth round): at 22:59:10 a one-off asks about a time still ahead, and a monthly thing comes
    at once, before the quiet hours, not a month on."""
    turn(box, OWNER, "run-1", "remind me today and every month", 10)
    box[0].reminders.clock = lambda: local(22, 59) + 10
    answer = remind(box, {"text": "lock the door", "date": "2027-01-15"})
    assert (answer["status"], answer["when"]["time"]) == ("not_set", "23:30")
    remind(box, {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})
    assert timing(box) == [("monthly", "09:00", 0, 0, local(22, 59) + 20, local(22, 59) + 20)]


def test_the_model_is_told_never_to_promise_a_reminder_core_did_not_set(box):
    """Seen live: "today's date has passed, I remind you now", in words, with no reminder and no buttons."""
    turn(box, OWNER, "run-1", "remind me", 10)
    assert "never promise" in remind(box, {"text": "x", "date": "2027-01-16"})["say"]


def test_moving_a_repeat_whose_first_is_today_drops_today(box):
    """A new time is a new start: the first-today moment goes with the old one."""
    turn(box, OWNER, "run-1", "remind me today, every month", 10)
    at_local(box, 21, 13)
    item = remind(box, {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})["id"]
    call(box, "plan", {"id": item, "date": "2027-02-15", "time": "20:00"})
    assert timing(box) == [("monthly", "20:00", 1, 0, local(20, days=31), None)]


def test_moving_a_repeat_onto_today_after_its_part_comes_today(box):
    """#217, seen live at 09:16: a monthly thing moved to today's morning slipped a whole month, silently."""
    turn(box, OWNER, "run-1", "remind me every month on the 11th", 10)
    item = remind(box, {"text": "cat pill", "date": "2027-02-11", "time": "19:00",
                        "repeat": {"kind": "monthly", "day": 11}})["id"]  # fmt: skip
    at_local(box, 9, 16)
    [moved] = call(box, "plan", {"id": item, "date": "2027-01-15", "part": "morning"})["reminders"]
    assert (moved["status"], moved["when"]["date"], moved["when"]["time"]) == ("moved", "2027-01-15", "13:00")
    assert moved["then"]["date"] == "2027-02-15"
    assert timing(box) == [("monthly", "09:00", 0, 0, local(13), local(13))]
    assert rows(box[0].conn, "SELECT on_date, json_extract(rule, '$.day') FROM item") == [("2027-01-15", 15)]


def test_moving_onto_today_at_a_passed_exact_time_is_refused_with_what_to_do(box):
    """#217: an exact time today that has passed is asked about, never slipped a month."""
    turn(box, OWNER, "run-1", "remind me every month on the 11th", 10)
    item = remind(box, {"text": "cat pill", "date": "2027-02-11", "time": "19:00",
                        "repeat": {"kind": "monthly", "day": 11}})["id"]  # fmt: skip
    at_local(box, 9, 16)
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "plan", {"id": item, "date": "2027-01-15", "time": "08:00"})
    assert timing(box) == [("monthly", "19:00", 1, 0, local(19, days=27), None)]


def test_moving_a_one_off_onto_today_keeping_its_passed_time_comes_today(box):
    """#217: only a date, the one-off's own flexible time passed today: the next part of the day."""
    turn(box, OWNER, "run-1", "remind me tomorrow", 10)
    item = remind(box, {"text": "call the vet", "date": "2027-01-16"})["id"]
    at_local(box, 10)
    assert call(box, "plan", {"id": item, "date": "2027-01-15"})["reminders"][0]["when"]["time"] == "13:00"
    assert timing(box) == [("once", "13:00", 0, 0, local(13), None)]


def test_one_extra_time_besides_a_repeat_is_an_item_of_its_own():
    """#217: "not given this month yet" is one more time besides the repeat, not a new day for it."""
    assert "An extra time besides a repeat" in plan_spec().description
    assert "an item of its own, once" in plan_spec().description


def test_every_three_days_from_today_comes_today_too(box):
    """The review's I7: "every 3 days, starting today" at 21:00 waited three days."""
    turn(box, OWNER, "run-1", "water the cactus every 3 days from today", 10)
    at_local(box, 21)
    remind(box, {"text": "cactus", "date": "2027-01-15", "repeat": {"kind": "days", "every": 3}})
    assert timing(box) == [("days", "09:00", 0, 0, local(21, 30), local(21, 30))]


def test_a_repeat_whose_first_day_is_not_today_starts_as_before(box):
    """The review's I1: "every Monday morning" or "on the 1st" said on Friday evening start on their own day."""
    turn(box, OWNER, "run-1", "remind me every monday morning and on the first", 10)
    at_local(box, 21)
    remind(box, {"text": "trash", "date": "2027-01-15", "part": "morning",
                 "repeat": {"kind": "weekly", "weekdays": ["mon"]}})  # fmt: skip
    remind(box, {"text": "rent", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 1}})
    assert timing(box) == [("weekly", "09:00", 0, 0, local(9, days=3), None),
                           ("monthly", "09:00", 0, 0, local(9, days=17), None)]  # fmt: skip


def test_a_daily_thing_said_after_its_time_starts_tomorrow(box):
    """The review's I1 (both rounds): a daily thing slips a day, as it always did, exact or not, never asked."""
    turn(box, OWNER, "run-1", "remind me every morning, and every day at 8", 10)
    at_local(box, 21)
    remind(box, {"text": "pill", "date": "2027-01-15", "part": "morning", "repeat": {"kind": "daily"}})
    remind(box, {"text": "walk", "date": "2027-01-15", "time": "08:00", "repeat": {"kind": "daily"}})
    assert timing(box) == [("daily", "09:00", 0, 0, local(9, days=1), None),
                           ("daily", "08:00", 1, 0, local(8, days=1), None)]  # fmt: skip


def test_a_monthly_thing_at_an_exact_time_today_that_passed_is_asked_about(box):
    """The review's I2 (first round): "monthly, today at 08:00" at 10:00 slipped a month unasked."""
    turn(box, OWNER, "run-1", "remind me monthly from today at 8", 10)
    at_local(box, 10)
    with pytest.raises(ToolRefused, match="today's 08:00 has passed"):
        remind(box, {"text": "x", "date": "2027-01-15", "time": "08:00", "repeat": {"kind": "monthly", "day": 15}})
    assert timing(box) == []


def test_today_first_is_set_at_the_persons_press(box):
    """The repeat that waits for the person's button brings its first-today with it, and the card says it."""
    turn(box, OWNER, "run-1", "do what this letter says", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay monthly.")
    call(box, "get", {"id": "ev-letter"})
    at_local(box, 21, 13)
    answer = remind(box, {"text": "pay", "date": "2027-01-15", "for": "member",
                          "repeat": {"kind": "monthly", "day": 15}})  # fmt: skip
    assert answer["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)
    [(_, card)] = texts(box[0].conn, "reminder_ask:")
    assert "21:45" in card
    assert box[0].reminders.pressed(box[0].conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert timing(box) == [("monthly", "09:00", 0, 0, local(21, 45), local(21, 45))]


# ---- what waits to be marked done (ported from the retired reminders and mark_done, #255) ---------------------------
def test_the_list_shows_what_waits_to_be_marked_done(box):
    waiting(box[0].conn)
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    assert loose(box)[0]["waits_done"] == "2027-01-10"


def test_a_thing_marked_done_by_mistake_opens_again(box):
    reminder, _ = waiting(box[0].conn)
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    item = f"i{item_of(box[0].conn, reminder)}"
    call(box, "done", {"id": item})
    assert call(box, "done", {"id": item, "undo": True})["status"] == "open"
    assert box[0].conn.execute("SELECT COUNT(*) FROM item_done").fetchone()[0] == 0
    assert loose(box)[0]["waits_done"] == "2027-01-10"


def test_a_reminder_without_buttons_waits_for_nothing(box):
    """#255 I1a: sent without ✅, nobody could ever mark it."""
    waiting(box[0].conn, until_done=0)
    turn(box, OWNER, "run-1", "what is on", 10)
    assert loose(box)[0]["waits_done"] is None


# ---- the final review of matters PR 2/4 ------------------------------------------------------------------------------
def test_an_event_gets_every_reminder_and_stays_listed_until_its_day(box):
    """C1: the first reminder of a flight closed it, the second never came and the flight left the list."""
    owner(box)
    evenings = [{"days_before": 2, "part": "evening"}, {"days_before": 1, "part": "evening"}]
    call(box, "plan", {"text": "flight", "date": "2027-03-05", "time": "07:40", "todo": False, "remind": evenings})
    at(box, 2027, 3, 3, 19, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert [item["id"] for item in loose(box)] == ["i1"]
    at(box, 2027, 3, 4, 19, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]


def test_an_event_closes_when_its_last_reminder_comes_on_its_day(box):
    owner(box)
    call(box, "plan", {"text": "call grandma", "date": "2027-01-20", "time": "18:00", "todo": False, "remind": [{}]})
    at(box, 2027, 1, 20, 18, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(box[0].conn, "SELECT state FROM item") == [("done",)]


def test_a_newer_occurrence_done_early_still_ends_the_older_ones_repeats(box):
    """I2: February done before it came; when its time passes, January's daily nagging ends (§5.9.3)."""
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "time": "10:00",
                       "repeat": {"kind": "monthly", "day": 20},
                       "remind": [{"comes_again": {"every": "day", "until_done": True}}]})  # fmt: skip
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 2, 17, 12, 0, 0)
    call(box, "done", {"id": "i1", "date": "2027-02-20"})
    at(box, 2027, 2, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0
    box[0].reminders.repeat_due()
    at(box, 2027, 2, 21, 10, 0, 1)
    assert box[0].reminders.repeat_due() == 0


def test_a_change_never_refuses_after_it_wrote(box):
    """I3: how a missed reminder comes again cannot change; the rest of the change stands and the answer says so."""
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-01-20", "time": "10:00", "remind": [{}]})
    at(box, 2027, 1, 22, 10, 0, 0)
    box[0].reminders.fire_due()  # two days late: missed
    answer = call(box, "plan", {"id": "i1", "text": "pay the gas bill", "todo": False})
    assert answer["status"] == "changed"
    assert answer["reminders"][0]["status"] == "unchanged"
    assert "missed" in answer["reminders"][0]["why"]
    assert rows(box[0].conn, "SELECT text, todo FROM item") == [("pay the gas bill", 0)]


def test_a_drop_undone_brings_back_a_reminder_still_waiting_for_its_tick(box):
    """I4: it came and waited for ✅ when dropped; the undo puts it back waiting, and it comes again."""
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-01-20", "time": "10:00", "remind": [{}]})
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 1, 20, 10, 30)
    call(box, "drop", {"id": "i1"})
    assert "passed" not in call(box, "drop", {"id": "i1", "undo": True})
    assert rows(box[0].conn, "SELECT state, dropped FROM reminder") == [("done", 0)]
    assert loose(box)[0]["waits_done"] == "2027-01-20"
    at(box, 2027, 1, 20, 11, 30, 1)
    assert box[0].reminders.repeat_due() == 1


def test_the_author_is_told_when_another_member_takes_their_reminder_off_an_item(box):
    """I5 (#266): a member's plan(id, remind) on a shared item removes the owner's reminder: the owner hears."""
    owner(box)
    call(box, "matter", {"title": "House bills"})
    call(box, "plan", {"matter": "m1", "text": "pay the bill", "date": "2027-02-20", "time": "10:00", "remind": [{}]})
    turn(box, MEMBER, "run-2", "remind me instead", 20)
    call(box, "plan", {"id": "i1", "remind": [{"for": "me"}]}, run_id="run-2")
    assert texts(box[0].conn, "reminder_c") == [(OWNER, "Member cancelled your reminder: pay the bill")]


def test_done_on_a_past_open_month_names_the_next_one_too(box):
    """I1 (a ruling): §5.9.3 closes the latest open month first; the answer names the next open one, so a receipt for
    it can be marked with its date."""
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "time": "10:00",
                       "repeat": {"kind": "monthly", "day": 20}, "remind": [{}]})  # fmt: skip
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 2, 17, 12, 0, 0)
    answer = call(box, "done", {"id": "i1"})
    assert (answer["occurrence"], answer["next_open"]) == ("2027-01-20", "2027-02-20")


# ---- the owner's check of 2026-12-14: a reminder names its reader, an appointment gets ✅ ----------------------------
def test_the_model_writes_a_reminder_for_its_reader():
    [plan] = [tool for tool in TOOLS if tool.name == "plan"]
    text = plan.spec()["inputSchema"]["properties"]["text"]["description"]
    assert "whoever gets it" in text
    assert "never their name" in text
    assert "never today or tomorrow" in text


def test_the_model_is_told_an_appointment_is_no_to_do():
    [plan] = [tool for tool in TOOLS if tool.name == "plan"]
    assert "false for an appointment, a visit, a class or a flight" in plan.spec()["description"]


# ---- a repeat's reminder ahead of its day (#265) ---------------------------------------------------------------------
def with_lead(box, rule, on, lead, start=None):
    """A repeating item on `on` and its reminder `lead` days before each of its days, at 09:00."""
    conn = box[0].conn
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="pay the bill", on_date=on, rule=rule,
                            todo=True, now=NOW)  # fmt: skip
    created = box[0].reminders.create(
        creator="owner", recipients=["owner"], text="pay the bill", rule=rule, start=start or on.fromordinal(
            on.toordinal() - lead), at=time(9), exact=False, night_ok=False, private=False, run_id=None, item=item,
        days_before=lead,
    )  # fmt: skip
    return created.id


def due_at(conn, reminder):
    stamp = conn.execute("SELECT next_due FROM reminder WHERE id = ?", (reminder,)).fetchone()[0]
    return datetime.fromtimestamp(stamp, ZONE)


def test_a_monthly_bill_reminded_two_days_before_fires_on_the_30th_then_the_27th(box):
    reminder = with_lead(box, Rule("monthly", day=1), date(2027, 2, 1), 2)
    conn = box[0].conn
    assert due_at(conn, reminder) == datetime(2027, 1, 30, 9, tzinfo=ZONE)
    at(box, 2027, 1, 30, 9, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-02-01",)]
    assert due_at(conn, reminder) == datetime(2027, 2, 27, 9, tzinfo=ZONE)


def test_done_early_skips_that_occurrence_and_leaves_the_next(box):
    owner(box)
    with_lead(box, Rule("monthly", day=1), date(2027, 2, 1), 2)
    assert call(box, "done", {"id": "i1", "date": "2027-02-01"})["occurrence"] == "2027-02-01"
    at(box, 2027, 1, 30, 9, 0, 1)
    assert box[0].reminders.fire_due() == 0
    conn = box[0].conn
    assert rows(conn, "SELECT COUNT(*) FROM event_log WHERE kind = 'reminder_skipped_done'") == [(1,)]
    at(box, 2027, 2, 27, 9, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-03-01",)]


def test_moving_a_reminder_with_a_lead_anchors_its_rule_on_the_occurrence(box):
    reminder = with_lead(box, Rule("weekly", weekdays=(3,)), date(2027, 1, 21), 1)
    box[0].reminders.move("owner", reminder, date(2027, 1, 19), None)
    conn = box[0].conn
    rule, lead = conn.execute("SELECT rule, days_before FROM reminder WHERE id = ?", (reminder,)).fetchone()
    assert (Rule.from_json(rule).weekdays, lead) == ((2,), 1)
    assert rows(conn, "SELECT on_date FROM item") == [("2027-01-20",)]
    assert due_at(conn, reminder) == datetime(2027, 1, 19, 9, tzinfo=ZONE)


def test_skip_through_and_restore_honour_the_lead(box):
    reminder = with_lead(box, Rule("monthly", day=1), date(2027, 2, 1), 2)
    conn = box[0].conn
    moment = datetime(2027, 1, 30, 10, tzinfo=ZONE).timestamp()
    skip_through(conn, ZONE, moment, EventLog(conn))
    assert due_at(conn, reminder) == datetime(2027, 2, 27, 9, tzinfo=ZONE)
    box[0].reminders.cancel("owner", reminder)
    box[0].reminders.clock = lambda: moment
    assert box[0].reminders.restore("owner", reminder) == datetime(2027, 2, 27, 9, tzinfo=ZONE)


def lead_plan(box, date_, repeat, lead):
    owner(box)
    return call(box, "plan", {"text": "pay rent", "date": date_, "repeat": repeat,
                              "remind": [{"days_before": lead}]})  # fmt: skip


def test_plan_takes_a_lead_on_a_monthly_item(box):
    answer = lead_plan(box, "2027-02-01", {"kind": "monthly", "day": 1}, 2)
    assert answer["reminders"][0]["when"]["date"] == "2027-01-30"
    conn = box[0].conn
    assert rows(conn, "SELECT start_date, days_before FROM reminder") == [("2027-01-30", 2)]
    (rule,) = conn.execute("SELECT rule FROM reminder").fetchone()
    assert Rule.from_json(rule) == Rule("monthly", day=1)


def test_a_weekly_item_with_a_lead_of_one(box):
    answer = lead_plan(box, "2027-01-21", {"kind": "weekly", "weekdays": ["thu"]}, 1)
    assert answer["reminders"][0]["when"]["date"] == "2027-01-20"


def test_an_every_two_weeks_item_with_a_lead(box):
    answer = lead_plan(box, "2027-01-22", {"kind": "weeks", "every": 2}, 3)
    assert answer["reminders"][0]["when"]["date"] == "2027-01-19"
    at(box, 2027, 1, 19, 9, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert due_at(box[0].conn, 1) == datetime(2027, 2, 2, 9, tzinfo=ZONE)


def test_an_occurrence_already_inside_the_lead_fires_at_once(box):
    answer = lead_plan(box, "2027-01-16", {"kind": "monthly", "day": 16}, 3)
    assert (answer["reminders"][0]["when"]["date"], answer["reminders"][0]["when"]["time"]) == ("2027-01-15", "13:00")
    conn = box[0].conn
    assert rows(conn, "SELECT first_at IS NOT NULL FROM reminder") == [(1,)]
    at(box, 2027, 1, 15, 13, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-16",)]
    assert due_at(conn, 1) == datetime(2027, 2, 13, 9, tzinfo=ZONE)


def test_an_occurrence_today_inside_the_lead_fires_at_once_keyed_today(box):
    lead_plan(box, "2027-01-15", {"kind": "monthly", "day": 15}, 3)
    at(box, 2027, 1, 15, 13, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(box[0].conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-15",)]


def test_moving_an_item_with_a_lead_moves_its_firing(box):
    lead_plan(box, "2027-02-01", {"kind": "monthly", "day": 1}, 2)
    answer = call(box, "plan", {"id": "i1", "date": "2027-02-05"})
    assert answer["reminders"][0]["when"]["date"] == "2027-02-03"
    conn = box[0].conn
    rule, start, lead = conn.execute("SELECT rule, start_date, days_before FROM reminder").fetchone()
    assert (Rule.from_json(rule), start, lead) == (Rule("monthly", day=5), "2027-02-03", 2)


def test_binding_a_lead_repeat_to_a_document_keeps_its_lead(box):
    """The final review's I1: bind_new, bind_found and a moved deadline all bind; none takes the lead away."""
    reminder = with_lead(box, Rule("monthly", day=1), date(2027, 2, 1), 2)
    conn = box[0].conn
    matters.bind_fact(conn, reminder, "not-a-date", 1)
    assert rows(conn, "SELECT days_before FROM reminder") == [(2,)]
    assert rows(conn, "SELECT on_date FROM item") == [("2027-02-01",)]
    at(box, 2027, 1, 30, 9, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert due_at(conn, reminder) == datetime(2027, 2, 27, 9, tzinfo=ZONE)


def test_a_soon_firing_pushed_past_its_day_by_the_night_stands_for_that_day(box):
    """The final review's M1: set at 23:30 on the day itself, it comes at 08:00 the next morning, still for that day,
    so a ✅ on it never skips next month's."""
    at(box, 2027, 1, 15, 23, 30)
    lead_plan(box, "2027-01-15", {"kind": "monthly", "day": 15}, 3)
    at(box, 2027, 1, 16, 8, 0, 1)
    assert box[0].reminders.fire_due() == 1
    conn = box[0].conn
    assert rows(conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-15",)]
    assert due_at(conn, 1) == datetime(2027, 2, 12, 9, tzinfo=ZONE)


def test_moving_an_item_checks_its_lead_against_the_new_gap(box):
    """The final review's M2: a lead of 28 fits the 30th (29 days to 28 February), not the 15th (28 days between)."""
    lead_plan(box, "2027-01-30", {"kind": "monthly", "day": 30}, 28)
    with pytest.raises(ToolRefused, match="0 to 27"):
        call(box, "plan", {"id": "i1", "date": "2027-03-15"})


def test_channel_the_question_goes_as_soon_as_openclaw_sent_the_answer(box):
    """#541: once OpenClaw sent the model's answer, Core's question with its button goes at once, under the message."""
    after_a_letter(box)
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    conn = box[0].conn
    assert texts(conn, "reminder_ask:") == []
    box[0].reminders.say_now(OWNER, 10, 501)
    [(chat, text)] = texts(conn, "reminder_ask:")
    assert "pay" in text
    assert chat == OWNER
    payload = json.loads(conn.execute("SELECT payload FROM outbound ORDER BY id DESC").fetchone()[0])
    assert payload["reply_to"] == 10
    assert conn.execute("SELECT action FROM button_action").fetchone()[0].startswith("remind:")
    box[0].reminders.say_unsaid(older_than=0)
    assert len(texts(conn, "reminder_ask:")) == 1  # said once


def test_a_daily_course_with_an_end_stops_reminding_after_its_last_day(box):
    """The owner, 2026-12-21: "about three days", not for life. A repeat's until is the end of its days: its
    reminders stop after the last one."""
    owner(box)
    call(box, "plan", {"text": "take the pills", "date": "2027-01-20", "until": "2027-01-22", "time": "10:00",
                       "repeat": {"kind": "daily"}, "todo": False, "remind": [{}]})  # fmt: skip
    at(box, 2027, 1, 22, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1  # the last day still reminds
    at(box, 2027, 1, 23, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0
    conn = box[0].conn
    assert rows(conn, "SELECT state, next_due FROM reminder") == [("done", None)]
    at(box, 2027, 1, 28, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0


def course(box, **extra):
    owner(box)
    call(box, "plan", {"text": "take the pills", "date": "2027-01-20", "until": "2027-01-22", "time": "10:00",
                       "repeat": {"kind": "daily"}, "todo": False, "remind": [{}]} | extra)  # fmt: skip


def test_a_course_missed_across_its_end_catches_up_only_its_last_day(box):
    course(box)
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 1, 24, 10, 0, 1)  # Klepa was down from the 21st: the 23rd and the 24th were never its days
    box[0].reminders.fire_due()
    found = rows(box[0].conn, "SELECT item_occurrence FROM reminder_firing ORDER BY id")
    assert found == [("2027-01-20",), ("2027-01-22",)]
    assert rows(box[0].conn, "SELECT state FROM reminder") == [("done",)]


def test_a_restore_after_a_courses_end_ends_its_reminder(box):
    course(box)
    conn = box[0].conn
    stamp = datetime(2027, 1, 22, 10, 0, 1, tzinfo=ZONE).timestamp()
    skip_through(conn, ZONE, stamp, EventLog(conn))
    assert rows(conn, "SELECT state, next_due FROM reminder") == [("done", None)]


def test_a_weekly_series_with_a_lead_reminds_the_evening_before_its_last_day_and_no_more(box):
    owner(box)
    call(box, "plan", {"text": "the course", "date": "2027-01-20", "until": "2027-02-03", "time": "10:00",
                       "repeat": {"kind": "weekly", "weekdays": ["wed"]}, "todo": False,
                       "remind": [{"days_before": 1, "time": "19:00"}]})  # fmt: skip
    at(box, 2027, 2, 2, 19, 0, 1)
    assert box[0].reminders.fire_due() == 1  # for the 3rd of February, the last one
    assert rows(box[0].conn, "SELECT state FROM reminder") == [("done",)]


def test_the_matters_view_shows_no_next_day_past_a_courses_end(box):
    course(box)
    at(box, 2027, 1, 23, 9, 0)
    assert loose(box)[0]["next"] is None


def test_the_week_lists_a_course_only_on_its_days(box):
    from klepa_core.week import Week

    course(box)
    tools = box[0]
    reminders = tools.reminders
    week = Week(tools.conn, tools.outbox, reminders.locale, reminders.members, ZONE, (time(23), time(8)), True,
                EventLog(tools.conn), clock=lambda: NOW)  # fmt: skip
    items = week.items("owner", date(2027, 1, 18), date(2027, 1, 31), left=False)
    # bills PR 3 (#585): a daily course is one line, from its first day in the period to its end
    assert [(item.kind, item.day, item.until) for item in items] == [("often", date(2027, 1, 20), date(2027, 1, 22))]
    assert week.items("owner", date(2027, 1, 25), date(2027, 1, 31), left=False) == []


def test_a_later_until_brings_an_ended_course_back(box):
    course(box)
    at(box, 2027, 1, 22, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(box[0].conn, "SELECT state FROM reminder") == [("done",)]
    at(box, 2027, 1, 22, 12, 0)
    call(box, "plan", {"id": "i1", "until": "2027-01-24"})
    at(box, 2027, 1, 23, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 1, 25, 10, 0, 1)
    assert box[0].reminders.fire_due() == 0


def test_an_ended_course_takes_a_new_repeat_with_a_later_end(box):
    course(box)
    at(box, 2027, 1, 22, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    call(box, "plan", {"id": "i1", "until": "2027-02-28", "repeat": {"kind": "weekly", "weekdays": ["wed"]}})
    assert rows(box[0].conn, "SELECT state FROM reminder") == [("active",)]
    assert next_day(box) == date(2027, 1, 27)


def next_day(box, reminder=1):
    due = box[0].conn.execute("SELECT next_due FROM reminder WHERE id = ?", (reminder,)).fetchone()[0]
    return datetime.fromtimestamp(due, ZONE).date()


def gym(box, weekdays, **more):
    """A weekly thing with one reminder a day ahead and one on the day."""
    owner(box)
    return call(box, "plan", {"text": "gym", "date": "2027-01-18", "time": "18:00", "todo": False,
                              "repeat": {"kind": "weekly", "weekdays": weekdays},
                              "remind": [{"time": "16:30"}, {"days_before": 1, "time": "20:00"}]} | more)  # fmt: skip


def test_weekdays_are_named_and_a_number_is_refused(box):
    """#596: the model counted Monday as 1, and three reminders were set a day late."""
    from klepa_core.host.tools import REPEAT_SCHEMA

    days = REPEAT_SCHEMA["properties"]["weekdays"]["items"]
    assert days == {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}
    gym(box, ["mon"])
    with pytest.raises(ToolRefused, match="mon, tue, wed"):
        call(box, "plan", {"id": "i1", "repeat": {"kind": "weekly", "weekdays": [1]}})
    assert json.loads(rows(box[0].conn, "SELECT rule FROM item")[0][0])["weekdays"] == [0]


def test_a_repeat_changes_in_place_with_its_reminders(box):
    """#597: a weekly item on the wrong day could be neither changed nor, past the first, dropped in one turn."""
    gym(box, ["tue"])
    answer = call(box, "plan", {"id": "i1", "repeat": {"kind": "weekly", "weekdays": ["mon"]}})
    conn = box[0].conn
    assert rows(conn, "SELECT COUNT(*) FROM item") == [(1,)]
    assert rows(conn, "SELECT id, state FROM reminder ORDER BY id") == [(1, "active"), (2, "active")]
    assert (next_day(box, 1), next_day(box, 2)) == (date(2027, 1, 18), date(2027, 1, 17))
    assert [json.loads(rule)["weekdays"] for (rule,) in rows(conn, "SELECT rule FROM reminder")] == [[0], [0]]
    assert json.loads(rows(conn, "SELECT rule FROM item")[0][0])["weekdays"] == [0]
    assert [one["status"] for one in answer["reminders"]] == ["moved", "moved"]


def test_a_new_repeat_keeps_its_own_days_whatever_the_date(box):
    gym(box, ["mon"])
    call(box, "plan", {"id": "i1", "date": "2027-01-19", "repeat": {"kind": "weekly", "weekdays": ["mon", "fri"]}})
    assert json.loads(rows(box[0].conn, "SELECT rule FROM item")[0][0])["weekdays"] == [0, 4]
    assert next_day(box) == date(2027, 1, 22)


def test_a_new_repeat_too_close_for_a_reminder_ahead_is_refused_and_changes_nothing(box):
    gym(box, ["mon"])
    with pytest.raises(ToolRefused, match="takes 0 only"):
        call(box, "plan", {"id": "i1", "repeat": {"kind": "daily"}})
    assert json.loads(rows(box[0].conn, "SELECT rule FROM item")[0][0])["kind"] == "weekly"
    assert next_day(box) == date(2027, 1, 18)


def test_a_one_off_that_partly_came_takes_a_repeat_whole(box):
    """The review's I1: the reminder that came stays over, and the item keeps the repeat, not its old one-off rule."""
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-01-16", "time": "10:00", "todo": False,
                       "remind": [{"days_before": 1, "time": "20:00"}, {"time": "08:00"}]})  # fmt: skip
    at(box, 2027, 1, 15, 20, 0, 1)
    assert box[0].reminders.fire_due() == 1
    call(box, "plan", {"id": "i1", "date": "2027-01-19", "repeat": {"kind": "weekly", "weekdays": ["tue"]}})
    conn = box[0].conn
    assert rows(conn, "SELECT id, state FROM reminder ORDER BY id") == [(1, "done"), (2, "active")]
    assert json.loads(rows(conn, "SELECT rule FROM item")[0][0])["weekdays"] == [1]
    assert next_day(box, 2) == date(2027, 1, 19)


def test_a_new_repeat_with_no_day_before_the_end_is_refused(box):
    """The review's I2: the answer promised a reminder that would never come."""
    course(box)  # to Friday 2027-01-22
    with pytest.raises(ToolRefused, match="after its last day"):
        call(box, "plan", {"id": "i1", "repeat": {"kind": "weekly", "weekdays": ["mon"]}})
    assert json.loads(rows(box[0].conn, "SELECT rule FROM item")[0][0])["kind"] == "daily"


def test_a_new_repeat_leaves_out_a_reminder_with_no_time_before_the_end(box):
    gym(box, ["mon"], until="2027-01-22", remind=[{"time": "16:30"}, {"days_before": 6, "time": "20:00"}])
    answer = call(box, "plan", {"id": "i1", "repeat": {"kind": "weekly", "weekdays": ["wed"]}})
    assert rows(box[0].conn, "SELECT id, state FROM reminder ORDER BY id") == [(1, "active"), (2, "cancelled")]
    assert {"status": "ended", "reminder": 2} in answer["reminders"]


def test_a_new_repeat_may_drop_the_reminder_it_has_no_room_for(box):
    """The review's I3: refused, though the call itself took the reminder a day ahead off."""
    gym(box, ["mon"])
    call(box, "plan", {"id": "i1", "repeat": {"kind": "daily"}, "remind": [{"time": "16:30"}]})
    assert rows(box[0].conn, "SELECT id, state FROM reminder ORDER BY id") == [(1, "active"), (2, "cancelled")]
    assert json.loads(rows(box[0].conn, "SELECT rule FROM reminder WHERE id = 1")[0][0])["kind"] == "daily"


def test_a_later_end_with_a_new_repeat_is_answered_once(box):
    """The review's M1: one reminder was answered twice, with two different days."""
    course(box)
    at(box, 2027, 1, 22, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    answer = call(box, "plan", {"id": "i1", "until": "2027-02-28", "repeat": {"kind": "weekly", "weekdays": ["wed"]}})
    assert [one["status"] for one in answer["reminders"]] == ["moved"]


def test_a_finished_one_off_given_a_repeat_is_open_and_says_it_has_no_reminder(box):
    """The review's M4."""
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-01-15", "time": "10:00", "todo": False, "remind": [{}]})
    at(box, 2027, 1, 15, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    box[0].conn.execute("UPDATE item SET state = 'done'")
    answer = call(box, "plan", {"id": "i1", "date": "2027-01-19", "repeat": {"kind": "weekly", "weekdays": ["tue"]}})
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]
    assert "no reminder" in answer["say"]


def test_the_view_names_a_repeats_weekdays_as_plan_takes_them(box):
    """The review's I4."""
    gym(box, ["mon", "fri"])
    assert loose(box)[0]["repeat"]["weekdays"] == ["mon", "fri"]


def test_a_repeat_on_several_days_takes_a_new_time_in_place(box):
    gym(box, ["mon", "fri"], remind=[{}])
    call(box, "plan", {"id": "i1", "time": "19:00"})
    conn = box[0].conn
    assert rows(conn, "SELECT at_time FROM reminder") == [("19:00",)]
    assert json.loads(rows(conn, "SELECT rule FROM reminder")[0][0])["weekdays"] == [0, 4]


def test_a_later_until_says_when_the_course_comes_again(box):
    course(box)
    at(box, 2027, 1, 22, 10, 0, 1)
    box[0].reminders.fire_due()
    at(box, 2027, 1, 22, 12, 0)
    answer = call(box, "plan", {"id": "i1", "until": "2027-01-24"})
    assert [entry["status"] for entry in answer["reminders"]] == ["rearmed"]


def test_a_monthly_bill_planned_gets_its_rows(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    assert rows(box[0].conn, "SELECT cycle, state FROM due_period") == [("2027-01-20", "open")]


def test_an_appointment_gets_no_rows(box):
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-01-20", "todo": False,
                       "repeat": {"kind": "monthly", "day": 20}})  # fmt: skip
    assert rows(box[0].conn, "SELECT COUNT(*) FROM due_period") == [(0,)]


def test_a_bill_moved_to_a_new_day_gets_the_new_days_rows(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    call(box, "plan", {"id": "i1", "date": "2027-02-05"})
    # the 20th was a day of the old rule only, still ahead and made by the rule: it goes with the move
    assert rows(box[0].conn, "SELECT cycle FROM due_period ORDER BY cycle") == [("2027-02-05",)]


def test_plan_keeps_the_kind_it_is_given_and_shows_it(box):
    owner(box)
    call(box, "plan", {"text": "take the pills", "date": "2027-01-20", "until": "2027-01-22", "time": "10:00",
                       "repeat": {"kind": "daily"}, "todo": False, "kind": "event"})  # fmt: skip
    assert loose(box)[0]["kind"] == "event"


def test_plan_defaults_the_kind_from_todo(box):
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-01-20"})
    call(box, "plan", {"text": "dentist", "date": "2027-01-21", "todo": False})
    assert [item["kind"] for item in loose(box)] == ["due", "event"]


def test_plan_id_changes_the_kind(box):
    owner(box)
    call(box, "plan", {"text": "buy a case", "date": "2027-01-20"})
    call(box, "plan", {"id": "i1", "kind": "task"})
    assert loose(box)[0]["kind"] == "task"


def test_an_unknown_kind_is_refused(box):
    owner(box)
    with pytest.raises(ToolRefused, match="kind: event, due or task"):
        call(box, "plan", {"text": "x", "date": "2027-01-20", "kind": "bill"})


def test_done_with_a_row_closes_that_period(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "time": "10:00",
                       "repeat": {"kind": "monthly", "day": 20}, "remind": [{}]})  # fmt: skip
    period = rows(box[0].conn, "SELECT id FROM due_period")[0][0]
    answer = call(box, "done", {"id": "i1", "row": f"p{period}"})
    assert (answer["status"], answer["occurrence"]) == ("done", "2027-01-20")
    assert rows(box[0].conn, "SELECT state FROM due_period") == [("done",)]


def test_done_with_another_items_row_is_refused(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    call(box, "plan", {"text": "pay power", "date": "2027-01-22", "repeat": {"kind": "monthly", "day": 22}})
    other = rows(box[0].conn, "SELECT id FROM due_period WHERE item_id = 2")[0][0]
    with pytest.raises(ToolRefused, match="no such period of this item"):
        call(box, "done", {"id": "i1", "row": f"p{other}"})


def test_done_with_a_dropped_row_is_refused(box):
    """#593.10: a row dropped when its item stopped being due is no period to close."""
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    period = rows(box[0].conn, "SELECT id FROM due_period")[0][0]
    box[0].conn.execute("UPDATE due_period SET state = 'dropped'")
    with pytest.raises(ToolRefused, match="no such period of this item"):
        call(box, "done", {"id": "i1", "row": f"p{period}"})


def test_done_on_a_done_day_is_already_done_and_keeps_the_evidence(box):
    owner(box)
    store(box[0].conn, "ev-receipt", "owner", "receipt.pdf")
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    call(box, "done", {"id": "i1", "date": "2027-01-20"})
    answer = call(box, "done", {"id": "i1", "date": "2027-01-20", "evidence": "ev-receipt"})
    assert answer["status"] == "already done"
    assert rows(box[0].conn, "SELECT evidence FROM item_done") == [("ev-receipt",)]


def test_done_keeps_the_record_that_shows_it(box):
    owner(box)
    store(box[0].conn, "ev-receipt", "owner", "receipt.pdf")
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    call(box, "done", {"id": "i1", "date": "2027-01-20", "evidence": "ev-receipt"})
    assert rows(box[0].conn, "SELECT evidence FROM item_done") == [("ev-receipt",)]


def test_done_with_a_record_it_cannot_see_is_refused(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    with pytest.raises(ToolRefused, match="no such record"):
        call(box, "done", {"id": "i1", "date": "2027-01-20", "evidence": "ev-nowhere"})


def test_done_before_the_item_began_says_so(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    with pytest.raises(ToolRefused, match="before this item began: nothing to close"):
        call(box, "done", {"id": "i1", "date": "2026-12-20"})


def test_done_row_and_date_together_are_refused(box):
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}})
    with pytest.raises(ToolRefused, match="row or date, not both"):
        call(box, "done", {"id": "i1", "row": "p1", "date": "2027-01-20"})


def test_done_closes_any_row_it_has(box):
    """Review I3: a row made 35 days ahead is closed by its id, past the 31 days a bare date looks at."""
    owner(box)
    call(box, "plan", {"text": "pay rent", "date": "2027-01-17", "repeat": {"kind": "monthly", "day": 17}})
    period = rows(box[0].conn, "SELECT id FROM due_period WHERE cycle = '2027-02-17'")[0][0]
    answer = call(box, "done", {"id": "i1", "row": f"p{period}"})
    assert (answer["status"], answer["occurrence"]) == ("done", "2027-02-17")


# ---- bills PR 2a: a bill's nudge and its period ----------------------------------------------------------------------
BILL = {"text": "pay rent", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}}


def periods_of(box):
    return rows(box[0].conn, "SELECT cycle, due_on, label, state, made_by FROM due_period ORDER BY cycle")


def test_a_bill_is_planned_nudged_with_its_period(box):
    owner(box)
    answer = call(box, "plan", BILL | {"nudge": True, "period": {"due_on": "2027-01-22", "label": "January"}})
    assert box[0].conn.execute("SELECT nudge FROM item").fetchone()[0] == 1
    assert periods_of(box) == [("2027-01-20", "2027-01-22", "January", "open", "filing")]
    assert answer["period"]["status"] in ("adopted", "added")
    assert answer["period"]["due_on"] == "2027-01-22"
    assert answer["period"]["row"].startswith("p")


def test_period_adopts_the_near_row(box):
    owner(box)
    call(box, "plan", BILL)
    assert [row[0] for row in periods_of(box)] == ["2027-01-20"]  # 02-20 is past 35 days
    answer = call(box, "plan", {"id": "i1", "period": {"due_on": "2027-01-25"}})
    assert answer["period"]["status"] == "adopted"
    assert periods_of(box) == [("2027-01-20", "2027-01-25", None, "open", "filing")]


def test_period_on_a_paid_row_says_so(box):
    owner(box)
    call(box, "plan", BILL)
    period = rows(box[0].conn, "SELECT id FROM due_period")[0][0]
    call(box, "done", {"id": "i1", "row": f"p{period}"})
    answer = call(box, "plan", {"id": "i1", "period": {"due_on": "2027-01-21"}})
    assert answer["period"]["status"] == "paid"
    assert answer["period"]["say"].startswith(f"p{period} is already paid on ")
    assert answer["period"]["say"].endswith(
        ": if this record is that bill, do nothing; new: true only for another period"
    )
    assert len(periods_of(box)) == 1
    added = call(box, "plan", {"id": "i1", "period": {"due_on": "2027-01-21", "new": True}})
    assert added["period"]["status"] == "added"
    assert len(periods_of(box)) == 2


def test_nudge_refuses_remind(box):
    owner(box)
    with pytest.raises(ToolRefused, match=r"^this bill is reminded every morning until paid; only if they want"):
        call(box, "plan", BILL | {"nudge": True, "remind": [{}]})
    call(box, "plan", BILL | {"nudge": True})
    with pytest.raises(ToolRefused, match=r"^this bill is reminded every morning until paid; only if they want"):
        call(box, "plan", {"id": "i1", "remind": [{}]})


@pytest.mark.parametrize(
    "params", [{"text": "pay once", "date": "2027-01-20"}, BILL | {"kind": "event"}, BILL | {"kind": "task"}]
)
def test_nudge_on_a_one_off_is_refused(box, params):
    owner(box)
    with pytest.raises(ToolRefused, match=r"^nudge: a repeating due item only$"):
        call(box, "plan", params | {"nudge": True})
    with pytest.raises(ToolRefused, match=r"^period: a repeating due item only$"):
        call(box, "plan", params | {"period": {"due_on": "2027-01-22"}})


def test_matters_shows_rows_and_nudged(box):
    owner(box)
    call(box, "plan", BILL | {"nudge": True, "period": {"due_on": "2027-01-22", "label": "January"}})
    [item] = loose(box)
    [row] = item["rows"]
    assert (row["due_on"], row["label"], row["state"]) == ("2027-01-22", "January", "open")
    assert row["row"].startswith("p")
    assert item["nudged"] == "two days before, then every morning until paid"


# ---- bills PR 2b: «paid» on a bill, and a new bill's own reminders ----
def test_done_on_a_bill_with_no_row_closes_its_oldest_open_period(box):
    owner(box)
    call(box, "plan", BILL | {"date": "2027-01-10", "repeat": {"kind": "monthly", "day": 10}, "nudge": True})
    call(box, "plan", {"id": "i1", "period": {"due_on": "2026-12-10", "new": True}})
    older, newer = [row[0] for row in rows(box[0].conn, "SELECT id FROM due_period ORDER BY due_on")]
    answer = call(box, "done", {"id": "i1"})
    states = dict(rows(box[0].conn, "SELECT id, state FROM due_period"))
    assert (states[older], states[newer]) == ("done", "open")
    assert answer["closed"] == f"p{older}"
    assert answer["open"] == [f"p{newer}"]


def test_done_on_a_bill_with_no_open_period_says_when_it_was_paid(box):
    owner(box)
    call(box, "plan", BILL | {"nudge": True})
    period = rows(box[0].conn, "SELECT id FROM due_period")[0][0]
    call(box, "done", {"id": "i1", "row": f"p{period}"})
    answer = call(box, "done", {"id": "i1"})
    assert (answer["status"], answer["row"], "next" in answer) == ("already done", f"p{period}", False)


def test_done_on_an_item_not_nudged_still_closes_the_latest(box):
    owner(box)
    call(box, "plan", BILL | {"date": "2026-12-10", "repeat": {"kind": "monthly", "day": 10}})
    answer = call(box, "done", {"id": "i1"})
    assert "closed" not in answer
    assert rows(box[0].conn, "SELECT COUNT(*) FROM due_period WHERE state = 'done'") == [(1,)]


def test_making_an_item_a_bill_cancels_its_reminders(box):
    owner(box)
    call(box, "plan", BILL | {"remind": [{"days_before": 1, "part": "evening"}, {"days_before": 3, "part": "morning"}]})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(2,)]
    answer = call(box, "plan", {"id": "i1", "nudge": True})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(0,)]
    assert answer["cancelled_reminders"] == "cancelled 2: the bill reminds every morning until paid"


def test_a_bill_left_with_reminders_loses_them_on_its_next_change(box):
    """Review M3: a cancel cut short once is finished by the next plan of the bill."""
    owner(box)
    call(box, "plan", BILL | {"remind": [{"days_before": 1, "part": "evening"}]})
    box[0].conn.execute("UPDATE item SET nudge = 1 WHERE id = 1")
    answer = call(box, "plan", {"id": "i1", "text": "pay the heating"})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(0,)]
    assert answer["cancelled_reminders"] == "cancelled 1: the bill reminds every morning until paid"


def test_a_bill_with_no_reminders_says_nothing_of_them(box):
    owner(box)
    call(box, "plan", BILL)
    answer = call(box, "plan", {"id": "i1", "nudge": True})
    assert "cancelled_reminders" not in answer


# ---- bills PR 3: an item kept out of the summaries (#598) ------------------------------------------------------------
def test_plan_can_keep_an_item_out_of_summaries(box):
    owner(box)
    call(box, "plan", {"text": "gym", "date": "2027-01-20", "in_summary": False, "summaries_of": "all"})
    assert rows(box[0].conn, "SELECT in_summary FROM item") == [(0,)]
    [item] = loose(box)
    assert item["in_summary"] is False


def test_plan_changes_in_summary_and_keeps_the_reminders(box):
    owner(box)
    call(box, "plan", {"text": "gym", "date": "2027-01-20", "remind": [{"days_before": 1, "part": "evening"}]})
    call(box, "plan", {"id": "i1", "in_summary": False, "summaries_of": "all"})
    assert rows(box[0].conn, "SELECT in_summary FROM item") == [(0,)]
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(1,)]
    [item] = loose(box)
    assert item["in_summary"] is False


# ---- a moment told is one that comes (#588, #589, #461) --------------------------------------------------------------


def test_a_repeat_given_to_a_one_off_that_came_stays(box):
    """#589: the reminder took the new day and put its own "once" back on the item, with no word of it."""
    owner(box)
    call(box, "plan", {"text": "water the plants", "date": "2027-01-20", "time": "10:00", "remind": [{}]})
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    answer = call(box, "plan", {"id": "i1", "date": "2027-01-22", "repeat": {"kind": "daily"}})
    assert json.loads(rows(box[0].conn, "SELECT rule FROM item")[0][0])["kind"] == "daily"
    assert "no reminder now" in answer["say"]


def test_a_course_whose_only_moment_has_passed_is_refused(box):
    """#588: planned for today after its time, it answered "tomorrow", past its last day."""
    owner(box)
    with pytest.raises(ToolRefused, match=r"^that comes after its last day, 2027-01-15"):
        call(box, "plan", {"text": "take the pills", "date": "2027-01-15", "until": "2027-01-15", "time": "08:00",
                           "repeat": {"kind": "daily"}, "todo": False, "remind": [{}]})  # fmt: skip
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(0,)]


def test_a_part_of_today_that_passed_still_comes_soon_on_a_courses_last_day(box):
    owner(box)
    answer = call(box, "plan", {"text": "take the pills", "date": "2027-01-15", "until": "2027-01-15",
                                "repeat": {"kind": "weekly", "weekdays": ["fri"]}, "todo": False,
                                "remind": [{"part": "morning"}]})  # fmt: skip
    assert answer["reminders"][0]["status"] == "set"
    assert rows(box[0].conn, "SELECT date(next_due, 'unixepoch') FROM reminder") == [("2027-01-15",)]


def test_a_new_time_for_an_ended_course_is_refused(box):
    course(box)
    at(box, 2027, 1, 22, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 1, 23, 9, 0)
    with pytest.raises(ToolRefused, match=r"cannot go with it: that comes after its last day, 2027-01-22"):
        call(box, "plan", {"id": "i1", "time": "18:00"})
    assert rows(box[0].conn, "SELECT at_time FROM item") == [("10:00",)]


def test_the_matters_view_shows_no_reminder_past_a_shortened_courses_end(box):
    course(box)
    at(box, 2027, 1, 20, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    call(box, "plan", {"id": "i1", "until": "2027-01-20"})
    assert [reminder["next"] for reminder in loose(box)[0]["reminders"]] == [None]


def test_done_after_a_lead_closes_the_day_it_was_about(box):
    """#461: an older day nobody marked was closed instead."""
    owner(box)
    call(box, "plan", {"text": "pay the rent", "date": "2027-01-20", "time": "10:00",
                       "repeat": {"kind": "monthly", "day": 20}, "remind": [{"days_before": 3}]})  # fmt: skip
    at(box, 2027, 2, 17, 10, 0, 1)
    assert box[0].reminders.fire_due() >= 1
    answer = call(box, "done", {"id": "i1"})
    assert (answer["occurrence"], answer["older_open"]) == ("2027-02-20", "2027-01-20")  # it may have meant that one
    again = call(box, "done", {"id": "i1"})  # #958: said again, it closes no other, and names the older one
    assert (again["status"], again["older_open"]) == ("already done", "2027-01-20")
    assert call(box, "done", {"id": "i1", "date": "2027-01-20"})["occurrence"] == "2027-01-20"


def test_a_reminder_set_inside_the_lead_of_the_last_day_comes_and_is_shown(box):
    """The review's I1: it comes soon today for the last day, two days on; that is not past the end."""
    owner(box)
    plan = {"text": "the course", "date": "2027-01-17", "repeat": {"kind": "weekly", "weekdays": ["sun"]},
            "todo": False, "remind": [{"days_before": 3}]}  # fmt: skip
    answer = call(box, "plan", plan | {"until": "2027-01-17"})
    assert answer["reminders"][0]["status"] == "set"
    assert "then" not in answer["reminders"][0]  # the rule's next one is past the end
    assert loose(box)[0]["reminders"][0]["next"]["date"] == "2027-01-15"
    at(box, 2027, 1, 15, 13, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert rows(box[0].conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-17",)]


def test_a_run_that_ended_without_an_answer_says_cores_lines_soon(box):
    """#548: tool calls alone, or a cancelled send, left them waiting two minutes. Not at once: OpenClaw may still be
    sending the answer when the run ends."""
    after_a_letter(box)
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    reminders, start = box[0].reminders, box[0].reminders.clock()
    count = "SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'reminder_ask:%'"
    reminders.clock = lambda: start + 20
    assert reminders.say_unsaid() == 0  # its run goes on
    reminders.run_ended(OWNER, 10)
    assert reminders.say_unsaid() == 0
    reminders.clock = lambda: start + 49
    assert reminders.say_unsaid() == 0
    reminders.clock = lambda: start + 50
    assert reminders.say_unsaid() == 1
    assert rows(box[0].conn, count) == [(1,)]
    reminders.run_ended(OWNER, 10)  # nothing waits: nothing to do


def test_an_ended_run_never_makes_a_line_wait_longer(box):
    after_a_letter(box)
    remind(box, {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    reminders, start = box[0].reminders, box[0].reminders.clock()
    reminders.clock = lambda: start + 119
    reminders.run_ended(OWNER, 10)
    reminders.clock = lambda: start + 120
    assert reminders.say_unsaid() == 1


# ---- #645: one thing asked for at several times ----------------------------------------------------------------------
OVEN = {"text": "check the oven", "date": "2027-01-15"}


def times_of(box):
    return [row[0] for row in rows(box[0].conn, "SELECT at_time FROM reminder WHERE state = 'active' ORDER BY at_time")]


def test_two_times_of_one_message_are_two_reminders(box):
    turn(box, OWNER, "run-1", "check the oven at 12:00 and at 21:00", 10)
    assert remind(box, OVEN | {"time": "12:00"})["status"] == "set"
    assert remind(box, OVEN | {"time": "21:00"})["status"] == "set"
    assert remind(box, OVEN | {"time": "21:00"})["status"] == "already there"  # the same call made twice
    assert times_of(box) == ["12:00", "21:00"]


def test_two_parts_of_the_day_of_one_message_are_two_reminders(box):
    turn(box, OWNER, "run-1", "pills tomorrow morning and evening", 10)
    pills = {"text": "pills", "date": "2027-01-16"}
    assert remind(box, pills | {"part": "morning"})["status"] == "set"
    assert remind(box, pills | {"part": "evening"})["status"] == "set"
    assert times_of(box) == ["09:00", "19:00"]


def test_a_night_time_asked_beside_a_day_time_never_replaces_it(box):
    """The issue's own case: 21:00 is set at once, 23:30 is asked about; the yes comes in the next message."""
    turn(box, OWNER, "run-1", "check the oven at 21:00 and at 23:30", 10)
    assert remind(box, OVEN | {"time": "21:00"})["status"] == "set"
    assert remind(box, OVEN | {"time": "23:30"})["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, OVEN | {"time": "23:30", "night": True}, run_id="run-2")["status"] == "set"
    assert times_of(box) == ["21:00", "23:30"]


def test_a_yes_the_model_forgot_to_pass_is_not_lost(box):
    """The second call comes without night: true: not set, but the yes and what it was about still stand."""
    turn(box, OWNER, "run-1", "check the oven at 21:00 and at 23:30", 10)
    remind(box, OVEN | {"time": "21:00"})
    remind(box, OVEN | {"time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, OVEN | {"time": "23:30"}, run_id="run-2")["status"] == "not_set"
    assert remind(box, OVEN | {"time": "23:30", "night": True}, run_id="run-2")["status"] == "set"
    assert times_of(box) == ["21:00", "23:30"]


def test_a_yes_after_the_first_time_has_come_still_adds_the_second(box):
    """Review I1: the first had fired, so it was not looked at, and the second took its place."""
    at(box, 2027, 1, 15, 20, 55)
    turn(box, OWNER, "run-1", "check the oven at 21:00 and at 23:30", 10)
    remind(box, OVEN | {"time": "21:00"})
    remind(box, OVEN | {"time": "23:30"})
    at(box, 2027, 1, 15, 21, 0, 1)
    assert box[0].reminders.fire_due() == 1
    at(box, 2027, 1, 15, 21, 5)
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, OVEN | {"time": "23:30", "night": True}, run_id="run-2")["status"] == "set"
    assert rows(box[0].conn, "SELECT at_time, state FROM reminder ORDER BY id") == [
        ("21:00", "done"),
        ("23:30", "active"),
    ]


def test_another_time_in_place_of_the_night_one_is_a_second_reminder_too(box):
    """Review I2: the question's other answer, "not at night, 22:30 then"."""
    turn(box, OWNER, "run-1", "check the oven at 21:00 and at 23:30", 10)
    remind(box, OVEN | {"time": "21:00"})
    remind(box, OVEN | {"time": "23:30"})
    turn(box, OWNER, "run-2", "not at night, 22:30 then", 11)
    assert remind(box, OVEN | {"time": "22:30"}, run_id="run-2")["status"] == "set"
    assert times_of(box) == ["21:00", "22:30"]
    turn(box, OWNER, "run-3", "check the oven at 20:00", 12)  # no answer to that question any more
    assert remind(box, OVEN | {"time": "20:00"}, run_id="run-3")["status"] == "already there"


def test_an_answer_about_another_thing_makes_no_second_one(box):
    """Re-review N1: the night question was about the pills, and the oven's new time is a change."""
    turn(box, OWNER, "run-1", "check the oven at 21:00, and the pills at 23:30", 10)
    remind(box, OVEN | {"time": "21:00"})
    remind(box, {"text": "pills", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes, and the oven at 22:00 rather", 11)
    assert remind(box, OVEN | {"time": "22:00"}, run_id="run-2")["status"] == "already there"


def test_of_two_the_same_the_one_at_that_time_is_meant(box):
    turn(box, OWNER, "run-1", "check the oven at 12:00 and at 21:00", 10)
    remind(box, OVEN | {"time": "12:00"})
    second = remind(box, OVEN | {"time": "21:00"})
    turn(box, OWNER, "run-2", "check the oven at 21:00", 11)
    assert remind(box, OVEN | {"time": "21:00"}, run_id="run-2")["id"] == second["id"]


def test_a_time_said_as_today_and_moved_on_is_one_reminder(box):
    """No time was named, so Core chose one; the call made again minutes later is the same, not another."""
    owner(box)
    at(box, 2027, 1, 15, 20, 10)
    assert remind(box, OVEN)["status"] == "set"
    at(box, 2027, 1, 15, 20, 20)
    assert remind(box, OVEN)["status"] == "already there"


def test_the_copy_for_the_other_person_hides_no_other(box):
    """#267 M5: only the first of the same things was looked at, so a third was made."""
    turn(box, OWNER, "run-1", "pills", 10)
    pills = {"text": "pills", "date": "2027-01-16", "time": "09:00"}
    first = remind(box, pills)
    second = remind(box, pills | {"for": "member"})
    assert second["status"] == "set"
    turn(box, OWNER, "run-2", "pills", 11)
    assert remind(box, pills, run_id="run-2")["id"] == first["id"]
    assert remind(box, pills | {"for": "member"}, run_id="run-2")["id"] == second["id"]
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(2,)]


# ---- #409: a slow yes ------------------------------------------------------------------------------------------------
def slow_yes(box, answered, wanted, asked_at=(23, 12)):
    """Asked at 23:12 about 23:14 ("in two minutes"); the yes comes later and the model counts the time anew."""
    at(box, 2027, 1, 15, *asked_at)
    turn(box, OWNER, "run-1", "remind me in two minutes to check the oven", 10)
    remind(box, OVEN | {"time": f"{asked_at[0]}:{asked_at[1] + 2:02}"})
    at(box, 2027, 1, 15, *answered)
    turn(box, OWNER, "run-2", "yes", 11)
    return remind(box, OVEN | {"time": wanted, "night": True}, run_id="run-2")


def test_a_slow_yes_allows_the_time_counted_anew(box):
    assert slow_yes(box, (23, 25), "23:27")["status"] == "set"


@pytest.mark.parametrize(("answered", "wanted"), [((23, 25), "23:40"), ((23, 12), "23:13")])
def test_a_yes_allows_no_other_time(box, answered, wanted):
    """Far from the moment asked and from now; or the moment asked is still ahead."""
    with pytest.raises(ToolRefused, match="ask the person"):
        slow_yes(box, answered, wanted)


def asked_at_2312(box):
    at(box, 2027, 1, 15, 23, 12)
    turn(box, OWNER, "run-1", "remind me in two minutes to check the oven", 10)
    remind(box, OVEN | {"time": "23:14"})
    at(box, 2027, 1, 15, 23, 25)


def test_a_question_left_unanswered_allows_nothing_else(box):
    """Review I3: a night: true of the model's own, for another thing, near now."""
    asked_at_2312(box)
    turn(box, OWNER, "run-2", "remind them in 3 minutes to call", 11)
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, {"text": "call", "date": "2027-01-15", "time": "23:28", "for": "member", "night": True},
               run_id="run-2")  # fmt: skip


def test_a_slow_yes_is_the_first_message_after_the_question(box):
    asked_at_2312(box)
    turn(box, OWNER, "run-2", "no, leave it", 11)
    turn(box, OWNER, "run-3", "in 3 minutes, the oven", 12)
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, OVEN | {"time": "23:28", "night": True}, run_id="run-3")


def test_a_slow_yes_stands_while_another_night_is_asked_about(box):
    """Another night question in the turn of the yes drops no moment the yes still answers."""
    at(box, 2027, 1, 15, 23, 12)
    turn(box, OWNER, "run-1", "remind me in two minutes to check the oven", 10)
    remind(box, OVEN | {"time": "23:14"})
    at(box, 2027, 1, 15, 23, 25)
    turn(box, OWNER, "run-2", "yes, and at 5 wake me", 11)
    assert (
        remind(box, {"text": "wake up", "date": "2027-01-16", "time": "05:00"}, run_id="run-2")["status"] == "not_set"
    )
    assert remind(box, OVEN | {"time": "23:27", "night": True}, run_id="run-2")["status"] == "set"


def test_a_yes_an_hour_later_allows_nothing(box):
    at(box, 2027, 1, 15, 23, 2)
    turn(box, OWNER, "run-1", "remind me in two minutes to check the oven", 10)
    remind(box, OVEN | {"time": "23:04"})
    at(box, 2027, 1, 16, 0, 10)
    turn(box, OWNER, "run-2", "yes", 11)
    with pytest.raises(ToolRefused, match="ask the person"):
        remind(box, OVEN | {"date": "2027-01-16", "time": "00:12", "night": True}, run_id="run-2")


# ---- #208: a null inside a field is one left out ---------------------------------------------------------------------
def test_a_null_inside_a_field_is_as_if_left_out(box):
    owner(box)
    answer = call(box, "plan", {
        "text": "rent", "date": "2027-01-20",
        "repeat": {"kind": "monthly", "every": None, "weekdays": None, "day": 20, "month": None},
        "remind": [{"days_before": None, "time": None, "part": None, "for": None, "night": None,
                    "comes_again": {"every": None, "times": None, "until_done": None}}],
    })  # fmt: skip
    assert answer["reminders"][0]["status"] == "set"
    assert rows(box[0].conn, "SELECT at_time, days_before, again_every, again_times FROM reminder") == [
        ("09:00", 0, "hour", 3)
    ]


def test_until_done_is_yes_or_no(box):
    """#204: a word there was taken for no, and the reminder stopped after three times."""
    owner(box)
    with pytest.raises(ToolRefused, match="until_done"):
        remind(box, {"text": "rent", "date": "2027-01-20", "comes_again": {"until_done": "yes"}})


# ---- #267: minors of the matters tools -------------------------------------------------------------------------------
def test_a_member_moves_an_item_with_the_owners_reminder_when_others_are_off(box):
    """M1: the check took the caller for the reminder's author."""
    owner(box)
    call(box, "matter", {"title": "House"})
    remind(box, {"text": "rent", "date": "2027-01-20", "time": "09:00", "matter": "m1"})
    box[0].reminders.for_others = False
    turn(box, MEMBER, "run-2", "move the rent", 11)
    assert call(box, "plan", {"id": "i1", "date": "2027-01-21"}, run_id="run-2")["status"] == "changed"


def test_an_item_that_reminds_another_stays_out_of_a_personal_thing(box):
    """M2: the other one would get reminders they no longer see."""
    owner(box)
    remind(box, {"text": "rent", "date": "2027-01-20", "time": "09:00", "for": "both"})
    call(box, "matter", {"title": "Mine", "private": True})
    with pytest.raises(ToolRefused, match="reminds someone else"):
        call(box, "plan", {"id": "i1", "matter": "m1"})
    assert rows(box[0].conn, "SELECT space_id, matter_id FROM item") == [("shared", None)]
    answer = call(box, "plan", {"id": "i1", "matter": "m1", "remind": [{"time": "09:00"}]})  # for the person alone
    assert answer["status"] == "changed"


def test_a_repeat_needs_its_first_day(box):
    """M4: the repeat was dropped in silence."""
    owner(box)
    with pytest.raises(ToolRefused, match="repeat needs its date"):
        call(box, "plan", {"text": "vitamins", "repeat": {"kind": "daily"}})
    call(box, "plan", {"text": "vitamins"})
    with pytest.raises(ToolRefused, match="repeat needs its date"):
        call(box, "plan", {"id": "i1", "repeat": {"kind": "daily"}})


def test_a_thing_is_closed_without_its_title(box):
    """M6."""
    owner(box)
    call(box, "matter", {"title": "Trip"})
    assert call(box, "matter", {"id": "m1", "close": True})["status"] == "closed"
    assert rows(box[0].conn, "SELECT title, state FROM matter") == [("Trip", "closed")]
    with pytest.raises(ToolRefused, match="title"):
        call(box, "matter", {"notes": "x"})


def test_a_past_day_closed_says_what_to_do_with_a_later_receipt(box):
    """N2: next_open came with no word of what it is for."""
    owner(box)
    call(box, "plan", {"text": "rent", "date": "2026-12-20", "repeat": {"kind": "monthly", "day": 20}})
    box[0].conn.execute("UPDATE item SET created_at = 1")
    answer = call(box, "done", {"id": "i1"})
    if "next_open" in answer:
        assert "next_open" in answer["say"]
    else:
        pytest.fail(f"no next_open: {answer}")


# ---- #257: what waits for its mark -----------------------------------------------------------------------------------
def test_a_moved_repeats_open_day_still_waits(box):
    """Its day is still to be done, whatever its new time."""
    owner(box)
    remind(box, {"text": "rent", "date": "2027-01-15", "time": "10:00", "repeat": {"kind": "monthly", "day": 15}})
    at(box, 2027, 1, 15, 10, 0, 1)
    box[0].reminders.fire_due()
    call(box, "plan", {"id": "i1", "time": "12:00"})
    assert loose(box)[0]["waits_done"] == "2027-01-15"


def test_a_change_that_names_the_thing_it_is_in_already_passes(box):
    """Review M1: only a move into a personal thing is looked at."""
    owner(box)
    call(box, "matter", {"title": "Mine", "private": True})
    call(box, "plan", {"text": "rent", "date": "2027-01-20", "matter": "m1", "remind": [{}]})
    box[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    assert call(box, "plan", {"id": "i1", "matter": "m1", "text": "the rent"})["status"] == "changed"


def test_a_moved_one_off_waits_for_no_old_mark(box):
    """Its old time is over: only the new one comes."""
    owner(box)
    remind(box, {"text": "rent", "date": "2027-01-15", "time": "10:00"})
    at(box, 2027, 1, 15, 10, 0, 1)
    box[0].reminders.fire_due()
    assert loose(box)[0]["waits_done"] == "2027-01-15"
    call(box, "plan", {"id": "i1", "date": "2027-01-20"})
    assert loose(box)[0]["waits_done"] is None


# ---- #267: events past their day ------------------------------------------------------------------------------------
def keep(box, *moment):
    """The daily keeper's pass at a local moment."""
    at(box, *moment)
    Keeper(box[0].conn, ZONE, clock=box[0].reminders.clock).run_now()


def state(box):
    return rows(box[0].conn, "SELECT state FROM item")


def test_a_concert_in_the_evening_is_not_over_at_its_morning_reminder(box):
    """N1: it stays listed until it happens, and the next day's pass closes it."""
    owner(box)
    call(box, "plan", {"text": "concert", "date": "2027-01-20", "time": "20:00", "todo": False,
                       "remind": [{"time": "09:00"}]})  # fmt: skip
    at(box, 2027, 1, 20, 9, 0, 1)
    assert box[0].reminders.fire_due() == 1
    assert state(box) == [("open",)]
    keep(box, 2027, 1, 20, 23, 0)
    assert state(box) == [("open",)]
    keep(box, 2027, 1, 21, 6, 0)
    assert state(box) == [("done",)]


def test_a_trip_is_over_after_its_last_day(box):
    owner(box)
    call(box, "plan", {"text": "trip", "date": "2027-01-20", "until": "2027-01-23", "todo": False,
                       "remind": [{"time": "09:00"}]})  # fmt: skip
    at(box, 2027, 1, 20, 9, 0, 1)
    assert box[0].reminders.fire_due() == 1
    keep(box, 2027, 1, 23, 12, 0)
    assert state(box) == [("open",)]
    keep(box, 2027, 1, 24, 6, 0)
    assert state(box) == [("done",)]


def test_an_event_reminded_the_day_before_closes_after_its_day(box):
    owner(box)
    call(box, "plan", {"text": "dentist", "date": "2027-01-20", "time": "10:00", "todo": False,
                       "remind": [{"days_before": 1, "part": "evening"}]})  # fmt: skip
    at(box, 2027, 1, 19, 19, 0, 1)
    assert box[0].reminders.fire_due() == 1
    keep(box, 2027, 1, 21, 6, 0)
    assert state(box) == [("done",)]


def test_the_pass_leaves_what_someone_must_still_do(box):
    """A to-do past its day, a bill, a repeat and an event with a reminder still to come stay open."""
    owner(box)
    call(box, "plan", {"text": "pay tax", "date": "2027-01-20", "remind": [{}]})
    call(box, "plan", {"text": "yoga", "date": "2027-01-20", "todo": False, "repeat": {"kind": "days", "every": 7},
                       "remind": [{}]})  # fmt: skip
    call(box, "plan", {"text": "interview", "date": "2027-01-20", "todo": False, "remind": [{}]})
    box[0].conn.execute("UPDATE reminder SET next_due = ?", (NOW + 90 * 86400,))
    keep(box, 2027, 1, 25, 6, 0)
    assert state(box) == [("open",), ("open",), ("open",)]


def test_a_dropped_event_brought_back_after_its_day_closes(box):
    """N3."""
    owner(box)
    call(box, "plan", {"text": "concert", "date": "2027-01-20", "todo": False, "remind": [{}]})
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 22, 9, 0)
    call(box, "drop", {"id": "i1", "undo": True})
    keep(box, 2027, 1, 22, 9, 1)
    assert state(box) == [("done",)]


def test_a_dropped_one_off_that_was_done_comes_back_done(box):
    """M3."""
    owner(box)
    call(box, "plan", {"text": "pay tax", "date": "2027-01-20", "remind": [{}]})
    call(box, "done", {"id": "i1"})
    call(box, "drop", {"id": "i1"})
    call(box, "drop", {"id": "i1", "undo": True})
    assert state(box) == [("done",)]


@pytest.mark.parametrize("dated", [True, False])
def test_a_done_one_off_dropped_and_brought_back_promises_no_reminder(box, dated):
    """The review of #267 M3: one with no date came back open, one with a date named a reminder that never comes."""
    owner(box)
    call(box, "plan", {"text": "buy milk"} | ({"date": "2027-01-20", "remind": [{}]} if dated else {}))
    call(box, "done", {"id": "i1"})
    call(box, "drop", {"id": "i1"})
    answer = call(box, "drop", {"id": "i1", "undo": True})
    assert rows(box[0].conn, "SELECT state FROM item") == [("done",)]
    assert not answer.get("next")


# ---- #460, #209: a day already inside its lead -----------------------------------------------------------------------
RENT = {"text": "pay the rent", "date": "2027-01-18", "repeat": {"kind": "monthly", "day": 18},
        "remind": [{"days_before": 5, "part": "morning"}]}  # fmt: skip


def next_at(box, first=False):
    found = rows(box[0].conn, "SELECT next_due FROM reminder WHERE state = 'active' ORDER BY next_due")
    assert first or len(found) == 1
    [due] = found[0]
    return datetime.fromtimestamp(due, ZONE).strftime("%m-%d %H:%M")


def rent_told_and_done(box):
    """The 18th, five days ahead: said at once (15 January), then marked done."""
    owner(box)
    call(box, "plan", RENT)
    assert next_at(box) == "01-15 13:00"
    at(box, 2027, 1, 15, 13, 0, 1)
    box[0].reminders.fire_due()
    call(box, "done", {"id": "i1"})


def test_a_moved_day_already_done_does_not_come_again(box):
    rent_told_and_done(box)
    at(box, 2027, 1, 15, 15, 0)
    call(box, "plan", {"id": "i1", "date": "2027-01-19"})
    assert next_at(box) == "02-14 09:00"


def test_a_moved_day_nobody_did_still_comes_soon(box):
    owner(box)
    call(box, "plan", RENT)
    at(box, 2027, 1, 15, 13, 0, 1)
    box[0].reminders.fire_due()
    at(box, 2027, 1, 15, 15, 0)
    call(box, "plan", {"id": "i1", "date": "2027-01-19"})
    assert next_at(box) == "01-15 19:00"


def test_a_new_reminder_of_a_day_already_done_waits_for_the_next(box):
    rent_told_and_done(box)
    at(box, 2027, 1, 15, 15, 0)
    call(box, "plan", {"id": "i1", "remind": [{"days_before": 6}, {"days_before": 4}]})
    found = rows(box[0].conn, "SELECT next_due FROM reminder WHERE state = 'active' ORDER BY next_due")
    assert [datetime.fromtimestamp(due, ZONE).strftime("%m-%d") for (due,) in found] == ["02-12", "02-14"]


@pytest.mark.parametrize(
    ("item_time", "then"), [("09:00", "02-12 09:00"), ("20:00", "01-15 19:00"), (None, "01-15 19:00")]
)
def test_a_day_whose_own_time_has_passed_does_not_come_soon(box, item_time, then):
    """Today's, at 15:00: over when it was at 09:00; still ahead at 20:00, and all day with no time of its own."""
    owner(box)
    at(box, 2027, 1, 15, 15, 0)
    given = {} if item_time is None else {"time": item_time}
    call(box, "plan", {"text": "class", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15},
                       "remind": [{"days_before": 3, "part": "morning"}]} | given)  # fmt: skip
    assert next_at(box) == then


def test_a_drop_undone_inside_the_lead_comes_for_that_day(box):
    owner(box)
    call(box, "plan", RENT | {"date": "2027-01-28", "repeat": {"kind": "monthly", "day": 28}})
    assert next_at(box) == "01-23 09:00"
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 24, 10, 0)  # the reminder's own moment passed while it was dropped
    call(box, "drop", {"id": "i1", "undo": True})
    assert next_at(box) == "01-24 13:00"


def test_a_drop_undone_after_its_first_moment_comes_for_that_day(box):
    owner(box)
    call(box, "plan", RENT)
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 15, 15, 0)  # its first moment, 13:00, passed while it was dropped
    call(box, "drop", {"id": "i1", "undo": True})
    assert next_at(box) == "01-15 19:00"


def test_a_drop_undone_after_that_day_was_told_does_not_come_twice(box):
    owner(box)
    call(box, "plan", RENT)
    at(box, 2027, 1, 15, 13, 0, 1)
    box[0].reminders.fire_due()
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 16, 10, 0)
    call(box, "drop", {"id": "i1", "undo": True})
    assert next_at(box) == "02-13 09:00"


def test_a_button_pressed_later_still_reminds_of_the_day_in_the_lead(box):
    """The first moment was worked out when the question was asked; the press comes after it."""
    owner(box)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by the 18th.")
    call(box, "get", {"id": "ev-letter"})
    asked = [{"days_before": 5, "part": "morning", "for": "member"}]
    answer = call(box, "plan", RENT | {"remind": asked})
    assert answer["reminders"][0]["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)
    at(box, 2027, 1, 15, 15, 0)  # past 13:00, the moment it was asked with
    assert box[0].reminders.pressed(box[0].conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert next_at(box) == "01-15 19:00"


def test_the_last_seconds_before_quiet_hours_are_not_in_them(box):
    owner(box)
    at(box, 2027, 1, 15, 22, 59, 55)
    call(box, "plan", {"text": "pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}, "remind": [{}]})
    [(due,)] = rows(box[0].conn, "SELECT next_due FROM reminder")
    assert datetime.fromtimestamp(due, ZONE).strftime("%H:%M:%S") == "22:59:59"


def test_a_night_yes_with_no_time_asks_the_model_for_it(box):
    """#209: the date alone set it at 09:00, not at the night time the person said yes to."""
    turn(box, OWNER, "run-1", "check the oven at 23:30", 10)
    remind(box, OVEN | {"time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    with pytest.raises(ToolRefused, match="night: true needs"):
        remind(box, OVEN | {"date": "2027-01-16", "night": True}, run_id="run-2")


def sent_for(box):
    """What went out: when, and the day it stood for."""
    found = rows(box[0].conn, "SELECT due_at, item_occurrence FROM reminder_firing WHERE state = 'sent' ORDER BY id")
    return [(datetime.fromtimestamp(due, ZONE).strftime("%m-%d %H:%M"), day) for due, day in found]


def fired_at(box, *moment):
    at(box, *moment)
    box[0].reminders.fire_due()
    return sent_for(box)


def test_a_drop_undone_after_the_last_day_brings_no_reminder_back(box):
    """The review's 2: it came for a day past the item's end."""
    owner(box)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "until": "2027-01-27",
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{"days_before": 3}]})  # fmt: skip
    at(box, 2027, 1, 21, 10, 0)
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 30, 10, 0)
    answer = call(box, "drop", {"id": "i1", "undo": True})
    assert not answer.get("next")
    assert not [day for _, day in fired_at(box, 2027, 2, 5, 9, 0, 1) if day > "2027-01-27"]


def test_two_reminders_that_come_soon_for_one_day_are_one_message(box):
    """The review's 3: on a drop undone, and on setting them."""
    owner(box)
    at(box, 2027, 1, 11, 10, 0)
    call(box, "plan", RENT | {"remind": [{"days_before": 5}, {"days_before": 2}]})
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 17, 10, 0)
    call(box, "drop", {"id": "i1", "undo": True})
    assert fired_at(box, 2027, 1, 17, 13, 0, 1) == [("01-17 13:00", "2027-01-18")]
    turn(box, OWNER, "run-2", "drop the rent again", 11)
    call(box, "drop", {"id": "i1"}, run_id="run-2")  # told by one of them: neither comes for that day again
    at(box, 2027, 1, 17, 14, 0)
    call(box, "drop", {"id": "i1", "undo": True}, run_id="run-2")
    assert next_at(box, first=True) == "02-13 09:00"


def test_a_day_told_by_an_earlier_reminder_still_gets_the_later_one(box):
    owner(box)
    at(box, 2027, 1, 11, 10, 0)
    call(box, "plan", RENT | {"remind": [{"days_before": 5}, {"days_before": 2}]})
    assert len(fired_at(box, 2027, 1, 13, 9, 0, 1)) == 1
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 17, 10, 0)
    call(box, "drop", {"id": "i1", "undo": True})
    assert fired_at(box, 2027, 1, 17, 13, 0, 1)[1:] == [("01-17 13:00", "2027-01-18")]


def test_two_that_come_soon_and_again_differently_both_come(box):
    """One hourly three times never swallows the one that comes every day until paid."""
    owner(box)
    until_paid = {"days_before": 4, "comes_again": {"every": "day", "until_done": True}}
    call(box, "plan", RENT | {"remind": [{"days_before": 5}, until_paid]})
    assert len(fired_at(box, 2027, 1, 15, 13, 0, 1)) == 2


@pytest.mark.parametrize("wanted", [[{"days_before": 5, "part": "morning"}, {"part": "day"}],
                                    [{"part": "day"}, {"days_before": 5, "part": "morning"}]])  # fmt: skip
def test_one_that_comes_soon_and_one_due_then_are_one_message(box, wanted):
    """The re-review's C: whichever of them is sent first."""
    owner(box)
    at(box, 2027, 1, 18, 10, 0)
    call(box, "plan", RENT | {"remind": wanted})
    assert fired_at(box, 2027, 1, 18, 13, 0, 1) == [("01-18 13:00", "2027-01-18")]


@pytest.mark.parametrize("wanted", [[{"days_before": 5}, {"days_before": 4, "for": "both"}],
                                    [{"days_before": 5, "for": "both"}, {"days_before": 4}]])  # fmt: skip
def test_one_for_both_covers_one_persons(box, wanted):
    owner(box)
    call(box, "plan", RENT | {"remind": wanted})
    assert len(fired_at(box, 2027, 1, 15, 13, 0, 1)) == 1


def test_one_that_is_covered_ends_its_older_repeats_too(box):
    """The third look's 1: last month's came every day beside this month's."""
    owner(box)
    paid = {"every": "day", "until_done": True}
    mine = {"part": "day", "comes_again": paid}
    call(box, "plan", RENT | {"remind": [mine]})
    assert len(fired_at(box, 2027, 1, 18, 13, 0, 1)) == 1
    at(box, 2027, 2, 18, 10, 0)
    both = {"days_before": 5, "part": "morning", "for": "both", "comes_again": paid}
    call(box, "plan", {"id": "i1", "remind": [mine, both]})
    assert fired_at(box, 2027, 2, 18, 13, 0, 1)[1:] == [("02-18 13:00", "2027-02-18")]
    at(box, 2027, 2, 19, 13, 0, 2)
    assert box[0].reminders.repeat_due() == 1


def test_two_at_one_time_for_different_days_both_come(box):
    """At 08:00 on the 16th: the 15th's, which the night held back, and the 17th's own."""
    owner(box)
    at(box, 2027, 1, 15, 23, 30)
    wanted = [{"days_before": 1, "part": "morning"}, {"days_before": 1, "time": "08:00"}]
    call(box, "plan", {"text": "bins", "date": "2027-01-15", "repeat": {"kind": "days", "every": 2}, "remind": wanted})
    assert sorted(day for _, day in fired_at(box, 2027, 1, 16, 8, 0, 1)) == ["2027-01-15", "2027-01-17"]


@pytest.mark.parametrize("other", ["again_every = 'day'", "again_times = NULL", "until_done = 0"])
def test_two_that_come_again_in_any_other_way_both_come(box, other):
    owner(box)
    call(box, "plan", RENT | {"remind": [{"days_before": 5}, {"days_before": 4}]})
    box[0].conn.execute(f"UPDATE reminder SET {other} WHERE days_before = 4")
    assert len(fired_at(box, 2027, 1, 15, 13, 0, 1)) == 2


def test_a_course_brought_back_after_its_end_comes_again_once_its_end_moves(box):
    """The re-review's B: it was left cancelled, and a later end brought nothing back."""
    owner(box)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "until": "2027-01-27",
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{}]})  # fmt: skip
    for day in (18, 25):
        fired_at(box, 2027, 1, day, 9, 0, 1)
        call(box, "done", {"id": "i1"})
    at(box, 2027, 1, 28, 10, 0)
    call(box, "drop", {"id": "i1"})
    assert call(box, "drop", {"id": "i1", "undo": True})["passed"]
    assert fired_at(box, 2027, 2, 1, 9, 0, 1)[2:] == []
    answer = call(box, "plan", {"id": "i1", "until": "2027-03-01"})
    assert answer["reminders"][0]["status"] == "rearmed"
    assert next_at(box) == "02-08 09:00"


def test_an_ended_course_named_anew_says_it_has_ended(box):
    """The third look's 6: it said "changed", and nothing was to come."""
    owner(box)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "until": "2027-01-20",
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{}]})  # fmt: skip
    fired_at(box, 2027, 1, 18, 9, 0, 1)
    call(box, "done", {"id": "i1"})
    at(box, 2027, 1, 28, 10, 0)
    assert call(box, "plan", {"id": "i1", "remind": [{}]})["reminders"] == [{"status": "ended", "reminder": 1}]
    answer = call(box, "plan", {"id": "i1", "remind": [{}], "until": "2027-03-01"})
    assert [entry["status"] for entry in answer["reminders"]] == ["rearmed"]


def ended_pills(box, **extra):
    owner(box)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "until": "2027-01-20",
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{}]} | extra)  # fmt: skip
    fired_at(box, 2027, 1, 18, 9, 0, 1)


def test_the_last_one_that_still_comes_again_has_not_ended(box):
    """The last look's: "ended" was said, and it came again within the hour."""
    ended_pills(box)
    at(box, 2027, 1, 18, 9, 10)
    assert call(box, "plan", {"id": "i1", "remind": [{}]})["reminders"] == []
    call(box, "done", {"id": "i1"})
    assert [entry["status"] for entry in call(box, "plan", {"id": "i1", "remind": [{}]})["reminders"]] == ["ended"]


def test_beside_an_ended_one_what_is_still_to_come_is_named(box):
    """The last look's: "ended" alone reads as if no reminder were left."""
    owner(box)
    both = [{"days_before": 1}, {}]
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "todo": False, "remind": both})
    fired_at(box, 2027, 1, 17, 9, 0, 1)
    at(box, 2027, 1, 18, 8, 30)
    ended, kept = call(box, "plan", {"id": "i1", "remind": both})["reminders"]
    assert ended == {"status": "ended", "reminder": 1}
    assert (kept["status"], kept["reminder"], kept["when"]["time"], kept["for"]) == ("kept", 2, "09:00", ["Owner"])
    assert call(box, "plan", {"id": "i1", "text": "the visit"})["reminders"] == []


def test_one_past_a_nearer_end_has_ended_too(box):
    """The review of `kept`: it named a Monday after the new last day."""
    owner(box)
    both = [{"days_before": 3}, {}]
    call(box, "plan", {"text": "class", "date": "2027-01-18", "until": "2027-01-27", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": both})  # fmt: skip
    for day in (18, 22):
        fired_at(box, 2027, 1, day, 9, 0, 1)
    at(box, 2027, 1, 22, 10, 0)
    answer = call(box, "plan", {"id": "i1", "until": "2027-01-23", "remind": both})
    assert [entry["status"] for entry in answer["reminders"]] == ["ended", "ended"]


def test_of_a_thing_already_done_only_what_is_still_ahead_is_kept(box):
    owner(box)
    both = [{"days_before": 1}, {}]
    call(box, "plan", {"text": "pay", "date": "2027-01-18", "remind": both})
    fired_at(box, 2027, 1, 17, 9, 0, 1)
    call(box, "done", {"id": "i1"})
    at(box, 2027, 1, 18, 8, 30)
    answer = call(box, "plan", {"id": "i1", "remind": both})
    # named again, the one with a time ahead of it is wanted: it comes, and the answer says so (#828)
    assert [entry["status"] for entry in answer["reminders"]] == ["ended", "kept"]
    fired_at(box, 2027, 1, 18, 9, 0, 1)


def bins_with_one_day_left(box):
    """The early reminder came its last time on the 22nd; the day itself, the 25th, is left."""
    owner(box)
    both = [{"days_before": 3}, {}]
    call(box, "plan", {"text": "bins", "date": "2027-01-18", "until": "2027-01-27",
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": both})  # fmt: skip
    for day in (18, 22):
        fired_at(box, 2027, 1, day, 9, 0, 1)
        call(box, "done", {"id": "i1", "date": "2027-01-18"} if day == 18 else {"id": "i1"})
    at(box, 2027, 1, 23, 10, 0)
    return both


def test_a_repeat_whose_last_day_is_done_early_has_ended(box):
    both = bins_with_one_day_left(box)
    answer = call(box, "plan", {"id": "i1", "remind": both})
    assert [entry["status"] for entry in answer["reminders"]] == ["ended", "ended"]


def test_one_changed_beside_an_ended_one_is_not_kept_too(box):
    both = bins_with_one_day_left(box)
    both[1] = {"comes_again": {"every": "day", "times": 2}}
    answer = call(box, "plan", {"id": "i1", "remind": both})
    assert sorted((entry["status"], entry["reminder"]) for entry in answer["reminders"]) == [
        ("changed", 2),
        ("ended", 1),
    ]


def held_by_the_night(box, thing, *last):
    """Klepa was off in the evening and back at 23:10: the evening's reminder waits for 08:00."""
    owner(box)
    both = [{"days_before": 1}, {"part": "evening"}]
    call(box, "plan", {"todo": False, "remind": both} | thing)
    for day in range(17, last[1]):
        fired_at(box, 2027, 1, day, 19, 0, 1)
    fired_at(box, 2027, *last, 23, 10)
    at(box, 2027, *last, 23, 20)
    return both


def test_the_last_one_held_by_the_night_is_kept_for_the_morning(box):
    """The last look's: a pill's reminder was said to have ended, and came at 08:00."""
    both = held_by_the_night(box, {"text": "pills", "date": "2027-01-18", "until": "2027-01-25",
                                   "repeat": {"kind": "weekly", "weekdays": ["mon"]}}, 1, 25)  # fmt: skip
    entries = {entry["reminder"]: entry for entry in call(box, "plan", {"id": "i1", "remind": both})["reminders"]}
    assert entries[1]["status"] == "ended"
    assert entries[2]["status"] == "kept"
    assert (entries[2]["when"]["date"], entries[2]["when"]["time"]) == ("2027-01-26", "08:00")
    before = len(sent_for(box))
    assert len(fired_at(box, 2027, 1, 26, 8, 0, 1)) == before + 1


def test_a_held_one_goes_by_its_own_day_not_the_mornings(box):
    """The 26th is done early; what waits for 08:00 is the 25th's."""
    held_by_the_night(box, {"text": "pills", "date": "2027-01-18", "repeat": {"kind": "daily"},
                            "remind": [{"part": "evening"}]}, 1, 25)  # fmt: skip
    call(box, "done", {"id": "i1", "date": "2027-01-26"})
    [row] = box[0].reminders.on_item(1, ("active",))
    assert f"{box[0].reminders.to_come(row):%d.%m %H:%M}" == "26.01 08:00"
    call(box, "done", {"id": "i1", "date": "2027-01-25"})
    assert f"{box[0].reminders.to_come(row):%d.%m %H:%M}" == "27.01 19:00"


def test_a_repeat_done_early_has_not_ended(box):
    owner(box)
    call(box, "plan", {"text": "bins", "date": "2027-01-18", "repeat": {"kind": "weekly", "weekdays": ["mon"]},
                       "remind": [{}]})  # fmt: skip
    call(box, "done", {"id": "i1", "date": "2027-01-18"})
    assert call(box, "plan", {"id": "i1", "remind": [{}]})["reminders"] == []


def test_a_soon_one_still_to_come_has_not_ended(box):
    """Its moment is after the day its rule would name: it stands for the day it was set for."""
    owner(box)
    at(box, 2027, 1, 16, 10, 0)
    wanted = [{"days_before": 3}]
    call(box, "plan", {"text": "class", "date": "2027-01-18", "until": "2027-01-18", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": wanted})  # fmt: skip
    assert next_at(box) == "01-16 13:00"
    assert call(box, "plan", {"id": "i1", "remind": wanted})["reminders"] == []


def test_a_soon_one_held_by_the_night_has_not_ended(box):
    """For the last day, at 19:00 the evening before; Klepa off until 23:10: it comes at 08:00."""
    owner(box)
    at(box, 2027, 1, 17, 17, 30)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "until": "2027-01-18", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]},
                       "remind": [{"days_before": 1, "part": "morning"}]})  # fmt: skip
    fired_at(box, 2027, 1, 17, 23, 10)
    [row] = box[0].reminders.on_item(1, ("active",))
    assert f"{box[0].reminders.to_come(row):%d.%m %H:%M}" == "18.01 08:00"
    assert len(fired_at(box, 2027, 1, 18, 8, 0, 1)) == 1


def test_an_ended_one_is_named_once(box):
    ended_pills(box)
    call(box, "done", {"id": "i1"})
    answer = call(box, "plan", {"id": "i1", "remind": [{"comes_again": {"every": "day", "times": 2}}]})
    assert len(answer["reminders"]) == 1


def test_a_one_time_reminder_that_came_is_set_again_when_named_anew(box):
    owner(box)
    call(box, "plan", {"text": "call", "date": "2027-01-18", "todo": False, "remind": [{}]})
    fired_at(box, 2027, 1, 18, 9, 0, 1)
    at(box, 2027, 1, 18, 10, 0)
    assert [entry["status"] for entry in call(box, "plan", {"id": "i1", "remind": [{}]})["reminders"]] == ["set"]
    assert next_at(box) == "01-18 13:00"


def test_two_that_come_soon_for_different_people_both_come(box):
    owner(box)
    call(box, "plan", RENT | {"remind": [{"days_before": 5}, {"days_before": 4, "for": "member"}]})
    assert len(fired_at(box, 2027, 1, 15, 13, 0, 1)) == 2


@pytest.mark.parametrize(
    ("now", "day", "own", "then"),
    [
        ((13, 5), 15, "14:00", "01-15 13:45"),  # not at 19:00, after the class
        ((13, 40), 15, "14:00", "02-12 09:00"),  # too near to be of use
        ((23, 30), 16, "06:00", "02-13 09:00"),  # the morning is after the flight
    ],
)
def test_soon_is_before_the_items_own_time(box, now, day, own, then):
    """The review's 4."""
    owner(box)
    at(box, 2027, 1, 15, *now)
    monthly = {"kind": "monthly", "day": day}
    call(box, "plan", {"text": "class", "date": f"2027-01-{day}", "time": own, "repeat": monthly,
                       "remind": [{"days_before": 3, "part": "morning"}]})  # fmt: skip
    assert next_at(box) == then


def test_soon_never_comes_at_night_even_for_an_exact_time(box):
    owner(box)
    at(box, 2027, 1, 15, 23, 30)
    call(box, "plan", RENT | {"remind": [{"days_before": 5, "time": "12:00"}]})
    assert next_at(box) == "01-16 08:00"


@pytest.mark.parametrize(("now", "then"), [((13, 5), "01-18 13:45"), ((15, 0), "02-13 09:00")])
def test_a_drop_undone_on_the_day_minds_the_items_own_time(box, now, then):
    owner(box)
    at(box, 2027, 1, 12, 10, 0)
    call(box, "plan", RENT | {"time": "14:00"})
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 18, *now)
    call(box, "drop", {"id": "i1", "undo": True})
    assert next_at(box) == then


def test_a_drop_undone_after_the_day_was_done_early_waits_for_the_next(box):
    owner(box)
    at(box, 2027, 1, 12, 10, 0)
    call(box, "plan", RENT)
    call(box, "done", {"id": "i1"})
    call(box, "drop", {"id": "i1"})
    at(box, 2027, 1, 15, 10, 0)
    call(box, "drop", {"id": "i1", "undo": True})
    assert next_at(box) == "02-13 09:00"


def test_a_button_pressed_after_the_items_own_time_waits_for_the_next(box):
    at(box, 2027, 1, 13, 8, 30)
    asked_for_the_member(box, RENT | {"time": "14:00", "remind": [{"days_before": 5, "part": "morning",
                                                                   "for": "member"}]})  # fmt: skip
    at(box, 2027, 1, 18, 15, 0)
    press(box)
    assert next_at(box) == "02-13 09:00"


def test_at_once_is_always_ahead(box):
    last = datetime(2027, 1, 15, 22, 59, 59, tzinfo=ZONE)
    assert first_time.at_once(last, (time(23), time(8)), ZONE) == last + timedelta(seconds=1)


def asked_for_the_member(box, plan):
    owner(box)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by the 18th.")
    call(box, "get", {"id": "ev-letter"})
    answer = call(box, "plan", plan)
    assert answer["reminders"][0]["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)


def press(box):
    assert box[0].reminders.pressed(box[0].conn.execute("SELECT * FROM button_action").fetchone(), "owner")


def test_a_button_pressed_after_midnight_keeps_the_day_it_was_asked_for(box):
    """The review's 5: keyed on February's day, a ✅ on it took February's reminder away."""
    at(box, 2027, 1, 18, 23, 30)
    asked_for_the_member(box, RENT | {"remind": [{"days_before": 5, "for": "member"}]})
    at(box, 2027, 1, 19, 0, 5)
    press(box)
    assert fired_at(box, 2027, 1, 19, 8, 0, 1) == [("01-19 08:00", "2027-01-18")]


def test_a_drop_undone_after_midnight_keeps_the_day_it_was_for(box):
    at(box, 2027, 1, 18, 23, 30)
    owner(box)
    call(box, "plan", RENT)
    at(box, 2027, 1, 19, 0, 5)
    call(box, "drop", {"id": "i1"})
    call(box, "drop", {"id": "i1", "undo": True})
    assert fired_at(box, 2027, 1, 19, 8, 0, 1) == [("01-19 08:00", "2027-01-18")]


@pytest.mark.parametrize(
    ("asked", "pressed", "day", "lead", "then"),
    [
        ((13, 8, 30), (13, 10, 0), 18, 5, "01-13 13:00"),
        ((15, 8, 30), (15, 10, 0), 15, 0, "01-15 13:00"),
        ((15, 8, 30), (15, 23, 30), 15, 0, "02-15 09:00"),  # nothing new at night for today (the owner's to say)
        ((13, 8, 30), (19, 10, 0), 18, 5, "02-13 09:00"),
    ],
)
def test_a_button_pressed_after_its_moment_still_reminds_of_that_day(box, asked, pressed, day, lead, then):
    """The review's 6: the whole month was lost."""
    at(box, 2027, 1, *asked)
    asked_for_the_member(box, {"text": "rent", "date": f"2027-01-{day}", "repeat": {"kind": "monthly", "day": day},
                               "remind": [{"days_before": lead, "part": "morning", "for": "member"}]})  # fmt: skip
    at(box, 2027, 1, *pressed)
    press(box)
    assert next_at(box) == then


@pytest.mark.parametrize(
    ("own", "asked", "then"),
    [("14:00", "13:00", "02-15 13:00"), ("13:00", "13:00", "01-15 19:00")],  # over by then; or its own time, late
)
def test_a_button_pressed_on_the_day_minds_what_is_over(box, own, asked, then):
    at(box, 2027, 1, 15, 12, 50)
    asked_for_the_member(box, {"text": "class", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15},
                               "time": own, "remind": [{"time": asked, "for": "member"}]})  # fmt: skip
    at(box, 2027, 1, 15, 14, 30)
    press(box)
    assert next_at(box) == then


def test_a_button_for_an_event_pressed_after_it_began_waits_for_the_next(box):
    """The re-review's E: a pill is still worth a reminder late, a class is not."""
    at(box, 2027, 1, 15, 12, 50)
    asked_for_the_member(box, {"text": "class", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15},
                               "todo": False, "time": "13:00", "remind": [{"for": "member"}]})  # fmt: skip
    at(box, 2027, 1, 15, 14, 30)
    press(box)
    assert next_at(box) == "02-15 13:00"


def test_a_button_pressed_just_before_the_night_comes_at_once(box):
    """The re-review's F: it was set for tomorrow morning, for today's thing."""
    at(box, 2027, 1, 15, 8, 30)
    asked_for_the_member(box, {"text": "rent", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15},
                               "remind": [{"part": "morning", "for": "member"}]})  # fmt: skip
    at(box, 2027, 1, 15, 22, 58, 45)
    press(box)
    assert next_at(box) == "01-15 22:58"


def test_a_button_of_a_daily_repeat_pressed_late_waits_for_tomorrow(box):
    at(box, 2027, 1, 15, 8, 30)
    asked_for_the_member(box, {"text": "pill", "date": "2027-01-15", "repeat": {"kind": "daily"},
                               "remind": [{"part": "morning", "for": "member"}]})  # fmt: skip
    at(box, 2027, 1, 15, 10, 0)
    press(box)
    assert next_at(box) == "01-16 09:00"


def test_a_button_pressed_days_later_stands_for_the_day_of_the_press(box):
    at(box, 2027, 1, 17, 10, 0)
    weekly = {"text": "bins", "date": "2027-01-18", "repeat": {"kind": "weekly", "weekdays": ["mon"]}}
    asked_for_the_member(box, weekly | {"remind": [{"days_before": 3, "part": "morning", "for": "member"}]})
    at(box, 2027, 1, 22, 10, 0)
    press(box)
    assert fired_at(box, 2027, 1, 22, 13, 0, 1) == [("01-22 13:00", "2027-01-25")]


def test_a_button_pressed_when_no_day_is_left_sets_nothing_and_says_so(box):
    asked_for_the_member(box, RENT | {"until": "2027-01-31", "remind": [{"days_before": 2, "for": "member"}]})
    at(box, 2027, 1, 19, 10, 0)
    press(box)
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder") == [(0,)]
    assert texts(box[0].conn, "reminder_not_set")


def test_a_day_moved_after_it_was_done_waits_with_new_reminders_too(box):
    """The review's 7."""
    rent_told_and_done(box)
    at(box, 2027, 1, 15, 15, 0)
    call(box, "plan", {"id": "i1", "date": "2027-01-19", "remind": [{"days_before": 6, "part": "morning"}]})
    assert next_at(box) == "02-13 09:00"


def test_a_night_yes_for_one_of_two_times_is_no_missing_time(box):
    """The review's 11: both were given."""
    turn(box, OWNER, "run-1", "check the oven at 23:30 and in the morning", 10)
    both = OVEN | {"remind": [{"time": "23:30"}, {"days_before": 0, "part": "morning"}], "date": "2027-01-16"}
    assert call(box, "plan", both)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    both["remind"] = [given | {"night": True} for given in both["remind"]]
    assert call(box, "plan", both, run_id="run-2")["status"] == "planned"
    assert times_of(box) == ["09:00", "23:30"]


# ---- #266, #204: the author hears of another's change ----------------------------------------------------------------
def member_changes(box, change):
    owner(box)
    call(box, "matter", {"title": "House"})
    call(box, "plan", {"text": "rent", "date": "2027-01-20", "time": "09:00", "matter": "m1",
                       "remind": [{}, {"days_before": 1}]})  # fmt: skip
    turn(box, MEMBER, "run-2", "change the rent", 11)
    assert call(box, "plan", {"id": "i1"} | change, run_id="run-2")["status"] == "changed"
    return texts(box[0].conn, "reminder_")


def test_the_author_hears_once_that_another_moved_their_reminders(box):
    said = member_changes(box, {"date": "2027-01-21"})
    assert said == [(OWNER, "Member changed your reminder: rent. Next: 20.01 09:00.")]


def test_the_author_hears_that_another_changed_how_it_comes_again(box):
    said = member_changes(box, {"remind": [{"for": "owner", "comes_again": {"every": "day"}},
                                           {"days_before": 1, "for": "owner"}]})  # fmt: skip
    assert said == [(OWNER, "Member changed your reminder: rent. Next: 19.01 09:00.")]


def test_reminders_named_anew_are_changed_not_cancelled(box):
    """The author still gets one, at another time: "cancelled" would be untrue."""
    said = member_changes(box, {"remind": [{"for": "both", "time": "12:00"}]})
    assert said == [(OWNER, "Member changed your reminder: rent. Next: 20.01 12:00.")]


def test_reminders_taken_off_are_one_line(box):
    assert member_changes(box, {"remind": []}) == [(OWNER, "Member cancelled your reminder: rent")]


def test_a_persons_own_change_tells_nobody(box):
    owner(box)
    remind(box, {"text": "rent", "date": "2027-01-20", "time": "09:00"})
    call(box, "plan", {"id": "i1", "date": "2027-01-21"})
    assert texts(box[0].conn, "reminder_") == []


def test_a_night_yes_beside_a_day_before_is_no_missing_time(box):
    turn(box, OWNER, "run-1", "check the oven at 23:30, and tell me a day before", 10)
    both = OVEN | {"remind": [{"time": "23:30"}, {"days_before": 1}], "date": "2027-01-18"}
    assert call(box, "plan", both)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    both["remind"] = [given | {"night": True} for given in both["remind"]]
    assert call(box, "plan", both, run_id="run-2")["status"] == "planned"


def test_the_night_question_of_one_there_already_is_about_its_own_moment(box):
    """#460: it was kept without the days before, so the yes matched nothing."""
    owner(box)
    call(box, "plan", RENT | {"date": "2027-01-28", "repeat": {"kind": "monthly", "day": 28}})
    late = RENT | {"date": "2027-01-28", "repeat": {"kind": "monthly", "day": 28},
                   "remind": [{"days_before": 5, "time": "23:30"}]}  # fmt: skip
    turn(box, OWNER, "run-2", "and the rent at 23:30, five days before", 11)
    assert call(box, "plan", late, run_id="run-2")["quiet_hours"]
    turn(box, OWNER, "run-3", "yes, both", 12)
    late["remind"][0]["night"] = True
    assert call(box, "plan", late | {"again": True}, run_id="run-3")["status"] == "planned"


def to_send(box, prefix="reminder_c"):
    """The lines that will go: to whom, what, and not before when."""
    found = (
        box[0]
        .conn.execute(
            "SELECT chat_id, payload, next_attempt_at FROM outbound WHERE idempotency_key LIKE ? AND state = 'PENDING' "
            "ORDER BY id",
            (f"{prefix}%",),
        )
        .fetchall()
    )
    return [(row["chat_id"], json.loads(row["payload"])["text"], row["next_attempt_at"]) for row in found]


def test_an_author_who_no_longer_sees_it_is_told_nothing_of_it(box):
    """The review's 1: its new text went to the one it was hidden from."""
    owner(box)
    call(box, "matter", {"title": "House"})
    call(box, "plan", {"text": "rent", "date": "2027-01-20", "matter": "m1", "remind": [{"for": "member"}]})
    turn(box, MEMBER, "run-2", "make it mine", 11)
    call(box, "matter", {"title": "Mine", "private": True}, run_id="run-2")
    call(box, "plan", {"id": "i1", "matter": "m2"}, run_id="run-2")
    call(box, "plan", {"id": "i1", "text": "a gift", "date": "2027-01-22"}, run_id="run-2")
    call(box, "plan", {"id": "i1", "remind": []}, run_id="run-2")
    call(box, "drop", {"id": "i1"}, run_id="run-2")
    assert to_send(box) == []


@pytest.mark.parametrize("then", ["moved", "dropped"])
def test_an_author_hears_nothing_of_a_thing_hidden_by_the_change_or_before_it(box, then):
    owner(box)
    call(box, "matter", {"title": "House"})
    call(box, "plan", {"text": "rent", "date": "2027-01-20", "matter": "m1", "remind": [{"for": "member"}]})
    turn(box, MEMBER, "run-2", "make it mine", 11)
    call(box, "matter", {"title": "Mine", "private": True}, run_id="run-2")
    hidden = {"id": "i1", "matter": "m2", "text": "a gift"}
    if then == "moved":
        call(box, "plan", hidden | {"date": "2027-01-22"}, run_id="run-2")
    else:
        call(box, "plan", hidden, run_id="run-2")
        call(box, "drop", {"id": "i1"}, run_id="run-2")
    assert to_send(box) == []


def test_a_reminder_taken_off_with_its_thing_hidden_is_named_as_it_was(box):
    owner(box)
    call(box, "matter", {"title": "House"})
    call(box, "plan", {"text": "rent", "date": "2027-01-20", "matter": "m1", "remind": [{}]})
    turn(box, MEMBER, "run-2", "make it mine", 11)
    call(box, "matter", {"title": "Mine", "private": True}, run_id="run-2")
    call(box, "plan", {"id": "i1", "matter": "m2", "text": "a gift", "remind": [{}]}, run_id="run-2")
    assert [line[:2] for line in to_send(box)] == [(OWNER, "Member cancelled your reminder: rent")]


def test_a_change_that_changes_nothing_is_not_told(box):
    """The review's 10."""
    assert member_changes(box, {"time": "09:00"}) == []


@pytest.mark.parametrize("change", [{"todo": False}, {"remind": [{"comes_again": {"until_done": True, "every": "day"},
                                                                  "for": "owner"}]}])  # fmt: skip
def test_a_change_to_one_that_came_already_is_told_without_a_next(box, change):
    """The review's 8: #204's own case, "it comes no more" and "every day until done"."""
    owner(box)
    call(box, "matter", {"title": "House"})
    remind(box, {"text": "rent", "date": "2027-01-15", "time": "10:00", "matter": "m1"})
    at(box, 2027, 1, 15, 10, 0, 1)
    assert box[0].reminders.fire_due() == 1
    turn(box, MEMBER, "run-2", "change the rent", 11)
    call(box, "plan", {"id": "i1"} | change, run_id="run-2")
    assert [line[1] for line in to_send(box)] == ["Member changed your reminder: rent."]


def test_each_change_is_told_at_once_and_is_true_then(box):
    """A line that waited said by then what a later change had undone (the re-reviews)."""
    member_changes(box, {"date": "2027-01-21"})
    call(box, "plan", {"id": "i1", "time": "12:00"}, run_id="run-2")
    call(box, "drop", {"id": "i1"}, run_id="run-2")
    assert to_send(box) == [
        (OWNER, "Member changed your reminder: rent. Next: 20.01 09:00.", None),
        (OWNER, "Member changed your reminder: rent. Next: 20.01 12:00.", None),
        (OWNER, "Member cancelled your reminder: rent", None),
    ]


@pytest.mark.parametrize("then", ["dropped", "hidden"])
def test_a_reminder_taken_off_is_told_whatever_comes_of_its_item(box, then):
    member_changes(box, {"remind": [{}]})
    if then == "dropped":
        call(box, "drop", {"id": "i1"}, run_id="run-2")
    else:
        call(box, "matter", {"title": "Mine", "private": True}, run_id="run-2")
        call(box, "plan", {"id": "i1", "matter": "m2"}, run_id="run-2")
    assert [line[1] for line in to_send(box)] == ["Member cancelled your reminder: rent"]


def test_a_drop_is_told_to_the_other_author_whoever_was_first(box):
    """The first reminder is the member's own: the owner's was not told of."""
    owner(box)
    call(box, "matter", {"title": "House"})
    call(box, "plan", {"text": "rent", "date": "2027-01-20", "matter": "m1", "remind": []})
    turn(box, MEMBER, "run-2", "remind me", 11)
    call(box, "plan", {"id": "i1", "remind": [{"for": "me"}]}, run_id="run-2")
    turn(box, OWNER, "run-3", "and me", 12)
    call(box, "plan", {"id": "i1", "remind": [{"for": "member"}, {"days_before": 1, "for": "me"}]}, run_id="run-3")
    assert [row[0] for row in box[0].conn.execute("SELECT created_by FROM reminder ORDER BY id")] == ["member", "owner"]
    turn(box, MEMBER, "run-4", "drop it", 13)
    call(box, "drop", {"id": "i1"}, run_id="run-4")
    assert [line[:2] for line in to_send(box)] == [(OWNER, "Member cancelled your reminder: rent")]
    call(box, "drop", {"id": "i1", "undo": True}, run_id="run-4")
    assert [line[1] for line in to_send(box, "reminder_restored")] == ["Member brought back your reminder: rent"]

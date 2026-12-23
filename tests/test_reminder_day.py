"""#725: a reminder often comes before the thing itself, so its message says when the thing is, not when it comes."""

import json
from datetime import date, datetime, time

import pytest

from klepa_core.host.instruction import reminder_instruction
from klepa_core.recurrence import Rule
from test_plan_tools import ZONE, at, call, owner
from test_plan_tools import box as box
from test_plan_tools import mem as mem

EVENING_BEFORE = [{"days_before": 1, "part": "evening"}]


def fire(box, *moment, words=True):
    """The messages of what fires then: what the turn is told of each, and Core's own line."""
    reminders = box[0].reminders
    reminders.words = words
    at(box, *moment)
    reminders.fire_due()
    reminders.repeat_due()
    rows = box[0].conn.execute("SELECT id, fallback FROM reminder_words ORDER BY id").fetchall()
    return [(reminders.words_text(int(row["id"])), str(row["fallback"])) for row in rows]


def told(text):
    """The line of a turn's message that says when the thing is, if any."""
    lines = [line for line in text.splitlines() if line.startswith("When it is: ")]
    assert len(lines) <= 1
    return lines[0].removeprefix("When it is: ") if lines else None


def test_the_evening_before_says_tomorrow(box):
    """The owner's case: a thing early on the 18th, told on the evening of the 17th, was said to be today."""
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "time": "07:30", "remind": EVENING_BEFORE})
    [(text, core)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert told(text) == "tomorrow, Monday 18 January, at 07:30"
    assert "Now: Sunday 17 January, 19:00" in text
    assert core == "Reminder: visit\nWhen: 18.01 07:30"


def test_a_time_soon_after_midnight_names_its_night(box):
    owner(box)
    call(box, "plan", {"text": "flight", "date": "2027-01-18", "time": "03:00", "remind": EVENING_BEFORE})
    [(text, core)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert told(text) == "tomorrow, Monday 18 January, at 03:00, in the night after Sunday 17 January"
    assert core == "Reminder: flight\nWhen: 18.01 03:00"


@pytest.mark.parametrize(("moment", "when"), [
    ((2027, 1, 18, 8, 10), "today, Monday 18 January, at 09:00"),
    ((2027, 1, 18, 11, 0), "today, Monday 18 January, at 09:00 (already past)"),
])  # fmt: skip
def test_one_that_comes_late_goes_by_the_day_it_comes(box, moment, when):
    """Klepa was off on the evening of the 17th."""
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "time": "09:00", "remind": EVENING_BEFORE})
    [(text, core)] = fire(box, *moment)
    assert told(text) == when
    assert core.splitlines()[:2] == ["Reminder: visit", "When: 18.01 09:00"]


def test_one_held_until_the_next_morning_says_yesterday(box):
    """Klepa was off on the evening of the day itself."""
    owner(box)
    call(box, "plan", {"text": "pay", "date": "2027-01-18", "remind": [{"part": "evening"}]})
    [(text, core)] = fire(box, 2027, 1, 19, 8, 0, 1)
    assert told(text) == "yesterday, Monday 18 January"
    assert core.splitlines()[:2] == ["Reminder: pay", "When: 18.01"]


def test_the_words_go_by_the_moment_the_turn_reads_them(box):
    """Fired in the evening, read after midnight."""
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "time": "09:00", "todo": False,
                       "remind": [{"days_before": 1, "time": "21:00"}]})  # fmt: skip
    fire(box, 2027, 1, 17, 21, 0, 1)
    at(box, 2027, 1, 18, 0, 1)
    assert told(box[0].reminders.words_text(1)) == "today, Monday 18 January, at 09:00"


def test_one_that_comes_again_the_next_day_says_it_was_yesterday(box):
    owner(box)
    call(box, "plan", {"text": "pay", "date": "2027-01-18",
                       "remind": [{"comes_again": {"every": "day", "until_done": True}}]})  # fmt: skip
    [(first, core)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert told(first) == "today, Monday 18 January"
    assert core == "Reminder: pay"  # on its day, and it has no time of its own: nothing to add
    _, (second, core) = fire(box, 2027, 1, 19, 9, 0, 1)
    assert told(second) == "yesterday, Monday 18 January"
    assert core == "Reminder: pay\nWhen: 18.01"
    assert told(fire(box, 2027, 1, 21, 9, 0, 1)[-1][0]) == "3 days ago, Monday 18 January"


def test_several_days_ahead_are_counted(box):
    owner(box)
    call(box, "plan", {"text": "pay", "date": "2027-01-20", "remind": [{"days_before": 3}]})
    [(text, core)] = fire(box, 2027, 1, 17, 9, 0, 1)
    assert told(text) == "in 3 days, Wednesday 20 January"
    assert core == "Reminder: pay\nWhen: 20.01"


def test_a_repeat_names_the_day_it_is_for(box):
    owner(box)
    call(box, "plan", {"text": "class", "date": "2027-01-18", "time": "14:00", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": EVENING_BEFORE})  # fmt: skip
    fire(box, 2027, 1, 17, 19, 0, 1)
    text, _ = fire(box, 2027, 1, 24, 19, 0, 1)[-1]
    assert told(text) == "tomorrow, Monday 25 January, at 14:00"


def test_at_its_own_time_cores_line_stays_short(box):
    owner(box)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "time": "09:00", "remind": [{}]})
    [(text, core)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert told(text) == "today, Monday 18 January, at 09:00 (now)"
    assert core == "Reminder: pills"


def test_one_that_comes_a_little_before_its_own_time_names_it(box):
    """Set twenty minutes before a class: it comes soon, and the class is not now."""
    owner(box)
    at(box, 2027, 1, 18, 13, 40)
    call(box, "plan", {"text": "class", "date": "2027-01-18", "time": "14:00", "todo": False, "remind": [{}]})
    box[0].conn.execute("UPDATE reminder SET next_due = next_due - 900, first_at = next_due - 900")
    [(text, core)] = fire(box, 2027, 1, 18, 13, 45, 1)
    assert told(text) == "today, Monday 18 January, at 14:00"
    assert core == "Reminder: class\nWhen: 18.01 14:00"


def test_a_part_of_its_day_names_the_time_still_ahead(box):
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "time": "15:00", "remind": [{"part": "morning"}]})
    [(text, core)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert told(text) == "today, Monday 18 January, at 15:00"
    assert core == "Reminder: visit\nWhen: 18.01 15:00"


def test_a_span_names_both_ends(box):
    owner(box)
    call(box, "plan", {"text": "guests", "date": "2027-01-18", "until": "2027-01-21", "todo": False,
                       "remind": EVENING_BEFORE})  # fmt: skip
    [(text, core)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert told(text) == "from tomorrow, Monday 18 January, to Thursday 21 January"
    assert core == "Reminder: guests\nWhen: 18.01 - 21.01"


def test_a_span_names_its_end_on_its_first_day_too(box):
    owner(box)
    call(box, "plan", {"text": "guests", "date": "2027-01-18", "until": "2027-01-21", "todo": False,
                       "remind": [{}]})  # fmt: skip
    [(text, core)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert told(text) == "from today, Monday 18 January, to Thursday 21 January"
    assert core == "Reminder: guests\nWhen: 18.01 - 21.01"


def test_the_last_day_of_a_repeat_makes_no_span(box):
    owner(box)
    call(box, "plan", {"text": "pills", "date": "2027-01-18", "until": "2027-01-27",
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": EVENING_BEFORE})  # fmt: skip
    [(text, _)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert told(text) == "tomorrow, Monday 18 January"


def test_a_bill_names_the_due_day_its_document_gave(box):
    owner(box)
    call(box, "plan", {"text": "internet", "date": "2027-01-18", "kind": "due",
                       "repeat": {"kind": "monthly", "day": 18}, "remind": EVENING_BEFORE})  # fmt: skip
    conn = box[0].conn
    conn.execute("DELETE FROM due_period")
    conn.execute("INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
                 "VALUES (1, '2027-01-18', '2027-01-20', 'open', 'filing', 0, 0)")  # fmt: skip
    [(text, _)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert told(text) == "in 3 days, Wednesday 20 January"
    conn.execute("UPDATE due_period SET state = 'dropped'")  # one no longer kept says nothing
    row = conn.execute("SELECT * FROM reminder").fetchone()
    assert box[0].reminders._thing(row, 1) == {"day": "2027-01-18", "last": None, "time": None}


def test_a_thing_without_a_day_names_none(box):
    owner(box)
    call(box, "plan", {"text": "call", "date": "2027-01-18", "remind": [{}]})
    box[0].conn.execute("UPDATE item SET on_date = NULL")
    [(text, core)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert told(text) is None
    assert core == "Reminder: call"


def test_a_message_queued_before_the_update_still_has_its_text(box):
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "remind": EVENING_BEFORE})
    fire(box, 2027, 1, 17, 19, 0, 1)
    conn = box[0].conn
    facts = json.loads(conn.execute("SELECT facts FROM reminder_words").fetchone()[0])
    conn.execute("UPDATE reminder_words SET facts = ?", (json.dumps(facts | {"thing": None}),))
    assert told(box[0].reminders.words_text(1)) is None
    facts.pop("thing")
    conn.execute("UPDATE reminder_words SET facts = ?", (json.dumps(facts),))
    assert "Reminder: visit" in box[0].reminders.words_text(1)


def test_cores_own_line_says_the_day_without_words_too(box):
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "time": "07:30", "remind": EVENING_BEFORE})
    fire(box, 2027, 1, 17, 19, 0, 1, words=False)
    [row] = box[0].conn.execute("SELECT payload FROM outbound WHERE idempotency_key LIKE 'reminder:%'").fetchall()
    assert json.loads(row[0])["text"] == "Reminder: visit\nWhen: 18.01 07:30"


def test_the_turn_is_told_to_go_by_the_things_own_day():
    text = " ".join(reminder_instruction("en").split())
    assert "When it is" in text
    assert "never call it today unless that line does" in text
    assert '("call tomorrow") is from the day it was written: go by that line' in text
    assert '("tomorrow is bin day") counts from the day in that line' in text
    assert '"First due" says which day the reminder is from' in text


# the review: what a message must not say
def test_a_deadline_a_document_moved_nearer_is_named_as_it_is_now(box):
    """Its reminder could not move with it and keeps its old day and lead."""
    owner(box)
    call(box, "plan", {"text": "pay", "date": "2027-01-20", "remind": [{"days_before": 3}]})
    box[0].conn.execute("UPDATE item SET on_date = '2027-01-18'")
    [(text, core)] = fire(box, 2027, 1, 17, 9, 0, 1)
    assert told(text) == "tomorrow, Monday 18 January"
    assert core == "Reminder: pay\nWhen: 18.01"


def test_a_deadline_a_document_moved_after_the_first_message_is_named_anew(box):
    owner(box)
    daily = {"every": "day", "until_done": True}
    call(box, "plan", {"text": "pay", "date": "2027-01-18", "remind": [EVENING_BEFORE[0] | {"comes_again": daily}]})
    fire(box, 2027, 1, 17, 19, 0, 1)
    box[0].conn.execute("UPDATE item SET on_date = '2027-01-25'")
    assert told(fire(box, 2027, 1, 18, 19, 0, 1)[-1][0]) == "in 7 days, Monday 25 January"


def test_the_evening_before_asked_for_at_night_names_the_right_day(box):
    """Set at 23:40 for "now", after midnight: the thing is today by then."""
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "time": "09:00", "todo": False,
                       "remind": EVENING_BEFORE})  # fmt: skip
    due = box[0].conn.execute("SELECT next_due FROM reminder").fetchone()[0] + 5.25 * 3600
    box[0].conn.execute("UPDATE reminder SET start_date = '2027-01-18', at_time = '00:15', next_due = ?, exact = 1, "
                        "night_ok = 1", (due,))  # fmt: skip
    [(text, core)] = fire(box, 2027, 1, 18, 0, 15, 1)
    assert told(text) == "today, Monday 18 January, at 09:00"
    assert core.splitlines()[1] == "When: 18.01 09:00"


def moved_in(box, text, *, rule=None):
    """As `move/apply.py` makes it: the old instruction as its text, its day the reminder's own, daily until done."""
    owner(box)
    box[0].reminders.create(creator="owner", recipients=["owner"], text=text, rule=rule or Rule("once"),
                            start=date(2027, 1, 17), at=time(19), exact=True, night_ok=True, private=False,
                            run_id=None, again_every="day", again_times=None, source="import")  # fmt: skip


def first_due(text):
    return [line.removeprefix("First due: ") for line in text.splitlines() if line.startswith("First due: ")]


def test_a_reminder_moved_from_the_old_klepa_names_no_day(box):
    """Its text is the old instruction and its day is the reminder's own: a day word in it counts from there."""
    moved_in(box, "tomorrow is bin day")
    [(text, core)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert (told(text), first_due(text)) == (None, ["today, Sunday 17 January"])
    assert core == "Reminder: tomorrow is bin day"
    again = fire(box, 2027, 1, 18, 19, 0, 1)[-1][0]
    assert (told(again), first_due(again)) == (None, ["yesterday, Sunday 17 January"])


def test_one_moved_from_the_old_klepa_that_comes_late_says_from_when(box):
    moved_in(box, "flight tomorrow at 13:00")
    [(text, _)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert first_due(text) == ["yesterday, Sunday 17 January"]


def test_one_moved_from_the_old_klepa_given_a_day_names_it(box):
    """The person said when it is since then."""
    moved_in(box, "flight")
    call(box, "plan", {"id": "i1", "date": "2027-01-20", "time": "10:30", "remind": EVENING_BEFORE})
    [(text, core)] = fire(box, 2027, 1, 19, 19, 0, 1)
    assert (told(text), first_due(text)) == ("tomorrow, Wednesday 20 January, at 10:30", [])
    assert core == "Reminder: flight\nWhen: 20.01 10:30"


def test_a_bill_a_document_moved_far_names_its_new_day(box):
    """By more than half a month: it is this month's bill all the same."""
    owner(box)
    call(box, "plan", {"text": "internet", "date": "2027-01-18", "kind": "due",
                       "repeat": {"kind": "monthly", "day": 18}, "remind": EVENING_BEFORE})  # fmt: skip
    conn = box[0].conn
    conn.execute("DELETE FROM due_period")
    conn.execute("INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
                 "VALUES (1, '2027-01-18', '2027-02-05', 'open', 'filing', 0, 0)")  # fmt: skip
    [(text, core)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert told(text) == "in 19 days, Friday 5 February"
    assert core == "Reminder: internet\nWhen: 05.02"


def test_a_bills_extra_period_does_not_name_another_months_day(box):
    """A second bill of January takes the free row of March: March's reminder is not about January."""
    owner(box)
    call(box, "plan", {"text": "internet", "date": "2027-01-18", "kind": "due",
                       "repeat": {"kind": "monthly", "day": 18}, "remind": EVENING_BEFORE})  # fmt: skip
    conn = box[0].conn
    conn.execute("DELETE FROM due_period")
    conn.execute("INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
                 "VALUES (1, '2027-03-18', '2027-01-25', 'open', 'filing', 0, 0)")  # fmt: skip
    march = [datetime(2027, 3, *moment, tzinfo=ZONE).timestamp() for moment in ((1, 0), (17, 19))]
    conn.execute("UPDATE reminder SET fired_until = ?, next_due = ?", march)
    text, core = fire(box, 2027, 3, 17, 19, 0, 1)[-1]
    assert told(text) == "tomorrow, Thursday 18 March"
    assert core == "Reminder: internet\nWhen: 18.03"


@pytest.mark.parametrize(("value", "when"), [
    ("2027-01-15", None),
    ("soon", None),
    ("2027-01-17", "today, Sunday 17 January"),
])  # fmt: skip
def test_a_workflows_reminder_names_only_the_date_of_its_record(box, value, when):
    """A deadline already past is reminded of on the next day, which is not the deadline: its text names the date."""
    owner(box)
    call(box, "plan", {"text": "bill.pdf: due", "date": "2027-01-17", "remind": [{}]})
    conn = box[0].conn
    # fmt: off
    conn.execute("INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, quote, "
                 "status, derived_under_external, created_by, created_at) "
                 "VALUES ('fact:x', 1, 'shared', 'due', 'date', ?, 'record', '', 'extracted', 0, 'core', 0)",
                 (value,))
    # fmt: on
    conn.execute("UPDATE item SET source = 'workflow', fact_key = 'fact:x', fact_version = 1")
    assert told(fire(box, 2027, 1, 17, 9, 0, 1)[0][0]) == when


def test_a_workflows_reminder_given_another_day_names_that(box):
    """The person moved it, with a lead of its own."""
    owner(box)
    call(box, "plan", {"text": "bill.pdf: due", "date": "2027-01-18", "remind": EVENING_BEFORE})
    box[0].conn.execute("UPDATE item SET source = 'workflow', fact_key = 'fact:none', fact_version = 1")
    assert told(fire(box, 2027, 1, 17, 19, 0, 1)[0][0]) == "tomorrow, Monday 18 January"


@pytest.mark.parametrize(("column", "value"), [("end_date", "2027-1-9x"), ("at_time", "half past"), ("on_date", "?")])
def test_a_day_that_cannot_be_read_holds_no_reminder_back(box, column, value):
    owner(box)
    call(box, "plan", {"text": "visit", "date": "2027-01-18", "remind": EVENING_BEFORE})
    box[0].conn.execute(f"UPDATE item SET {column} = ?", (value,))
    [(text, core)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert (told(text), core) == (None, "Reminder: visit")


def test_another_year_is_named(box):
    owner(box)
    call(box, "plan", {"text": "visa", "date": "2028-01-18", "remind": [{"days_before": 365}]})
    [(text, core)] = fire(box, 2027, 1, 18, 9, 0, 1)
    assert told(text) == "in 365 days, Tuesday 18 January 2028"
    assert core == "Reminder: visa\nWhen: 18.01.2028"


@pytest.mark.parametrize(("clock", "night"), [("04:59", True), ("05:00", False)])
def test_the_night_ends_at_five(box, clock, night):
    owner(box)
    call(box, "plan", {"text": "flight", "date": "2027-01-18", "time": clock, "remind": EVENING_BEFORE})
    [(text, _)] = fire(box, 2027, 1, 17, 19, 0, 1)
    assert ("in the night after Sunday 17 January" in told(text)) is night


def test_the_hour_the_clocks_skip_is_now(box):
    """02:30 on 28 March 2027 is 03:30."""
    owner(box)
    call(box, "plan", {"text": "feed", "date": "2027-03-28", "time": "09:00", "remind": [{}]})
    box[0].conn.execute("UPDATE item SET at_time = '02:30'")
    fire(box, 2027, 3, 28, 9, 0, 1)
    at(box, 2027, 3, 28, 3, 31)
    assert told(box[0].reminders.words_text(1)).endswith("(now)")

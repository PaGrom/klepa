"""#725: a reminder often comes before the thing itself, so its message says when the thing is, not when it comes."""

import json

import pytest

from klepa_core.host.instruction import reminder_instruction
from test_plan_tools import at, call, owner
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
    """Fired a minute before midnight, read a minute after."""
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
    assert '"today" or "tomorrow" in the reminder itself' in text

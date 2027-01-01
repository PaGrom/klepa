"""#1243: the next day's message ends the buttons of the one before, also of one that would not have come again, and a
reminder told once is not told again when its "done" is taken back. #1230: no offer to remind of a thing that a paper's
filing has just set a reminder of."""

from datetime import date, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core import matters
from klepa_core.host.answers import QuickAnswers
from klepa_core.host.asked import marked
from klepa_core.recurrence import Rule
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import at, box, owner, remind, rows  # noqa: F401  (box is a fixture)
from test_remind_once import PAY, came, state
from test_reminders import at as clock_at
from test_reminders import make, setup  # noqa: F401  (setup is a fixture)
from test_tools import NOW, store
from test_until_done import button, delivered, edits, messages

LATER, DONE = "reminder_later:", "reminder_done:"


# ---- the next day's message --------------------------------------------------------------------------------------
@pytest.fixture
def daily(setup):  # noqa: F811
    """A daily one told once a time, its first day's message sent."""
    reminders, conn, clock, _ = setup
    make(reminders, rule=Rule("daily"))
    conn.execute("UPDATE reminder SET until_done = 0")
    conn.execute("UPDATE item SET todo = 1")
    clock_at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 501)
    return reminders, conn, clock


def test_the_next_day_ends_the_buttons_of_one_told_once(daily):
    reminders, conn, clock = daily
    old = button(conn, "reminder:1:owner", LATER)
    clock_at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    assert edits(conn) == [(OWNER, [[{"text": "✅ Done", "disabled": {}}, {"text": "⏰ In an hour", "disabled": {}}]])]
    assert reminders.marked(old, "owner") is False
    assert button(conn, "reminder:2:owner", LATER)["used_at"] is None
    clock_at(clock, 2027, 1, 16, 11, 0, 5)
    reminders.repeat_due()
    assert len(messages(conn)) == 2


def test_and_of_one_whose_repeats_have_run_out(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders, rule=Rule("daily"))
    conn.execute("UPDATE reminder SET again_times = 1")
    clock_at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    clock_at(clock, 2027, 1, 15, 11, 0, 2)
    reminders.repeat_due()
    last = messages(conn)[-1][0]
    delivered(conn, last, 502)
    clock_at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    assert reminders.marked(button(conn, last, DONE), "owner") is False


def test_a_press_before_it_keeps_its_mark(daily):
    reminders, conn, clock = daily
    assert reminders.marked(button(conn, "reminder:1:owner", DONE), "owner")
    marked = edits(conn)
    clock_at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    assert edits(conn) == marked


def test_a_time_missed_in_between_leaves_none_of_them_live(daily):
    """The Mac was off at the second time: that one was never sent, and has no buttons to end."""
    reminders, conn, clock = daily
    conn.execute("UPDATE reminder SET rule = ?", (Rule("weekly", weekdays=(4,)).to_json(),))
    conn.execute("UPDATE reminder SET next_due = next_due + 6 * 86400")
    clock_at(clock, 2027, 1, 25, 9, 0, 0)
    reminders.fire_due()
    assert rows(conn, "SELECT state FROM reminder_firing ORDER BY id") == [("sent",), ("missed",)]
    clock_at(clock, 2027, 1, 29, 10, 0, 1)
    reminders.fire_due()
    assert reminders.marked(button(conn, "reminder:1:owner", LATER), "owner") is False


def test_another_reminder_of_the_thing_leaves_them(daily):
    """Its other hour of the day says nothing of this one: only its own next time does."""
    reminders, conn, clock = daily
    clock_at(clock, 2027, 1, 15, 12, 0, 0)
    reminders.create(
        creator="owner", recipients=["owner"], text="pay the bill", rule=Rule("daily"), start=date(2027, 1, 15),
        at=time(15), exact=True, night_ok=False, private=False, run_id=None, until_done=False, item=1,
    )  # fmt: skip
    clock_at(clock, 2027, 1, 15, 15, 0, 1)
    reminders.fire_due()
    assert button(conn, "reminder:1:owner", DONE)["used_at"] is None


# ---- a "done" taken back -----------------------------------------------------------------------------------------
def test_one_told_once_is_open_again_and_says_nothing(box):  # noqa: F811
    owner(box)
    remind(box, PAY)
    came(box, (16, 10, 0))
    call(box, "done", {"id": "i1"})
    assert call(box, "done", {"id": "i1", "undo": True})["status"] == "open"
    assert came(box, (16, 11, 30), (17, 10, 1)) == 1
    assert state(box) == ("open", 1)
    [shown] = call(box, "matters", {})["loose"]
    assert shown["waits_done"] == "2027-01-16"


def test_one_that_comes_again_does_so_as_before(box):  # noqa: F811
    owner(box)
    remind(box, {name: value for name, value in PAY.items() if name != "comes_again"})
    came(box, (16, 10, 0))
    call(box, "done", {"id": "i1"})
    call(box, "done", {"id": "i1", "undo": True})
    assert came(box, (16, 11, 30)) == 2


def test_the_one_that_comes_again_does_so_beside_one_told_once_after_it(box):  # noqa: F811
    """The extra time was the latest message: it must not stand in the other's way."""
    owner(box)
    call(box, "plan", {"text": "pay the club", "date": "2027-01-16",
                       "remind": [{"time": "10:00"}, {"time": "10:30", "comes_again": {"times": 0}}]})  # fmt: skip
    came(box, (16, 10, 0), (16, 10, 30))
    call(box, "done", {"id": "i1"})
    call(box, "done", {"id": "i1", "undo": True})
    came(box, (16, 11, 45))
    assert [key for key, *_ in messages(box[0].conn)] == ["reminder:1:owner", "reminder:2:owner", "reminder:1:owner:1"]


# ---- an offer to remind (#1230) ----------------------------------------------------------------------------------
TICKET = {"text": "The concert", "date": "2027-01-20", "time": "19:00", "todo": False,
          "remind": [{"days_before": 1, "part": "evening"}]}  # fmt: skip
OFFER = {"answers": ["Remind me", "No"]}


@pytest.fixture
def filed(fb):  # noqa: F811
    """A paper of the owner's was filed beside a turn of theirs, and has set a reminder they have not heard of."""
    conn = fb[0].conn
    fb[0].answers = QuickAnswers(conn, fb[0].outbox, None)
    store(conn, "r1", "owner", "ticket.pdf")
    filing_run(conn, "r1")
    fcall(fb, "matter", {"title": "Concert", "private": False})
    fcall(fb, "plan", TICKET | {"matter": "m1"})
    conn.execute("UPDATE filing SET state = 'done', ended_at = ?", (NOW,))
    turn(fb, OWNER, "run-1", "send me the ticket", 10)
    return fb


def test_no_offer_goes_out_for_what_a_filing_has_just_set(filed):
    answer = call(filed, "offer_answers", OFFER)
    assert answer["status"] == "not offered"
    assert answer["set_already"] == [
        {"id": "i1", "text": "The concert",
         "next": {"date": "2027-01-19", "weekday": "Tuesday", "time": "19:00", "days_from_today": 4}}
    ]  # fmt: skip
    assert "do not ask it" in answer["say"]
    assert marked("offer_answers", OFFER, answer) == answer  # not as asked: the model reads it before it speaks
    assert not filed[0].answers.attach(OWNER, 10, 900)


def test_a_question_about_something_else_goes_when_it_is_offered_again(filed):
    call(filed, "offer_answers", OFFER)
    assert call(filed, "offer_answers", {"answers": ["At 9", "At 10"]})["status"] == "offered"
    assert filed[0].answers.attach(OWNER, 10, 900)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE reminder SET state = 'cancelled', next_due = NULL",
        "UPDATE reminder SET state = 'done', next_due = NULL",
        "UPDATE reminder SET recipients = '[\"member\"]'",
        "UPDATE item SET state = 'cancelled'",
        "UPDATE filing SET fresh = 0",
        "UPDATE filing_effect SET kind = 'changed', change = '{}' WHERE kind = 'added'",  # it was there before
        "UPDATE filing_effect SET created_at = created_at - 90000",
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
        "SELECT 'owner', 'fresh', json_array(id), 'filing:1', 'sent', 1, 1 FROM filing_effect WHERE kind = 'added'",
    ],
)
def test_the_offer_goes_out_when_nothing_is_ahead_that_they_have_not_heard_of(filed, change):
    assert filed[0].conn.execute(change).rowcount
    assert call(filed, "offer_answers", OFFER)["status"] == "offered"


def test_it_holds_up_one_question_and_not_those_of_the_next_turns(filed):
    call(filed, "offer_answers", OFFER)
    turn(filed, OWNER, "run-2", "soup or pasta?", 11)
    assert call(filed, "offer_answers", {"answers": ["Soup", "Pasta"]}, run_id="run-2")["status"] == "offered"


def test_a_run_that_is_tried_again_is_told_again(filed):
    """OpenClaw runs a turn again under its id, perhaps without what the first attempt read."""
    call(filed, "offer_answers", OFFER)
    filed[0].conn.execute("UPDATE host_run SET prompt_built_at = prompt_built_at + 5 WHERE run_id = 'run-1'")
    assert call(filed, "offer_answers", OFFER)["status"] == "not offered"


def test_a_turn_whose_answer_never_came_told_them_nothing(filed):
    conn = filed[0].conn
    conn.execute("UPDATE host_run SET succeeded = 0 WHERE run_id = 'fil-1'")
    conn.execute(
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
        "SELECT 'owner', 'fresh', json_array(id), ? || 'owner:' || id || ':fil-1', 'sent', 1, 1 "
        "FROM filing_effect WHERE kind = 'added'",
        (matters.IN_CHAT,),
    )
    assert call(filed, "offer_answers", OFFER)["status"] == "not offered"


def test_a_notice_that_still_waits_for_its_turn_has_told_nobody(filed):
    filed[0].conn.execute(
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at) "
        "SELECT 'owner', 'fresh', json_array(id), 'filing:1', 'queued', 1 FROM filing_effect WHERE kind = 'added'"
    )
    assert call(filed, "offer_answers", OFFER)["status"] == "not offered"


def test_what_another_member_may_not_see_is_not_named(filed):
    filed[0].conn.execute("UPDATE item SET space_id = 'personal:owner'")
    filed[0].conn.execute("UPDATE matter SET space_id = 'personal:owner'")
    filed[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    turn(filed, MEMBER, "run-2", "hi", 20)
    assert call(filed, "offer_answers", OFFER, run_id="run-2")["status"] == "offered"


def test_what_the_person_planned_in_this_turn_holds_no_offer_back(box):  # noqa: F811
    box[0].answers = QuickAnswers(box[0].conn, box[0].outbox, None)
    owner(box)
    call(box, "plan", TICKET)
    assert call(box, "offer_answers", OFFER)["status"] == "offered"

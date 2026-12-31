"""#1153: a plan and its reminder that were set before something was forgotten, or kept from one of those it reminds,
stay due and come without it."""

import json
import re
from datetime import UTC, datetime, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core import set_before
from klepa_core.events import EventLog
from klepa_core.knowledge import Said
from klepa_core.not_told import NOT_TOLD
from klepa_core.recurrence import Rule
from klepa_core.reminders import Reminders
from klepa_core.week import Week
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import ZONE
from test_tools import NOW, read_as, store

DAY = 86400.0
NO_WORDS = "Reminder: something is set for this time, but I can no longer say what it is."
THIRD = 303
messages = iter(range(100, 10_000))


class Ticking:
    now = NOW


@pytest.fixture
def home(mem, core_db):  # noqa: F811
    cfg, tools, clock = core_db[0], mem[0], Ticking()
    members = {member.person_id: member for member in cfg.members}
    tools.clock = tools.knowledge.clock = lambda: clock.now
    tools.knowledge.journal.clock = lambda: datetime.fromtimestamp(clock.now, UTC).isoformat(timespec="milliseconds")
    tools.reminders = Reminders(
        tools.conn, tools.outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, EventLog(tools.conn),
        clock=lambda: clock.now,
    )  # fmt: skip
    mem[0].ticking = clock
    return mem


def says(home, who, text):
    """The person's message and its turn, a minute after the last one."""
    home[0].ticking.now += 60
    number = next(messages)
    turn(home, who, f"run{number}", text, number)
    return f"run{number}"


def knows(home, statement="The dentist is in room 7", *, who=OWNER, about="dentist", **more):
    run = says(home, who, statement)
    return call(home, "remember", {"statement": statement, "quote": statement, "about": about} | more, run)["fact"]


def plans(home, text="dentist, room 7", *, who=OWNER, people=("Owner", "Member"), day="2027-01-18", **more):
    run = says(home, who, f"remind us on 18 January at 10: {text}")
    remind = [{"for": "both" if len(people) > 1 else people[0], "time": "10:00"}]
    return call(home, "plan", {"text": text, "date": day, "remind": remind} | more, run)


def forgets(home, fact, who=OWNER, **more):
    return call(home, "forget", {"item": fact} | more, says(home, who, "forget that"))


def comes(home):
    """What each of them is sent when the reminder is due."""
    home[0].ticking.now = NOW + 3 * DAY + 3660  # 18 January, just after ten
    home[0].reminders.fire_due()
    rows = home[0].conn.execute(
        "SELECT chat_id, payload FROM outbound WHERE idempotency_key LIKE 'reminder:%' ORDER BY id"
    )
    told = {int(row[0]): json.loads(row[1])["text"].splitlines() for row in rows}
    return {"Owner" if chat == OWNER else "Member": lines for chat, lines in told.items() if chat in (OWNER, MEMBER)}


def test_the_reminder_comes_without_what_was_forgotten_since(home):
    room = knows(home)
    plans(home)
    assert forgets(home, room)["status"] == "hidden"
    told = comes(home)
    assert told["Owner"][0] == "Reminder: dentist"
    assert told["Member"][0] == "Reminder: dentist"


def test_what_is_put_back_is_said_again(home):
    room = knows(home)
    plans(home)
    forgets(home, room)
    forgets(home, room, undo=True)
    assert comes(home)["Owner"][0] == "Reminder: dentist, room 7"


def test_nothing_forgotten_changes_nothing(home):
    knows(home)
    plans(home)
    assert comes(home)["Owner"][0] == "Reminder: dentist, room 7"


def test_what_is_kept_from_one_of_two_goes_for_that_one_alone(home):
    room = knows(home)
    plans(home)
    run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
    kept = call(home, "remember", {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7",
                                   "about": "dentist", "private": True}, run)  # fmt: skip
    assert kept["space"] == "personal"
    call(home, "forget", {"item": room}, run)
    told = comes(home)
    assert told["Owner"][0] == "Reminder: dentist, room 7"
    assert told["Member"][0] == "Reminder: dentist"


def test_with_nothing_left_it_is_still_due_and_says_who_set_it(home):
    fact = knows(home, "The code of the gate is 4711", about="gate")
    plans(home, "4711")
    forgets(home, fact)
    told = comes(home)
    assert told["Owner"][0] == NO_WORDS
    assert told["Member"][0] == NO_WORDS
    assert "from Owner" in told["Member"]
    assert "4711" not in json.dumps(told)


def test_the_turn_that_words_it_is_told_the_same(home):
    fact = knows(home, "The code of the gate is 4711", about="gate")
    room = knows(home)
    plans(home, "4711")
    plans(home, "dentist, room 7", day="2027-01-19")
    forgets(home, fact)
    forgets(home, room)
    home[0].reminders.words = True
    comes(home)
    home[0].ticking.now += DAY
    home[0].reminders.fire_due()
    rows = home[0].conn.execute("SELECT id FROM reminder_words ORDER BY id").fetchall()
    said = [home[0].reminders.words_text(row[0]) for row in rows]
    assert len(said) == 4
    assert not any("4711" in one or "room" in one for one in said)
    assert set_before.NO_WORDS in said[0]
    assert "Reminder: dentist\n" in said[2]


def test_the_lists_show_it_without_too(home):
    room = knows(home)
    plans(home)
    forgets(home, room)
    for who in (OWNER, MEMBER):
        listed = call(home, "matters", {}, says(home, who, "what is coming up?"))["loose"]
        assert [one["text"] for one in listed] == ["dentist"]


def test_a_list_says_that_a_plan_has_no_words_left(home):
    fact = knows(home, "The code of the gate is 4711", about="gate")
    plans(home, "4711")
    forgets(home, fact)
    [one] = call(home, "matters", {}, says(home, MEMBER, "what is coming up?"))["loose"]
    assert one["text"] == NOT_TOLD
    assert one["say"] == set_before.NO_WORDS


def test_the_week_shows_it_without_too(home):
    room = knows(home)
    plans(home)
    forgets(home, room)
    tools = home[0]
    quiet = (time(23), time(8))
    week = Week(tools.conn, tools.outbox, tools.reminders.locale, tools.reminders.members, ZONE, quiet, True,
                EventLog(tools.conn), clock=tools.clock)  # fmt: skip
    start = datetime(2027, 1, 18).date()
    assert [one.text for one in week.items("member", start, start, left=False)] == ["dentist"]


def test_what_somebody_asked_for_in_their_own_words_is_not_taken_by_what_another_keeps(home):
    """Two rings: Member's own reminder without its words would tell them that Owner keeps something."""
    plans(home, "buy a ring", who=MEMBER, people=("Member",))
    run = says(home, OWNER, "Only for me: I am buying a ring")
    call(home, "remember", {"statement": "Owner is buying a ring", "quote": "I am buying a ring", "about": "ring",
                            "private": True}, run)  # fmt: skip
    assert comes(home)["Member"][0] == "Reminder: buy a ring"


def test_a_secret_goes_with_the_words_around_it(home):
    """Half a sentence about a secret tells that there is one."""
    plans(home, "Pick up the ring in town. Bring the umbrella", people=("Member",))
    run = says(home, OWNER, "Only for me: I am giving Member a ring")
    ring = {"statement": "Owner is giving Member a ring", "quote": "I am giving Member a ring", "about": "ring"}
    call(home, "remember", ring | {"private": True}, run)
    assert comes(home)["Member"][0] == "Reminder: Bring the umbrella"


def test_what_says_most_of_what_is_kept_goes_too(home):
    """Its number is not all of a secret: of a kept thing the rest is not told either."""
    knows(home, "The clinic is in Ring Street 5", about="clinic")
    plans(home, "clinic: chemotherapy, take the bus")
    run = says(home, OWNER, "Only for me: my chemotherapy is at the clinic on floor 3")
    call(home, "remember", {"statement": "Owner's chemotherapy is at the clinic on floor 3", "about": "clinic",
                            "quote": "my chemotherapy is at the clinic on floor 3", "private": True}, run)  # fmt: skip
    told = comes(home)
    assert told["Owner"][0] == "Reminder: clinic: chemotherapy, take the bus"
    assert told["Member"][0] == "Reminder: clinic, take the bus"


@pytest.mark.parametrize(
    ("kept", "text"),
    [
        ("I am afraid of the dentist", "take Felix to the dentist"),
        ("I am afraid of the dentist", "dentist, bring cash"),
        ("I owe Ann money", "pay the money for the flat"),
        ("I owe Ann money", "money for the school trip"),
        ("I do not like the school", "pick up Felix from school"),
        ("My doctor says I am too heavy", "take Felix to the doctor"),
        ("I am giving Member a bike for school", "pick up Felix from school"),
        ("the dentist is not in room 7 any more", "bus 7 to school"),
    ],
)
@pytest.mark.parametrize("about", [None, "dentist", "Owner"])
def test_a_word_in_common_with_what_another_keeps_empties_no_reminder(home, kept, text, about):
    """Nobody may miss the dentist for what somebody says of the dentist in their own chat."""
    plans(home, text)
    run = says(home, OWNER, f"only for me: {kept}")
    fact = {"statement": kept.replace("I am", "Owner is"), "quote": kept, "private": True, "about": about}
    call(home, "remember", {key: one for key, one in fact.items() if one is not None}, run)
    assert comes(home)["Member"][0] == f"Reminder: {text}"


def test_what_a_paper_told_all_of_them_stays_when_another_says_something_alone(home):
    plans(home, "clinic: chemotherapy, take the bus")
    home[0].conn.execute("UPDATE item SET source = 'document'")
    run = says(home, OWNER, "only for me: my chemotherapy is at the clinic")
    mine = {"statement": "Owner's chemotherapy is at the clinic", "quote": "my chemotherapy is at the clinic"}
    call(home, "remember", mine | {"about": "clinic", "private": True}, run)
    assert comes(home)["Member"][0] == "Reminder: clinic: chemotherapy, take the bus"


def test_words_given_to_the_plan_after_the_forgetting_stay(home):
    room = knows(home)
    plan = plans(home)
    forgets(home, room)
    run = says(home, OWNER, "call it dentist, room 7, new entrance")
    call(home, "plan", {"id": plan["id"], "text": "dentist, room 7, new entrance"}, run)
    assert comes(home)["Owner"][0] == "Reminder: dentist, room 7, new entrance"


def test_the_same_words_given_again_by_the_person_are_said_again(home):
    room = knows(home)
    plan = plans(home)
    forgets(home, room)
    run = says(home, OWNER, "it is in room 7 after all, put that into the reminder")
    call(home, "plan", {"id": plan["id"], "text": "dentist, room 7"}, run)
    assert {one[0] for one in comes(home).values()} == {"Reminder: dentist, room 7"}


def test_a_day_with_an_ending_is_named_and_given_again_as_any_other(home):
    """#1199: "the 21st of January" is told of in the answer, and counts again once the person says it anew."""
    day = knows(home, "The dentist is on the 21st of January 2027", field="date", value="2027-01-21")
    plan = plans(home, "dentist on the 21st of January")
    done = forgets(home, day)
    assert f"{plan['id']} (“dentist on the 21st of January”, from now on “dentist”)" in done["say"]
    run = says(home, OWNER, "it is on the 21st of January after all, put that into the reminder")
    call(home, "plan", {"id": plan["id"], "text": "dentist on the 21st of January, bring the card"}, run)
    assert {one[0] for one in comes(home).values()} == {"Reminder: dentist on the 21st of January, bring the card"}


def test_the_model_alone_does_not_give_the_words_back(home):
    room = knows(home)
    plan = plans(home)
    forgets(home, room)
    run = says(home, OWNER, "remind us at 11 instead")
    call(home, "plan", {"id": plan["id"], "text": "dentist, room 7", "time": "11:00"}, run)
    assert home[0].conn.execute("SELECT text_at FROM item").fetchone()[0] is None


def test_a_plan_named_as_it_is_shown_keeps_its_words_for_who_kept_them(home):
    room = knows(home)
    plan = plans(home)
    run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
    call(home, "remember", {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7",
                            "about": "dentist", "private": True}, run)  # fmt: skip
    call(home, "forget", {"item": room}, run)
    call(home, "plan", {"id": plan["id"], "text": "dentist", "time": "09:30"}, says(home, MEMBER, "make it 9:30"))
    assert home[0].conn.execute("SELECT text FROM item").fetchone()[0] == "dentist, room 7"


def test_a_reminder_that_waited_for_its_press_says_no_more_than_one_that_was_set(home):
    """The question was asked before the forgetting, the press comes after it."""
    room = knows(home)
    run = says(home, OWNER, "what does the letter say?")
    store(home[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(home[0].conn, "ev-letter", "Your visit to the dentist is on 18 January at 10.")
    call(home, "get", {"id": "ev-letter"}, run)
    remind = [{"for": "Member", "time": "10:00"}]
    call(home, "plan", {"text": "dentist, room 7", "date": "2027-01-18", "remind": remind}, run)
    waits = home[0].conn.execute("SELECT * FROM pending_reminder").fetchone()
    assert waits is not None
    home[0].reminders.say_unsaid(older_than=0)
    forgets(home, room)
    home[0].ticking.now += 60
    button = (
        home[0].conn.execute("SELECT * FROM button_action WHERE action LIKE ?", (f"%{waits['action_id']}",)).fetchone()
    )
    assert home[0].reminders.pressed(button, "owner")
    assert comes(home)["Member"][0] == "Reminder: dentist"


def test_a_further_reminder_of_the_plan_brings_the_words_not_back(home):
    room = knows(home)
    plan = plans(home)
    forgets(home, room)
    run = says(home, OWNER, "remind me at 9 too")
    call(home, "plan", {"id": plan["id"], "remind": [{"for": "Owner", "time": "09:00"}]}, run)
    assert comes(home)["Owner"][0] == "Reminder: dentist"


def test_what_is_told_anew_is_said(home):
    room = knows(home)
    plans(home)
    forgets(home, room)
    knows(home, "The dentist is in room 7 after all")
    assert comes(home)["Owner"][0] == "Reminder: dentist, room 7"


def test_the_answer_of_a_mark_does_not_say_it_either(home):
    room = knows(home)
    plan = plans(home)["id"]
    forgets(home, room)
    for _ in range(2):  # done, and already done
        run = says(home, OWNER, "the dentist is done")
        answer = call(home, "done", {"id": plan, "date": "2027-01-18"}, run)
        assert answer["text"] == "dentist"


@pytest.mark.parametrize(("text", "left"), [("dentist, room 7", "dentist"), ("room 7", "something I can no longer")])
def test_another_who_cancels_it_does_not_say_it_to_its_author(home, text, left):
    room = knows(home)
    plan = plans(home, text)
    forgets(home, room)
    call(home, "drop", {"id": plan["id"]}, says(home, MEMBER, "drop the dentist"))
    rows = home[0].conn.execute("SELECT payload FROM outbound WHERE chat_id = ?", (OWNER,)).fetchall()
    told = [json.loads(row[0])["text"] for row in rows]
    assert any(left in one for one in told)
    assert not any("room" in one for one in told)


# ---- what its owner is told ------------------------------------------------------------------------------------------
def test_who_has_it_forgotten_hears_which_plan_comes_without_it(home):
    room = knows(home)
    plan = plans(home)
    done = forgets(home, room)
    assert f"{plan['id']} (“dentist, room 7”, from now on “dentist”)" in done["say"]
    assert "due as before" in done["say"]


def test_and_which_has_no_words_left(home):
    fact = knows(home, "The code of the gate is 4711", about="gate")
    plan = plans(home, "4711")
    done = forgets(home, fact)
    assert f"{plan['id']} (“4711”) has no words left" in done["say"]


def test_who_keeps_it_hears_who_gets_the_plan_without_it(home):
    plan = plans(home)
    run = says(home, OWNER, "Only for me: the dentist is in room 7")
    kept = call(home, "remember", {"statement": "The dentist is in room 7", "quote": "the dentist is in room 7",
                                   "about": "dentist", "private": True}, run)  # fmt: skip
    assert f"{plan['id']} (“dentist, room 7”" in kept["say"]
    assert "Member" in kept["say"]


def test_a_plan_the_asker_does_not_see_is_not_named(home):
    room = knows(home)
    plans(home, "dentist, room 7: ask for the surprise", people=("Owner",))
    done = forgets(home, room, who=MEMBER)
    assert "surprise" not in json.dumps(done)


def test_a_plan_that_never_said_it_is_not_named(home):
    room = knows(home)
    plans(home, "swimming")
    assert "say" not in forgets(home, room)


# ---- the words -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("dentist, room 7", "dentist"),
        ("dentist in room 7", "dentist"),
        ("room 7, dentist", "dentist"),
        ("dentist (room 7)", "dentist"),
        ("dentist, room number 7", "dentist"),
        ("dentist, room no. 7, bring the card", "dentist, bring the card"),
        ("dentist, not room 7 but room 9", "dentist"),
        ("dentist, room 7 or 8", "dentist"),
        ("take bus 7 to room 7 at the dentist", "take bus 7 at the dentist"),
        ("dentist room 7 at 7:30", "dentist at 7:30"),
        ("dentist, room 7a", "dentist, room 7a"),
        ("dentist, 7 pm", "dentist, 7 pm"),
        ("dentist in 7 days", "dentist in 7 days"),
        ("dentist (room 7), and at 9 the bank", "dentist, and at 9 the bank"),
        ("dentist, floor 7", "dentist, floor 7"),
        ("dentist (room 7), take the bus", "dentist, take the bus"),
        ("dentist. Room 7. Take the bus", "dentist. Take the bus"),
        ("take the 7 bus to the dentist, room 7", "take the 7 bus to the dentist"),
        ("dentist in the room 7 on Monday", "dentist on Monday"),
        ("Dentist, room 7, bring the insurance card", "Dentist, bring the insurance card"),
        ("dentist: buy 7 rolls after", "dentist: buy 7 rolls after"),
        ("dentist, row 17", "dentist, row 17"),
        ("room 7", ""),
        ("swimming at 7:30", "swimming at 7:30"),
        ("dentist", "dentist"),
        ("call the dentist about the room", "call the dentist about the room"),
    ],
)
def test_a_number_goes_with_its_name_and_the_rest_stays(home, text, left):
    room = knows(home)
    at = home[0].ticking.now
    forgets(home, room)
    unsaid = set_before.Unsaid(home[0].conn, "owner", home[0].clock())
    assert unsaid.left(text, at) == left


UNDATED = ("The dentist is on the 21st of January at 9:30", {})
BOTH = ("The dentist is on 21 January 2027 at 9:30", {"field": "date", "value": "2027-01-21"})


@pytest.mark.parametrize(
    ("statement", "more", "text", "left"),
    [
        ("Bring cash to the dentist", {}, "dentist: cash", "dentist"),
        ("Bring cash to the dentist", {}, "dentist, take the bus", "dentist, take the bus"),
        ("The shed key is under the red pot", {}, "clean the pot in the kitchen", "clean the pot in the kitchen"),
        ("The dentist is on 18 January 2027", {"field": "date", "value": "2027-01-18"}, "dentist on 18 January, 9 am",
         "dentist, 9 am"),
        ("The dentist is on 18 January 2027", {"field": "date", "value": "2027-01-18"}, "dentist, 18.01.", "dentist"),
        ("The fee of the dentist is 89,90 euro", {"field": "number", "what": "fee", "value": "89.90"},
         "dentist, 89,90 euro in cash", "dentist, cash"),
        ("The number of the dentist is 0176 1234567", {"field": "number", "what": "phone", "value": "0176 1234567"},
         "call the dentist, +49 176 123 45 67, about the tooth", "call the dentist, about the tooth"),
        ("The number of the dentist is 0176 1234567", {"field": "number", "what": "phone", "value": "0176 1234567"},
         "call the dentist +49 176 1234567", "call the dentist"),
        ("The rent of the flat is 1.200,00 euro",
         {"field": "number", "what": "rent", "value": "1.200,00", "about": "flat"},
         "pay for the flat, 1200 euro", "pay for the flat"),
        ("The fee of the dentist is 40 euro", {"field": "number", "what": "fee", "value": "40"},
         "pay the dentist, 40 euro before Tuesday", "pay the dentist, before Tuesday"),
        ("Take 2 pills of vitamin D", {"field": "number", "what": "pills", "value": "2", "about": "vitamin D"},
         "vitamin D, 2 pills at 9 and 1 at 20", "vitamin D"),
        ("Take 2 pills of vitamin D", {"field": "number", "what": "pills", "value": "2", "about": "vitamin D"},
         "vitamin D, 2 pills at 9", "vitamin D, at 9"),
        (*BOTH, "call the dentist, on 21 January at 9:30", "call the dentist"),
        (*BOTH, "call the dentist on 21 January at 9:30", "call the dentist"),
        (*BOTH, "dentist, on Thursday 21 January at 9:30", "dentist"),
        (*BOTH, "dentist on 22 January at 9:30", "dentist on 22 January"),
        (*BOTH, "meet the dentist Ann January at 9:30", "meet the dentist Ann"),
        (*BOTH, "dentist on the 21st of January at 9:30, bring the card", "dentist, bring the card"),
        (*BOTH, "dentist on January 21st at 9:30", "dentist"),
        (*BOTH, "dentist on January 21st at 10:30", "dentist at 10:30"),
        (*BOTH, "dentist at 9:30 and bring the card by 21 January", "dentist and bring the card by 21 January"),
        (*BOTH, "dentist on Thursday the 21st at 9:30", "dentist"),
        (*BOTH, "dentist on 21st January at 10:30", "dentist at 10:30"),
        (*BOTH, "dentist on the 22nd of January at 9:30", "dentist on the 22nd of January"),
        (*BOTH, "dentist on the 21st floor", "dentist on the 21st floor"),
        (*BOTH, "dentist floor 2 January 21 at 9:30", "dentist floor 2"),
        ("The dentist is on the 21st of January", {}, "dentist, on 21 January", "dentist"),
        ("The dentist is on January 21st", {}, "dentist, on 21 January", "dentist"),
        ("The dentist is on 21 January or on 3 February", {}, "dentist, room 7", "dentist, room 7"),
        (*UNDATED, "call the dentist on the 21st", "call the dentist"),
        (*UNDATED, "dentist on the 21st with Felix", "dentist with Felix"),
        ("The dentist is on the 21st at 9:30", {}, "dentist, on 21 January at 9:30", "dentist"),
        ("The dentist is on the 21st at 9:30", {}, "dentist, from 21 January to 23 January at 9:30", "dentist"),
        ("The dentist is on 21 January at 9:30", {}, "dentist, from 21 to 23 January at 9:30", "dentist"),
        ("The dentist is at 9:30", {}, "dentist, on 22 January at 9:30", "dentist, on 22 January"),
        (*BOTH, "drop by the dentist on 21 January", "drop by the dentist"),
        (*BOTH, "dentist on 21 January by 10:30", "dentist by 10:30"),
        (*BOTH, "dentist, on 21 February at 9:30", "dentist, on 21 February"),
        (*BOTH, "pay the dentist by the 21st", "pay the dentist by the 21st"),
        (*BOTH, "dentist, from 21 to 23 January at 9:30", "dentist"),
        (*UNDATED, "buy flowers for the dentist on the 21st", "buy flowers for the dentist"),
        ("The dentist is on the 21st of January at 9", {}, "call the dentist on the 21st", "call the dentist"),
        ("The dentist is on the 21st of January at 9", {}, "dentist on the 21st with Felix", "dentist with Felix"),
        ("The dentist in room 7 is on 21 January", {}, "dentist, room 7", "dentist"),
        (*BOTH, "dentist on January 22nd at 9:30, call on January 2nd", "dentist on January 22nd, call on January 2nd"),
        (*BOTH, "dentist, on the 22nd of January at 9:30", "dentist, on the 22nd of January"),
        (*BOTH, "dentist at 9:30, call on 21 February, again on the 1st of February",
         "dentist, call on 21 February, again on the 1st of February"),
        ("The dentist is on the 21st of January", {}, "dentist on the 21st of January, bring it", "dentist, bring it"),
        (*BOTH, "dentist on Thursday 21 January at 9:30", "dentist"),
        ("The dentist is at 9:30", {}, "dentist, from 9:30 to 10:00", "dentist"),
    ],
)  # fmt: skip
def test_words_days_and_sums(home, statement, more, text, left):
    fact = knows(home, statement, **more)
    at = home[0].ticking.now
    forgets(home, fact)
    assert set_before.Unsaid(home[0].conn, "owner", home[0].clock()).left(text, at) == left


FEE = ("The fee of the dentist is 100 euro", {"field": "number", "what": "fee", "value": "100"}, "dentist")
SWIMMING = ("Swimming is on 18 January 2027 at 15:30", {"field": "date", "value": "2027-01-18"}, "swimming")
AT = ("Swimming is at 15:30", {"field": "other", "what": "hour", "value": "15:30"}, "swimming")
DOSE = ("The dose of ibuprofen is 2 pills", {"field": "number", "what": "dose", "value": "2"}, "ibuprofen")
PHONE = (
    "The phone of the plumber is 0176 1234567",
    {"field": "number", "what": "phone", "value": "0176 1234567"},
    "plumber",
)
STREET = ("The address of the dentist is Ring Street 5", {"field": "address", "value": "Ring Street 5"}, "dentist")
VET = ("The vet is called Dr. Miller", {"field": "name", "value": "Dr. Miller"}, "vet")
LETTERED = ("The dentist is in room 7a", {}, "dentist")
CODE = ("The code of the gate is 4711", {"field": "number", "what": "code", "value": "4711"}, "gate")


@pytest.mark.parametrize(
    ("fact", "text", "left"),
    [
        (FEE, "take bus 100 to the airport", None),
        (FEE, "take bus 100 to the dentist", None),
        (FEE, "flight LH 100 to Rome", None),
        (FEE, "drive 100 km to Ann", None),
        (FEE, "dentist, 100 euro", "dentist"),
        (FEE, "dentist, 100€ in cash", "dentist, cash"),
        (AT, "the train leaves at 15:30", None),
        (AT, "swimming at 15:30", "swimming"),
        (SWIMMING, "collect the passport by 18 January", None),
        (SWIMMING, "hand in the tax form before 18.01.2027", None),
        (SWIMMING, "between 11 and 18 January: feed the cat", None),
        (SWIMMING, "train to Ann 18.01. 9:40", None),
        (SWIMMING, "swimming on 18 January, bring the towel", "swimming, bring the towel"),
        (DOSE, "never more than 2 pills of ibuprofen", "ibuprofen"),
        (DOSE, "ibuprofen 2 pills in the morning and 1 in the evening", "ibuprofen"),
        (DOSE, "take 2 pills of ibuprofen after food", "ibuprofen after food"),
        (DOSE, "2 pills of vitamin D", None),
        (DOSE, "do not take more than 2 pills of ibuprofen", "ibuprofen"),
        (DOSE, "ibuprofen, at most 2 pills", "ibuprofen"),
        (DOSE, "do not forget 2 pills of ibuprofen and the card", "do not forget of ibuprofen and the card"),
        (PHONE, "call 01761234567 about the sink", "call about the sink"),
        (CODE, "gate code 4711 (or 4712)", "gate"),
        (CODE, "code 4711", ""),
        (STREET, "dentist, Ring Street 5", "dentist"),
        (STREET, "dentist at Ring Street 5, bring cash", "dentist, bring cash"),
        (STREET, "dentist, 5 minutes early", None),
        (VET, "vet, Dr. Miller, bring the cat", "vet, bring the cat"),
        (VET, "vet with the cat", None),
        (LETTERED, "dentist, room 7a", "dentist"),
        (LETTERED, "dentist, room 7", None),
    ],
)
def test_only_what_is_said_of_the_same_thing_goes_and_no_half_is_left(home, fact, text, left):
    statement, more, about = fact
    key = knows(home, statement, about=about, **more)
    at = home[0].ticking.now
    forgets(home, key)
    told = set_before.Unsaid(home[0].conn, "owner", home[0].clock()).left(text, at)
    assert told == (text if left is None else left)


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("dentist in room 7 at 9, bring the X-ray", "dentist at 9, bring the X-ray"),
        (
            "do not forget the insurance card for the dentist in room 7",
            "do not forget the insurance card for the dentist",
        ),
        ("No milk before the dentist in room 7", "No milk before the dentist"),
        ("dentist room 7 and then pick up Felix from room 3", "dentist and then pick up Felix from room 3"),
        ("dentist room 7 bring 20 euro and the insurance card", "dentist bring 20 euro and the insurance card"),
        ("dentist not in room 7, but at 9", "dentist"),
        ("dentist room 7 with 2 passports", "dentist with 2 passports"),
        ("CT, room 7", "CT"),
        ("Room No. 7, dentist", "dentist"),
        ("dentist is not in room 7, swimming", "dentist, swimming"),
        ("ct in room 7", "ct"),
        ("dentist, bring ID to room 7", "dentist, bring ID"),
        ("dentist Dr Li room 7", "dentist Dr Li"),
        ("CT room 7 dentist", "CT dentist"),
        ("dentist not in room 7, room 9", "dentist, room 9"),
        ("dentist room 7 or 8 bring the card", "dentist bring the card"),
        ("dentist, room 7 at 9:30", "dentist, at 9:30"),
        ("dentist, room 7 at 9", "dentist, at 9"),
        ("dentist, room 7 on Monday", "dentist, on Monday"),
        ("dentist, room 7 until Monday", "dentist, until Monday"),
        ("dentist, 18.01 room 7 at 9:30", "dentist, 18.01 at 9:30"),
        ("dentist, room 7 at 9 or 10", "dentist, at 9 or 10"),
        ("dentist, at room 7 before Monday", "dentist, before Monday"),
        ("dentist, room 7 on 18 January", "dentist, on 18 January"),
        ("dentist, room 7 9:30", "dentist, 9:30"),
        ("dentist, not in room 7 but at 9", "dentist"),
        ("dentist in room 7 or 9:30", "dentist or 9:30"),
        ("dentist (card (blue), room 7)", "dentist (card (blue))"),
        ("at room 7, 9:30", ""),
    ],
)
def test_what_does_not_belong_to_the_number_stays(home, text, left):
    room = knows(home)
    at = home[0].ticking.now
    forgets(home, room)
    assert set_before.Unsaid(home[0].conn, "owner", home[0].clock()).left(text, at) == left


@pytest.mark.parametrize(
    ("statement", "about", "more", "text"),
    [
        (
            "The dentist costs 100 euro",
            "dentist",
            {"field": "number", "what": "price", "value": "100"},
            "the school costs 100 euro",
        ),
        (
            "The dentist costs 1200 euro",
            "dentist",
            {"field": "number", "what": "price", "value": "1200"},
            "dentist, line 1200",
        ),
        ("The theatre has row 7", "theatre", {}, "cinema, row 7"),
    ],
)
def test_the_same_number_of_another_thing_stays(home, statement, about, more, text):
    key = knows(home, statement, about=about, **more)
    at = home[0].ticking.now
    forgets(home, key)
    assert set_before.Unsaid(home[0].conn, "owner", home[0].clock()).left(text, at) == text


@pytest.mark.parametrize(
    ("said", "about", "text", "left"),
    [
        ("The dentist hurt Felix", "dentist", "take Felix to the dentist at 10", None),
        ("The dentist hurt Felix", None, "take Felix to the dentist at 10", None),
        ("The teacher called about Felix", "teacher", "Felix: meet the teacher at 10", None),
        ("The teacher called about Felix", None, "Felix: call the teacher", None),
        ("I owe Ann money", "Ann", "give Ann the money", None),
        ("The parcel is at the post office", "parcel", "send the parcel to Ann from the post office, passport", None),
        ("I am pregnant", None, "doctor, pregnant", "doctor"),
        ("Felix is allergic to nuts and eggs", "Felix", "buy milk, nuts and eggs", None),
        ("Felix is allergic to nuts and eggs", None, "buy nuts and eggs", None),
        ("Ann likes milk and bread", "Ann", "buy milk and bread", None),
        ("I want milk", None, "buy milk", None),
        ("The parcel is at the post office", "parcel", "go to the post office", None),
        (
            "The parcel is at the post office",
            "parcel",
            "take the parcel to the post office before 18:00",
            "parcel before 18:00",
        ),
        ("The teacher wants a meeting", "teacher", "meeting with the teacher at 9, room 4", "teacher at 9, room 4"),
        ("My diagnosis is depression", None, "psychiatrist, depression", None),
        ("The passport of Felix expires in 2027", "passport", "book the holiday 2027", None),
        ("The passport of Felix expires in 2027", "passport", "tax form 2027, send it", None),
        ("The code of the gate is 4711", "gate", "flight 4711 to Rome", None),
        ("Swimming is on 18 January", "swimming", "pay for swimming by 18 January", None),
        ("Swimming is at 15:30", "swimming", "swimming, pick up Felix at 15:30", None),
    ],
)
@pytest.mark.parametrize("kept", [False, True])
def test_a_name_and_a_thing_alone_do_not_tell_it(home, said, about, text, left, kept):
    for name in ("Felix", "Ann"):
        home[0].conn.execute(
            "INSERT INTO entity(id, space_id, type, name, created_at, updated_at) "
            "VALUES (?, 'shared', 'person', ?, 0, 0)",
            (f"person:{name}", name),
        )
    names = tuple(str(row[0]) for row in home[0].conn.execute("SELECT name FROM member"))
    kind = {"Swimming is on 18 January": ("date", "2027-01-18"), "Swimming is at 15:30": ("other:hour", "15:30")}
    fact = Said(said, said, *kind.get(said, (None, None)))
    one = set_before.of_said(fact, () if about is None else (about,), names, kept=kept, persons=("Felix", "Ann"))
    assert set_before.without(text, one, names) == (text if left is None else left)


def keeps_the_ring(home):
    ring = {"statement": "Owner is giving Member a ring", "quote": "I am giving Member a ring", "about": "ring"}
    call(home, "remember", ring | {"private": True}, says(home, OWNER, "Only for me: I am giving Member a ring"))


def test_a_new_text_does_not_tell_the_others_what_it_was_told_without(home):
    """ "And milk too" is no word about the ring."""
    plan = plans(home, "buy bread. Pick up the ring")
    keeps_the_ring(home)
    run = says(home, OWNER, "and milk too, please")
    done = call(home, "plan", {"id": plan["id"], "text": "buy bread and milk. Pick up the ring"}, run)
    assert done["others_are_told"].startswith("only Member: \u201cbuy bread and milk\u201d")
    told = comes(home)
    assert told["Member"][0] == "Reminder: buy bread and milk"
    assert told["Owner"][0] == "Reminder: buy bread and milk. Pick up the ring"


def test_nor_who_changes_it_that_the_others_miss_a_day_with_an_ending(home):
    """The changed plan keeps the day; whoever keeps it hears that the others do not get it (#1199)."""
    plan = plans(home, "dentist on the 21st of January")
    says_it = "The dentist is on the 21st of January 2027"
    day = {"statement": says_it, "quote": says_it, "about": "dentist", "field": "date", "value": "2027-01-21"}
    call(home, "remember", day | {"private": True}, says(home, OWNER, f"Only for me: {says_it}"))
    run = says(home, OWNER, "and bring the card, please")
    text = "dentist on the 21st of January, bring the card"
    done = call(home, "plan", {"id": plan["id"], "text": text}, run)
    assert done["others_are_told"].startswith("only Member: \u201cdentist, bring the card\u201d")


def test_the_same_words_said_again_free_nothing_that_another_keeps(home):
    room = knows(home)
    plan = plans(home, "dentist, room 7. Pick up the ring")
    keeps_the_ring(home)
    forgets(home, room)
    run = says(home, OWNER, "it is in room 7 after all")
    call(home, "plan", {"id": plan["id"], "text": "dentist, room 7. Pick up the ring"}, run)
    assert "ring" not in comes(home)["Member"][0]


def test_naming_the_ring_in_an_order_does_not_free_it_for_the_others(home):
    plan = plans(home, "buy bread. Pick up the ring")
    keeps_the_ring(home)
    run = says(home, OWNER, "first pick up the ring, then buy bread")
    call(home, "plan", {"id": plan["id"], "text": "Pick up the ring. Buy bread"}, run)
    assert comes(home)["Member"][0] == "Reminder: Buy bread"


@pytest.mark.parametrize(
    "asks",
    [
        ("remind me at 9:30", {"remind": [{"for": "Member", "time": "09:30"}]}),
        ("remind both of us at 9:30", {"remind": [{"for": "both", "time": "09:30"}]}),
        ("move it to 19 January at 9", {"date": "2027-01-19", "time": "09:00"}),
        ("remind me of it now", {"remind": [{"for": "Member", "now": True}]}),
    ],
)
@pytest.mark.parametrize("secret", ["ring", "room"])
def test_a_reminder_the_reader_asks_for_gives_them_no_words_of_the_others_plan(home, asks, secret):
    """The words are the plan's, whoever made the reminder."""
    if secret == "room":
        room = knows(home)
        plan = plans(home)
        run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
        call(home, "remember", {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7",
                                "about": "dentist", "private": True}, run)  # fmt: skip
        call(home, "forget", {"item": room}, run)
    else:
        plan = plans(home, "dentist, buy bread. Pick up the ring")
        keeps_the_ring(home)
    said, how = asks
    call(home, "plan", {"id": plan["id"]} | how, says(home, MEMBER, said))
    home[0].conn.execute("DELETE FROM reminder WHERE created_by = 'owner' AND recipients = '[\"owner\"]'")
    for days in (1, 3, 4, 5):
        home[0].ticking.now = NOW + days * DAY + 3660
        home[0].reminders.fire_due()
    payloads = [
        row[0]
        for row in home[0].conn.execute(
            "SELECT payload FROM outbound WHERE idempotency_key LIKE 'reminder:%' AND chat_id = ?", (MEMBER,)
        )
    ]
    assert payloads
    assert all("dentist" in one for one in payloads)
    assert not any("ring" in one or "room 7" in one for one in payloads)


def test_another_who_sets_a_reminder_on_the_readers_own_plan_makes_no_hole_in_it(home):
    plan = plans(home, who=MEMBER)
    run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
    call(home, "remember", {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7",
                            "about": "dentist", "private": True}, run)  # fmt: skip
    call(home, "plan", {"id": plan["id"], "remind": [{"for": "both", "time": "09:30"}]},
         says(home, OWNER, "remind both of us at 9:30"))  # fmt: skip
    assert comes(home)["Member"][0] == "Reminder: dentist, room 7"


def test_a_change_by_who_was_not_told_takes_nothing_from_who_keeps_it(home):
    plan = plans(home, "dentist. Pick up the ring")
    keeps_the_ring(home)
    done = call(
        home, "plan", {"id": plan["id"], "text": "dentist, bring the card"}, says(home, MEMBER, "add: bring the card")
    )
    assert "ring" not in json.dumps(done)
    told = comes(home)
    assert told["Member"][0] == "Reminder: dentist, bring the card"
    assert told["Owner"][0] == "Reminder: dentist, bring the card. Pick up the ring"


def test_and_the_number_goes_back_to_its_place(home):
    room = knows(home)
    plan = plans(home)
    run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
    call(home, "remember", {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7",
                            "about": "dentist", "private": True}, run)  # fmt: skip
    call(home, "forget", {"item": room}, run)
    call(home, "plan", {"id": plan["id"], "text": "dentist, bring the card"}, says(home, MEMBER, "add: bring the card"))
    told = comes(home)
    assert told["Member"][0] == "Reminder: dentist, bring the card"
    assert told["Owner"][0] in (
        "Reminder: dentist, bring the card. room 7",
        "Reminder: dentist, room 7, bring the card",
    )


def test_a_new_room_takes_the_place_of_the_one_that_somebody_keeps(home):
    """Whoever keeps room 7 is not told both after another has written room 9."""
    room = knows(home)
    plan = plans(home)
    run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
    call(home, "remember", {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7",
                            "about": "dentist", "private": True}, run)  # fmt: skip
    call(home, "forget", {"item": room}, run)
    done = call(home, "plan", {"id": plan["id"], "text": "dentist, room 9"}, says(home, MEMBER, "it is in room 9"))
    assert "7" not in json.dumps({**done, "id": ""})
    told = comes(home)
    assert told["Member"][0] == "Reminder: dentist, room 9"
    assert told["Owner"][0] == "Reminder: dentist, room 9"


def test_what_another_keeps_is_not_told_by_the_answer_to_a_forget(home):
    room = knows(home)
    plans(home, "dentist, room 7, pick up the ring")
    ring = {"statement": "Owner is giving Member a ring", "quote": "I am giving Member a ring", "about": "ring"}
    call(home, "remember", ring | {"private": True}, says(home, OWNER, "Only for me: I am giving Member a ring"))
    done = forgets(home, room, who=MEMBER)
    assert "from now on" in done["say"]
    assert re.search(r"\bring\b", json.dumps(done)) is None  # the word: "bring" is another


# ---- the lines to somebody else --------------------------------------------------------------------------------------
def lines_to(home, chat=OWNER):
    rows = home[0].conn.execute("SELECT payload FROM outbound WHERE chat_id = ? ORDER BY id", (chat,))
    return [json.loads(row[0])["text"] for row in rows]


@pytest.mark.parametrize("change", [{"remind": [{"for": "both", "time": "09:00"}]}, {"remind": []}])
@pytest.mark.parametrize(("text", "left"), [("dentist, room 7", "dentist"), ("room 7", "something I can no longer")])
def test_another_who_changes_it_does_not_say_it_to_its_author(home, change, text, left):
    room = knows(home)
    plan = plans(home, text)
    forgets(home, room)
    call(home, "plan", {"id": plan["id"]} | change, says(home, MEMBER, "at 9 instead, for both; or not at all"))
    told = lines_to(home)
    assert any(left in one for one in told)
    assert not any("room" in one for one in told)


@pytest.mark.parametrize(("text", "left"), [("rent, code 4711", "rent"), ("4711", "something I can no longer")])
def test_a_bill_somebody_drops_is_named_without_it_too(home, text, left):
    code = knows(home, "The code of the rent is 4711", about="rent")
    bill = {"text": text, "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}, "nudge": True}
    plan = call(home, "plan", bill, says(home, OWNER, f"remind me of the bill on the 25th of each month: {text}"))
    home[0].conn.execute("UPDATE item SET space_id = 'shared', source = 'document'")  # the household's
    forgets(home, code)
    call(home, "drop", {"id": plan["id"]}, says(home, MEMBER, "drop that bill"))
    told = lines_to(home)
    assert any(left in one for one in told)
    assert not any("4711" in one for one in told)


def test_the_week_says_that_a_plan_has_no_words_left(home):
    room = knows(home)
    plans(home, "room 7")
    forgets(home, room)
    tools = home[0]
    week = Week(tools.conn, tools.outbox, tools.reminders.locale, tools.reminders.members, ZONE, (time(23), time(8)),
                True, EventLog(tools.conn), clock=tools.clock)  # fmt: skip
    start = datetime(2027, 1, 18).date()
    assert [one.text for one in week.items("member", start, start, left=False)] == ["something I can no longer name"]


def test_a_reminder_made_by_a_press_has_the_time_of_its_question(home):
    tools = home[0]
    since = tools.clock() - 60
    day = datetime(2027, 1, 18).date()
    tools.reminders.create(
        creator="owner", recipients=["member"], text="dentist, room 7", rule=Rule("once"), start=day, at=time(10),
        exact=False, night_ok=False, private=False, run_id=None, since=since,
    )  # fmt: skip
    for table in ("item", "reminder"):
        assert tools.conn.execute(f"SELECT text_at FROM {table}").fetchone()[0] == since


def test_the_answer_names_only_what_this_forgetting_took(home):
    room = knows(home)
    ring = plans(home, "buy bread. Pick up the ring")
    visit = plans(home, "dentist, room 7")
    keeps_the_ring(home)
    said = forgets(home, room)["say"]
    assert f"{visit['id']} (" in said
    assert f"{ring['id']} (" not in said


def test_who_forgets_what_they_kept_hears_that_they_are_not_told_it_either(home):
    plan = plans(home)
    run = says(home, OWNER, "Only for me: the dentist is in room 7")
    mine = {"statement": "The dentist is in room 7", "quote": "the dentist is in room 7", "about": "dentist"}
    kept = call(home, "remember", mine | {"private": True}, run)["fact"]
    done = forgets(home, kept)
    assert comes(home)["Owner"][0] == "Reminder: dentist"
    assert plan["id"] in done["say"]


def test_who_takes_the_familys_fact_away_after_keeping_it_hears_for_whom(home):
    room = knows(home)
    plans(home)
    run = says(home, OWNER, "The dentist is in room 7, and that is only for me")
    mine = {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7", "about": "dentist"}
    first = call(home, "remember", mine | {"private": True}, run)
    then = call(home, "forget", {"item": room}, run)
    said = first.get("say", "") + then.get("say", "")
    assert "from now on \u201cdentist\u201d) for Member" in said
    assert "for Owner" not in said


def keeps_the_room(home, who=OWNER):
    run = says(home, who, "The dentist is in room 7, and that is only for me")
    mine = {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7", "about": "dentist"}
    return run, call(home, "remember", mine | {"private": True}, run)


@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("author", [OWNER, MEMBER])
def test_who_has_it_forgotten_does_not_hear_that_another_keeps_it(home, kept, author):
    room = knows(home)
    plan = plans(home, who=author)
    if kept:
        keeps_the_room(home)
    said = forgets(home, room, who=MEMBER).get("say", "")
    if not kept or author == MEMBER:  # else nothing is said at all (#1178)
        assert f"{plan['id']} (\u201cdentist, room 7\u201d, from now on \u201cdentist\u201d)" in said
    assert ") for " not in said
    assert "Owner" not in said


@pytest.mark.parametrize("kept", [False, True])
def test_nor_does_who_keeps_it_hear_that_a_third_keeps_it_too(home, kept):
    home[0].members[THIRD] = "third"
    home[0].names["third"] = "Olga"
    room = knows(home)
    plans(home)
    home[0].conn.execute("UPDATE reminder SET recipients = ?", (json.dumps([*home[0].members.values()]),))
    if kept:
        keeps_the_room(home, THIRD)
    run, first = keeps_the_room(home)
    then = call(home, "forget", {"item": room}, run)
    assert ") for Member, Olga" in first.get("say", "") + then.get("say", "")

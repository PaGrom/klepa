"""#1153: a plan and its reminder that were set before something was forgotten, or kept from one of those it reminds,
stay due and come without it."""

import json
from datetime import UTC, datetime, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core import set_before
from klepa_core.events import EventLog
from klepa_core.not_told import NOT_TOLD
from klepa_core.reminders import Reminders
from klepa_core.week import Week
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import ZONE
from test_tools import NOW

DAY = 86400.0
NO_WORDS = "Reminder: something is set for this time, but I can no longer say what it is."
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
    run = says(home, OWNER, "Only for me: I am buying a ring")
    call(home, "remember", {"statement": "Owner is buying a ring", "quote": "I am buying a ring", "about": "ring",
                            "private": True}, run)  # fmt: skip
    assert comes(home)["Member"][0] == "Reminder: Bring the umbrella"


def test_a_word_of_what_is_kept_is_enough(home):
    """Its number is not all of a secret: of a kept thing the rest is not told either."""
    knows(home, "The clinic is in Ring Street 5", about="clinic")
    plans(home, "clinic: chemotherapy, take the bus")
    run = says(home, OWNER, "Only for me: my chemotherapy is at the clinic on floor 3")
    call(home, "remember", {"statement": "Owner's chemotherapy is at the clinic on floor 3", "about": "clinic",
                            "quote": "my chemotherapy is at the clinic on floor 3", "private": True}, run)  # fmt: skip
    told = comes(home)
    assert told["Owner"][0] == "Reminder: clinic: chemotherapy, take the bus"
    assert told["Member"][0] == "Reminder: clinic, take the bus"


AFRAID = {"statement": "Owner is afraid of the dentist", "about": "Owner", "private": True,
          "quote": "I am afraid of the dentist"}  # fmt: skip


def test_what_the_family_knows_of_is_no_secret_when_somebody_keeps_a_word_about_it(home):
    """Nobody may miss the dentist for what another says of the dentist in their own chat."""
    knows(home, "The dentist takes no cards")
    plans(home, "dentist, bring cash")
    call(home, "remember", AFRAID, says(home, OWNER, f"only for me: {AFRAID['quote']}"))
    assert comes(home)["Member"][0] == "Reminder: dentist, bring cash"


def test_what_a_paper_told_all_of_them_stays_when_another_says_something_alone(home):
    plans(home, "dentist, bring cash")
    home[0].conn.execute("UPDATE item SET source = 'document'")
    call(home, "remember", AFRAID, says(home, OWNER, f"only for me: {AFRAID['quote']}"))
    assert comes(home)["Member"][0] == "Reminder: dentist, bring cash"


def test_words_given_to_the_plan_after_the_forgetting_stay(home):
    room = knows(home)
    plan = plans(home)
    forgets(home, room)
    run = says(home, OWNER, "call it dentist, room 7, new entrance")
    call(home, "plan", {"id": plan["id"], "text": "dentist, room 7, new entrance"}, run)
    assert comes(home)["Owner"][0] == "Reminder: dentist, room 7, new entrance"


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


def test_another_who_cancels_it_does_not_say_it_to_its_author(home):
    room = knows(home)
    plan = plans(home)
    forgets(home, room)
    call(home, "drop", {"id": plan["id"]}, says(home, MEMBER, "drop the dentist"))
    rows = home[0].conn.execute("SELECT payload FROM outbound WHERE chat_id = ?", (OWNER,)).fetchall()
    told = [json.loads(row[0])["text"] for row in rows]
    assert any("dentist" in one for one in told)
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
        ("dentist, office number 7", "dentist"),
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
         "dentist, 89,90 euro in cash", "dentist, in cash"),
        ("The number of the dentist is 0176 1234567", {"field": "number", "what": "phone", "value": "0176 1234567"},
         "call the dentist, +49 176 123 45 67, about the tooth", "call the dentist, about the tooth"),
        ("The number of the dentist is 0176 1234567", {"field": "number", "what": "phone", "value": "0176 1234567"},
         "call the dentist +49 176 1234567", "call the dentist"),
        ("The rent of the flat is 1.200,00 euro", {"field": "number", "what": "rent", "value": "1.200,00"},
         "pay for the flat, 1200 euro", "pay for the flat"),
    ],
)  # fmt: skip
def test_words_days_and_sums(home, statement, more, text, left):
    fact = knows(home, statement, **more)
    at = home[0].ticking.now
    forgets(home, fact)
    assert set_before.Unsaid(home[0].conn, "owner", home[0].clock()).left(text, at) == left

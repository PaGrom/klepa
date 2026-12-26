"""#1009: one thing said in one message has one space. A fact kept for one person alone is not written where the family
reads it by the same message, whichever call comes first, and what Klepa is told to say of it is true."""

from __future__ import annotations

import json
from datetime import date

import pytest

from klepa_core.host import matter_tools, one_space
from klepa_core.host.asked import MARK, marked
from klepa_core.host.tools import ToolRefused
from klepa_core.knowledge import Said
from klepa_core.still_says import gives_away, says_all
from test_filing_turn import fb  # noqa: F401  (a fixture)
from test_memory_tools import MEMBER, OWNER, call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_one_matter import filed, things
from test_plan_tools import box  # noqa: F401  (a fixture)

RING = {"statement": "Nora is giving a ring for the birthday", "quote": "I am giving a ring for the birthday"}
SAID = "remember, I am giving a ring for the birthday"
BOILER = {  # "at home": a word they did not say, so Core's caution holds (#1034)
    "statement": "the boiler at home was serviced on 2026-05-12",
    "quote": "the boiler was serviced on 12.05.2026",
    "about": "boiler",
    "field": "date",
    "value": "2026-05-12",
}
SERVICED = "remember: the boiler was serviced on 12.05.2026"


@pytest.fixture
def home(box):  # noqa: F811
    """A family matter each, made by the other member; and the owner was just shown something of their own."""
    turn(box, MEMBER, "other", "make them", 1)
    birthday = call(box, "matter", {"title": "Felix's birthday", "notes": "Guests at 18:00"}, "other")["id"]
    boiler = call(box, "matter", {"title": "Boiler", "notes": "Repair man: Otto"}, "other")["id"]
    turn(box, OWNER, "before", "remember only for me: the code of my locker is 4471", 2)
    own = {"statement": "the code of the locker is 4471", "quote": "the code of my locker is 4471", "private": True}
    call(box, "remember", own, "before")
    call(box, "recall", {"mine": True}, "before")
    return box, birthday, boiler


def said(home, text, run="run-1", message=10):
    turn(home[0], OWNER, run, text, message)
    return lambda tool, params: call(home[0], tool, params, run)


def refused(ask, tool, params):
    with pytest.raises(ToolRefused) as caught:
        ask(tool, params)
    return str(caught.value)


def family(home):
    """All that the other member reads, in one text."""
    box = home[0]  # noqa: F811
    run = f"look-{box[0].conn.execute('SELECT COUNT(*) FROM host_run').fetchone()[0]}"
    turn(box, MEMBER, run, "what do we have?", 900 + int(run[5:]))
    shown = [call(box, "matters", {}, run), call(box, "recall", {}, run)]
    rows = box[0].conn.execute("SELECT id FROM matter WHERE space_id = 'shared' AND state = 'open'").fetchall()
    shown += [call(box, "matters", {"id": f"m{row[0]}"}, run) for row in rows]
    return json.dumps(shown, ensure_ascii=False)


# ---- remember first --------------------------------------------------------------------------------------------------
def test_a_new_matter_that_tells_it_is_theirs_too(home):
    ask = said(home, SERVICED)
    assert ask("remember", BOILER)["space"] == "personal"
    made = ask("matter", {"title": "Boiler maintenance", "notes": "Serviced on 12 May 2026"})
    assert (made["status"], made["seen_by"]) == ("made", "only the person who writes to you")
    assert "only they see it" in made["say"]
    assert "maintenance" not in family(home)


@pytest.mark.parametrize("change", [{"notes": "Guests at 18:00. Present: a ring"}, {"title": "Birthday and the ring"}])
def test_the_present_is_not_written_where_the_family_reads_it(home, change):
    ask = said(home, SAID)
    ask("remember", RING)
    says = refused(ask, "matter", {"id": home[1]} | change)
    assert "“ring”" in says
    assert "tell them" in says  # when nothing remains of it, they hear that it was not put there
    assert "ring" not in family(home)
    assert ask("matter", {"id": home[1], "notes": "Guests at 19:00"})["status"] == "changed"  # the rest goes


def test_the_present_is_no_item_there_either(home):
    ask = said(home, SAID)
    ask("remember", RING)
    assert "“ring”" in refused(ask, "plan", {"text": "Pick up the ring", "matter": home[1], "date": "2027-02-20"})
    assert ask("plan", {"text": "Order the birthday cake", "matter": home[1]})["status"] == "planned"
    mine = ask("plan", {"text": "Pick up the ring"})
    assert "“ring”" in refused(ask, "plan", {"id": mine["id"], "matter": home[1]})
    assert "ring" not in family(home)


def test_a_day_tells_it_beside_a_word_of_it_alone(home):
    ask = said(home, SERVICED)
    ask("remember", BOILER)
    assert "2026-05-12" in refused(ask, "matter", {"id": home[2], "notes": "Repair man: Otto. Last time: 12 May 2026"})
    assert "2026-05-12" in refused(ask, "plan", {"text": "Done by Otto", "matter": home[2], "date": "2026-05-12"})
    assert ask("matter", {"id": home[1], "notes": "Guests at 18:00 on 12 May 2026"})["status"] == "changed"


def test_a_fact_known_already_is_looked_at_as_well(home):
    said(home, SAID)("remember", RING)
    ask = said(home, "remember, I am giving a ring for the birthday!", "run-2", 11)
    again = ask("remember", RING)
    assert (again["status"], again["space"]) == ("same", "personal")
    assert "this person alone" in again["say"]
    assert "“ring”" in refused(ask, "matter", {"id": home[1], "notes": "Present: a ring"})


def test_a_same_fact_is_known_by_the_new_words_too(home):
    price = {"about": "present", "field": "number", "value": "500"}
    said(home, "the present costs 500")("remember", {"statement": "the present costs 500",
                                                     "quote": "the present costs 500"} | price)  # fmt: skip
    ask = said(home, "the necklace costs 500", "run-2", 11)
    ask("remember", {"statement": "the necklace costs 500", "quote": "the necklace costs 500"} | price)
    assert "“necklace”" in refused(ask, "matter", {"id": home[1], "notes": "Buy a necklace"})


def test_a_fact_for_everyone_stops_nothing(home):
    said(home, SAID)("remember", RING)
    ask = said(home, "remember the ring for everyone: I am giving a ring for the birthday", "run-2", 11)
    assert ask("remember", RING | {"for_everyone": True})["space"] == "shared"
    assert ask("matter", {"id": home[1], "notes": "Present: a ring"})["status"] == "changed"


def test_another_message_is_not_looked_at(home):
    """A matter written with nothing remembered is #1020."""
    said(home, SAID)("remember", RING)
    ask = said(home, "put the ring into the birthday's matter", "run-2", 11)
    assert ask("matter", {"id": home[1], "notes": "Present: a ring"})["status"] == "changed"


# ---- the matter or the item first ------------------------------------------------------------------------------------
def test_a_matter_made_before_goes_with_the_fact(home):
    ask = said(home, SERVICED)
    made = ask("matter", {"title": "Boiler maintenance", "notes": "Serviced on 12.05.2026"})
    assert made["seen_by"] == "the whole family"
    ask("plan", {"text": "Call for the next service", "matter": made["id"]})
    says = ask("remember", BOILER)["say"]
    assert f"{made['id']} (“Boiler maintenance”) is theirs alone too" in says
    assert "first that it is theirs alone" in says
    assert "maintenance" not in family(home)
    assert "next service" not in family(home)
    kept = home[0][0].conn.execute("SELECT DISTINCT space_id FROM item WHERE matter_id = ?", (int(made["id"][1:]),))
    assert [row[0] for row in kept] == ["personal:owner"]


def test_a_replay_hears_whose_the_matter_is_now(home):
    ask = said(home, SERVICED)
    params = {"title": "Boiler maintenance", "notes": "Serviced on 12.05.2026"}
    ask("matter", params)
    ask("remember", BOILER)
    box = home[0]  # noqa: F811
    box[0].conn.execute("UPDATE host_run SET run_id = 'dead' WHERE run_id = 'run-1'")
    box[0].conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT 'run-again', boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
        "registered_at, expires_at FROM host_run WHERE run_id = 'dead'"
    )
    again = call(box, "matter", params, "run-again")
    assert again["seen_by"] == "only the person who writes to you"
    assert not [key for key in again if key.startswith("_")]


def test_a_text_written_before_is_put_back(home):
    ask = said(home, SAID)
    ask("matter", {"id": home[1], "notes": "Guests at 19:00. Present: a ring"})
    says = ask("remember", RING)["say"]
    assert "Guests at 19:00. Present: a ring" in says  # so that the rest is written again
    assert "“ring”" in says
    assert "first that it is theirs alone" in says
    told = family(home)
    assert "ring" not in told
    assert "Guests at 18:00" in told


def test_an_identical_call_twice_keeps_the_way_back(home):
    ask = said(home, SERVICED)
    params = {"title": "Boiler maintenance", "notes": "Serviced on 12.05.2026"}
    assert ask("matter", params)["status"] == "made"
    assert ask("matter", params)["status"] == "already there"
    ask("remember", BOILER)
    assert "maintenance" not in family(home)


@pytest.mark.parametrize("when", ["since", "between"])
def test_a_text_another_member_changed_is_named_and_not_put_back(home, when):
    ask = said(home, SAID)
    ask("matter", {"id": home[1], "notes": "Present: a ring"})
    turn(home[0], MEMBER, "theirs", "add the cake", 30)
    call(home[0], "matter", {"id": home[1], "notes": "Present: a ring. Cake: Olga"}, "theirs")
    if when == "between":
        ask("matter", {"id": home[1], "notes": "Present: a ring. Cake: Olga. Balloons"})
    says = ask("remember", RING)["say"]
    assert f"the family reads it in {home[1]}" in says
    assert "never say that it is theirs alone" in says
    assert "first that it is theirs alone" not in says
    assert "ring" in family(home)  # the model takes it out: what else is there stays


def test_an_item_made_before_is_taken_out(home):
    ask = said(home, SAID)
    item = ask("plan", {"text": "Pick up the ring", "matter": home[1]})["id"]
    says = ask("remember", RING)["say"]
    assert f"{item} (“Pick up the ring”) is taken out of" in says
    assert "ring" not in family(home)
    row = home[0][0].conn.execute("SELECT matter_id, state FROM item WHERE id = ?", (int(item[1:]),)).fetchone()
    assert tuple(row) == (None, "open")


def test_a_thing_that_was_there_is_not_taken_out_for_one_more_reminder_of_it(home):
    """`plan` answers "planned" for an extra time of a thing that is there already."""
    earlier = said(home, "put the ring order into the birthday's matter", "early", 5)
    order = {"text": "Order the rings", "date": "2027-01-15"}  # today
    thing = earlier("plan", order | {"matter": home[1], "remind": [{"time": "12:00"}]})["id"]
    ask = said(home, SAID + ", and remind me of the order right now")
    again = ask("plan", order | {"remind": [{"time": "now"}, {"time": "15:00"}]})
    assert (again["status"], again["id"]) == ("planned", thing)
    assert f"the family reads it in {thing}" in ask("remember", RING)["say"]
    assert "Order the rings" in family(home)


def test_an_item_that_reminds_the_other_member_stays_and_is_named(home):
    ask = said(home, SAID + ", remind Felix")
    made = ask("plan", {"text": "Pick up the ring", "matter": home[1], "date": "2027-02-20",
                        "remind": [{"time": "12:00", "for": "member"}]})  # fmt: skip
    says = ask("remember", RING)["say"]
    assert f"the family reads it in {made['id']}" in says
    assert "first that it is theirs alone" not in says


def test_a_new_matter_with_the_other_members_reminder_is_not_moved(home):
    ask = said(home, SAID + ", remind Felix")
    made = ask("matter", {"title": "The ring"})["id"]
    ask("plan", {"text": "Go to the jeweller", "matter": made, "date": "2027-02-20",
                 "remind": [{"time": "12:00", "for": "member"}]})  # fmt: skip
    assert f"the family reads it in {made}" in ask("remember", RING)["say"]


# ---- whoever else is told --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("first", ["remember", "plan"])
def test_a_loose_item_for_the_other_member_is_their_order_and_said(home, first):
    ask = said(home, SAID + ", remind Felix of the ring")
    plan = {"text": "Pick up the ring", "date": "2027-02-20", "remind": [{"time": "12:00", "for": "member"}]}
    if first == "remember":
        ask("remember", RING)
        says = ask("plan", plan)["say"]
    else:
        ask("plan", plan)
        says = ask("remember", RING)["say"]
        assert "first that it is theirs alone" not in says
    assert "reads it too" in says


# ---- the family has it already ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("fact", [RING, BOILER])
def test_what_the_family_has_is_not_kept_a_second_time(box, fact):  # noqa: F811
    turn(box, OWNER, "first", f"remember, {fact['quote']}", 1)
    shared = call(box, "remember", fact, "first")
    assert shared["space"] == "shared"
    turn(box, OWNER, "before", "remember only for me: the code of my locker is 4471", 2)
    own = {"statement": "the code of the locker is 4471", "quote": "the code of my locker is 4471", "private": True}
    call(box, "remember", own, "before")
    call(box, "recall", {"mine": True}, "before")
    turn(box, OWNER, "run-1", f"remember, {fact['quote']}", 10)
    again = call(box, "remember", fact)
    assert (again["status"], again["space"], again["fact"]) == ("same", "shared", shared["fact"])
    asked = call(box, "remember", fact | {"private": True})
    assert asked["space"] == "personal"
    assert f"the family's memory has this already ({shared['fact']}" in asked["say"]


# ---- the stored answers ----------------------------------------------------------------------------------------------
def test_no_answer_shows_what_core_keeps_for_the_way_back(home):
    ask = said(home, SAID)
    answers = [
        ask("matter", {"id": home[1], "notes": "Guests at 20:00"}),
        ask("plan", {"text": "Order the cake", "matter": home[1]}),
        ask("remember", RING),
    ]
    assert not [key for answer in answers for key in answer if key.startswith("_")]


# ---- which words tell ------------------------------------------------------------------------------------------------
def test_which_words_give_a_fact_away():
    ring = Said("Nora is giving a ring for Felix's birthday", "I am giving a ring for the birthday")
    assert gives_away("Present: a ring", "", ring, ("Nora", "Felix")) == ["ring"]
    assert gives_away("Two rings", "", ring, ()) == ["rings"]
    assert gives_away("Bring the cake to Felix", "", ring, ("Nora", "Felix")) == []
    assert gives_away("Birthday: guests at 19:00", "Felix's birthday", ring, ("Nora", "Felix")) == []
    hat = Said("a hat for the birthday", "I am giving a hat for the birthday")
    assert gives_away("Present: a hat", "", hat, ()) == ["hat"]
    assert gives_away("Milk and bread for the week", "", hat, ()) == []
    cars = Said("Nora sold the cars", "I sold my cars")
    assert gives_away("Buy carpets", "", cars, ()) == []
    pin = Said("the safe code is 4821", "The safe code is 4821")
    assert gives_away("Pin 4821", "", pin, ()) == ["4821"]
    room = Said("the room is 7", "my room is 7", "number", "7")
    assert gives_away("7 rolls for Sunday", "", room, ()) == []
    assert gives_away("Number 7", "The room", room, ()) == ["7"]
    clinic = Said("the clinic visit is on 2026-12-22", "my clinic visit is on 22 December 2026", "date", "2026-12-22")
    assert gives_away("Bins out: 22 December", "", clinic, ()) == []
    assert gives_away("Next time: 22 December", "Clinic", clinic, ()) == ["2026-12-22"]


def test_the_words_for_who_sees_it_are_the_same():
    assert one_space.ALONE == matter_tools.ALONE


# ---- a filing's matter, a press that is waited for, a record ---------------------------------------------------------
def shown(box):  # noqa: F811
    """The owner was just shown something of their own."""
    store(box[0].conn, "ev-own", "owner", "own.pdf", private=True)
    turn(box, OWNER, "before", "remember only for me: the code of my locker is 4471", 2)
    own = {"statement": "the code of the locker is 4471", "quote": "the code of my locker is 4471", "private": True}
    call(box, "remember", own, "before")
    call(box, "recall", {"mine": True}, "before")


def test_the_familys_paper_stays_in_the_familys_matter(fb):  # noqa: F811
    """`matter` says "made" too when it takes over what the filing of the paper made (#981)."""
    thing = filed(fb)
    shown(fb)
    turn(fb, OWNER, "run-1", SAID, 10)
    taken = call(fb, "matter", {"title": "The ring", "records": ["r1"]})
    assert (taken["status"], taken["id"]) == ("made", thing)
    says = call(fb, "remember", RING)["say"]
    assert "It said “The ring”" in says
    assert things(fb) == [(thing, "Payment", ["r1"])]
    assert fb[0].conn.execute("SELECT DISTINCT space_id FROM matter").fetchall()[0][0] == "shared"


def test_a_matter_the_filings_own_was_joined_into_is_named(fb):  # noqa: F811
    filed(fb)
    shown(fb)
    turn(fb, OWNER, "run-1", SAID, 10)
    mine = call(fb, "matter", {"title": "The ring"})["id"]
    assert "one thing" in call(fb, "matter", {"id": mine, "records": ["r1"]})["note"]
    assert f"the family reads it in {mine}" in call(fb, "remember", RING)["say"]


def test_a_filing_neither_looks_nor_leaves_a_key(fb):  # noqa: F811
    filed(fb)
    assert not fb[0].conn.execute("SELECT 1 FROM host_tool_effect WHERE result LIKE '%_was%'").fetchall()


def test_a_reminder_that_waits_for_a_press_is_another_members_too(home):
    store(home[0][0].conn, "letter", "owner", "Shop.pdf")
    read_as(home[0][0].conn, "letter", "The shop opens at ten")
    ask = said(home, SAID)
    ask("get", {"id": "letter"})  # what a paper may have asked for, the person confirms
    made = ask("matter", {"title": "The ring"})["id"]
    for_felix = [{"time": "12:00", "for": "member"}]
    waits = ask("plan", {"text": "Go to the jeweller", "matter": made, "date": "2027-02-20", "remind": for_felix})
    assert waits["reminders"][0]["status"] == "waits_for_the_persons_button"
    assert f"the family reads it in {made}" in ask("remember", RING)["say"]


def test_an_item_changed_before_is_named(home):
    earlier = said(home, "order the cake", "early", 5)
    thing = earlier("plan", {"text": "Order the cake", "matter": home[1]})["id"]
    ask = said(home, SAID)
    ask("plan", {"id": thing, "text": "Order the cake and the ring"})
    assert f"the family reads it in {thing}" in ask("remember", RING)["say"]


def test_what_is_private_of_a_family_paper_is_not_written_there_either(home):
    """#739, #944: asked for one person alone from a letter of the family."""
    conn = home[0][0].conn
    store(conn, "letter", "owner", "Clinic.pdf")
    read_as(conn, "letter", "Please go to the green pavilion on 20 February")
    ask = said(home, "remember only for me where in the clinic I have to go")
    ask("remember", {"statement": "Nora goes to the green pavilion", "quote": "go to the green pavilion",
                     "record": "letter", "private": True})  # fmt: skip
    assert "“green”" in refused(ask, "matter", {"id": home[1], "notes": "Clinic: green pavilion"})


# ---- what Klepa hears before she writes ------------------------------------------------------------------------------
def test_no_answer_that_says_who_sees_it_ends_the_turn(home):
    """`answer_now` lets the words written before the answers go out; these answers have something to say."""
    ask = said(home, SERVICED)
    kept = ask("remember", BOILER)
    assert MARK not in marked("remember", BOILER, kept)
    made = {"title": "Boiler maintenance", "notes": "Serviced on 12 May 2026"}
    assert MARK not in marked("matter", made, ask("matter", made))


# ---- what the review of the code found -------------------------------------------------------------------------------
BIRTHDAY = {"about": "Felix", "field": "date", "value": "2027-03-04"}


def test_a_day_the_family_knows_does_not_swallow_what_else_is_said_of_it(home):
    stand = home[0]
    turn(stand, MEMBER, "theirs", "remember: Felix's birthday is on 4 March 2027", 5)
    known = {"statement": "Felix's birthday is on 4 March 2027", "quote": "Felix's birthday is on 4 March 2027"}
    assert call(stand, "remember", known | BIRTHDAY, "theirs")["space"] == "shared"
    words = "on 4 March 2027 I am giving Felix a ring"
    ask = said(home, f"remember: {words}")
    kept = ask("remember", {"statement": f"Nora says: {words}", "quote": words} | BIRTHDAY)
    assert (kept["status"], kept["space"]) == ("remembered", "personal")
    assert "“ring”" in refused(ask, "matter", {"id": home[1], "notes": "Present: a ring"})


def test_a_shared_fact_of_the_same_sentence_lifts_nothing(fb):  # noqa: F811
    turn(fb, MEMBER, "theirs", "make a matter for my birthday", 5)
    matter = call(fb, "matter", {"title": "Felix's birthday"}, "theirs")["id"]
    words = "Felix's birthday is on 4 March, and only for me: I am giving a ring"
    turn(fb, OWNER, "run-1", words, 10)
    assert call(fb, "remember", {"statement": "Felix's birthday is on 4 March", "quote": words})["space"] == "shared"
    ring = {"statement": "Nora is giving a ring", "quote": words, "private": True}
    assert call(fb, "remember", ring)["space"] == "personal"
    with pytest.raises(ToolRefused, match="ring"):
        call(fb, "matter", {"id": matter, "notes": "Present: a ring"})


@pytest.mark.parametrize("what", ["a text", "a record", "an item", "an item's text"])
def test_a_new_matter_with_something_of_another_member_is_not_moved(home, what):
    stand = home[0]
    ask = said(home, SAID)
    made = ask("matter", {"title": "The ring"})["id"]
    thing = ask("plan", {"text": "Go to the jeweller", "matter": made})["id"]
    turn(stand, MEMBER, "theirs", "write it down", 30)
    if what == "a text":
        call(stand, "matter", {"id": made, "notes": "Otto wants 80 euro in cash"}, "theirs")
    elif what == "a record":
        store(stand[0].conn, "bill", "member", "Jeweller.pdf")
        call(stand, "matter", {"id": made, "records": ["bill"]}, "theirs")
    elif what == "an item":
        call(stand, "plan", {"text": "Pay Otto", "matter": made}, "theirs")
    else:
        call(stand, "plan", {"id": thing, "text": "Go to the jeweller, and pay Otto"}, "theirs")
    assert f"the family reads it in {made}" in ask("remember", RING)["say"]
    assert stand[0].conn.execute("SELECT space_id FROM matter WHERE id = ?", (int(made[1:]),)).fetchone()[0] == "shared"


def test_an_item_another_member_changed_since_is_not_taken_out(home):
    ask = said(home, SAID)
    thing = ask("plan", {"text": "Pick up the ring", "matter": home[1]})["id"]
    turn(home[0], MEMBER, "theirs", "and the cake", 30)
    call(home[0], "plan", {"id": thing, "text": "Pick up the ring and the cake"}, "theirs")
    assert f"the family reads it in {thing}" in ask("remember", RING)["say"]


DATED = {"statement": "Nora is giving a ring for the birthday on 20 February 2027",
         "quote": "I am giving a ring for the birthday on 20 February 2027"}  # fmt: skip


@pytest.mark.parametrize("known", ["in the notes", "of an item"])
@pytest.mark.parametrize("first", ["remember", "plan"])
def test_a_day_the_family_has_there_tells_nothing(home, known, first):
    earlier = said(home, "the party is on 20 February 2027", "early", 5)
    if known == "in the notes":
        earlier("matter", {"id": home[1], "notes": "Party on 20 February 2027"})
    else:
        earlier("plan", {"text": "Party", "date": "2027-02-20", "matter": home[1]})
    ask = said(home, f"remember, {DATED['quote']}")
    cake = {"text": "Cake delivery", "date": "2027-02-20", "matter": home[1]}
    answers = {}
    for tool in (first, "plan" if first == "remember" else "remember"):
        answers[tool] = ask(tool, cake if tool == "plan" else DATED)
    assert "Cake delivery" in family(home)
    assert "first that it is theirs alone" in answers["remember"]["say"]
    assert "Done with it" not in answers["remember"]["say"]


def test_a_day_nobody_knows_there_still_tells(home):
    ask = said(home, f"remember, {DATED['quote']}")
    ask("remember", DATED)
    assert "2027-02-20" in refused(ask, "plan", {"text": "Cake delivery", "date": "2027-02-20", "matter": home[1]})


@pytest.mark.parametrize("first", ["remember", "plan"])
def test_whoever_made_a_loose_item_reads_what_is_written_into_it(home, first):
    stand = home[0]
    turn(stand, MEMBER, "theirs", "remind Nora to buy a cake", 30)
    remind = {"date": "2027-02-20", "remind": [{"time": "12:00", "for": "owner"}]}
    cake = call(stand, "plan", {"text": "Buy a cake"} | remind, "theirs")["id"]
    ask = said(home, SAID)
    answers = {}
    for tool in (first, "plan" if first == "remember" else "remember"):
        answers[tool] = ask(tool, {"id": cake, "text": "Buy a cake and the ring"} if tool == "plan" else RING)
    second = answers["plan" if first == "remember" else "remember"]["say"]
    assert "Member reads it too" in second
    assert first == "remember" or "first that it is theirs alone" not in second


def test_an_item_is_named_or_mended_beside_its_matter(home):
    ask = said(home, SAID)
    ask("matter", {"id": home[1], "notes": "Present: a ring"})
    ask("matter", {"id": home[1], "notes": "Present: a ring. Balloons"})
    ask("plan", {"text": "Pick up the ring", "matter": home[1]})
    says = ask("remember", RING)["say"]
    assert "It said “Present: a ring. Balloons”" in says
    assert "is taken out of" in says
    assert "ring" not in family(home)
    assert "Guests at 18:00" in family(home)


def test_what_the_family_had_in_an_item_tells_nothing_in_the_notes(home):
    earlier = said(home, "order the rings", "early", 5)
    earlier("plan", {"text": "Order the rings", "matter": home[1]})
    ask = said(home, SAID)
    ask("matter", {"id": home[1], "notes": "Rings: ask Otto"})
    assert "Done with it" not in ask("remember", RING)["say"]
    assert "Rings: ask Otto" in family(home)


def test_a_small_one_right_now_goes_out_with_its_item(home):
    ask = said(home, SAID + ", and remind me right now")
    order = {"text": "Order the ring", "date": "2027-01-15"}  # today
    thing = ask("plan", order | {"matter": home[1], "remind": [{"time": "12:00"}]})["id"]
    ask("plan", order | {"remind": [{"time": "now"}]})
    assert f"{thing} (“Order the ring”) is taken out of" in ask("remember", RING)["say"]
    left = home[0][0].conn.execute("SELECT 1 FROM item WHERE matter_id = ?", (int(home[1][1:]),))
    assert left.fetchall() == []


def test_a_bill_of_the_household_is_looked_at_too(home):
    conn = home[0][0].conn
    conn.execute(
        "INSERT INTO item(space_id, created_by, text, todo, state, source, created_at, updated_at, kind, nudge) "
        "VALUES ('shared', 'owner', 'Electricity', 0, 'open', 'document', 1, 1, 'task', 1)"
    )
    bill = f"i{conn.execute('SELECT MAX(id) FROM item').fetchone()[0]}"
    ask = said(home, SAID)
    ask("remember", RING)
    assert "“ring”" in refused(ask, "plan", {"id": bill, "text": "Electricity, and the ring"})


def test_what_is_private_of_a_family_paper_is_taken_back(home):
    conn = home[0][0].conn
    store(conn, "letter", "owner", "Clinic.pdf")
    read_as(conn, "letter", "Please go to the green pavilion on 20 February")
    ask = said(home, "remember only for me where in the clinic I have to go")
    ask("matter", {"id": home[1], "notes": "Clinic: green pavilion"})
    kept = ask("remember", {"statement": "Nora goes to the green pavilion", "quote": "go to the green pavilion",
                            "record": "letter", "private": True})  # fmt: skip
    assert "It said “Clinic: green pavilion”" in kept["say"]
    assert "Guests at 18:00" in family(home)


@pytest.mark.parametrize("order", [("remember", "plan"), ("plan", "remember")])
def test_an_item_bound_to_the_kept_fact_tells_it(home, order):
    words = "remember, my passport ends on 20 February 2027"
    fact = {"statement": "the passport at home ends on 20 February 2027",
            "quote": "my passport ends on 20 February 2027",
            "about": "passport", "field": "date", "value": "2027-02-20"}  # fmt: skip
    key = said(home, words, "early", 5)("remember", fact)["fact"]
    ask = said(home, words)
    bound = {"text": "The day", "fact": key, "matter": home[1]}
    if order[0] == "remember":
        assert ask("remember", fact)["status"] == "same"
        assert "passport" in refused(ask, "plan", bound)
    else:
        thing = ask("plan", bound)["id"]
        assert f"{thing} (“The day”) is taken out of" in ask("remember", fact)["say"]


def test_the_stored_answers_say_how_it_is_now(home):
    ask = said(home, SAID)
    notes = {"id": home[1], "notes": "Present: a ring"}
    item = {"text": "Pick up the ring", "matter": home[1]}
    ask("matter", notes)
    ask("plan", item)
    ask("remember", RING)
    stored = [json.loads(row[0]) for row in home[0][0].conn.execute(
        "SELECT result FROM host_tool_effect WHERE tool != 'remember' ORDER BY rowid DESC LIMIT 2")]  # fmt: skip
    assert (stored[0]["matter"], stored[0]["seen_by"]) == (None, one_space.ALONE)
    assert stored[1]["say"] == one_space.SINCE


@pytest.mark.parametrize(
    ("kept", "text", "found"),
    [
        ("I am giving Felix a TV", "Present: a TV", ["tv"]),
        ("I am giving Felix a PS5", "Buy: PS5", ["ps5"]),
        ("the safe code is 1984", "Pin 1984", ["1984"]),
        ("my new number is 064 123 45 67", "Call 064 123 45 67", ["0641234567"]),
        ("my new number is 064 123 45 67", "Call +381 64 1234567", ["381641234567"]),
        ("pay to RS35 2600 0560 1001 6113 79", "RS35260005601001611379", ["35260005601001611379"]),
        ("we go away in 2027", "Taxes 2027", []),
        ("my locker code is 2027", "The locker: 2027", ["locker", "2027"]),
        ("my locker code is 4821", "Pin 4821 (3 tries)", ["4821"]),
        ("my locker code is 4821", "Flat 12 - 4821", ["4821"]),
        ("my salary is 120.000", "Budget: 120000", ["120000"]),
        ("my salary is 120,000", "Budget: 120.000", ["120000"]),
        ("my number is 064.123.45.67", "Call 064 1234567", ["0641234567"]),
        ("the bank says 20-45-67", "Sort code 20-45-67", ["204567"]),
        ("the bus is at 12.30", "Dinner 12.30", []),
        ("I am giving hats", "Halt here", []),
        ("I sell boats", "No need to boast", []),
        ("REMEMBER: THE KEY IS IN THE BOX", "Tea is in", []),
        ("GIVING A TV", "A cup of tea by the tv", []),
        ("the shop is open 10-12", "Repairs 10-12", []),
        ("the visit is on 12.05.2026 at 18:00", "Bins: 12.05.2026, 18:00", []),
        ("my doctor said to rest", "Ask what the teacher said", []),
        ("I bought a car", "Clean the carpet", []),
        ("we go by car", "We go shopping", []),
        ("I sing at the party", "Parcel for Otto", []),
        ("the contract is of May 2015", "Taxes of 2015", []),
        ("the visit is on 12/05/2026", "Bins: 12/05/2026", []),
    ],
)
def test_short_words_and_numbers(kept, text, found):
    given = gives_away(text, "", Said(kept, kept), ("Nora", "Felix"))
    assert [one.casefold() for one in given][: len(found) or None] == found


def test_a_number_or_a_day_known_there_tells_nothing():
    phone = Said("the number is 064 123 45 67", "my new number is 064 123 45 67")
    assert gives_away("Call 0641234567", "Otto: 064 123 45 67", phone, ()) == []
    party = Said("the birthday is on 2027-02-20", "the birthday is on 20 February 2027", "date", "2027-02-20")
    day = date(2027, 2, 20)
    assert gives_away("Hall: 20 February 2027", "Birthday", party, ()) == ["2027-02-20"]
    assert gives_away("Hall: 20 February 2027", "Birthday", party, (), known=[day]) == []


def test_what_the_family_has_in_its_memory_is_no_secret_for_a_matter(home):
    turn(home[0], MEMBER, "theirs", "remember: Nora is giving a ring for the birthday", 5)
    call(home[0], "remember", {"statement": RING["statement"], "quote": RING["statement"]}, "theirs")
    ask = said(home, SAID)
    assert (
        "the family's memory has this already" in ask("remember", {**RING, "quote": "a ring", "private": True})["say"]
    )
    assert ask("matter", {"id": home[1], "notes": "Present: a ring"})["status"] == "changed"


def test_a_loose_item_that_waits_for_a_press_is_named_too(home):
    store(home[0][0].conn, "letter", "owner", "Shop.pdf")
    read_as(home[0][0].conn, "letter", "The shop opens at ten")
    ask = said(home, SAID)
    ask("get", {"id": "letter"})
    for_felix = {"date": "2027-02-20", "remind": [{"time": "12:00", "for": "member"}]}
    waits = ask("plan", {"text": "Pick up the ring"} | for_felix)
    assert waits["reminders"][0]["status"] == "waits_for_the_persons_button"
    assert "Member reads it too" in ask("remember", RING)["say"]


def test_only_other_words_for_a_thing_of_that_day_tell_nothing(home):
    earlier = said(home, "the party is on 20 February 2027", "early", 5)
    thing = earlier("plan", {"text": "Party", "date": "2027-02-20", "matter": home[1]})["id"]
    ask = said(home, f"remember, {DATED['quote']}")
    ask("plan", {"id": thing, "text": "Party with music"})
    assert "first that it is theirs alone" in ask("remember", DATED)["say"]


def test_an_item_is_named_when_the_notes_cannot_be_put_back(home):
    ask = said(home, SAID)
    ask("matter", {"id": home[1], "notes": "Present: a ring"})
    thing = ask("plan", {"text": "Pick up the ring", "matter": home[1]})["id"]
    turn(home[0], MEMBER, "theirs", "add the cake", 30)
    call(home[0], "matter", {"id": home[1], "notes": "Present: a ring. Cake: Olga"}, "theirs")
    says = ask("remember", RING)["say"]
    assert f"the family reads it in {home[1]}" in says
    assert f"{thing} (“Pick up the ring”) is taken out of" in says


def test_an_item_told_to_both_right_now_is_not_taken_out(home):
    ask = said(home, SAID + ", and tell Felix and me right now to order it")
    order = {"text": "Order the ring", "date": "2027-01-15"}  # today
    thing = ask("plan", order | {"matter": home[1], "remind": [{"time": "12:00", "for": "both"}]})["id"]
    ask("plan", order | {"remind": [{"time": "now", "for": "member"}]})
    assert f"the family reads it in {thing}" in ask("remember", RING)["say"]


def test_a_loose_item_bound_to_the_fact_tells_whom_it_reminds(home):
    ask = said(home, "remember, my passport ends on 20 February 2027, and remind Felix")
    fact = {"statement": "the passport at home ends on 20 February 2027",
            "quote": "my passport ends on 20 February 2027",
            "field": "date", "value": "2027-02-20"}  # fmt: skip
    key = ask("remember", fact)["fact"]
    remind = [{"time": "12:00", "for": "member"}]
    assert "Member reads it too" in ask("plan", {"text": "The day", "fact": key, "remind": remind})["say"]


def test_a_thing_on_the_day_nobody_knew_is_taken_out(home):
    ask = said(home, f"remember, {DATED['quote']}")
    thing = ask("plan", {"text": "Cake delivery", "date": "2027-02-20", "matter": home[1]})["id"]
    assert f"{thing} (“Cake delivery”) is taken out of" in ask("remember", DATED)["say"]


@pytest.mark.parametrize("word", ["Embassy", "Consul"])
def test_a_fact_known_already_is_looked_for_by_its_old_words_and_the_new(home, word):
    date_of = {"about": "passport", "field": "date", "value": "2027-02-20"}
    old, new = "my passport ends on 20 February 2027, embassy", "my passport ends on 20 February 2027, consul"
    said(home, old, "early", 5)("remember", {"statement": old, "quote": old, "private": True} | date_of)
    ask = said(home, new)
    ask("matter", {"id": home[1], "notes": f"{word}: at ten"})
    kept = ask("remember", {"statement": new, "quote": new, "private": True} | date_of)
    assert kept["status"] == "same"
    assert f"It said “{word}: at ten”" in kept["say"]


def test_a_day_put_on_a_thing_there_or_brought_there_tells(home):
    earlier = said(home, "the cake", "early", 5)
    there = earlier("plan", {"text": "Cake", "matter": home[1]})["id"]
    loose = earlier("plan", {"text": "Delivery", "date": "2027-02-20"})["id"]
    ask = said(home, f"remember, {DATED['quote']}")
    ask("remember", DATED)
    assert "2027-02-20" in refused(ask, "plan", {"id": there, "date": "2027-02-20"})
    assert "2027-02-20" in refused(ask, "plan", {"id": loose, "matter": home[1]})


def test_a_bill_that_has_the_words_and_the_day_already_is_changed_freely(home):
    conn = home[0][0].conn
    conn.execute(
        "INSERT INTO item(space_id, created_by, text, on_date, todo, state, source, created_at, updated_at, kind, "
        "nudge) VALUES ('shared', 'owner', 'Birthday hall, ring road', '2027-02-20', 0, 'open', 'document', 1, 1, "
        "'task', 1)"
    )
    bill = f"i{conn.execute('SELECT MAX(id) FROM item').fetchone()[0]}"
    ask = said(home, f"remember, {DATED['quote']}")
    ask("remember", DATED)
    assert ask("plan", {"id": bill, "text": "Birthday hall, ring road, by card"})["status"] == "changed"


def test_what_the_family_knows_is_the_same_field_of_the_same_thing(home):
    stand = home[0]
    turn(stand, MEMBER, "theirs", "remember: Felix's birthday is on 4 March 2027; the code is new", 5)
    known = {"statement": "Felix's birthday is on 4 March 2027", "quote": "Felix's birthday is on 4 March 2027"}
    shared = call(stand, "remember", known | BIRTHDAY, "theirs")["fact"]
    ask = said(home, "remember: on 4 March 2027 is Felix's birthday. Birthday on 4 March 2027")
    again = {"statement": "on 4 March 2027 is Felix's birthday",
             "quote": "on 4 March 2027 is Felix's birthday"}  # fmt: skip
    assert ask("remember", again | BIRTHDAY)["fact"] == shared
    other = {"statement": "Birthday on 4 March 2027", "quote": "Birthday on 4 March 2027"}
    assert ask("remember", other | BIRTHDAY | {"about": "Olga"})["space"] == "personal"


def test_the_same_words_with_another_value_are_another_fact(home):
    stand = home[0]
    turn(stand, MEMBER, "theirs", "remember: the hall costs as agreed, 300", 5)
    words = {"statement": "the hall costs as agreed", "about": "hall", "field": "number"}
    call(stand, "remember", words | {"quote": "the hall costs as agreed, 300", "value": "300"}, "theirs")
    knowledge = stand[0].knowledge
    assert len(knowledge.known_to_all("the hall costs as agreed", "hall", "number", "300")) == 1
    assert knowledge.known_to_all("the hall costs as agreed", "hall", "number", "400") == []


def test_a_matter_with_a_paper_of_the_family_stays_theirs(home):
    store(home[0][0].conn, "receipt", "owner", "Shop.pdf")
    ask = said(home, SAID)
    made = ask("matter", {"title": "The ring", "records": ["receipt"]})["id"]
    assert f"the family reads it in {made}" in ask("remember", RING)["say"]


@pytest.mark.parametrize("reads", ["the family", "Felix", "nobody new"])
def test_an_item_of_theirs_shown_to_others_by_this_message(home, reads):
    """Its words are not new, but whoever reads them now did not before."""
    earlier = said(home, "pick up the ring", "early", 5)
    thing = earlier("plan", {"text": "Pick up the ring", "date": "2027-02-20"})["id"]
    ask = said(home, SAID)
    shown = {
        "the family": {"matter": home[1]},
        "Felix": {"remind": [{"time": "12:00", "for": "member"}]},
        "nobody new": {"date": "2027-02-21"},
    }
    ask("plan", {"id": thing} | shown[reads])
    says = ask("remember", RING)["say"]
    wanted = {"the family": f"the family reads it in {thing}", "Felix": "Member reads it too",
              "nobody new": "first that it is theirs alone"}  # fmt: skip
    assert wanted[reads] in says
    assert reads == "nobody new" or "first that it is theirs alone" not in says


@pytest.mark.parametrize(
    ("known", "news"),
    [
        ("The dinner is on 4 March 2027", "The dinner on 4 March 2027 is with Member"),
        ("The party on 4 March 2027 is for Felix", "The party on 4 March 2027 is not for Felix"),
        ("The visit is on 4 March 2027", "The visit is on 4 March 2027 at 10:30"),
        ("The rent is due on 4 March 2027", "I could not pay the rent on 4 March 2027"),
        ("The parcel on 4 March 2027 is for Felix", "The parcel on 4 March 2027 is from Felix"),
    ],
)
def test_news_of_a_known_day_is_kept(home, known, news):
    of_it = {"about": "that day", "field": "date", "value": "2027-03-04"}
    turn(home[0], MEMBER, "theirs", f"remember: {known}", 5)
    call(home[0], "remember", {"statement": known, "quote": known} | of_it, "theirs")
    kept = said(home, f"remember: {news}")("remember", {"statement": news, "quote": news} | of_it)
    assert (kept["status"], kept["space"]) == ("remembered", "personal")


def test_the_familys_own_words_with_a_quote_that_says_more_are_no_known_fact(home):
    turn(home[0], MEMBER, "theirs", "remember: Felix's birthday is on 4 March 2027", 5)
    known = {"statement": "Felix's birthday is on 4 March 2027", "quote": "Felix's birthday is on 4 March 2027"}
    call(home[0], "remember", known | BIRTHDAY, "theirs")
    words = "on Felix's birthday, 4 March 2027, I am giving a ring"
    ask = said(home, words)
    assert ask("remember", known | BIRTHDAY | {"quote": words, "private": True})["space"] == "personal"
    assert "ring" in refused(ask, "matter", {"id": home[1], "notes": "Present: a ring"})


def test_a_year_of_now_and_a_number_in_groups_beside_what_is_there():
    code = Said("the locker code is 2027", "my locker code is 2027")
    assert gives_away("Now 2027", "Locker", code, ()) == ["2027"]
    assert gives_away("Now 2027", "Locker 2027", code, ()) == []
    assert gives_away("Now 2031", "Locker", code, ()) == []
    bank = Said("pay to 2600 0560 1001", "pay to 2600 0560 1001")
    assert gives_away("Account 2600 0560 1001", "", bank, ()) == ["260005601001"]  # once, and not each group


def test_a_day_with_a_nought_is_the_same_day():
    assert says_all("The visit is on 4 March", "The visit is on 04 March")
    assert not says_all("The visit is on 5 March", "The visit is on 04 March")

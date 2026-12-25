"""#1009: one thing said in one message has one space. A fact kept for one person alone is not written where the family
reads it by the same message, whichever call comes first, and what Klepa is told to say of it is true."""

from __future__ import annotations

import json

import pytest

from klepa_core.host import matter_tools, one_space
from klepa_core.host.asked import MARK, marked
from klepa_core.host.tools import ToolRefused
from klepa_core.knowledge import Said
from klepa_core.still_says import gives_away
from test_filing_turn import fb  # noqa: F401  (a fixture)
from test_memory_tools import MEMBER, OWNER, call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_one_matter import filed, things
from test_plan_tools import box  # noqa: F401  (a fixture)

RING = {"statement": "Nora is giving a ring for the birthday", "quote": "I am giving a ring for the birthday"}
SAID = "remember, I am giving a ring for the birthday"
BOILER = {
    "statement": "the boiler was serviced on 2026-05-12",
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


@pytest.mark.parametrize("who", ["the other member", "this message"])
def test_a_text_changed_since_is_named_and_not_put_back(home, who):
    ask = said(home, SAID)
    ask("matter", {"id": home[1], "notes": "Present: a ring"})
    if who == "the other member":
        turn(home[0], MEMBER, "theirs", "add the cake", 30)
        call(home[0], "matter", {"id": home[1], "notes": "Present: a ring. Cake: Olga"}, "theirs")
    else:
        ask("matter", {"id": home[1], "notes": "Present: a ring. Balloons"})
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

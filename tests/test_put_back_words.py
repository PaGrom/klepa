"""#1062: what a person had taken out without a question comes back without one. #1071: in a turn that read their mail,
what the message itself has hidden may leave a saved text, and nothing else."""

import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from klepa_core.still_says import lost_just_it
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_kept_out_of_sight import FACT, MINE, letter, of
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_private_leaves_the_thing import BOTH, ONLY_ME, VISIT
from test_tools import NOW, store

WITHOUT = "Dentist, bring the card"
SET_ANEW = "Name every reminder of it with remind"


def said(fb):  # noqa: F811
    return rows(fb[0].conn, "SELECT text, recipients, state FROM reminder ORDER BY id")


def waiting(fb):  # noqa: F811
    return rows(fb[0].conn, "SELECT COUNT(*) FROM pending_reminder")[0][0]


@pytest.fixture
def visit(fb):  # noqa: F811
    """A letter's appointment that reminds both, its room the owner's alone since run-1; (its id, the family's fact)."""
    [shared] = letter(fb, FACT)
    item = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    call(fb, "get", {"id": "ev-doc"})  # the talk has read a letter: from now on new words for Member want a press
    call(fb, "remember", MINE)
    call(fb, "plan", {"id": item, "text": WITHOUT})
    assert [row[0] for row in said(fb)] == [WITHOUT]
    return item, shared


def back(fb, shared, run="run-2", message=11, words="Put it back"):  # noqa: F811
    turn(fb, OWNER, run, words, message)
    return call(fb, "forget", {"item": shared, "undo": True}, run_id=run)


def test_put_back_the_reminder_has_its_words_again_at_once(fb, visit):  # noqa: F811
    item, shared = visit
    was = said(fb)
    back(fb, shared)
    answer = call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")
    assert answer["status"] == "changed"
    assert "_was" not in answer
    assert said(fb) == [(VISIT["text"], was[0][1], was[0][2])]
    assert waiting(fb) == 0


def test_also_by_a_later_message_and_twice(fb, visit):  # noqa: F811
    item, shared = visit
    back(fb, shared)
    turn(fb, OWNER, "run-3", "and in the calendar?", 12)
    call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-3")
    turn(fb, OWNER, "run-4", ONLY_ME, 13)
    call(fb, "remember", MINE, run_id="run-4")
    call(fb, "plan", {"id": item, "text": WITHOUT}, run_id="run-4")
    back(fb, shared, "run-5", 14)
    call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-5")
    assert [row[0] for row in said(fb)] == [VISIT["text"]]
    assert waiting(fb) == 0


@pytest.mark.parametrize(
    "text", ["Dentist, room 12, bring the card and 100 euro", "Dentist, room 13, bring the card", "Pay account 1234"]
)
def test_any_other_words_still_wait_for_a_press(fb, visit, text):  # noqa: F811
    item, shared = visit
    back(fb, shared)
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": text}, run_id="run-2")


def test_nor_before_the_family_has_it_again(fb, visit):  # noqa: F811
    item, _ = visit
    turn(fb, OWNER, "run-2", "what does the letter say?", 11)
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")


def test_nor_when_another_fact_was_put_back(fb):  # noqa: F811
    card = of("ev-doc", "Bring the insurance card", field="other", value="insurance card")
    room, other = letter(fb, FACT, card, words="the room and the insurance card only for me")
    item = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    call(fb, "get", {"id": "ev-doc"})
    call(fb, "remember", MINE)
    call(fb, "plan", {"id": item, "text": WITHOUT})
    turn(fb, OWNER, "run-2", "the card too, only for me", 11)
    assert other in call(fb, "remember", card | {"private": True}, run_id="run-2")["say"]
    back(fb, other, "run-3", 12)
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-3")
    assert room


def test_nor_for_somebody_it_did_not_remind(fb, visit):  # noqa: F811
    item, shared = visit
    fb[0].conn.execute("UPDATE reminder SET recipients = '[\"member\"]'")
    back(fb, shared)
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")


def test_nor_once_the_answers_are_gone(fb, visit):  # noqa: F811
    """They are kept for a week; then it costs a press, as before."""
    item, shared = visit
    back(fb, shared)
    fb[0].conn.execute("DELETE FROM host_tool_effect WHERE tool = 'plan'")
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")


def hide_again(fb, run, message):  # noqa: F811
    turn(fb, OWNER, run, ONLY_ME, message)
    call(fb, "remember", MINE, run_id=run)


@pytest.mark.parametrize("text_back", [True, False])
def test_nor_once_it_is_kept_from_them_again(fb, visit, text_back):  # noqa: F811
    """An undo of before opens nothing: the family does not have it now."""
    item, shared = visit
    back(fb, shared)
    if text_back:
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")
    hide_again(fb, "run-3", 12)
    if text_back:
        call(fb, "plan", {"id": item, "text": WITHOUT}, run_id="run-3")
    turn(fb, OWNER, "run-4", "what does the letter say?", 13)
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-4")
    assert said(fb)[0][0] == WITHOUT


def test_an_old_press_does_not_serve_again(fb, visit):  # noqa: F811
    """They kept it once more since; then a letter has the model put it back."""
    item, shared = visit
    back(fb, shared)
    call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")
    hide_again(fb, "run-3", 12)
    fb[0].clock = lambda: NOW + 60
    call(fb, "plan", {"id": item, "text": WITHOUT}, run_id="run-3")
    back(fb, shared, "run-4", 13, words="what does the letter say?")
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-4")


def test_nor_once_it_is_forgotten(fb, visit):  # noqa: F811
    item, shared = visit
    back(fb, shared)
    turn(fb, OWNER, "run-3", "forget the room", 12)
    call(fb, "forget", {"item": shared}, run_id="run-3")
    turn(fb, OWNER, "run-4", "what does the letter say?", 13)
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-4")


def test_nor_when_they_did_not_ask_for_it_back(fb, visit):  # noqa: F811
    """A letter may have the model put it back; new words for Member then want the press, as ever."""
    item, shared = visit
    back(fb, shared, words="what does the letter say?")
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-2")


@pytest.mark.parametrize("asked", [True, False])
def test_a_bills_text_for_the_other_ones_mornings_too(fb, asked):  # noqa: F811
    """A household bill reminds the owner each morning by its text; Member keeps the room from them."""
    [shared] = letter(fb, FACT, sender="member")
    monthly = {"kind": "due", "nudge": True, "repeat": {"kind": "monthly", "day": 20}, "date": "2027-01-20"}
    turn(fb, OWNER, "made", "a bill", 8)
    call(fb, "matter", {"title": "House bills"}, run_id="made")
    item = call(fb, "plan", monthly | {"text": VISIT["text"], "matter": "m1"}, run_id="made")["id"]
    turn(fb, MEMBER, "run-m", ONLY_ME, 20)
    call(fb, "get", {"id": "ev-doc"}, run_id="run-m")
    call(fb, "remember", MINE, run_id="run-m")
    call(fb, "plan", {"id": item, "text": WITHOUT}, run_id="run-m")
    turn(fb, MEMBER, "run-n", "Put it back" if asked else "what does the letter say?", 21)
    call(fb, "forget", {"item": shared, "undo": True}, run_id="run-n")
    text = {"id": item, "text": VISIT["text"]}
    if asked:
        assert call(fb, "plan", text, run_id="run-n")["status"] == "changed"
    else:
        with pytest.raises(ToolRefused, match="Owner is reminded of this bill"):
            call(fb, "plan", text, run_id="run-n")


def test_nor_by_another_member(fb, visit):  # noqa: F811
    """Also when the reminder is theirs to change."""
    item, shared = visit
    fb[0].conn.execute("UPDATE reminder SET created_by = 'member'")
    back(fb, shared)
    turn(fb, MEMBER, "run-m", "what does the letter say?", 20)
    call(fb, "get", {"id": "ev-doc"}, run_id="run-m")
    with pytest.raises(ToolRefused, match=SET_ANEW):
        call(fb, "plan", {"id": item, "text": VISIT["text"]}, run_id="run-m")


# ---- #1071 -----------------------------------------------------------------------------------------------------------
NOTES = "Dentist at the old mill\nRoom 12, bring the card\nAsk about the 2 fillings"


def read_mail(fb, run="run-1"):  # noqa: F811
    fb[0].conn.execute(
        "INSERT INTO module_call(module_id, person_id, run_id, tool, args_sha256, outcome, bytes, at) "
        "VALUES ('mail', 'owner', ?, 'read', '', 'ok', 9, ?)",
        (run, NOW),
    )


def thing(fb, notes=NOTES, *, words=ONLY_ME, hide=True):  # noqa: F811
    """A family thing whose notes have the room; the owner's message about it, in a turn that has read their mail."""
    letter(fb, FACT, words=words)
    turn(fb, OWNER, "made", "make a thing of it", 9)
    item = call(fb, "matter", {"title": "Teeth", "notes": notes}, run_id="made")["id"]
    read_mail(fb)
    if hide:
        assert "is out of the family's memory" in call(fb, "remember", MINE)["say"]
    return item


def notes(fb):  # noqa: F811
    return rows(fb[0].conn, "SELECT notes FROM matter")[0][0]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (NOTES, NOTES.replace("Room 12, bring", "Bring")),
        ("Room 12\nAsk about the 2 fillings", "Ask about the 2 fillings"),
        (NOTES, NOTES.replace("Room 12, bring", "Bring") + "\nTake the bus"),  # words may be added, as before
    ],
)
def test_what_the_message_has_hidden_may_leave_the_notes(fb, before, after):  # noqa: F811
    item = thing(fb, before)
    call(fb, "matter", {"id": item, "notes": after})
    assert notes(fb) == after


@pytest.mark.parametrize(
    "after",
    [
        NOTES.replace("Room 12, bring the card", "Bring"),  # the card is no part of it
        NOTES.replace("\nAsk about the 2 fillings", ""),
        NOTES.replace("Room 12, bring the card\n", ""),
        NOTES.replace("Room 12, bring", "Room 13, bring"),
        NOTES.replace("Room 12, bring the card", "\u2611 Bring the card"),
        NOTES.replace("Room 12, bring the card", "The card bring"),
        "",
    ],
)
def test_and_nothing_else_may(fb, after):  # noqa: F811
    item = thing(fb)
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "matter", {"id": item, "notes": after})
    assert notes(fb) == NOTES


@pytest.mark.parametrize(
    ("line", "less"),
    [
        ("Pay the deposit 12 500 euro", "Pay the deposit 500 euro"),
        ("Pay the deposit 12.500 euro", "Pay the deposit 500 euro"),
        ("Take 12 drops a day", "Take drops a day"),
        ("Call the clinic: +381 12 345", "Call the clinic: +381 345"),
        ("Room 12, bring 12 photos", "Bring photos"),
        ("Garage code 12", "Garage code"),
        ("Dentist on 12 March at the mill", "Dentist on March at the mill"),
        ("12", ""),
        ("Room 12 500", "500"),
    ],
)
def test_the_same_short_number_of_something_else_stays(fb, line, less):  # noqa: F811
    """A letter could change a sum or a dose with it."""
    item = thing(fb, f"Teeth\n{line}")
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "matter", {"id": item, "notes": f"Teeth\n{less}"})


@pytest.mark.parametrize(
    ("line", "less"),
    [
        ("Room 12, bring 12 photos", "Bring 12 photos"),
        ("Dentist, in room 12", "Dentist"),
        ("Dentist, 2 fillings, room 12", "Dentist, 2 fillings"),
    ],
)
def test_and_its_own_goes(fb, line, less):  # noqa: F811
    item = thing(fb, f"Teeth\n{line}")
    call(fb, "matter", {"id": item, "notes": f"Teeth\n{less}"})
    assert notes(fb) == f"Teeth\n{less}"


def kept(core_db, statement, quote, field, value, about="garage"):
    """The family's fact, hidden or not, by its key."""
    conn = core_db[1]
    store(conn, "ev-1", "owner", "letter.pdf")
    conn.execute(
        "INSERT INTO entity(id, space_id, type, name, created_at, updated_at) VALUES ('e', 'shared', 'other', ?, 0, 0)",
        (about,),
    )
    conn.execute(
        "INSERT INTO fact(key, version, space_id, entity_id, statement, field_kind, field_value, source_kind, "
        "source_evidence_id, source_page, quote, status, derived_under_external, created_by, created_at) "
        "VALUES ('k', 1, 'shared', 'e', ?, ?, ?, 'record', 'ev-1', 1, ?, 'hidden', 0, 'owner', 0)",
        (statement, field, value, quote),
    )
    return conn


PRICE = ("The repair costs 1980 EUR", "Total 1.980,00 EUR", "amount:price", "1980 EUR")
DAY = ("The appointment is on 2027-01-20", "on 20.01.2027", "date", "2027-01-20")
CARIES = ("Tooth: caries", "caries", "diagnosis", "caries")
ROOM_12 = ("The visit is in room 12", "Room 12", "number:room", "12")
VISIT_COSTS = ("The visit costs 50 EUR", "50 EUR", "amount", "50 EUR")


@pytest.mark.parametrize(
    ("fact", "line", "less", "just_it"),
    [
        (PRICE, "Garage: repair 1 980 EUR, tyres", "Garage: repair, tyres", True),
        (PRICE, "Garage: 1.980,00 EUR, tyres", "Garage: tyres", True),
        (PRICE, "Garage 1980, tyres", "Garage, tyres", True),
        (PRICE, "Pay 21 980 EUR", "Pay", False),
        (PRICE, "Pay 11 980 EUR", "Pay 11", False),
        (DAY, "Dentist on 20.01.2027, card", "Dentist, card", True),
        (DAY, "Dentist, 20 January 2027", "Dentist", True),
        (DAY, "Dentist on 20 March", "Dentist on March", False),
        (DAY, "Pay 20 euro", "Pay euro", False),
        (VISIT_COSTS, "Give Nora 50 EUR for school", "Give Nora for school", False),
        (CARIES, "Tooth: caries, call", "Tooth, call", True),
        (CARIES, "Tooth: caries, 12 500 euro, call", "Tooth: euro, call", False),
        (CARIES, "Call 064 123 45 67 caries", "Call", False),
        (CARIES, "Tooth: caries, 20:30, card", "Tooth, card", False),
        (ROOM_12, "Dentist, room 12, card", "Dentist, card", True),
        (ROOM_12, "Dentist, room 12a, card", "Dentist, card", False),
    ],
)
def test_however_a_sum_or_a_day_is_written(core_db, fact, line, less, just_it):
    assert lost_just_it(kept(core_db, *fact), ["k"], line, less) is just_it


def test_nor_what_the_message_has_put_back_again(fb):  # noqa: F811
    item = thing(fb)
    [(key,)] = rows(fb[0].conn, "SELECT key FROM fact WHERE space_id = 'shared'")
    call(fb, "forget", {"item": f"fact:{key}", "undo": True})
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "matter", {"id": item, "notes": NOTES.replace("Room 12, bring", "Bring")})


def test_a_word_that_may_mean_something_else_is_no_wish(fb):  # noqa: F811
    item = thing(fb, words="what does the private clinic write?")
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "matter", {"id": item, "notes": NOTES.replace("Room 12, bring", "Bring")})


def test_nor_what_the_message_has_not_hidden(fb):  # noqa: F811
    item = thing(fb, hide=False)
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "matter", {"id": item, "notes": NOTES.replace("Room 12, bring", "Bring")})


def test_nor_when_only_the_letter_asks_for_it(fb):  # noqa: F811
    """The model hid it, but the person's own words ask for nothing of the kind."""
    item = thing(fb, words="what is new in my mail?")
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "matter", {"id": item, "notes": NOTES.replace("Room 12, bring", "Bring")})


def test_an_items_text_too(fb):  # noqa: F811
    letter(fb, FACT)
    item = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    read_mail(fb)
    call(fb, "remember", MINE)
    with pytest.raises(ToolRefused, match="is left out or changed"):
        call(fb, "plan", {"id": item, "text": "Dentist"})
    assert call(fb, "plan", {"id": item, "text": WITHOUT})["status"] == "changed"
    assert json.loads(said(fb)[0][1]) == ["owner", "member"]
    assert said(fb)[0][0] == WITHOUT

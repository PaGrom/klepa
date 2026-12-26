"""#1062: what a person had taken out without a question comes back without one. #1071: in a turn that read their mail,
what the message itself has hidden may leave a saved text, and nothing else."""

import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_kept_out_of_sight import FACT, MINE, letter, of
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_private_leaves_the_thing import BOTH, ONLY_ME, VISIT
from test_tools import NOW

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


def test_nor_by_another_member(fb, visit):  # noqa: F811
    item, shared = visit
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

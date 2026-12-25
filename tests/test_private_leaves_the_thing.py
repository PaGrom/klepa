"""#944: a fact of a family record kept private stood on in the text of the family's thing the same record made, while
Klepa said it was taken out of the family's memory. Now she is told where it stands, and may take just it out."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, read_as, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import sent
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_tools import store

LETTER = "Your appointment with the dentist. Room 12, second floor. Bring the insurance card."
VISIT = {"text": "Dentist, room 12, bring the card", "date": "2027-01-20", "time": "10:00", "todo": False}
BOTH = {"remind": [{"days_before": 1, "part": "evening"}]}
ROOM = {"record": "ev-doc", "page": 1, "statement": "The dentist is in room 12", "quote": "Room 12", "about": "dentist",
        "field": "number", "what": "room", "value": "12"}  # fmt: skip
ONLY_ME = "remember the room only for me, show it to nobody"


def paper(fb, *plans, private=False):  # noqa: F811
    """A letter to the family, and what its filing made; then the owner's message about it."""
    conn = fb[0].conn
    store(conn, "ev-doc", "owner", "letter.pdf", private=private)
    read_as(conn, "ev-doc", LETTER)
    filing_run(conn, "ev-doc")
    ids = [call(fb, "plan", plan, run_id="fil-1")["id"] for plan in plans]
    conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    turn(fb, OWNER, "run-1", ONLY_ME, 10)
    call(fb, "get", {"id": "ev-doc"})
    return ids


def test_it_is_told_which_family_thing_still_says_it(fb):  # noqa: F811
    [visit, _] = paper(fb, VISIT | BOTH, {"text": "Insurance card to take along", "date": "2027-01-20"} | BOTH)
    say = call(fb, "remember", ROOM | {"private": True})["say"]
    assert f"{visit} (“Dentist, room 12, bring the card”)" in say
    assert "Insurance" not in say
    assert "never say that it is out of the family's memory" in say


@pytest.mark.parametrize("said", [{"value": "room 12"}, {"field": None, "value": None, "what": None}])
def test_however_the_fact_was_given(fb, said):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    fact = {key: value for key, value in (ROOM | said).items() if value is not None}
    assert visit in call(fb, "remember", fact | {"private": True})["say"]


def test_a_thing_that_says_nothing_of_it_is_not_named(fb):  # noqa: F811
    paper(fb, VISIT | BOTH | {"text": "Dentist, bring the card"})
    assert "still" not in call(fb, "remember", ROOM | {"private": True})["say"].replace("still the family's", "")


def test_nor_is_one_that_is_the_persons_alone(fb):  # noqa: F811
    paper(fb, VISIT | BOTH)
    fb[0].conn.execute("UPDATE reminder SET recipients = '[\"owner\"]'")
    assert "“Dentist" not in call(fb, "remember", ROOM | {"private": True})["say"]


def test_the_notes_and_the_title_of_the_records_thing_too(fb):  # noqa: F811
    paper(fb)
    made = call(fb, "matter", {"title": "Teeth", "notes": "Room 12, second floor", "records": ["ev-doc"]})["id"]
    assert f"{made} (“Room 12, second floor”)" in call(fb, "remember", ROOM | {"private": True})["say"]


def test_the_familys_fact_forgotten_it_is_told_again(fb):  # noqa: F811
    """That is when Klepa said that it was out of the family's memory."""
    [visit] = paper(fb, VISIT | BOTH)
    shared = call(fb, "remember", ROOM)["fact"]
    assert visit in call(fb, "remember", ROOM | {"private": True})["say"]
    turn(fb, OWNER, "run-2", "yes, forget it there", 11)
    assert visit in call(fb, "forget", {"item": shared}, run_id="run-2")["say"]
    call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"}, run_id="run-2")
    call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    turn(fb, OWNER, "run-3", "no, forget it after all", 12)
    assert "say" not in call(fb, "forget", {"item": shared}, run_id="run-3")


@pytest.mark.parametrize("text", ["Dentist, bring the card", "Dentist. Bring the card"])
def test_to_take_just_it_out_costs_no_press(fb, text):  # noqa: F811
    """#793 asks for the press when a turn that read a letter gives another member new words; these are fewer."""
    [visit] = paper(fb, VISIT | BOTH)
    call(fb, "remember", ROOM | {"private": True})
    assert call(fb, "plan", {"id": visit, "text": text})["status"] == "changed"
    assert rows(fb[0].conn, "SELECT text FROM reminder") == [(text,)]
    assert "12" not in str(sent(fb, after=6 * 24 * 3600))


@pytest.mark.parametrize(
    "text", ["Pay account 1234", "Dentist", "Dentist, bring the card and 100 euro", "Dentist, room 13, bring the card"]
)
def test_any_other_text_still_does(fb, text):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    call(fb, "remember", ROOM | {"private": True})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": text})


def test_nor_may_it_be_taken_out_before_it_is_kept(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})


def test_another_members_private_fact_is_no_reason(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    turn(fb, MEMBER, "run-m", "keep the room to me", 20)
    call(fb, "remember", ROOM | {"private": True}, run_id="run-m")
    turn(fb, OWNER, "run-2", "what does the letter say?", 11)
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"}, run_id="run-2")


def test_a_reminder_another_member_set_keeps_its_words_till_the_press(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    fb[0].conn.execute("UPDATE reminder SET created_by = 'member'")
    call(fb, "remember", ROOM | {"private": True})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})


def test_the_day_of_a_thing_tells_a_private_date(fb):  # noqa: F811
    conn = fb[0].conn
    [visit] = paper(fb, VISIT | BOTH | {"text": "Dentist"})
    conn.execute("UPDATE evidence_text SET text = 'The dentist sees you on 20.01.2027.' WHERE evidence_id = 'ev-doc'")
    day = {"record": "ev-doc", "page": 1, "statement": "The dentist is on 2027-01-20", "quote": "on 20.01.2027",
           "about": "dentist", "field": "date", "value": "2027-01-20"}  # fmt: skip
    assert f"{visit} (“Dentist”)" in call(fb, "remember", day | {"private": True})["say"]


@pytest.mark.parametrize(("text", "named"), [("Go to room 12 with the card", True), ("Buy 12 eggs", False)])
def test_a_thing_nothing_ties_to_the_record(fb, text, named):  # noqa: F811
    """One made in the chat: by the words of the quote, not by a short number."""
    paper(fb)
    made = call(fb, "plan", {"text": text, "date": "2027-01-20"} | BOTH)["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    assert (made in call(fb, "remember", ROOM | {"private": True})["say"]) is named

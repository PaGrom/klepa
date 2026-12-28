"""#944: a fact of a family record kept private stood on in the text of the family's thing the same record made, while
Klepa said it was taken out of the family's memory. Now she is told where it stands, and may take just it out."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from klepa_core.knowledge import Said
from klepa_core.still_says import tells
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
    say = call(fb, "remember", ROOM | {"private": True})["say"]
    assert f"{made} (“Room 12, second floor”)" in say
    assert say.count(f"{made} (") == 1  # once, though this message wrote it too (#1009)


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


@pytest.mark.parametrize(
    ("text", "less"), [("Take 12 drops a day", "Take drops a day"), ("Pay 12 500 euro", "Pay 500 euro")]
)
def test_the_same_short_number_of_something_else_is_no_reason(fb, text, less):  # noqa: F811
    """#1071's review: the room is 12, and so are the drops."""
    [other] = paper(fb, {"text": text, "date": "2027-01-20"} | BOTH)
    call(fb, "remember", ROOM | {"private": True})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": other, "text": less})


def test_nor_may_it_be_taken_out_before_it_is_kept(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})


def test_another_members_private_fact_is_no_reason(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    turn(fb, MEMBER, "run-m", "keep the room to me", 20)
    kept = call(fb, "remember", ROOM | {"private": True}, run_id="run-m")
    assert "comes without it now" not in kept["say"]  # Owner sent the letter: nobody is kept from it (#1153)
    turn(fb, OWNER, "run-2", "what does the letter say?", 11)
    assert "room 12" in str(call(fb, "matters", {}, run_id="run-2"))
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


def test_a_fact_without_a_value_is_not_found_by_a_short_number_alone(fb):  # noqa: F811
    paper(fb)
    made = call(fb, "plan", {"text": "Buy 12 eggs", "date": "2027-01-20"} | BOTH)["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    bare = {"record": "ev-doc", "page": 1, "statement": "The dentist is in room 12", "quote": "Room 12, second floor"}
    assert made not in call(fb, "remember", bare | {"private": True})["say"]


def test_what_is_gone_or_the_persons_own_is_not_named(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    gone = call(fb, "matter", {"title": "Room 12 at the dentist"})["id"]
    own = call(fb, "matter", {"title": "My room 12", "private": True})["id"]
    fb[0].conn.execute("UPDATE matter SET state = 'removed' WHERE id = ?", (int(gone[1:]),))
    fb[0].conn.execute("UPDATE item SET state = 'cancelled'")
    say = call(fb, "remember", ROOM | {"private": True})["say"]
    assert [one for one in (visit, gone, own) if f"{one} (" in say] == []


@pytest.mark.parametrize(
    ("was", "text"), [("Dentist, room 12, card", "card"), ("Dentist, room 12, door 12", "Dentist, door 12")]
)
def test_the_things_own_name_stays_and_the_fact_goes_whole(fb, was, text):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH | {"text": was})
    call(fb, "remember", ROOM | {"private": True})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": text})


def test_the_small_word_before_it_goes_too(fb):  # noqa: F811
    """And who set the reminder stays known, so that another time of it is still theirs to set."""
    conn = fb[0].conn
    [visit] = paper(fb, VISIT | BOTH | {"text": "Dentist at room 12"})
    conn.execute("UPDATE reminder SET run_id = 'run-0'")
    call(fb, "remember", ROOM | {"private": True})
    assert call(fb, "plan", {"id": visit, "text": "Dentist"})["status"] == "changed"
    assert rows(conn, "SELECT text, run_id FROM reminder") == [("Dentist", "run-0")]


def test_a_private_fact_forgotten_since_is_no_reason(fb):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH)
    kept = call(fb, "remember", ROOM | {"private": True})["fact"]
    call(fb, "forget", {"item": kept})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": "Dentist"})
    call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})  # as everybody is told it now: no new text
    assert rows(fb[0].conn, "SELECT text, run_id FROM reminder") == [("Dentist, room 12, bring the card", "fil-1")]


def test_nor_is_a_fact_of_the_persons_own_record(fb):  # noqa: F811
    """Nobody asked there that the family should not know it."""
    [visit] = paper(fb, VISIT | BOTH)
    store(fb[0].conn, "ev-own", "owner", "own.pdf", private=True)
    read_as(fb[0].conn, "ev-own", LETTER)
    call(fb, "remember", ROOM | {"record": "ev-own"})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})


def test_another_members_private_thing_is_not_told(fb):  # noqa: F811
    """The review: their surprise was quoted to the very person."""
    paper(fb, VISIT | BOTH)
    turn(fb, MEMBER, "run-m", "a surprise party, only for me", 20)
    party = {"text": "Surprise party, room 12", "date": "2027-01-21", "private": True}
    hidden = call(fb, "plan", party | BOTH, run_id="run-m")["id"]
    say = call(fb, "remember", ROOM | {"private": True})["say"]
    assert "Surprise" not in say
    assert f"{hidden} (" not in say


@pytest.mark.parametrize(
    ("was", "text"),
    [
        ("Dentist, do not take aspirin before, room 12", "Dentist, take aspirin before"),
        ("Dentist, wait for the doctor at the door, room 12", "Dentist, wait the doctor door"),
    ],
)
def test_words_that_stand_apart_from_the_fact_stay(fb, was, text):  # noqa: F811
    [visit] = paper(fb, VISIT | BOTH | {"text": was})
    call(fb, "remember", ROOM | {"private": True, "statement": "The room is 12, do not be late"})
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):
        call(fb, "plan", {"id": visit, "text": text})


def test_a_reminder_with_older_words_is_named_too(fb):  # noqa: F811
    """One that waits for the press keeps the words it had (#793)."""
    [visit] = paper(fb, VISIT | BOTH)
    fb[0].conn.execute("UPDATE item SET text = 'Dentist, bring the card'")
    assert f"{visit} (“Dentist, room 12, bring the card”)" in call(fb, "remember", ROOM | {"private": True})["say"]
    fb[0].conn.execute("UPDATE reminder SET state = 'done', next_due = NULL")
    assert f"{visit} (" not in call(fb, "remember", ROOM | {"private": True})["say"]


# the walk of 0.3.91: the family's fact joined two things, and the model hid it between two calls of remember
MOVED = "Your appointment is moved to Wednesday, 20 January 2027, 11:30.\n\nRoom 7. Bring the insurance card."
JOINED = {"record": "ev-doc", "page": 1, "statement": "Bring the insurance card to the dentist and go to room 7",
          "quote": "Room 7. Bring the insurance card.", "about": "Klepa Test", "field": "number", "what": "room",
          "value": "7"}  # fmt: skip
MINE = {"record": "ev-doc", "page": 1, "quote": "20 January 2027, 11:30.\n\nRoom 7.", "about": "dentist",
        "field": "number", "what": "room", "value": "7", "private": True}  # fmt: skip
RENAMED = "Appointment at the dentist, room 7. Bring the insurance card."


def renamed(fb, visit):  # noqa: F811
    """A thing there already, which the filing of a letter gave the room in its name, and the family's joined fact."""
    conn = fb[0].conn
    store(conn, "ev-doc", "owner", "letter.pdf", private=False)
    read_as(conn, "ev-doc", MOVED)
    filing_run(conn, "ev-doc")
    call(fb, "plan", {"id": visit, "text": RENAMED}, run_id="fil-1")
    shared = call(fb, "remember", JOINED, run_id="run-0")["fact"]
    turn(fb, OWNER, "run-1", ONLY_ME, 11)
    call(fb, "get", {"id": "ev-doc"})
    return shared


def the_walk(fb, shared):  # noqa: F811
    with pytest.raises(ToolRefused, match="the statement holds a number the quote does not"):
        call(fb, "remember", MINE | {"statement": "On 20.01 the dentist is in room 7", "quote": "Room 7."})
    hidden = call(fb, "forget", {"item": shared})
    return hidden, call(fb, "remember", MINE | {"statement": "The dentist is in room 7"})


def test_a_familys_matter_is_the_familys_with_nobody_else_in_it_yet(fb):  # noqa: F811
    """The test install has one member: with no others to see it, neither call said a word."""
    fb[0].members = {OWNER: "owner"}
    turn(fb, OWNER, "run-0", "the dentist on 20 January at 11:30", 9)
    matter = call(fb, "matter", {"title": "Teeth"}, run_id="run-0")["id"]
    plan = {"text": "Dentist", "date": "2027-01-20", "time": "11:30", "matter": matter}
    visit = call(fb, "plan", plan | BOTH, run_id="run-0")["id"]
    hidden, kept = the_walk(fb, renamed(fb, visit))
    assert f"{visit} (“{RENAMED}”)" in hidden["say"]
    assert f"{visit} (“{RENAMED}”)" in kept["say"]


def loose(fb, day="2027-01-20"):  # noqa: F811
    turn(fb, OWNER, "run-0", "the dentist at 11:30, for both of us", 9)
    visit = call(fb, "plan", {"text": "Dentist", "date": day, "time": "11:30"} | BOTH, run_id="run-0")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    return visit


def test_a_thing_the_letter_only_gave_a_name(fb):  # noqa: F811
    """A filing that changes nothing but the words leaves no trace of it: the letter names the thing's day."""
    visit = loose(fb)
    hidden, kept = the_walk(fb, renamed(fb, visit))
    assert f"{visit} (“{RENAMED}”)" in hidden["say"]
    assert f"{visit} (“{RENAMED}”)" in kept["say"]


def test_a_short_number_on_a_day_the_letter_does_not_name_is_another_one(fb):  # noqa: F811
    """It is not asked to be changed; but it says the dentist's room, so it comes without it (#1153)."""
    visit = loose(fb, "2027-01-21")
    _, kept = the_walk(fb, renamed(fb, visit))
    still, _, without = kept["say"].partition("; what was set with it is due as before")
    assert f"{visit} (" not in still
    assert f"{visit} (“{RENAMED}”, from now on “Appointment at the dentist. Bring the insurance card.”)" in without


def test_the_other_half_of_a_joined_fact_stays_the_familys(fb):  # noqa: F811
    hidden, _ = the_walk(fb, renamed(fb, loose(fb)))
    assert "“Bring the insurance card to the dentist and go to room 7”" in hidden["rest"]
    rest = {"record": "ev-doc", "page": 1, "statement": "Bring the insurance card to the dentist",
            "quote": "Bring the insurance card.", "about": "Klepa Test"}  # fmt: skip
    assert call(fb, "remember", rest)["space"] == "shared"
    told = str(call(fb, "recall", {"about": "Klepa Test"}))
    assert "Bring the insurance card to the dentist" in told


def test_a_fact_of_the_persons_own_words_has_no_other_half(fb):  # noqa: F811
    turn(fb, OWNER, "run-1", "our door code is 4455", 9)
    own = call(fb, "remember", {"statement": "The door code is 4455", "quote": "our door code is 4455"})["fact"]
    assert "rest" not in call(fb, "forget", {"item": own})


@pytest.mark.parametrize(("space", "named"), [("shared", True), ("personal:owner", False)])
def test_a_matter_of_the_persons_own_is_not_the_familys(fb, space, named):  # noqa: F811
    turn(fb, OWNER, "run-0", "the dentist on 20 January at 11:30", 9)
    matter = call(fb, "matter", {"title": "Teeth"}, run_id="run-0")["id"]
    fb[0].conn.execute("UPDATE matter SET space_id = ?", (space,))
    plan = {"text": "Dentist", "date": "2027-01-20", "time": "11:30", "matter": matter}
    visit = call(fb, "plan", plan | BOTH, run_id="run-0")["id"]
    shared = renamed(fb, visit) if named else None
    if shared is None:  # a family letter's filing changes no thing of a person's own
        store(fb[0].conn, "ev-doc", "owner", "letter.pdf", private=False)
        read_as(fb[0].conn, "ev-doc", MOVED)
        fb[0].conn.execute("UPDATE item SET text = ?", (RENAMED,))
        turn(fb, OWNER, "run-1", ONLY_ME, 11)
    say = call(fb, "remember", MINE | {"statement": "The dentist is in room 7"})["say"]
    assert (f"{visit} (" in say) is named


def test_a_household_bill_is_the_familys_with_nobody_else_in_it_yet(fb):  # noqa: F811
    visit = loose(fb)
    shared = renamed(fb, visit)
    fb[0].members = {OWNER: "owner"}
    assert "say" not in call(fb, "forget", {"item": shared})
    call(fb, "forget", {"item": shared, "undo": True})
    fb[0].conn.execute("UPDATE item SET space_id = 'shared', nudge = 1, source = 'document'")
    turn(fb, OWNER, "run-2", "no, forget it after all", 12)
    assert visit in call(fb, "forget", {"item": shared}, run_id="run-2")["say"]


def test_a_letter_that_names_the_day_in_figures(fb):  # noqa: F811
    visit = loose(fb)
    shared = renamed(fb, visit)
    fb[0].conn.execute(
        "UPDATE evidence_text SET text = 'Your appointment: 20.01., 11:30. Room 7. Bring the insurance card.'"
    )
    call(fb, "forget", {"item": shared})
    mine = MINE | {"statement": "The dentist is in room 7", "quote": "Your appointment: 20.01., 11:30. Room 7."}
    assert visit in call(fb, "remember", mine)["say"]


def test_other_things_on_a_day_of_the_letter_keep_their_numbers(fb):  # noqa: F811
    """The review: "Take 7 drops" was named, and the model told to take the number out of it."""
    turn(fb, OWNER, "run-00", "for both of us", 8)
    others = {"Buy 7 rolls": "2027-01-20", "Take 7 drops": "2027-02-10", "Concert, row 7": "2027-03-01"}
    made = [call(fb, "plan", {"text": text, "date": day} | BOTH, run_id="run-00")["id"] for text, day in others.items()]
    visit = loose(fb)
    shared = renamed(fb, visit)
    fb[0].conn.execute("UPDATE evidence_text SET text = text || ' Then on 10.02. and 1 March 2027.'")
    hidden, kept = the_walk(fb, shared)
    for say in (hidden["say"], kept["say"]):
        assert [one for one in (visit, *made) if f"{one} (" in say] == [visit]
    day = {"statement": "The dentist is on 2027-01-20", "quote": "20 January 2027", "field": "date",
           "value": "2027-01-20"}  # fmt: skip
    turn(fb, OWNER, "run-2", "nor the day", 12)
    say = call(fb, "remember", {k: v for k, v in MINE.items() if k != "what"} | day, run_id="run-2")["say"]
    assert [one for one in made if f"{one} (" in say] == []


@pytest.mark.parametrize("statement", ["The dentist is in room seven, bring the card", "Bring the card, room 7"])
def test_what_they_keep_does_not_come_back_with_the_rest(fb, statement):  # noqa: F811
    """The review: under other words, by the quote that holds it."""
    the_walk(fb, renamed(fb, loose(fb)))
    again = {"record": "ev-doc", "page": 1, "statement": statement, "quote": JOINED["quote"], "about": "Klepa Test"}
    answer = call(fb, "remember", again)
    assert (answer["status"], answer["space"]) == ("same", "personal")
    assert "quote only its own words" in answer["say"]


def test_another_seven_of_the_letter_is_the_familys(fb):  # noqa: F811
    the_walk(fb, renamed(fb, loose(fb)))
    fb[0].conn.execute("UPDATE evidence_text SET text = text || ' Bring 7 photos.'")
    photos = {"record": "ev-doc", "page": 1, "statement": "Bring 7 photos", "quote": "Bring 7 photos."}
    assert call(fb, "remember", photos)["space"] == "shared"


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("Dentist, room 7", True),
        ("Dentist (rooms 7)", True),
        ("The dentist: room no. 7", True),
        ("Dentist, roo. 7", True),
        ("The 7 room", True),
        ("Take 7 drops to the room", False),
        ("Room, 7 drops", True),  # in doubt it is
        ("7. Room of the dentist", False),
        ("Dentist, room 17", False),
        ("Dentist, room 7a", False),
        ("At 7:30 to the dentist", False),
    ],
)
def test_a_short_number_is_known_by_the_word_beside_it(text, told):
    assert (
        tells(text, Said("The dentist is in room 7", "Please come to room 7. Bring the card", "number:cabinet", "7"))
        is told
    )


@pytest.mark.parametrize(
    ("text", "fact", "told"),
    [
        ("Cabinet 7", Said("It is on the door: 7", "7", "number:cabinet", "7"), True),
        ("Buy 7 eggs", Said("It is on the door: 7", "7", "number:cabinet", "7"), False),
        ("Cab. 7", Said("The dentist: cabinet 7", "7", "number", "7"), True),
        ("Sobi 7", Said("Soba 7", "7", "number", "7"), True),
        ("Room 7", Said("The dentist is in room 7-3", "room 7-3", "number", "7-3"), False),
        ("Go to room 7", Said("The dentist is in room 7", "In room 7 on floor 3"), True),
        ("Lamp for floor 3", Said("The dentist is in room 7", "In room 7 on floor 3"), True),
        ("Buy 3 eggs", Said("The dentist is in room 7", "In room 7 on floor 3"), False),
        ("Call 44556677", Said("The clinic has 44556677", "Phone 44556677", "phone", "44556677"), True),
        ("Concert on 20 January 2027", Said("It is on 2027-01-20", "on 20.01.2027", "date", "2027-01-20"), False),
    ],
)
def test_whether_words_of_the_record_tell_it(text, fact, told):
    assert tells(text, fact) is told


@pytest.mark.parametrize(
    ("statement", "named"),
    [
        ("The dentist is on 2027-01-20", True),
        ("The check-up is on 20 January 2027", False),  # nothing says that it is this one
    ],
)
def test_a_day_kept_private_of_a_thing_only_renamed(fb, statement, named):  # noqa: F811
    """The second review: the letter leaves no trace in it, and it stands on the very day."""
    turn(fb, OWNER, "run-00", "for both of us", 8)
    others = [call(fb, "plan", {"text": text, "date": "2027-01-20"} | BOTH, run_id="run-00")["id"]
              for text in ("Granny's birthday", "The January sale")]  # fmt: skip
    visit = loose(fb)
    renamed(fb, visit)
    day = {"record": "ev-doc", "page": 1, "statement": statement, "quote": "20 January 2027", "about": "Klepa Test",
           "field": "date", "value": "2027-01-20", "private": True}  # fmt: skip
    say = call(fb, "remember", day).get("say") or ""
    assert (f"{visit} (" in say) is named
    assert not [one for one in others if f"{one} (" in say]


def gathered(fb, text, *, by_other=True, day="2027-02-01"):  # noqa: F811
    """The letter lies in "Health" with a recipe, whose filing made this."""
    conn = fb[0].conn
    paper(fb)
    store(conn, "ev-other", "owner", "other.pdf")
    thing = call(fb, "matter", {"title": "Health", "records": ["ev-doc", "ev-other"]})["id"]
    made = call(fb, "plan", {"text": text, "date": day, "matter": thing})["id"]
    if by_other:
        filing_run(conn, "ev-other", run_id="fil-2")
        filing = conn.execute("SELECT extraction_id FROM filing WHERE evidence_id = 'ev-other'").fetchone()[0]
        conn.execute("INSERT INTO filing_effect(filing_id, kind, item_id, created_at) VALUES (?, 'added', ?, 1)",
                     (filing, int(made[1:])))  # fmt: skip
    statement = "The surgery of the dentist is in room 12"
    return made, call(fb, "remember", ROOM | {"private": True, "statement": statement})["say"]


def test_another_papers_number_in_the_same_thing_is_not_named(fb):  # noqa: F811
    """#983: the recipe's 12 drops are not the room, and "just that" would be taken out of them."""
    made, say = gathered(fb, "Take 12 drops")
    assert f"{made} (" not in say


@pytest.mark.parametrize(
    ("text", "by_other"),
    [("Up to the floor, 12", True), ("Surgery 12", True), ("Dentists, rm 12", True), ("Up, 12", False)],
)
def test_what_may_be_the_letters_too_still_is(fb, text, by_other):  # noqa: F811
    """Better one named too many than the private one left standing."""
    made, say = gathered(fb, text, by_other=by_other)
    assert f"{made} (" in say


@pytest.mark.parametrize("text", ["Dr. Smith, 12", "Up, 12"])
def test_on_a_day_the_letter_names_it_is_whatever_its_words(fb, text):  # noqa: F811
    """Two letters of one visit: the first made it, and the second, which tells the room, adds nothing."""
    conn = fb[0].conn
    made, say = gathered(fb, text, day="2027-01-20")
    assert f"{made} (" not in say
    conn.execute("UPDATE evidence_text SET text = text || ' On 20.01.2027.' WHERE evidence_id = 'ev-doc'")
    assert f"{made} (" in call(fb, "remember", ROOM | {"private": True})["say"]


@pytest.mark.parametrize("by", ["filing", "fact"])
def test_a_thing_both_papers_made_is_the_letters_too(fb, by):  # noqa: F811
    conn = fb[0].conn
    made, _ = gathered(fb, "Up, 12")
    if by == "filing":
        conn.execute("INSERT INTO filing_effect(filing_id, kind, item_id, created_at) SELECT extraction_id, 'closed', "
                     "?, 1 FROM filing WHERE evidence_id = 'ev-doc'", (int(made[1:]),))  # fmt: skip
    else:
        conn.execute("UPDATE item SET fact_key = (SELECT key FROM fact WHERE source_evidence_id = 'ev-doc')")
    assert f"{made} (" in call(fb, "remember", ROOM | {"private": True})["say"]


def test_what_was_planned_from_another_papers_fact_is_that_papers(fb):  # noqa: F811
    conn = fb[0].conn
    made, say = gathered(fb, "Take 12 drops", by_other=False)
    assert f"{made} (" in say
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, status, source_kind, source_evidence_id, quote, "
        "derived_under_external, created_by, created_at) "
        "VALUES ('fact:x', 1, 'shared', 's', 'extracted', 'record', 'ev-other', 'q', 0, 'owner', 1)")  # fmt: skip
    conn.execute("UPDATE item SET fact_key = 'fact:x'")
    assert f"{made} (" not in call(fb, "remember", ROOM | {"private": True})["say"]

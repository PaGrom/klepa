"""#1039: what a person asks to keep from the others, out of a record of theirs, leaves the family's memory at once and
without a question; what another member gave stays the family's."""

import contextlib
import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core.forgetting import Forgetting
from klepa_core.host.answers import QuickAnswers
from klepa_core.host.letter import HELD
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, read_as, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_private_leaves_the_thing import BOTH, ONLY_ME, ROOM, VISIT
from test_tools import store

LETTER = (
    "Dear Owner and Member, your appointment with the dentist is on 20.01.2027 in room 12. "
    "Bring the insurance card and 12 photos."
)
FACT = ROOM | {"quote": "room 12"}
DAY = {"record": "ev-doc", "page": 1, "statement": "The appointment is on 2027-01-20", "about": "dentist",
       "quote": "your appointment with the dentist is on 20.01.2027 in room 12", "field": "date",
       "value": "2027-01-20"}  # fmt: skip
CARD = {"record": "ev-doc", "page": 1, "statement": "Bring the insurance card", "quote": "Bring the insurance card"}
MINE = FACT | {"private": True}
WARRANTY = "The warranty lasts 2 years"


def of(record, statement, quote=None, about=None, field=None, what=None, value=None):
    """A fact of a record, as the model gives it."""
    fact = {"record": record, "page": 1, "statement": statement, "quote": quote or statement, "about": about,
            "field": field, "what": what, "value": value}  # fmt: skip
    return {key: one for key, one in fact.items() if one is not None}


def letter(fb, *facts, sender="owner", text=LETTER, words=ONLY_ME):  # noqa: F811
    """A letter to the family, read by itself, and then the owner's words about it."""
    tools = fb[0]
    tools.answers = QuickAnswers(tools.conn, tools.outbox, None)
    store(tools.conn, "ev-doc", sender, "letter.pdf")
    read_as(tools.conn, "ev-doc", text)
    filing_run(tools.conn, "ev-doc")
    keys = [call(fb, "remember", fact, run_id=early(fb, sender, number))["fact"] for number, fact in enumerate(facts)]
    turn(fb, OWNER, "run-1", words, 10)
    return keys


def run_again(fb, run="run-1b"):  # noqa: F811
    """Another run of the message of run-1."""
    fb[0].conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT ?, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at FROM host_run WHERE run_id = 'run-1'",
        (run,),
    )


def familys(fb):  # noqa: F811
    return [row[0] for row in rows(
        fb[0].conn, "SELECT statement FROM fact WHERE space_id = 'shared' AND superseded_by IS NULL "
        "AND status != 'hidden' ORDER BY id")]  # fmt: skip


def early(fb, who, number):  # noqa: F811
    run = f"early-{number}"
    turn(fb, OWNER if who == "owner" else MEMBER, run, "what is in the letter?", 500 + number)
    return run


def heard(fb, person, words="dentist"):  # noqa: F811
    """What Klepa's memory tells a person, and what the search does."""
    run = f"ask-{person}-{words}-{len(rows(fb[0].conn, 'SELECT id FROM host_message'))}"
    turn(fb, OWNER if person == "owner" else MEMBER, run, "what is coming up?", 700 + len(run) + hash(run) % 10_000)
    return json.dumps(
        [call(fb, "recall", {"about": words}, run_id=run), call(fb, "recall", {}, run_id=run)], ensure_ascii=False
    )


def test_it_is_out_of_the_familys_memory_at_once_and_nothing_is_asked(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    assert "room 12" in heard(fb, "member")
    answer = call(fb, "remember", MINE)
    assert (answer["status"], answer["space"]) == ("remembered", "personal")
    assert "ask whether" not in answer["say"]
    assert "anyone may open it" in answer["say"]
    assert "out of the family's memory" in answer["say"]
    assert "without private" not in answer["say"]  # there is no rest to tell the family again
    assert "room 12" not in heard(fb, "member").lower()
    assert "room 12" in heard(fb, "owner")
    assert rows(fb[0].conn, "SELECT status FROM fact WHERE key = ?", shared[5:]) == [("hidden",)]


def test_every_fact_of_the_record_that_tells_it_goes(fb):  # noqa: F811
    other = FACT | {"statement": "Go to room 12 on the day", "about": "the visit", "field": None, "value": None,
                    "what": None, "quote": "in room 12."}  # fmt: skip
    letter(fb, FACT, {key: one for key, one in other.items() if one is not None}, CARD)
    say = call(fb, "remember", MINE)["say"]
    assert "Go to room 12 on the day" in say  # what else is in it can be told the family again
    assert "without private" in say
    told = heard(fb, "member", "card") + heard(fb, "member")
    assert "oom 12" not in told
    assert "insurance card" in told


def test_a_fact_that_tells_something_else_beside_it_stays_without_its_quote(fb):  # noqa: F811
    """The day's quote holds the room as well: whole or not at all (#1028)."""
    letter(fb, FACT, DAY)
    assert "in room 12" in heard(fb, "member")
    call(fb, "remember", MINE)
    told = heard(fb, "member")
    assert "The appointment is on 2027-01-20" in told
    assert "room 12" not in told
    assert "in room 12" in heard(fb, "owner")


def test_a_date_too(fb):  # noqa: F811
    letter(fb, DAY)
    call(fb, "remember", DAY | {"private": True, "statement": "The dentist sees me on 2027-01-20",
                                "quote": "is on 20.01.2027"})  # fmt: skip
    assert "2027-01-20" not in heard(fb, "member")


def test_the_same_number_of_something_else_is_asked_about_and_held_back_till_then(fb):  # noqa: F811
    photos = CARD | {"statement": "12 photos are needed", "quote": "12 photos", "about": "dentist", "field": "number",
                     "what": "photos", "value": "12"}  # fmt: skip
    letter(fb, photos)
    say = call(fb, "remember", MINE)["say"]
    assert "ask whether" in say
    assert "12 photos are needed" in say
    assert familys(fb) == ["12 photos are needed"]


@pytest.mark.parametrize("both", [False, True])
def test_what_another_member_sent_stays_the_familys(fb, both):  # noqa: F811
    """The letter names both as its readers; the one it is to be hidden from sent it, or both did."""
    letter(fb, FACT, sender="owner" if both else "member")
    if both:
        fb[0].conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, received_at, authenticated_subject) "
            "VALUES ('k2', 'ev-doc', '2026-10-06T10:00:00Z', 'member')"
        )
    answer = call(fb, "remember", MINE)
    assert answer["space"] == "personal"
    assert "Member" in answer["say"]
    assert "stays the family's" in answer["say"]
    assert "ask whether" not in answer["say"]
    assert "out of the family's memory" not in answer["say"]
    assert "room 12" in heard(fb, "member")


def test_and_nothing_of_it_is_taken_out_of_the_familys_things(fb):  # noqa: F811
    letter(fb, FACT, sender="member")
    visit = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    assert f"{visit} (" not in call(fb, "remember", MINE)["say"]


def test_what_another_member_said_in_their_own_words_stays_too(fb):  # noqa: F811
    """Said again, it left the fact as it was: only the call's answer tells whose word it was."""
    letter(fb, FACT)
    turn(fb, MEMBER, "run-m", "remember, the dentist is in room 12", 20)
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said | {"statement": "the dentist is in room 12"}, run_id="run-m")
    say = call(fb, "remember", MINE)["say"]
    assert "Member" in say
    assert "room 12" in heard(fb, "member")


def test_to_have_it_read_out_is_not_to_give_it(fb):  # noqa: F811
    """The other one's turn took the fact from the letter while they asked about it."""
    letter(fb)
    turn(fb, MEMBER, "run-m", "what is in the letter?", 20)
    call(fb, "remember", FACT, run_id="run-m")
    assert "out of the family's memory" in call(fb, "remember", MINE)["say"]
    assert "room 12" not in heard(fb, "member")


def test_the_familys_own_word_for_it_is_not_called_a_secret(fb):  # noqa: F811
    """A typed fact is for later: until then she says that the family knows it."""
    letter(fb)
    turn(fb, OWNER, "run-0", "the dentist is in room 12", 21)
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said, run_id="run-0")
    say = call(fb, "remember", MINE)["say"]
    assert "the family's memory has this already" in say
    assert "out of the family's memory" not in say


def test_nor_with_a_fact_of_the_record_beside_it(fb):  # noqa: F811
    """Hidden, that one would tell nobody less; and what the message wrote for the family stands."""
    letter(fb, FACT | {"statement": "Go to room 12 on the day"})
    thing = call(fb, "matter", {"title": "Teeth"}, run_id="fil-1")["id"]
    turn(fb, OWNER, "run-0", "the dentist is in room 12", 21)
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said | {"about": "the dentist, Dr. Smith"}, run_id="run-0")
    call(fb, "matter", {"id": thing, "notes": "Teeth: room 12"})
    say = call(fb, "remember", MINE)["say"]
    assert "the family's memory has this already" in say
    assert "Go to room 12 on the day" in familys(fb)
    assert "It said" not in say
    assert rows(fb[0].conn, "SELECT notes FROM matter") == [("Teeth: room 12",)]


def test_a_background_turn_hides_nothing(fb):  # noqa: F811
    letter(fb, FACT)
    with contextlib.suppress(ToolRefused):
        call(fb, "remember", MINE, run_id="fil-1")
    assert "room 12" in heard(fb, "member")


def test_one_thing_a_message_but_for_those_it_names(fb):  # noqa: F811
    """The owner's rule for what leaves a list: a letter that asks for it all cannot empty the memory."""
    letter(fb, FACT, CARD)
    call(fb, "remember", MINE)  # the message names the room
    assert "ask whether" in call(fb, "remember", CARD | {"private": True})["say"]
    assert CARD["statement"] in familys(fb)
    turn(fb, OWNER, "run-2", "the room and the insurance card only for me", 30)
    call(fb, "remember", MINE | {"statement": "The dentist sits in room 12"}, run_id="run-2")
    assert "ask whether" not in call(fb, "remember", CARD | {"private": True}, run_id="run-2")["say"]


def test_a_new_reading_does_not_bring_it_back(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "what is in the letter?", 20)
    assert call(fb, "remember", FACT, run_id="run-m")["status"] == "withheld"  # it is kept, not forgotten (#1108)
    assert "room 12" not in heard(fb, "member")


# ---- what is something else stays ------------------------------------------------------------------------------------
RENT = of("ev-doc", "The monthly rent is 1500 euros", None, "flat", "number", "rent", "1500")
DEPOSIT = of("ev-doc", "The deposit is 1500 euros", None, "flat", "number", "deposit", "1500")
MONDAY = of("ev-doc", "Nora is seen at 14:30 on Monday", None, None, "other", "hour", "14:30")
FRIDAY = of("ev-doc", "Felix is seen at 14:30 on Friday", None, None, "other", "hour", "14:30")


@pytest.mark.parametrize(
    ("theirs", "mine"),
    [
        (RENT, DEPOSIT),
        (RENT, {key: one for key, one in DEPOSIT.items() if key not in ("field", "what", "about")}),
        ({key: one for key, one in RENT.items() if key not in ("field", "what", "value")}, DEPOSIT),
        (FRIDAY, MONDAY),
        (FRIDAY | {"about": "Felix"}, MONDAY | {"about": "Nora"}),
    ],
)
def test_the_same_long_number_at_another_place_is_another_one(fb, theirs, mine):  # noqa: F811
    """The review: four digits were enough wherever they stood, and the rent went with the deposit."""
    letter(fb, theirs, text=f"{RENT['quote']}. {DEPOSIT['quote']}. {MONDAY['quote']}. {FRIDAY['quote']}.")
    say = call(fb, "remember", mine | {"private": True})["say"]
    assert familys(fb) == [theirs["statement"]]
    assert "out of the family's memory" not in say


@pytest.mark.parametrize(
    ("quote", "theirs", "mine", "gone"),
    [
        ("Rent 1500 euros, deposit 1500 euros", {"statement": "The rent is 1500 euros", "value": "1500"},
         {"statement": "The deposit is 1500 euros", "value": "1500"}, False),
        ("Door 12, room 12", {"statement": "The dentist: room 12, by door 12", "what": "door", "value": "12"},
         {"statement": "The dentist is in room 12", "what": "room", "value": "12"}, False),
        ("Owner is seen at 14:30, Member is seen at 14:30", {"statement": "Member is seen at 14:30", "value": "14:30"},
         {"statement": "Owner is seen at 14:30", "value": "14:30"}, False),
        ("Pay the rent, 1500 euros", {"statement": "The landlord gets 1500 euros of rent", "value": "1500"},
         {"statement": "The rent is 1500 euros", "value": "1500"}, True),
        ("Surgery of the knee is required", {"statement": "Member is to have an operation", "field": None},
         {"statement": "The knee must be operated", "field": None}, False),
        ("Take 2 pills in the morning and 2 drops at night", {"statement": "2 drops at night", "value": "2"},
         {"statement": "2 pills in the morning", "value": "2"}, False),
    ],
)  # fmt: skip
def test_two_facts_of_one_sentence(fb, quote, theirs, mine, gone):  # noqa: F811
    """Which of the two numbers is meant is told by the field, by the name, or by a word they share."""
    record = {"record": "ev-doc", "page": 1, "quote": quote, "field": "number"}
    if "what" not in theirs:
        record |= {"field": "other", "about": "Teeth"} if "14:30" in quote else {"about": "flat"}
        theirs, mine = theirs | {"what": None}, mine | {"what": None}
    theirs, mine = ({key: one for key, one in (record | fact).items() if one is not None} for fact in (theirs, mine))
    letter(fb, theirs, text=f"{quote}.", words="only for me")
    say = call(fb, "remember", mine | {"private": True})["say"]
    assert (familys(fb) == []) is gone
    assert ("out of the family's memory now" in say) is gone
    assert theirs["statement"] in say  # that it may tell the same as well is never passed over


TWO = "On 20.01.2027 the gas inspection comes at 9 and the dentist sees Nora at 14"


@pytest.mark.parametrize("about", [("gas inspection", "dentist"), (None, None), (None, "dentist")])
def test_two_things_of_one_day_in_one_sentence(fb, about):  # noqa: F811
    dates = {"field": "date", "value": "2027-01-20"}
    gas = of("ev-doc", "The gas inspection is on 2027-01-20", TWO, about[0]) | dates
    mine = of("ev-doc", "The dentist is on 2027-01-20", TWO, about[1]) | dates
    letter(fb, gas, text=f"{TWO}.", words="only for me")
    say = call(fb, "remember", mine | {"private": True})["say"]
    assert familys(fb) == [gas["statement"]]
    assert gas["statement"] in say


SAME = {"what": None, "field": "number", "value": "1500"}


@pytest.mark.parametrize(
    ("theirs", "mine", "quotes"),
    [
        ("The rent of the flat is 1500 euros", "The deposit for the flat is 1500 euros", None),
        ("Rent: EUR 1500", "Deposit: EUR 1500", None),
        ("The rent is 1500 euros", "It is 1500 euros", ("The rent is 1500 euros", "The deposit is 1500 euros")),
        (
            "The rent of the flat is 1500 euros",
            "The flat's deposit is 1500 euros",
            ("Rent and deposit: 1500 euros",) * 2,
        ),
        ("Rent: EUR 1500", "EUR 1500", ("Rent and deposit: EUR 1500",) * 2),
    ],
)
def test_what_two_sums_of_one_thing_share_is_no_sign(fb, theirs, mine, quotes):  # noqa: F811
    """The thing's own name, a unit, or nothing at all."""
    first, second = quotes or (theirs, mine)
    text = f"{first}. {second}." if first != second else f"{first}."
    letter(fb, of("ev-doc", theirs, first, "flat", "number", None, "1500"), text=text, words="only for me")
    kept = of("ev-doc", mine, second, "flat", "number", None, "1500")
    say = call(fb, "remember", kept | {"private": True})["say"]
    assert familys(fb) == [theirs]
    assert theirs in say


@pytest.mark.parametrize(
    ("quote", "theirs", "mine", "gone"),
    [
        ("Owner and Member go to room 12", ("Member goes to room 12", "12"), ("Owner goes to room 12", "12"), False),
        ("The talk is in room 12, the visit in room 12", ("The talk is in room 12", "12"),
         ("The visit is in room 12", "12"), False),
        ("Flat, rent and deposit: 1500", ("The rent of the flat is 1500", "1500"), ("For the flat: 1500", "1500"),
         False),
        ("Monthly rent and deposit: 1500", ("The monthly rent is 1500", "1500"),
         ("The monthly deposit is 1500", "1500"), False),
        ("Account and accountant: 1500", ("The accountant takes 1500", "1500"), ("The account: 1500", "1500"), False),
        ("Rent and deposit, 1500 each", ("The rent costs 1500", "1500"), ("The deposit costs 1500", "1500"), False),
        ("Stanarina 1500 evra", ("Stanarina je 1500 evra", "1500"), ("Placam 1500 evra stanarine", "1500"),
         True),
        ("Surgery of the knee is required", ("Surgery of the knee is required", None),
         ("The knee must be operated", None), True),
    ],
)  # fmt: skip
def test_one_place_two_facts(fb, quote, theirs, mine, gone):  # noqa: F811
    first, second = (of("ev-doc", one, quote, "flat", "number" if value else None, None, value)
                     for one, value in (theirs, mine))  # fmt: skip
    letter(fb, first, text=f"{quote}.", words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert (familys(fb) == []) is gone
    assert theirs[0] in say


@pytest.mark.parametrize(
    ("quote", "theirs", "mine", "about"),
    [
        ("Rent and deposit: 1500 euros each", "The rent is 1500 euros", "The deposit is 1500 euros", None),
        ("Rent and deposit: 1500 euros each", "The rent is 1500 euros", "The deposit is 1500 euros", "flat"),
        ("Take 2 pills in the morning and 2 drops at night", "2 drops at night", "2 pills in the morning", None),
    ],
)
def test_nor_without_a_field(fb, quote, theirs, mine, about):  # noqa: F811
    """The number and its unit stand in both; the model often names no field."""
    letter(fb, of("ev-doc", theirs, quote, about), text=f"{quote}.", words="only for me")
    say = call(fb, "remember", of("ev-doc", mine, quote, about) | {"private": True})["say"]
    assert familys(fb) == [theirs]
    assert theirs in say


@pytest.mark.parametrize(
    ("quote", "value", "theirs", "mine"),
    [
        ("Phone and case, price 1500 each", "1500", ("The phone's price 1500", "phone"),
         ("The case has the price 1500", "case")),
        ("The lecture and the check-up each starts 14:30", "14:30", ("The lecture starts 14:30", "lecture"),
         ("The check-up starts 14:30", "check-up")),
    ],
)  # fmt: skip
def test_a_word_before_the_number_is_not_yet_its_name(fb, quote, value, theirs, mine):  # noqa: F811
    first, second = (of("ev-doc", said, quote, about, "number", None, value) for said, about in (theirs, mine))
    letter(fb, first, text=f"{quote}.", words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert familys(fb) == [theirs[0]]
    assert theirs[0] in say


@pytest.mark.parametrize("fields", [("kabinet", "kabinet"), ("room", "kabinet"), ("kabinet", None)])
def test_a_room_of_a_letter_in_another_language(fb, fields):  # noqa: F811
    """The family's own word for it stands in both facts, and not in the letter."""
    first, second = (
        of("ev-doc", said, "room 7", about, "number", field, "7")
        for said, about, field in (
            ("Pregled je u kabinetu 7", "pregled", fields[0]),
            ("Kabinet 7", "klinika", fields[1]),
        )
    )
    letter(fb, first, text="Your appointment is in room 7. Bring your card.", words="only for me")
    call(fb, "remember", second | {"private": True})
    assert familys(fb) == []


SEVEN = "Your appointment is in room 7. Bring your card."


@pytest.mark.parametrize("fields", [("room", "room"), ("room", None), (None, None)])
@pytest.mark.parametrize("mine", ["Pregled je u kabinetu 7", "Ordinacija broj 7", "Pregled je u 7. kabinetu"])
def test_a_room_the_family_has_in_english_and_its_keeper_in_their_own_language(fb, fields, mine):  # noqa: F811
    """Two languages' words for a room are one; an "only for me" costs no press (the exam of 2026-12-27)."""
    first = of("ev-doc", "The appointment is in room 7", "Your appointment is in room 7", "appointment", "number",
               fields[0], "7")  # fmt: skip
    letter(fb, first, text=SEVEN, words="only for me")
    done = call(fb, "remember", of("ev-doc", mine, "room 7", "klinika", "number", fields[1], "7") | {"private": True})
    assert familys(fb) == []
    assert "ask whether" not in done["say"]


def test_and_when_the_model_names_no_value(fb):  # noqa: F811
    letter(fb, of("ev-doc", "The appointment is in room 7", "in room 7"), text=SEVEN)
    call(fb, "remember", of("ev-doc", "Pregled je u kabinetu 7", "Your appointment is in room 7") | {"private": True})
    assert familys(fb) == []


def test_and_when_the_number_stands_apart_from_its_word(fb):  # noqa: F811
    letter(fb, of("ev-doc", "The appointment is in room 7", "in room 7"), text=SEVEN)
    mine = of("ev-doc", "Soba u klinici: 7", "Your appointment is in room 7", "klinika", "number", "soba", "soba 7")
    call(fb, "remember", mine | {"private": True})
    assert familys(fb) == []


@pytest.mark.parametrize(("named", "stays"), [("Owner", False), ("Member", True), ("Owner and Member", False)])
def test_a_room_of_somebody_else_is_asked_about(fb, named, stays):  # noqa: F811
    """The same room may be another's visit, and in two languages nothing else shows it."""
    theirs = f"{named} go to the surgeon in room 7"
    letter(fb, of("ev-doc", theirs, "in room 7", "surgeon", "number", "room", "7"), text=SEVEN, words="only for me")
    mine = of("ev-doc", "Pregled je u kabinetu 7", "Your appointment is in room 7", "klinika", "number", "soba", "7")
    call(fb, "remember", mine | {"private": True})
    assert familys(fb) == ([theirs] if stays else [])


@pytest.mark.parametrize(
    ("text", "quote", "theirs", "mine"),
    [
        ("The flat has 7 rooms, go to room 7a.", "The flat has 7 rooms", "The flat has 7 rooms", "Kabinet 7"),
        ("Room 7, floor 7.", "Room 7, floor 7", "The practice is on floor 7", "Pregled je u kabinetu 7"),
        ("Go to 7, please.", "Go to 7", "The practice is on floor 7", "Pregled je u kabinetu 7"),
        ("Flat, rent and deposit: 150.", "Flat, rent and deposit: 150", "Rent of the flat 150", "Depozit za stan 150"),
        ("Room 7 costs 7 euro.", "Room 7 costs 7 euro", "The appointment is in room 7", "Pregled je u kabinetu 7"),
    ],
)
def test_another_kind_of_number_or_two_of_them_is_asked_about(fb, text, quote, theirs, mine):  # noqa: F811
    first, second = (of("ev-doc", said, quote, about, "number", None, mine.split()[-1]) for said, about in (
        (theirs, "practice"), (mine, "klinika")))  # fmt: skip
    letter(fb, first, text=text, words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert familys(fb) == [theirs]
    assert theirs in say


@pytest.mark.parametrize(
    ("quotes", "theirs", "mine"),
    [
        (("Owner and Member go to room 12",) * 2, "Member goes to room 12", "Owner goes to room 12"),
        (("The lecture is in room 12", "The check-up is in room 12"), "The lecture: room 12", "The check-up: room 12"),
    ],
)
def test_a_room_of_two_people_or_of_two_things(fb, quotes, theirs, mine):  # noqa: F811
    each = zip((theirs, mine), quotes, ("lecture", "check-up"), strict=True)
    first, second = (of("ev-doc", said, quote, about, "number", "room", "12") for said, quote, about in each)
    letter(fb, first, text=". ".join(dict.fromkeys(quotes)) + ".", words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert familys(fb) == [theirs]
    assert theirs in say


@pytest.mark.parametrize("pair", [("Daniel", "Daniela"), ("Jovan", "Jovana"), ("Trainer", "Train")])
@pytest.mark.parametrize("day", [False, True])
def test_a_name_and_two_letters_more_is_another_ones(fb, pair, day):  # noqa: F811
    """Children and relatives are no members, so nothing else tells them apart."""
    value, field, shown = ("2027-03-01", "date", "01.03.2027") if day else ("1500", "number", "1500 euros")
    quotes = [f"{name}: fee {shown}" for name in pair]
    first, second = (of("ev-doc", f"The fee: {value}", quote, name, field, "fee", value)
                     for quote, name in zip(quotes, pair, strict=True))  # fmt: skip
    letter(fb, first, text=". ".join(quotes) + ".", words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert familys(fb) == [first["statement"]]
    assert first["statement"] in say


@pytest.mark.parametrize("about", [True, False])
@pytest.mark.parametrize(
    ("quote", "field", "value", "theirs", "mine"),
    [
        ("Phone and case, price 1500 each", "price", "1500", ("The phone has the price 1500", "phone"),
         ("The case has the price 1500", "case")),
        ("Take aspirin and ibuprofen, dose 200 each", "dose", "200", ("Aspirin: dose 200", "aspirin"),
         ("Ibuprofen: dose 200", "ibuprofen")),
        ("Nora and Pavel go to room 12", "room", "12", ("Pavel goes to room 12", "Pavel"),
         ("Nora goes to room 12", "Nora")),
    ],
)  # fmt: skip
def test_one_named_number_of_two(fb, quote, field, value, theirs, mine, about):  # noqa: F811
    """The sentence itself names both."""
    first, second = (of("ev-doc", said, quote, thing if about else None, "number", field, value)
                     for said, thing in (theirs, mine))  # fmt: skip
    letter(fb, first, text=f"{quote}.", words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert familys(fb) == [theirs[0]]
    assert theirs[0] in say


@pytest.mark.parametrize(
    ("quote", "fact", "theirs", "mine"),
    [
        ("You both go to room 12", ("number", "room", "12"), ("Member goes to room 12", None),
         ("Owner goes to room 12", None)),
        ("A warranty of 2 years on each", (None, None, None), (WARRANTY, "washing machine"), (WARRANTY, "phone")),
        ("We come twice on 20.01.2027", ("date", None, "2027-01-20"), ("The gas inspection is on 2027-01-20", None),
         ("The chimney sweep comes on 2027-01-20", None)),
        ("The fee: 1500", ("number", None, "1500"), ("Daniel pays 1500", None), ("Daniela pays 1500", None)),
        ("Pay 1500", ("number", "account", "1500"), ("Accountant 1500", None), ("Account 1500", "bank")),
    ],
)  # fmt: skip
def test_two_that_the_place_does_not_name(fb, quote, fact, theirs, mine):  # noqa: F811
    first, second = (of("ev-doc", said, quote, about, *fact) for said, about in (theirs, mine))
    if fact[1] == "account":
        first = of("ev-doc", theirs[0], quote, None, "number", None, "1500")
    letter(fb, first, text=f"{quote}.", words="only for me")
    say = call(fb, "remember", second | {"private": True})["say"]
    assert familys(fb) == [theirs[0]]
    assert theirs[0] in say


def test_one_thing_of_which_the_letter_says_two_words(fb):  # noqa: F811
    """Both say that it is about the dentist, so the two words are no two things."""
    quote = "Your check-up appointment is in room 12"
    letter(fb, FACT | {"statement": "The appointment: room 12", "quote": quote}, text=f"{quote}.", words="only for me")
    call(fb, "remember", MINE | {"statement": "The check-up: room 12"})
    assert familys(fb) == []


def test_one_sentence_about_two_things(fb):  # noqa: F811
    quote = f"Phone and washing machine: {WARRANTY}"
    letter(fb, of("ev-doc", WARRANTY, quote, "washing machine"), text=f"{quote}.", words="only for me")
    call(fb, "remember", of("ev-doc", WARRANTY, quote, "phone") | {"private": True})
    assert familys(fb) == [WARRANTY]


def test_what_they_typed_of_another_thing_is_asked_about(fb):  # noqa: F811
    letter(fb, text=f"Phone. {WARRANTY}.")
    turn(fb, OWNER, "run-0", f"the washing machine: {WARRANTY}", 21)
    typed = {"statement": WARRANTY, "quote": WARRANTY, "about": "washing machine"}
    call(fb, "remember", typed, run_id="run-0")
    say = call(fb, "remember", of("ev-doc", WARRANTY, about="phone") | {"private": True})["say"]
    assert "ask whether" in say
    assert "the family's memory has this already" not in say


def test_a_room_by_its_name_whatever_each_calls_the_visit(fb):  # noqa: F811
    """The reading and the person's turn seldom name a thing alike; there is one "room 12" in the letter."""
    letter(fb, FACT | {"statement": "The check-up is in room 12", "about": "check-up"}, words="only for me")
    call(fb, "remember", MINE)
    assert familys(fb) == []


def test_a_name_that_begins_another_is_not_the_same(fb):  # noqa: F811
    until = {"field": "date", "what": "expiry", "value": "2027-03-01"}
    card, car = (of("ev-doc", "Valid until 2027-03-01", f"{one.capitalize()} valid until 01.03.2027", one) | until
                 for one in ("card", "car"))  # fmt: skip
    letter(fb, card, text="Car valid until 01.03.2027. Card valid until 01.03.2027.", words="only for me")
    call(fb, "remember", car | {"private": True})
    assert familys(fb) == ["Valid until 2027-03-01"]


def test_a_day_said_without_its_year_is_named(fb):  # noqa: F811
    letter(fb, of("ev-doc", "The dentist is on 20 January", DAY["quote"]), words="only for me")
    mine = DAY | {"private": True, "quote": "is on 20.01.2027"}
    assert "The dentist is on 20 January" in call(fb, "remember", mine)["say"]


def test_all_that_may_tell_it_are_named(fb):  # noqa: F811
    codes = [of("ev-doc", f"The {one} code is 4471", f"{one.capitalize()} code 4471") for one in ("alarm", "garage")]
    letter(fb, *codes, text="Door code 4471. Alarm code 4471. Garage code 4471.", words="only for me")
    door = of("ev-doc", "The door code is 4471", "Door code 4471", "door", "number", "code", "4471")
    say = call(fb, "remember", door | {"private": True})["say"]
    assert familys(fb) == [one["statement"] for one in codes]
    assert all(one["statement"] in say for one in codes)


def test_the_same_words_of_another_thing_are_asked_about(fb):  # noqa: F811
    letter(fb, text=f"Phone. {WARRANTY}.")
    store(fb[0].conn, "ev-2", "owner", "washer.pdf")
    read_as(fb[0].conn, "ev-2", f"Washing machine. {WARRANTY}.")
    turn(fb, OWNER, "run-0", "what is in the other letter?", 31)
    call(fb, "remember", of("ev-2", WARRANTY, about="washing machine"), run_id="run-0")
    say = call(fb, "remember", of("ev-doc", WARRANTY, about="phone") | {"private": True})["say"]
    assert familys(fb) == [WARRANTY]
    assert "ask whether" in say


@pytest.mark.parametrize("about", [("phone", None), (None, "washing machine"), (None, None)])
def test_and_when_one_does_not_say_of_what(fb, about):  # noqa: F811
    letter(fb, text=f"Phone. {WARRANTY}.")
    store(fb[0].conn, "ev-2", "owner", "washer.pdf")
    read_as(fb[0].conn, "ev-2", f"Washing machine. {WARRANTY}.")
    turn(fb, OWNER, "run-0", "what is in the other letter?", 31)
    call(fb, "remember", of("ev-2", WARRANTY, about=about[1]), run_id="run-0")
    say = call(fb, "remember", of("ev-doc", WARRANTY, about=about[0]) | {"private": True})["say"]
    assert familys(fb) == [WARRANTY]
    assert "ask whether" in say


@pytest.mark.parametrize("about", ["phone", None])
def test_also_in_one_letter(fb, about):  # noqa: F811
    text = f"Phone. {WARRANTY}. Washing machine. {WARRANTY}."
    letter(fb, of("ev-doc", WARRANTY, about="washing machine"), text=text)
    say = call(fb, "remember", of("ev-doc", WARRANTY, about=about) | {"private": True})["say"]
    assert familys(fb) == [WARRANTY]
    assert "ask whether" in say


SHOES, INSURED, FAST = "Wear warm shoes", "Bring the insurance card", "Eat no breakfast"


def test_a_letter_cannot_empty_the_memory(fb):  # noqa: F811
    """The model's own words named each of them; the person's named none."""
    facts = [of("ev-doc", one) for one in (SHOES, INSURED, FAST)]
    letter(fb, *facts, text=f"{SHOES}. {INSURED}. {FAST}.", words="what does the letter from the clinic say?")
    for fact in facts:
        call(fb, "remember", fact | {"private": True, "statement": f"Clinic: {fact['statement']}"})
    assert familys(fb) == [INSURED, FAST]


def test_one_call_takes_one_that_is_not_named(fb):  # noqa: F811
    """Two facts tell the date; the message names neither, so one goes and the other is asked about."""
    second = DAY | {"statement": "The visit is on 2027-01-20"}
    letter(fb, DAY, {key: one for key, one in second.items() if key not in ("about", "field", "value")},
           words="only for me")  # fmt: skip
    say = call(fb, "remember", DAY | {"private": True, "statement": "I am seen on 2027-01-20"})["say"]
    assert familys(fb) == ["The visit is on 2027-01-20"]
    assert "Core holds that back from the others" in say


def test_a_word_that_many_facts_share_names_none(fb):  # noqa: F811
    ends = "card is blue, is paid, office is near, runs on, ends soon, costs a lot, pays well, has a number"
    many = [f"The insurance {what}" for what in ends.split(", ")]
    letter(fb, *(of("ev-doc", one) for one in many), text=". ".join(many), words="keep the insurance for me alone")
    for one in many[:2]:
        call(fb, "remember", of("ev-doc", one) | {"private": True, "statement": f"{one}, I know"})
    assert familys(fb) == many[1:]


def test_what_may_tell_it_still_is_named(fb):  # noqa: F811
    """One goes; the other says the day among other words, and it was said that the family's memory has it no more."""
    come = of("ev-doc", "Come to the dentist on 2027-01-20 with the card",
              "is on 20.01.2027 in room 12. Bring the insurance card")  # fmt: skip
    letter(fb, DAY, come, words="only for me")
    mine = DAY | {"private": True, "quote": "is on 20.01.2027", "statement": "I am seen then"}
    say = call(fb, "remember", mine)["say"]
    assert "out of the family's memory now" in say
    assert familys(fb) == [come["statement"]]
    assert f"(“{come['statement']}”)" in say


def test_a_yearly_date_by_its_day(fb):  # noqa: F811
    born = of("ev-doc", "Her birthday is on 2015-03-14", "born on 14.03.2015", "Nora", "date", "birthday",
              "2015-03-14")  # fmt: skip
    letter(fb, born | {"repeat": "yearly"}, text="Nora, born on 14.03.2015. We keep 14 March free for her.")
    mine = {"statement": "Nora has her birthday on 14 March", "quote": "14 March", "value": "--03-14", "private": True,
            "repeat": "yearly"}  # fmt: skip
    call(fb, "remember", born | mine)
    assert familys(fb) == []


def test_two_runs_of_a_message_take_one_together(fb):  # noqa: F811
    letter(fb, FACT, CARD, words="only for me")
    call(fb, "remember", MINE)
    run_again(fb)
    call(fb, "remember", CARD | {"private": True}, run_id="run-1b")
    assert familys(fb) == [CARD["statement"]]


def test_a_hide_and_a_removal_are_one_together(fb):  # noqa: F811
    """The owner's rule, whichever came first; what went already is no second one."""
    [shared, card] = letter(fb, FACT, CARD)
    call(fb, "remember", MINE)
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(fb, "forget", {"item": card})
    assert call(fb, "forget", {"item": shared})["status"] == "hidden"
    turn(fb, OWNER, "run-2", "forget that, and keep the other one for me", 12)
    call(fb, "forget", {"item": card}, run_id="run-2")
    warm = of("ev-doc", "12 photos", None, "dentist")
    call(fb, "remember", warm, run_id=early(fb, "owner", 9))
    call(fb, "remember", warm | {"private": True, "statement": "It takes 12 photos"}, run_id="run-2")
    assert "12 photos" in familys(fb)


def test_what_another_member_said_when_klepa_kept_it_apart_by_itself(fb):  # noqa: F811
    """Their conversation held things of their own, so nothing was written: the answer alone tells they said it."""
    letter(fb, FACT)
    turn(fb, MEMBER, "run-m", "remember, the dentist is in room 12", 20)
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    fb[0].knowledge.saw_own_personal = lambda *_: True
    assert "_was" not in call(fb, "remember", said, run_id="run-m")
    del fb[0].knowledge.saw_own_personal
    assert "Member gave the family this" in call(fb, "remember", MINE)["say"]
    assert "room 12" in heard(fb, "member")


def test_and_a_fact_without_a_value(fb):  # noqa: F811
    letter(fb, CARD)
    turn(fb, MEMBER, "run-m", "remember: Bring the insurance card", 20)
    said = {key: one for key, one in CARD.items() if key not in ("record", "page")}
    call(fb, "remember", said, run_id="run-m")
    assert "Member gave the family this" in call(fb, "remember", CARD | {"private": True})["say"]
    assert familys(fb) == [CARD["statement"]]


def test_an_older_paper_keeps_nothing_and_hides_nothing(fb):  # noqa: F811
    letter(fb, FACT)
    store(fb[0].conn, "ev-2", "owner", "new.pdf", received="2027-01-01T00:00:00Z")
    read_as(fb[0].conn, "ev-2", "The dentist is in room 14 now.")
    turn(fb, OWNER, "run-0", "only for me", 31)
    newer = {"record": "ev-2", "statement": "The dentist is in room 14", "quote": "room 14", "value": "14"}
    call(fb, "remember", MINE | newer, run_id="run-0")
    answer = call(fb, "remember", MINE)
    assert answer["status"] == "older"
    assert "kept for this person alone" not in answer["say"]
    assert "The dentist is in room 12" in answer["say"]
    assert familys(fb) == ["The dentist is in room 12"]
    assert "room 12" in heard(fb, "member")  # nor is it held back


def test_who_keeps_it_sees_the_familys_quote_whole(fb):  # noqa: F811
    letter(fb, FACT, DAY)
    call(fb, "remember", MINE)
    turn(fb, OWNER, "run-9", "when is it?", 40)
    [day] = [one for one in call(fb, "recall", {"about": "dentist"}, run_id="run-9")["items"]
             if one["statement"] == DAY["statement"]]  # fmt: skip
    assert "in room 12" in day["quote"]


# ---- put it back -------------------------------------------------------------------------------------------------
def offered(fb):  # noqa: F811
    answers = fb[0].answers
    assert answers.answered_by(OWNER, 10, "run-1", 900)
    return [row[0] for row in rows(fb[0].conn, "SELECT action FROM button_action ORDER BY rowid")]


def test_core_puts_the_button_under_her_answer(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    assert offered(fb) == ["answer:Put it back"]


@pytest.mark.parametrize("first", [False, True])
def test_beside_what_the_model_offers_itself(fb, first):  # noqa: F811
    letter(fb, FACT)
    own = {"answers": ["Remind me", "No", "Later"]}
    if first:
        call(fb, "offer_answers", own)
    call(fb, "remember", MINE)
    if not first:
        call(fb, "offer_answers", own)
    assert offered(fb) == ["answer:Remind me", "answer:No", "answer:Later", "answer:Put it back"]


def test_the_model_takes_back_its_own_alone(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "offer_answers", {"answers": ["No"]})
    call(fb, "remember", MINE)
    call(fb, "offer_answers", {"answers": []})
    assert offered(fb) == ["answer:Put it back"]


def test_a_turn_run_again_has_the_button_too(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    conn = fb[0].conn
    run_again(fb)
    fb[0].answers = QuickAnswers(conn, fb[0].outbox, None)  # Core started anew
    again = call(fb, "remember", MINE, run_id="run-1b")
    assert "out of the family's memory" in again["say"]
    assert "_was" not in again
    assert fb[0].answers.answered_by(OWNER, 10, "run-1b", 900)


def test_put_back_the_family_has_it_again_and_no_second_copy_is_kept(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    visit = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    kept = call(fb, "remember", MINE)
    assert shared in kept["say"]
    call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})
    turn(fb, OWNER, "run-2", "Put it back", 11)
    back = call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert back["status"] == "restored"
    assert "the family's memory has it again" in back["say"]
    assert "room 12" in heard(fb, "member")
    assert rows(fb[0].conn, "SELECT status FROM fact WHERE space_id = 'personal:owner'") == [("hidden",)]
    text = {"id": visit, "text": VISIT["text"]}
    assert call(fb, "plan", text, run_id="run-2")["status"] == "changed"


def test_and_it_can_be_kept_again_after_that(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, OWNER, "run-2", "Put it back", 11)
    call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    turn(fb, OWNER, "run-3", "no, the room only for me after all", 12)
    assert call(fb, "remember", MINE, run_id="run-3")["status"] == "remembered"
    assert "room 12" not in heard(fb, "member")
    assert "room 12" in heard(fb, "owner")


def test_what_they_keep_that_says_more_stays_theirs(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE | {"statement": "The dentist is in room 12, and I dread it"})
    turn(fb, OWNER, "run-2", "Put it back", 11)
    call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert "dread" in heard(fb, "owner")
    assert "dread" not in heard(fb, "member")


@pytest.mark.parametrize("undo", [False, True])
def test_only_who_keeps_it_may_bring_it_back(fb, undo):  # noqa: F811
    """The other one's conversation may still hold its id."""
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "bring back what was hidden", 20)
    with pytest.raises(ToolRefused, match="no such fact"):
        call(fb, "forget", {"item": shared, "undo": undo}, run_id="run-m")
    assert "room 12" not in heard(fb, "member")


def test_with_another_value_there_it_stays_theirs(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "the dentist is in room 14 now", 20)
    new = {"statement": "The dentist is in room 14", "quote": "room 14", "value": "14"}
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said | new, run_id="run-m")
    turn(fb, OWNER, "run-2", "Put it back", 11)
    with pytest.raises(ToolRefused, match="so it is not put back: recall"):
        call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert "room 12" in heard(fb, "owner")


def test_told_the_same_meanwhile_nothing_is_put_back(fb):  # noqa: F811
    """The family knows it: that another value stands there would be untrue."""
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "the dentist is in room 12", 20)
    call(fb, "remember", {key: one for key, one in FACT.items() if key not in ("record", "page")}, run_id="run-m")
    turn(fb, OWNER, "run-2", "Put it back", 11)
    back = call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert "the family has been told the same since" in back["say"]
    assert familys(fb) == ["The dentist is in room 12"]
    assert rows(fb[0].conn, "SELECT status FROM fact WHERE space_id = 'personal:owner'") == [("hidden",)]


def test_a_turn_run_again_in_other_words_says_it_too(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    run_again(fb)
    fb[0].answers = QuickAnswers(fb[0].conn, fb[0].outbox, None)
    say = call(fb, "remember", MINE | {"statement": "Room 12 is where the dentist is"}, run_id="run-1b")["say"]
    assert "out of the family's memory now" in say
    assert fb[0].answers.answered_by(OWNER, 10, "run-1b", 900)


def test_what_is_kept_besides_does_not_repeat_it(fb):  # noqa: F811
    letter(fb, FACT, CARD)
    call(fb, "remember", MINE)
    say = call(fb, "remember", of("ev-doc", "Bring the insurance", "Bring the insurance") | {"private": True})["say"]
    assert "The dentist is in room 12" not in say


def test_who_keeps_it_still_hears_its_id(fb):  # noqa: F811
    """They may ask to bring back what they kept, and told the family since."""
    [shared] = letter(fb, FACT)
    mine = call(fb, "remember", MINE)["fact"]
    turn(fb, OWNER, "run-2", "forget the room altogether", 11)
    call(fb, "forget", {"item": mine}, run_id="run-2")
    turn(fb, OWNER, "run-3", "what does the letter say?", 12)
    answer = call(fb, "remember", FACT, run_id="run-3")
    assert (answer["status"], answer["fact"]) == ("forgotten", shared)


def test_the_last_run_of_two_has_its_own_offer(fb):  # noqa: F811
    """One asked something and was cut off; the next hid it."""
    letter(fb, FACT)
    clock = [1000.0]
    answers = fb[0].answers = QuickAnswers(fb[0].conn, fb[0].outbox, None, clock=lambda: clock[0])
    call(fb, "offer_answers", {"answers": ["Yes", "No"]})
    clock[0] += 5
    run_again(fb)
    call(fb, "remember", MINE, run_id="run-1b")
    assert not answers.answered_by(OWNER, 10, "run-1", 899)
    assert answers.answered_by(OWNER, 10, "run-1b", 900)
    assert [row[0] for row in rows(fb[0].conn, "SELECT action FROM button_action")] == ["answer:Put it back"]
    assert not answers.answered_by(OWNER, 10, "run-1b", 901)  # used


def test_an_answer_that_never_came_has_no_button_later(fb):  # noqa: F811
    letter(fb, FACT)
    clock = [1000.0]
    fb[0].answers = QuickAnswers(fb[0].conn, fb[0].outbox, None, clock=lambda: clock[0])
    call(fb, "remember", MINE)
    clock[0] += 3600
    assert not fb[0].answers.answered_by(OWNER, 10, "run-1", 900)


def test_forgotten_altogether_it_is_still_theirs_alone_to_bring_back(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    mine = call(fb, "remember", MINE)["fact"]
    turn(fb, OWNER, "run-2", "forget the room altogether", 11)
    assert mine in call(fb, "forget", {"item": shared}, run_id="run-2")["note"]  # theirs stays till they say so
    turn(fb, MEMBER, "run-m", "remember the room from the letter", 20)
    answer = call(fb, "remember", FACT, run_id="run-m")
    assert answer == {"status": "withheld", "say": HELD}  # and no id of it
    with pytest.raises(ToolRefused, match="no such fact"):
        call(fb, "forget", {"item": shared, "undo": True}, run_id="run-m")
    assert familys(fb) == []


def test_put_back_takes_no_more_of_theirs_than_that(fb):  # noqa: F811
    """What an item of theirs stands on, and what they keep besides from the same letter."""
    [shared] = letter(fb, FACT)
    mine = call(fb, "remember", MINE)["fact"]
    card = call(fb, "remember", CARD | {"private": True})["fact"]
    dentist = of("ev-doc", "The dentist is in", "the dentist") | {"private": True}  # not a word more, and not that
    seen = call(fb, "remember", dentist)["fact"]
    fb[0].conn.execute(
        "INSERT INTO item(space_id, created_by, text, todo, state, fact_key, source, created_at, updated_at) "
        "VALUES ('personal:owner', 'owner', 'Go there', 1, 'open', ?, 'person', 0, 0)",
        (mine[5:],),
    )
    turn(fb, OWNER, "run-2", "Put it back", 11)
    assert "no copy apart" not in call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")["say"]
    kept = {row[0] for row in rows(fb[0].conn, "SELECT key FROM fact WHERE space_id = 'personal:owner' "
                                               "AND status != 'hidden'")}  # fmt: skip
    assert kept == {mine[5:], card[5:], seen[5:]}


# ---- the notes ------------------------------------------------------------------------------------------------------
def looked_through(fb, tmp_path):  # noqa: F811
    tools = fb[0]
    tools.conn.execute("DELETE FROM member_mask")
    tools.conn.executemany(
        "INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", [("owner", 1), ("member", 2)]
    )
    tools.forgetting = tools.knowledge.forgetting = Forgetting(tools.conn, tmp_path, ["owner", "member"])
    return lambda: rows(tools.conn, "SELECT agent, asker FROM note_forget WHERE state != 'undone' ORDER BY agent")


def test_only_the_others_notes_are_looked_through(fb, tmp_path):  # noqa: F811
    [shared] = letter(fb, FACT)
    concerned = looked_through(fb, tmp_path)
    call(fb, "remember", MINE)
    assert concerned() == [("m2", "owner")]
    assert call(fb, "forget", {"item": shared})["status"] == "hidden"  # the model's habit: it is done already
    assert concerned() == [("m2", "owner")]
    turn(fb, OWNER, "run-2", "forget the room altogether", 11)
    call(fb, "forget", {"item": shared}, run_id="run-2")
    assert concerned() == [("m1", "owner"), ("m2", "owner")]


@pytest.mark.parametrize("sender", ["owner", "member"])
def test_another_letter_that_says_it_too(fb, sender):  # noqa: F811
    letter(fb, FACT)
    store(fb[0].conn, "ev-2", sender, "second.pdf")
    read_as(fb[0].conn, "ev-2", "We remind you: the dentist is in room 12.")
    turn(fb, OWNER, "run-0", "what is in the other letter?", 31)
    other = of("ev-2", ROOM["statement"], "the dentist is in room 12", "the dentist")
    assert call(fb, "remember", other, run_id="run-0")["status"] == "remembered"
    say = call(fb, "remember", MINE)["say"]
    assert ("Member gave the family this" in say) is (sender == "member")
    assert ("room 12" in heard(fb, "member")) is (sender == "member")


def test_the_others_own_letter_a_reading_found_it_in_too(fb):  # noqa: F811
    """Known already, the fact kept its first record alone: only the reading tells that theirs says it as well."""
    [shared] = letter(fb, FACT)
    conn = fb[0].conn
    store(conn, "ev-2", "member", "second.pdf")
    read_as(conn, "ev-2", "We remind you: the dentist is in room 12.")
    filing_run(conn, "ev-2", run_id="fil-2")
    reading = conn.execute("SELECT id FROM extraction WHERE evidence_id = 'ev-2'").fetchone()[0]
    conn.execute(
        "INSERT INTO extraction_fact(extraction_id, fact_key, created) VALUES (?, ?, 0)", (reading, shared[5:])
    )
    assert "Member gave the family this" in call(fb, "remember", MINE)["say"]
    assert "room 12" in heard(fb, "member")

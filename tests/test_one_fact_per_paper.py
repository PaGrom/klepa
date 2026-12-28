"""#1123: a paper sent into the chat is remembered from twice, by the answer and by the background reading, each in its
own words. One value at one place of a paper is one fact, whichever of the two came first, and its reminders hold."""

from datetime import date

import pytest

from helpers import OWNER, SPACES, reader_of
from klepa_core.forgetting import Forgetting
from klepa_core.host.tools import ToolRefused
from klepa_core.matters import new_item
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_reader import NOW, extraction_run, read_document
from test_reader import remembered as answered

OLD = "Passport office. Name: Nora Winter. Passport number 550144. Valid until 14.02.2027."
NEW = "Passport office. Name: Nora Winter. New passport number 550199. Valid until 20.12.2036. The old one is void."
# as the answer in the chat calls it, and as the reading does
SAID = {"statement": "The new number is 550199", "quote": "New passport number 550199", "about": "new passport of Nora",
        "field": "id", "value": "550199"}  # fmt: skip
READ = {"statement": "Nora Winter's passport number is 550199", "about": "Nora Winter's passport", "field": "id",
        "quote": "Name: Nora Winter. New passport number 550199", "what": "passport number",
        "value": "550199"}  # fmt: skip
SAID_DAY = {"statement": "It is valid until 2036-12-20", "quote": "Valid until 20.12.2036.", "field": "date",
            "about": "new passport of Nora", "value": "2036-12-20"}  # fmt: skip
READ_DAY = {"statement": "Nora Winter's passport is valid until 2036-12-20", "about": "Nora Winter's passport",
            "quote": "number 550199. Valid until 20.12.2036", "field": "date", "what": "expiry",
            "value": "2036-12-20"}  # fmt: skip


@pytest.fixture
def talk(mem):  # noqa: F811
    mem[0].readers = {reader_of(space): space for space in SPACES}
    turn(mem, OWNER, "run-1", "here is a paper", 10)
    read_document(mem[0], "old", text=OLD)
    read_document(mem[0], "new", text=NEW)
    mem[0].conn.execute("UPDATE evidence SET received_at = '2026-01-01T10:00:00Z' WHERE id = 'old'")
    mem[0].conn.execute("UPDATE evidence SET received_at = '2026-12-01T10:00:00Z' WHERE id = 'new'")
    return mem


def said(mem, *facts, record="new", run_id="run-1", **more):  # noqa: F811
    """The answer in the chat remembers these from the paper."""
    return [call(mem, "remember", fact | {"record": record} | more, run_id=run_id) for fact in facts]


def read(mem, *facts, record="new", space="shared", number=1):  # noqa: F811
    box, run = mem[0], f"ext-{record}-{number}"
    reading = extraction_run(box.conn, record, space, run_id=run, text_hash=f"h{number}")
    answers = [answered(box, record, call=f"c{at}", run=run, **fact) for at, fact in enumerate(facts)]
    keep = {row[0] for row in box.conn.execute("SELECT fact_key FROM extraction_fact WHERE extraction_id = ?",
                                               (reading,))}  # fmt: skip
    box.knowledge.retire_extracted(record, keep, reading)
    box.conn.execute("UPDATE extraction SET state = 'done' WHERE id = ?", (reading,))
    return answers


def now(mem):  # noqa: F811
    return [tuple(row) for row in mem[0].conn.execute(
        "SELECT e.name, f.field_kind, f.field_value FROM fact f LEFT JOIN entity e ON e.id = f.entity_id "
        "WHERE f.superseded_by IS NULL AND f.status != 'hidden' ORDER BY f.id")]  # fmt: skip


def item_on(mem, fact, day="2036-12-20"):  # noqa: F811
    key = fact["fact"].removeprefix("fact:")
    conn, about = mem[0].conn, {"space_id": "shared", "created_by": "owner", "text": "passport ends"}
    return new_item(
        conn, **about, on_date=date.fromisoformat(day), rule=None, todo=False, fact=(key, fact["version"]), now=NOW
    )


def fact_of(mem, item):  # noqa: F811
    return tuple(mem[0].conn.execute("SELECT fact_key, fact_version FROM item WHERE id = ?", (item,)).fetchone())


BOTH = [
    ("Nora Winter's passport", "id:passport number", "550199"),
    ("Nora Winter's passport", "date:expiry", "2036-12-20"),
]


def test_the_reading_takes_over_what_the_answer_remembered(talk):
    first = said(talk, SAID, SAID_DAY)
    second = read(talk, READ, READ_DAY)
    assert now(talk) == BOTH
    assert [one["fact"] for one in second] == [one["fact"] for one in first]  # its id and what hangs on it hold


def test_the_answer_after_the_reading_finds_it_known(talk):
    first = read(talk, READ, READ_DAY)
    second = said(talk, SAID, SAID_DAY)
    assert now(talk) == BOTH
    assert [(one["status"], one["fact"]) for one in second] == [("same", one["fact"]) for one in first]


def test_a_renewal_takes_the_answers_fact_and_its_reminder_along(talk):
    was = {"statement": "Valid until 2027-02-14", "quote": "Valid until 14.02.2027", "value": "2027-02-14"}
    [old] = read(talk, READ_DAY | was, record="old")
    [first] = said(talk, SAID_DAY)
    item = item_on(talk, first)
    [done] = read(talk, READ_DAY)
    assert (done["status"], done["fact"]) == ("updated", old["fact"])
    assert now(talk) == BOTH[1:]
    assert fact_of(talk, item) == (old["fact"].removeprefix("fact:"), done["version"])


def test_the_id_the_answer_was_given_leads_to_the_one_fact(talk):
    read(talk, READ | {"statement": "It is 550144", "quote": "Passport number 550144", "value": "550144"}, record="old")
    [first] = said(talk, SAID)
    read(talk, READ)
    assert talk[0].knowledge.fact(["shared"], first["fact"].removeprefix("fact:"))["field_value"] == "550199"
    call(talk, "forget", {"item": first["fact"]})
    assert now(talk) == []
    call(talk, "forget", {"item": first["fact"], "undo": True})
    assert now(talk) == BOTH[:1]
    turn(talk, OWNER, "run-2", "no, forget it", 11)
    call(talk, "forget", {"item": first["fact"]}, run_id="run-2")
    [again] = read(talk, READ, number=2)
    assert again["status"] == "forgotten"


def test_what_is_forgotten_is_forgotten_in_both_wordings(talk):
    [old] = read(
        talk, READ | {"statement": "It is 550144", "quote": "Passport number 550144", "value": "550144"}, record="old"
    )
    said(talk, SAID)
    read(talk, READ)
    words, values = Forgetting.said(talk[0].knowledge, {"item": old["fact"], "words": None})
    assert SAID["statement"] in words
    assert READ["statement"] in words
    assert set(values) == {"550199", "550144"}


def test_a_reading_of_new_text_does_not_take_away_what_the_answer_remembered(talk):
    said(talk, SAID)
    read(talk, READ)
    read(talk, READ_DAY, number=2)
    assert now(talk) == BOTH


def test_a_known_value_takes_the_answers_too(talk):
    """The family knew it already, from an older paper: the reading finds it as it was."""
    other = {"statement": "The clinic is at 011 555", "quote": "Clinic 011 555", "field": "number", "value": "011 555"}
    read_document(talk[0], "one", text="Clinic 011 555. Bring the card.")
    read_document(talk[0], "two", text="The visit is on Monday. Clinic 011 555.")
    [known] = read(talk, other | {"about": "clinic", "what": "phone"}, record="one")
    said(talk, other | {"about": "visit on Monday"}, record="two")
    [done] = read(talk, other | {"about": "clinic", "what": "phone"}, record="two")
    assert (done["status"], done["fact"]) == ("same", known["fact"])
    assert now(talk) == [("clinic", "number:phone", "011 555")]


@pytest.mark.parametrize(
    "other",
    [
        {"value": "550144", "quote": "550144", "statement": "It is 550144"},  # another number
        {"field": "number"},  # another kind of thing
        {"quote": "passport 550199 again"},  # another place of the paper
        {"value": "7", "quote": "Flat 7", "statement": "Flat 7"},  # a small number is told by the same quote alone
    ],
)
def test_two_facts_of_a_paper_stay_two(talk, other):
    read_document(talk[0], "both", text="Name: Nora Winter. New passport number 550199, not 550144. Flat 7 in house 7. "
                                        "See passport 550199 again.")  # fmt: skip
    said(talk, SAID | other, record="both")
    mine = {"value": "7", "quote": "Flat 7 in house 7", "statement": "House 7"} if other.get("value") == "7" else {}
    read(talk, READ | mine, record="both")
    assert len(now(talk)) == 2


def test_a_small_number_of_the_same_quote_is_one(talk):
    room = {"statement": "Go to room 7", "quote": "in room 7", "about": "visit", "field": "number", "value": "7"}
    read_document(talk[0], "visit", text="The visit is in room 7 on Monday.")
    said(talk, room, record="visit")
    read(talk, room | {"about": "cardiology visit", "what": "room"}, record="visit")
    assert now(talk) == [("cardiology visit", "number:room", "7")]


def test_two_facts_of_one_reading_stay_two(talk):
    read(talk, READ_DAY, READ_DAY | {"about": "embassy", "statement": "The embassy waits until 2036-12-20"})
    assert len(now(talk)) == 2


def test_two_members_with_one_value_stay_two(talk):
    talk[0].knowledge.members = ["Nora", "Felix"]
    phone = {"statement": "The phone is 011 555 0199", "quote": "Nora and Felix, phone 011 555 0199", "field": "number",
             "what": "phone", "value": "011 555 0199", "about_type": "person"}  # fmt: skip
    read_document(talk[0], "card", text="Nora and Felix, phone 011 555 0199")
    said(talk, phone | {"about": "Felix"}, record="card")
    read(talk, phone | {"about": "Nora"}, record="card")
    assert [row[0] for row in now(talk)] == ["Felix", "Nora"]


def test_what_a_person_keeps_of_a_paper_of_the_familys_stays_theirs(talk):
    said(talk, SAID, private=True)
    read(talk, READ)
    spaces = talk[0].conn.execute("SELECT DISTINCT space_id FROM fact WHERE superseded_by IS NULL").fetchall()
    assert [row[0] for row in spaces] == ["personal:owner"]


def test_of_a_private_paper_it_is_one_and_stays_kept(talk):
    read_document(talk[0], "mine", private=True, text=NEW)
    [first] = said(talk, SAID, record="mine", private=True)
    [done] = read(talk, READ, record="mine", space="personal:owner")
    assert done["fact"] == first["fact"]
    assert now(talk) == BOTH[:1]
    kept = talk[0].conn.execute("SELECT fact_key FROM keeping WHERE until IS NULL").fetchall()
    assert [row[0] for row in kept] == [first["fact"].removeprefix("fact:")]


def test_a_renewal_of_a_private_paper_keeps_it_kept(talk):
    read_document(talk[0], "mine-old", private=True, text=OLD)
    read_document(talk[0], "mine", private=True, text=NEW)
    was = READ | {"statement": "It is 550144", "quote": "Passport number 550144", "value": "550144"}
    [old] = read(talk, was, record="mine-old", space="personal:owner")
    said(talk, SAID, record="mine", private=True)
    read(talk, READ, record="mine", space="personal:owner")
    assert now(talk) == BOTH[:1]
    rows = talk[0].conn.execute("SELECT k.fact_key, s.quote FROM keeping k JOIN keeping_said s ON s.keeping_id = k.id "
                                "WHERE k.until IS NULL").fetchall()  # fmt: skip
    assert {row[0] for row in rows} == {old["fact"].removeprefix("fact:")}
    assert SAID["quote"] in {row[1] for row in rows}


def test_a_forgotten_fact_of_the_answer_does_not_come_back_by_the_reading(talk):
    [first] = said(talk, SAID)
    call(talk, "forget", {"item": first["fact"]})
    [done] = read(talk, READ)
    assert done["status"] == "forgotten"
    assert now(talk) == []


@pytest.mark.parametrize("answer_first", [True, False])
@pytest.mark.parametrize(("mine", "its"), [(SAID, READ), (SAID_DAY, READ_DAY)])
def test_what_was_forgotten_does_not_come_back_by_the_answer(talk, answer_first, mine, its):
    """Forgotten in the reading's words, it is known in the answer's: by the value and its place."""
    if answer_first:
        said(talk, mine)
    [done] = read(talk, its)
    if not answer_first:
        said(talk, mine)
    call(talk, "forget", {"item": done["fact"]})
    turn(talk, OWNER, "run-2", "what does the paper say?", 11)
    [again] = said(talk, mine, run_id="run-2")
    assert again["status"] == "forgotten"
    assert now(talk) == []


def test_another_value_of_a_forgotten_ones_sentence_is_kept(talk):
    [done] = read(talk, READ)
    call(talk, "forget", {"item": done["fact"]})
    [day] = said(talk, SAID_DAY | {"quote": "New passport number 550199. Valid until 20.12.2036."})
    assert day["status"] == "remembered"


def test_what_the_answer_found_known_is_not_taken_away_by_a_reading_of_new_text(talk):
    read(talk, READ_DAY)
    said(talk, SAID_DAY)
    read(talk, READ, number=2)
    assert sorted(now(talk)) == sorted(BOTH)


def test_all_older_values_of_a_joined_fact_go_from_the_notes(talk):
    """A thing doubled before: the answer's had an older value of its own, joined with the new one."""
    old = {"statement": "The number is 550144", "quote": "Passport number 550144", "value": "550144"}
    [first] = said(talk, SAID | old, record="old")
    talk[0].conn.execute("UPDATE fact SET statement = 'as it was once' WHERE key = ?", (first["fact"][5:],))
    read_document(talk[0], "mid", text="Passport number 550177")
    mid = {"statement": "It is 550177", "quote": "Passport number 550177", "value": "550177"}
    [known] = read(talk, READ | mid, record="mid")
    talk[0].conn.execute("UPDATE evidence SET received_at = '2026-06-01T10:00:00Z' WHERE id = 'mid'")
    assert said(talk, SAID)[0]["status"] == "updated"
    assert read(talk, READ)[0]["fact"] == known["fact"]
    words, values = Forgetting.said(talk[0].knowledge, {"item": known["fact"], "words": None})
    assert "as it was once" in words
    assert set(values) == {"550199", "550177", "550144"}


def test_an_id_that_never_was_is_refused(talk):
    with pytest.raises(ToolRefused):
        call(talk, "forget", {"item": "fact:0123456789abcdef"})

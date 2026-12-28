"""#1123: a paper sent into the chat is remembered from twice, by the answer and by the background reading, each in its
own words. Whoever comes second is stored, and told what the other has of that value and place: said once more, the two
become one with their reminders; else both stay, for one date may mean two things."""

from datetime import date
from itertools import count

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
    mem[0].knowledge.ticks = lambda: next(SECONDS)
    turn(mem, OWNER, "run-1", "here is a paper", 10)
    read_document(mem[0], "old", text=OLD)
    read_document(mem[0], "new", text=NEW)
    read_document(mem[0], "lease", text="Lease. The lease starts and the first rent is due on 01.01.2027. Keep it.")
    mem[0].conn.execute("UPDATE evidence SET received_at = '2026-01-01T10:00:00Z' WHERE id = 'old'")
    mem[0].conn.execute("UPDATE evidence SET received_at = '2026-12-01T10:00:00Z' WHERE id = 'new'")
    return mem


def said(mem, *facts, record="new", run_id="run-1", one=True, **more):  # noqa: F811
    """The answer in the chat remembers these from the paper. `one`: it says that what it is shown is the same."""
    answers = []
    for fact in facts:
        answer = call(mem, "remember", fact | {"record": record} | more, run_id=run_id)
        if one and "beside" in answer:
            answer = call(mem, "remember", fact | {"record": record} | more, run_id=run_id)
        answers.append(answer)
    return answers


def read(mem, *facts, record="new", space="shared", number=1, one=True):  # noqa: F811
    """The reading remembers these. `one`: whether, or for which of them, it says that what it is shown is the same."""
    box, run = mem[0], f"ext-{record}-{number}"
    reading = extraction_run(box.conn, record, space, run_id=run, text_hash=f"h{number}")
    answers = [answered(box, record, call=f"c{at}", run=run, **fact) for at, fact in enumerate(facts)]
    for at, answer in enumerate(answers):
        if "beside" in answer and (one is True or (one is not False and at == one)):
            answers[at] = answered(box, record, call=f"again{at}", run=run, **facts[at])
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


RENT = {"statement": "The first rent is due on 2027-01-01", "about": "lease", "field": "date", "what": "first rent",
        "quote": "the first rent is due on 01.01.2027", "value": "2027-01-01"}  # fmt: skip
START = {"statement": "The lease starts on 2027-01-01", "about": "lease of the flat", "field": "date", "what": "start",
         "quote": "The lease starts and the first rent is due on 01.01.2027", "value": "2027-01-01"}  # fmt: skip


def leads_to(mem, fact):  # noqa: F811
    return "fact:" + mem[0].knowledge.key_now(fact["fact"].removeprefix("fact:"))


SECONDS = count(step=5)  # each call comes after the model has seen the answer of the one before


BOTH = [
    ("Nora Winter's passport", "id:passport number", "550199"),
    ("Nora Winter's passport", "date:expiry", "2036-12-20"),
]


def test_the_reading_and_the_answer_are_one(talk):
    first = said(talk, SAID, SAID_DAY)
    item = item_on(talk, first[1])
    second = read(talk, READ, READ_DAY)
    assert now(talk) == BOTH
    assert [leads_to(talk, one) for one in first] == [one["fact"] for one in second]
    assert fact_of(talk, item) == (second[1]["fact"].removeprefix("fact:"), second[1]["version"])


def test_who_comes_second_is_shown_what_the_other_has(talk):
    said(talk, SAID)
    [done] = read(talk, READ, one=False)
    assert done["status"] == "remembered"
    assert SAID["statement"] in done["beside"]
    assert len(now(talk)) == 2


@pytest.mark.parametrize("answer_first", [True, False])
def test_one_date_with_two_meanings_stays_two(talk, answer_first):
    """Nothing is lost while nobody says that they are the same, and the reminder stays on its own."""
    said_first = said(talk, RENT, record="lease", one=False) if answer_first else []
    began = read(talk, START, record="lease", one=False)
    [rent] = said_first or said(talk, RENT, record="lease", one=False)
    item = item_on(talk, rent, "2027-01-01")
    assert sorted(now(talk)) == [("lease", "date:first rent", "2027-01-01"), ("lease of the flat", "date:start",
                                                                             "2027-01-01")]  # fmt: skip
    shown = (began if answer_first else [rent])[0]["beside"]
    assert (RENT if answer_first else START)["statement"] in shown
    assert fact_of(talk, item) == (rent["fact"].removeprefix("fact:"), rent["version"])


def test_of_two_facts_of_the_reading_the_right_one_is_joined(talk):
    [rent] = said(talk, RENT, record="lease")
    item = item_on(talk, rent, "2027-01-01")
    due = RENT | {"about": "lease of the flat", "what": "rent due", "statement": "Rent is first due on 2027-01-01"}
    start, first = read(talk, START, due, record="lease", one=1)
    assert "beside" in start
    assert "beside" not in first
    assert sorted(row[1] for row in now(talk)) == ["date:rent due", "date:start"]
    assert fact_of(talk, item) == (first["fact"].removeprefix("fact:"), first["version"])


def test_of_two_facts_of_the_answer_the_nearer_is_shown(talk):
    said(talk, RENT, START | {"about": "lease"}, record="lease")
    [done] = read(talk, RENT | {"about": "lease of the flat"}, record="lease", one=False)
    assert RENT["statement"] in done["beside"]
    assert START["statement"] not in done["beside"]


def test_another_run_that_says_it_again_is_asked_again(talk):
    """A reading tried anew has not seen what the one before it was shown."""
    said(talk, SAID)
    read(talk, READ, one=False)
    [done] = read(talk, READ, number=2, one=False)
    assert "beside" in done
    assert len(now(talk)) == 2


def test_other_words_for_the_value_are_no_yes(talk):
    said(talk, SAID)
    read(talk, READ, READ | {"statement": "550199 is on the first page"}, one=False)
    assert len(now(talk)) == 2


def test_the_thing_the_family_had_stays_whoever_renewed_it(talk):
    """The answer renewed the older passport, the reading called it something new."""
    was = {"statement": "The number is 550144", "quote": "Passport number 550144", "value": "550144"}
    [old] = said(talk, SAID | was, record="old")
    assert said(talk, SAID)[0]["status"] == "updated"
    [done] = read(talk, READ)
    assert done["fact"] == old["fact"]
    assert now(talk) == [("new passport of Nora", "id", "550199")]
    read(talk, READ_DAY, number=2)
    assert len(now(talk)) == 2


def test_to_say_it_once_more_does_not_count_against_the_most_facts(talk, monkeypatch):
    monkeypatch.setattr("klepa_core.host.tools.EXTRACT_FACTS", 3)
    said(talk, SAID, SAID_DAY)
    read(talk, READ, READ_DAY)
    assert now(talk) == BOTH


def test_to_be_shown_the_other_is_no_way_round_the_most_facts(talk, monkeypatch):
    """A paper that has the reading say one value under many names, after the answer took it."""
    monkeypatch.setattr("klepa_core.host.tools.EXTRACT_FACTS", 3)
    said(talk, SAID)
    with pytest.raises(ToolRefused, match="at most 3"):
        read(talk, *(READ | {"about": f"passport {name}"} for name in "abcdefgh"), one=False)


def test_a_persons_own_word_is_not_replaced(talk):
    """They said it themselves, and then the answer has it from the paper too."""
    turn(talk, OWNER, "run-0", "the new passport of Nora has the number 550199", 9)
    call(talk, "remember", SAID | {"quote": "number 550199"}, run_id="run-0")
    read(talk, READ)
    [again] = said(talk, SAID)
    assert "beside" not in again
    rows = talk[0].conn.execute("SELECT status FROM fact WHERE superseded_by IS NULL ORDER BY id").fetchall()
    assert [row[0] for row in rows] == ["confirmed", "extracted"]


def test_two_calls_at_once_are_no_yes(talk):
    """The model had not seen the answer of the first when it sent the second."""
    read(talk, READ)
    talk[0].knowledge.ticks = lambda: 1.0
    said(talk, SAID)
    assert len(now(talk)) == 2


def test_a_resumed_attempt_is_asked_again(talk):
    """OpenClaw resumes a run under the same id: what is sent anew is no second word."""
    said(talk, SAID)
    read(talk, READ, one=False)
    conn = talk[0].conn
    conn.execute("UPDATE extraction SET state = 'running'")
    conn.execute("UPDATE host_run SET prompt_built_at = prompt_built_at + 60 WHERE run_id = 'ext-new-1'")
    assert "beside" in answered(talk[0], "new", call="resumed", run="ext-new-1", **READ)
    assert len(now(talk)) == 2


def test_a_fact_held_back_is_not_shown(talk, monkeypatch):
    [done] = read(talk, READ)
    monkeypatch.setattr("klepa_core.held.back", lambda *_, **__: {done["fact"].removeprefix("fact:"): {"second"}})
    [answer] = said(talk, SAID, one=False)
    assert "beside" not in answer


def test_a_third_time_changes_nothing(talk):
    [done] = read(talk, READ)
    said(talk, SAID)
    [again] = said(talk, SAID, one=False)
    assert (again["status"], again["fact"]) == ("same", done["fact"])
    assert "beside" not in again
    assert now(talk) == BOTH[:1]


def test_an_answer_told_again_to_a_later_attempt_asks_nothing(talk):
    """The stored answer comes each time: to say it once more would never end."""
    read(talk, READ)
    said(talk, SAID, one=False)
    talk[0].conn.execute("UPDATE host_run SET prompt_built_at = prompt_built_at + 60 WHERE run_id = 'run-1'")
    [again] = said(talk, SAID, one=False)
    assert again["status"] == "remembered"
    assert "beside" not in again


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
    assert (done["status"], done["fact"]) == ("same", old["fact"])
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
    assert leads_to(talk, first) == done["fact"]
    assert now(talk) == BOTH[:1]
    kept = talk[0].conn.execute("SELECT fact_key FROM keeping WHERE until IS NULL").fetchall()
    assert [row[0] for row in kept] == [done["fact"].removeprefix("fact:")]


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

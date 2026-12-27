"""#1058: a paper is read again, and the reading words its facts anew, or in another language. What a person forgot or
keeps from the others does not come back by it: it is known by the record, the value and the quote. The rest stays."""

import pytest

from klepa_core.privacy import PrivacyJournal
from test_memory_tools import KEY, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_reader import box, extraction_run, read_document  # noqa: F401  (box is a fixture)
from test_reader import remembered as answered

ROOM_AND_CARD = "Please go to room 7 and bring your insurance card."
LETTER = f"The visit is on 01.03.2027. {ROOM_AND_CARD} Doctor: Veber. Contract 48213377, floor 3. Ref. 48213377."
ROOM = {"statement": "The visit is in room 7", "quote": "go to room 7", "about": "visit", "field": "number",
        "what": "room", "value": "7"}  # fmt: skip
CARD = {"statement": "Bring the insurance card", "quote": ROOM_AND_CARD}
DAY = {"statement": "The visit is on 2027-03-01", "quote": "The visit is on 01.03.2027", "about": "visit",
       "field": "date", "value": "2027-03-01"}  # fmt: skip
DOCTOR = {"statement": "The doctor is Veber", "quote": "Doctor: Veber", "about": "visit", "field": "other",
          "what": "doctor", "value": "Veber"}  # fmt: skip
NUMBER = {"statement": "The contract is 48213377", "quote": "Contract 48213377", "about": "contract",
          "field": "number", "value": "48213377"}  # fmt: skip
# the same, as a reading in another language has it (Spanish: the code's tests hold no Cyrillic)
SALA = {"statement": "La visita es en la sala 7", "quote": "Please go to room 7", "about": "la visita",
        "field": "number", "what": "sala", "value": "7"}  # fmt: skip
TARJETA = {"statement": "Hay que traer la tarjeta del seguro", "quote": "bring your insurance card"}

LA_FECHA = {"statement": "La visita", "what": "fecha"}


@pytest.fixture
def paper(box):  # noqa: F811
    read_document(box, "doc", text=LETTER)
    box.knowledge.journal = PrivacyJournal(box.conn, KEY)
    return box


def read(box, number, *facts, space="shared"):  # noqa: F811
    """A reading of the paper that is done: what Core answered to each fact."""
    run = f"ext-{number}"
    reading = extraction_run(box.conn, "doc", space, run_id=run, text_hash=f"h{number}")
    answers = [answered(box, "doc", call=f"c{at}", run=run, **fact) for at, fact in enumerate(facts)]
    keep = {row[0] for row in box.conn.execute("SELECT fact_key FROM extraction_fact WHERE extraction_id = ?",
                                               (reading,))}  # fmt: skip
    box.knowledge.retire_extracted("doc", keep, reading)
    box.conn.execute("UPDATE extraction SET state = 'done' WHERE id = ?", (reading,))
    return answers


def told(box):  # noqa: F811
    return [row[0] for row in box.conn.execute(
        "SELECT statement FROM fact WHERE superseded_by IS NULL AND status != 'hidden' ORDER BY id")]  # fmt: skip


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize(
    ("gone", "again"),
    [
        (ROOM, SALA),
        (ROOM, SALA | {"field": "other", "what": "lugar"}),
        (ROOM, {"statement": "La visita es en la sala siete", "quote": "go to room 7"}),  # no value, and in words
        (ROOM, {"statement": "Hay que ir a la sala 7", "quote": ROOM_AND_CARD}),
        (CARD, TARJETA),
        (CARD, TARJETA | {"quote": ROOM_AND_CARD}),
        (DOCTOR, {"statement": "El doctor es Weber", "quote": "Doctor: Veber", "about": "doctor"}),
        (DAY, {"statement": "La visita es el 1 de marzo de 2027", "quote": "on 01.03.2027", "about": "la visita",
               "field": "date", "what": "visita", "value": "2027-03-01"}),
        # no field at first, but the words had the number; and a number of its own beside the forgotten one
        ({"statement": "Go to room 7", "quote": ROOM_AND_CARD}, SALA),
        (
            ROOM | {"quote": "go to room 7"},
            {
                "statement": "Sala 7, piso 3",
                "quote": LETTER[LETTER.index("go to") :],
                "field": "number",
                "about": "la visita",
                "what": "piso",
                "value": "3",
            },
        ),
        # the same long number at another place of the paper
        (NUMBER, {"statement": "La referencia es 48213377", "quote": "Ref. 48213377"}),
        # a day told with its year where the forgotten one had none
        (DAY | {"value": "--03-01", "statement": "The visit is on 01.03."}, DAY | LA_FECHA),
        (NUMBER, {"statement": "El contrato es el 48213377", "quote": "48213377", "about": "el contrato",
                  "field": "other", "what": "contrato", "value": "48213377"}),
    ],
)  # fmt: skip
def test_what_was_forgotten_does_not_come_back_in_other_words(paper, gone, again, keep):
    [first] = read(paper, 1, gone)
    if keep:
        paper.knowledge.keep_from_others("owner", [first["fact"][5:]])
    else:
        paper.knowledge.forget(["shared"], "owner", first["fact"])
    [answer] = read(paper, 2, again)
    assert answer["status"] == "forgotten"
    assert told(paper) == []
    assert read(paper, 3, again)[0]["status"] == "forgotten"  # nor by a third


def test_the_rest_of_its_sentence_stays_known(paper):
    """Nobody can tell in another language that the card is not the room: the family keeps the card it has."""
    room, _ = read(paper, 1, ROOM, CARD)
    paper.knowledge.forget(["shared"], "owner", room["fact"])
    read(paper, 2, SALA, TARJETA | {"quote": ROOM_AND_CARD})
    assert told(paper) == [CARD["statement"]]


@pytest.mark.parametrize(
    ("gone", "other"),
    [
        (ROOM, DAY),
        (ROOM, NUMBER),
        (ROOM, DOCTOR),
        (ROOM, TARJETA),  # its own words, without the room's
        (CARD, SALA | {"quote": ROOM_AND_CARD}),  # a number the forgotten one does not tell
        (NUMBER | {"quote": "Contract 48213377, floor 3"},
         {"statement": "Es el piso 3", "quote": "Contract 48213377, floor 3", "field": "number", "what": "piso",
          "about": "la visita", "value": "3"}),
    ],
)  # fmt: skip
def test_another_fact_of_the_paper_is_still_remembered(paper, gone, other):
    [first] = read(paper, 1, gone)
    paper.knowledge.forget(["shared"], "owner", first["fact"])
    assert read(paper, 2, other)[0]["status"] == "remembered"


def test_what_a_reading_only_worded_anew_is_not_forgotten(paper):
    """The first wording went as gone from the text, by no person: the third reading of it brings it back, and the
    second's does not go with it."""
    read(paper, 1, ROOM)
    assert read(paper, 2, SALA)[0]["status"] == "remembered"
    assert told(paper) == [SALA["statement"]]
    assert read(paper, 3, SALA | {"statement": "Vaya a la sala 7"})[0]["status"] == "same"
    assert read(paper, 4, ROOM)[0]["status"] == "remembered"
    assert told(paper) == [ROOM["statement"]]


def test_put_back_it_is_read_as_ever(paper):
    [first] = read(paper, 1, ROOM)
    paper.knowledge.forget(["shared"], "owner", first["fact"])
    paper.knowledge.restore(["shared"], "owner", first["fact"])
    assert read(paper, 2, SALA)[0]["status"] == "remembered"


def test_a_persons_own_paper_too(box):  # noqa: F811
    read_document(box, "doc", person="member", private=True, text=LETTER)
    box.knowledge.journal = PrivacyJournal(box.conn, KEY)
    [first] = read(box, 1, ROOM, space="personal:member")
    box.knowledge.forget(["personal:member"], "member", first["fact"])
    assert read(box, 2, SALA, space="personal:member")[0]["status"] == "forgotten"
    assert told(box) == []

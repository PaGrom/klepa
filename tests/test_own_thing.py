"""#1135: one name, two things: the person's own and the family's. The person's own comes first, whatever the ids are,
and what they told of it is found on either."""

import itertools

import pytest

from helpers import Clock, record
from klepa_core.events import EventLog
from klepa_core.knowledge import Knowledge, MessageSource, RecordSource, Refused
from klepa_core.restore import _apply

OWN, FAMILYS = "personal:owner", "shared"
ORDERS = pytest.mark.parametrize(("own", "familys"), [("other:a", "other:b"), ("other:b", "other:a")])
numbers = itertools.count(1)


@pytest.fixture
def memory(core_db):
    _, conn, _ = core_db
    return Knowledge(conn, EventLog(conn), clock=Clock())


def thing(memory, ident, space, name="dentist"):
    memory.conn.execute(
        "INSERT INTO entity(id, space_id, type, name, created_at, updated_at) VALUES (?, ?, 'other', ?, 0, 0)",
        (ident, space, name),
    )


def told(memory, day, space=OWN, about="Dentist", source=None):
    text = f"the dentist is on {day}.03.2027"
    return memory.remember(
        person="owner", space=space, statement=text, source=source or MessageSource(42, next(numbers), text),
        quote=text, entity=about, field_kind="date", field_value=f"2027-03-{day}", external=False,
    )  # fmt: skip


def days(memory, space=OWN):
    return sorted(str(row["field_value"])[-2:] for row in memory._current([space]))


def hang_on(memory, key, ident):
    """As chance wrote it until #1135."""
    memory.conn.execute("UPDATE fact SET entity_id = ? WHERE key = ?", (ident, key))


@ORDERS
def test_ones_own_thing_comes_before_the_familys_of_the_same_name(memory, own, familys):
    thing(memory, own, OWN)
    first = told(memory, 14)
    thing(memory, familys, FAMILYS)
    second = told(memory, 15)
    assert (second.status, second.key, days(memory)) == ("updated", first.key, ["15"])


@ORDERS
def test_the_family_has_only_its_own(memory, own, familys):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)
    told(memory, 14)
    told(memory, 16, FAMILYS)
    assert (days(memory), days(memory, FAMILYS)) == (["14"], ["16"])
    [row] = memory._current([FAMILYS])
    assert row["entity_id"] == familys


@ORDERS
def test_what_hangs_on_the_familys_thing_is_found_and_updated(memory, own, familys):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)
    first = told(memory, 14)
    hang_on(memory, first.key, familys)
    second = told(memory, 15)
    assert (second.status, second.key, days(memory)) == ("updated", first.key, ["15"])


@ORDERS
def test_the_same_words_again_are_the_same_on_either_thing(memory, own, familys):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)

    def said():
        text = "the dentist is a kind one"
        return memory.remember(person="owner", space=OWN, statement=text, quote=text, entity="dentist", external=False,
                               source=MessageSource(42, next(numbers), text))  # fmt: skip

    first = said()
    hang_on(memory, first.key, familys)
    again = said()
    assert (again.status, again.key) == ("same", first.key)


@ORDERS
def test_what_was_forgotten_of_a_paper_stays_so_on_either_thing(memory, own, familys):
    """The paper is read again in other words: only the thing, the field and the value tell that it is the same."""
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    page = RecordSource("ev1", 1, "Dentist, 14.03.2027, 9:00")
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)

    def read(statement):
        return memory.remember(
            person="owner", space=OWN, statement=statement, quote="Dentist, 14.03.2027", source=page, entity="dentist",
            field_kind="date", field_value="2027-03-14", external=True, asked=True,
        )  # fmt: skip

    first = read("the dentist is on 14.03.2027")
    hang_on(memory, first.key, familys)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    assert read("on 14.03.2027 the owner goes there").status == "forgotten"
    assert days(memory) == []


@ORDERS
@pytest.mark.parametrize("by", ["person", "restore"])
def test_a_forgotten_value_does_not_come_back_beside_a_new_one_on_the_other_thing(memory, own, familys, by):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)
    first = told(memory, 14)
    hang_on(memory, first.key, familys)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    told(memory, 15)
    if by == "person":
        with pytest.raises(Refused, match="another value is current now"):
            memory.restore([OWN], "owner", f"fact:{first.key}")
    else:
        entry = {"item": f"fact:{first.key}", "action": "unhide"}
        assert _apply(memory.conn, entry) == "kept"
    assert days(memory) == ["15"]


def of(memory, key):
    row = memory.conn.execute("SELECT entity_id FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)).fetchone()
    return row["entity_id"]


@ORDERS
def test_a_new_fact_is_written_of_ones_own_thing(memory, own, familys):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)
    assert of(memory, told(memory, 14).key) == own
    assert memory.entity_id("dentist", "other", OWN) == own


@ORDERS
def test_a_thing_that_was_hidden_is_not_meant(memory, own, familys):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)
    memory.conn.execute("UPDATE entity SET status = 'hidden' WHERE id = ?", (own,))
    assert of(memory, told(memory, 14).key) == familys


@pytest.mark.parametrize("hidden", [False, True])
def test_a_forgotten_value_stays_so_beside_a_new_one_of_the_same_or_another_name_of_the_thing(memory, hidden):
    """The other thing has only the alias in common; and the fact's own thing counts though it is hidden itself."""
    thing(memory, "other:a", OWN)
    first = told(memory, 14)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    if hidden:
        told(memory, 15)
        memory.conn.execute("UPDATE entity SET status = 'hidden'")
    else:
        thing(memory, "other:b", FAMILYS, name="Dr. Weber")
        memory.conn.execute("UPDATE entity SET aliases = '[\"Dr. Weber\"]' WHERE id = 'other:a'")
        hang_on(memory, told(memory, 15, about="Dr. Weber").key, "other:b")
    with pytest.raises(Refused, match="another value is current now"):
        memory.restore([OWN], "owner", f"fact:{first.key}")


def test_a_fact_is_not_the_newer_value_of_itself(memory):
    """After a restore an "unhide" may meet a fact that is there already."""
    first = told(memory, 14)
    assert _apply(memory.conn, {"item": f"fact:{first.key}", "action": "unhide"}) == "applied"
    assert days(memory) == ["14"]


def test_what_a_paper_says_against_a_person_comes_back_beside_their_word(memory):
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    page = RecordSource("ev1", 1, "the dentist is on 14.03.2027")
    told(memory, 15)
    against = told(memory, 14, source=page)
    assert against.status == "conflict"
    memory.forget([OWN], "owner", f"fact:{against.key}")
    assert _apply(memory.conn, {"item": f"fact:{against.key}", "action": "unhide"}) == "applied"


def test_words_of_no_thing_and_the_same_words_of_a_thing_are_two_facts(memory):
    def said(about):
        text = "the dentist is a kind one"
        return memory.remember(person="owner", space=OWN, statement=text, quote=text, entity=about, external=False,
                               source=MessageSource(42, next(numbers), text)).status  # fmt: skip

    assert [said(None), said(None), said("dentist"), said("dentist")] == ["remembered", "same", "remembered", "same"]


@ORDERS
def test_of_a_pair_as_chance_made_it_the_newer_is_corrected(memory, own, familys):
    thing(memory, own, OWN)
    thing(memory, familys, FAMILYS)
    told(memory, 14)
    second = told(memory, 15, about="eye doctor")
    hang_on(memory, second.key, familys)
    third = told(memory, 16)
    assert (third.status, third.key, days(memory)) == ("updated", second.key, ["14", "16"])


def two_doctors(memory):
    """Two things of the family's that share an other name are two things all the same."""
    thing(memory, "other:a", FAMILYS)
    thing(memory, "other:b", FAMILYS, name="eye doctor")
    memory.conn.execute("UPDATE entity SET aliases = '[\"doctor\"]' WHERE id IN ('other:a', 'other:b')")
    told(memory, 14, FAMILYS)
    return told(memory, 20, FAMILYS, about="eye doctor")


def test_a_shared_other_name_joins_no_two_things(memory):
    two_doctors(memory)
    assert told(memory, 15, FAMILYS, about="doctor").status == "updated"
    assert days(memory, FAMILYS) == ["15", "20"]


def test_a_fact_comes_back_beside_that_of_a_thing_that_shares_an_other_name(memory):
    eyes = two_doctors(memory)
    memory.forget([FAMILYS], "owner", f"fact:{eyes.key}")
    memory.restore([FAMILYS], "owner", f"fact:{eyes.key}")
    assert days(memory, FAMILYS) == ["14", "20"]


def test_a_private_word_on_the_familys_thing_leaves_the_familys_alone(memory):
    thing(memory, "other:a", FAMILYS)
    told(memory, 14, FAMILYS)
    mine = told(memory, 15)
    assert (mine.status, days(memory), days(memory, FAMILYS)) == ("remembered", ["15"], ["14"])


def test_the_familys_value_does_not_stand_in_the_way_of_a_private_one(memory):
    thing(memory, "other:a", FAMILYS)
    mine = told(memory, 15)
    memory.forget([OWN], "owner", f"fact:{mine.key}")
    told(memory, 14, FAMILYS)
    memory.restore([OWN], "owner", f"fact:{mine.key}")
    assert (days(memory), days(memory, FAMILYS)) == (["15"], ["14"])


def test_the_same_words_for_the_family_and_for_oneself_are_two_facts(memory):
    thing(memory, "other:a", FAMILYS)

    def said(space):
        text = "the dentist is a kind one"
        return memory.remember(person="owner", space=space, statement=text, quote=text, entity="dentist",
                               external=False, source=MessageSource(42, next(numbers), text)).status  # fmt: skip

    assert [said(FAMILYS), said(OWN)] == ["remembered", "remembered"]


def test_what_a_paper_says_against_a_word_does_not_keep_the_word_away(memory):
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    word = told(memory, 15)
    against = told(memory, 14, source=RecordSource("ev1", 1, "the dentist is on 14.03.2027"))
    assert against.status == "conflict"
    memory.forget([OWN], "owner", f"fact:{word.key}")
    memory.restore([OWN], "owner", f"fact:{word.key}")
    assert days(memory) == ["14", "15"]


def test_what_was_forgotten_of_one_thing_is_not_of_another(memory):
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    page = RecordSource("ev1", 1, "Dentist, 14.03.2027")

    def read(about, statement):
        return memory.remember(
            person="owner", space=OWN, statement=statement, quote="Dentist, 14.03.2027", source=page, entity=about,
            field_kind="date", field_value="2027-03-14", external=True, asked=True,
        )  # fmt: skip

    first = read("dentist", "the dentist is on 14.03.2027")
    memory.forget([OWN], "owner", f"fact:{first.key}")
    assert read("eye doctor", "on 14.03.2027 the eyes are looked at").status == "remembered"


def test_things_of_other_names_and_of_others_stay_apart(memory):
    thing(memory, "other:a", "personal:member")
    first = told(memory, 14)
    second = told(memory, 15, about="eye doctor")
    third = told(memory, 16, FAMILYS)
    assert [one.status for one in (first, second, third)] == ["remembered"] * 3
    assert (days(memory), days(memory, FAMILYS)) == (["14", "15"], ["16"])
    ids = {row["entity_id"] for space in (OWN, FAMILYS) for row in memory._current([space])}
    assert len(ids) == 3
    assert "other:a" not in ids

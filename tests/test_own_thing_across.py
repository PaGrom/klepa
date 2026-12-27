"""#1135 with #1058: one name in two scripts and in two spaces. The person's own thing first, then the one that has the
field, then the one written so; and what was told or forgotten before is found on every one of them."""

# ruff: noqa: F811 (the fixture of the other file)
import pytest

from helpers import record
from klepa_core.knowledge import MessageSource, RecordSource, Refused, Said, things_called
from klepa_core.privacy import PrivacyJournal
from klepa_core.restore import _apply
from test_own_thing import FAMILYS, ORDERS, OWN, days, hang_on, memory, numbers, of, told  # noqa: F401

LATIN = "Felix Winter"
CYRILLIC = "\u0424\u0435\u043b\u0438\u043a\u0441 \u0412\u0438\u043d\u0442\u0435\u0440"
MARIA, MASHA = "\u041c\u0430\u0440\u0438\u044f", "\u041c\u0430\u0448\u0430"
BOTH = pytest.mark.parametrize("space", [OWN, FAMILYS])  # where the second thing of the name is


def thing(memory, ident, space, name, kind="other", aliases="[]"):
    memory.conn.execute(
        "INSERT INTO entity(id, space_id, type, name, aliases, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, 0)",
        (ident, space, kind, name, aliases),
    )


def meant(memory, name, space=OWN, field="date", kind="other", member=None):
    return things_called(memory.conn, name, kind, space, field, member).meant


@ORDERS
def test_ones_own_comes_first_though_the_familys_has_the_field_and_is_written_so(memory, own, familys):
    thing(memory, own, OWN, CYRILLIC)
    thing(memory, familys, FAMILYS, LATIN)
    first = told(memory, 14, about=LATIN)
    hang_on(memory, first.key, familys)
    second = told(memory, 15, about=LATIN)
    assert (second.status, second.key, days(memory)) == ("updated", first.key, ["15"])
    assert of(memory, first.key) == own


@BOTH
@ORDERS
def test_in_one_space_the_field_comes_before_the_writing(memory, own, familys, space):
    has, written = own, familys
    thing(memory, has, space, CYRILLIC)
    first = told(memory, 14, about=CYRILLIC)
    thing(memory, written, space, LATIN)
    assert meant(memory, LATIN) == [has]
    assert meant(memory, LATIN, field="number") == [written]
    second = told(memory, 15, about=LATIN)
    assert (second.status, second.key, days(memory)) == ("updated", first.key, ["15"])


def test_one_of_each_space_is_meant_and_every_one_is_known(memory):
    for ident, space, name in (
        ("a", FAMILYS, LATIN),
        ("b", FAMILYS, CYRILLIC),
        ("c", OWN, CYRILLIC),
        ("d", OWN, LATIN),
    ):
        thing(memory, ident, space, name)
    assert things_called(memory.conn, LATIN, "other", OWN)[:2] == (["d", "a"], ["d", "c", "a", "b"])
    assert things_called(memory.conn, LATIN, "other", FAMILYS)[:2] == (["a"], ["a", "b"])


@BOTH
@ORDERS
def test_what_was_forgotten_of_a_paper_does_not_come_back_by_the_other_script(memory, own, familys, space):
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    page = RecordSource("ev1", 1, "Felix Winter, 14.03.2027, 9:00")
    thing(memory, own, OWN, LATIN)
    thing(memory, familys, space, CYRILLIC)

    def read(statement, about):
        return memory.remember(
            person="owner", space=OWN, statement=statement, quote="Felix Winter, 14.03.2027", source=page,
            entity=about, field_kind="date", field_value="2027-03-14", external=True, asked=True, reading=True,
        )  # fmt: skip

    first = read("he comes on 14.03.2027", LATIN)
    hang_on(memory, first.key, familys)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    assert read("on 14.03.2027 he is here", LATIN).status == "forgotten"
    assert read("the day is 14.03.2027", CYRILLIC).status == "forgotten"
    assert days(memory) == []


@BOTH
@ORDERS
def test_the_same_words_are_the_same_in_either_script(memory, own, familys, space):
    thing(memory, own, OWN, LATIN)
    thing(memory, familys, space, CYRILLIC)

    def said(about):
        text = "he likes tea"
        return memory.remember(person="owner", space=OWN, statement=text, quote=text, entity=about, external=False,
                               source=MessageSource(42, next(numbers), text))  # fmt: skip

    first = said(LATIN)
    hang_on(memory, first.key, familys)
    again = said(LATIN)
    assert (again.status, again.key) == ("same", first.key)


@BOTH
@ORDERS
@pytest.mark.parametrize("by", ["person", "restore"])
def test_a_forgotten_value_does_not_come_back_beside_a_new_one_in_the_other_script(memory, own, familys, space, by):
    thing(memory, own, OWN, LATIN)
    thing(memory, familys, space, CYRILLIC)
    first = told(memory, 14, about=LATIN)
    hang_on(memory, first.key, familys)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    second = told(memory, 15, about=LATIN)
    assert of(memory, second.key) == own
    if by == "person":
        with pytest.raises(Refused, match="another value is current now"):
            memory.restore([OWN], "owner", f"fact:{first.key}")
    else:
        assert _apply(memory.conn, {"item": f"fact:{first.key}", "action": "unhide"}) == "kept"
    assert days(memory) == ["15"]


@pytest.mark.parametrize("space", [OWN, FAMILYS])
def test_the_cat_of_the_name_keeps_nothing_away_and_takes_nothing(memory, space):
    thing(memory, "person:a", FAMILYS, LATIN, "person")
    thing(memory, "pet:a", space, CYRILLIC, "pet")
    assert meant(memory, LATIN, kind="person") == ["person:a"]
    first = told(memory, 14, about=LATIN)
    hang_on(memory, first.key, "person:a")
    memory.forget([OWN], "owner", f"fact:{first.key}")
    hang_on(memory, told(memory, 15, about="somebody").key, "pet:a")
    memory.restore([OWN], "owner", f"fact:{first.key}")
    assert days(memory) == ["14", "15"]


def test_an_other_name_shared_in_two_scripts_makes_no_one_thing(memory):
    thing(memory, "other:a", OWN, "dentist", aliases=f'["{LATIN}"]')
    thing(memory, "other:b", OWN, "eye doctor", aliases=f'["{CYRILLIC}"]')
    first = told(memory, 14, about="dentist")
    memory.forget([OWN], "owner", f"fact:{first.key}")
    told(memory, 15, about="eye doctor")
    memory.restore([OWN], "owner", f"fact:{first.key}")
    assert days(memory) == ["14", "15"]


@pytest.mark.parametrize("kind", ["person", "other"])
@pytest.mark.parametrize("name", [LATIN, CYRILLIC, MARIA, MASHA])
def test_a_paper_of_the_familys_never_means_a_private_thing(memory, name, kind):
    """Neither by the field, nor by the writing, nor by the short name of a member."""
    memory.members = [MARIA]
    for ident, called in (("person:a", LATIN), ("person:b", MARIA)):
        thing(memory, ident, OWN, called, "person")
        hang_on(memory, told(memory, 14, about=called).key, ident)
    assert things_called(memory.conn, name, kind, FAMILYS, "date", MARIA) == ([], [], [])
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    done = memory.remember(
        person="owner", space=FAMILYS, statement="the day is 16.03.2027", quote="16.03.2027", entity=name,
        source=RecordSource("ev1", 1, "16.03.2027"), entity_type=kind, field_kind="date", field_value="2027-03-16",
        external=True, reading=True,
    )  # fmt: skip
    assert done.status == "remembered"
    row = memory.conn.execute(
        "SELECT e.space_id FROM fact f JOIN entity e ON e.id = f.entity_id WHERE f.key = ?", (done.key,)
    ).fetchone()
    assert (row["space_id"], days(memory, FAMILYS)) == (FAMILYS, ["16"])
    assert set(days(memory)) == {"14"}


def test_the_short_name_of_a_member_means_ones_own_thing_of_them_first(memory):
    thing(memory, "person:a", FAMILYS, MARIA, "person")
    thing(memory, "person:b", OWN, MARIA, "person")
    assert meant(memory, MASHA, kind="person", member=MARIA) == ["person:b", "person:a"]
    assert meant(memory, MASHA, FAMILYS, kind="person", member=MARIA) == ["person:a"]
    thing(memory, "person:c", OWN, MASHA, "person")  # ones own plumber, filed under that very name
    assert meant(memory, MASHA, kind="person", member=MARIA) == ["person:c"]
    assert things_called(memory.conn, MASHA, "person", OWN, "date", MARIA)[1:] == (
        ["person:c"],
        ["person:c", "person:b", "person:a"],
    )


def test_what_was_forgotten_of_a_voice_message_is_known_in_the_other_script(memory):
    memory.journal = PrivacyJournal(memory.conn, b"k" * 32)
    record(memory.conn, "ev1", chat_id=42, message_id=1)
    first = told(memory, 14, FAMILYS, LATIN, RecordSource("ev1", 1, "the dentist is on 14.03.2027"))
    memory.forget([FAMILYS], "owner", f"fact:{first.key}")
    again = Said("he comes", "he comes", "date", "2027-03-14", None)
    assert memory.was_put_out("ev1", 42, 1, again, CYRILLIC) == first.key
    assert memory.was_put_out("ev1", 42, 1, again, "Felix Sommer") is None


@BOTH
def test_a_thing_that_was_hidden_keeps_no_value_away(memory, space):
    thing(memory, "other:a", OWN, LATIN)
    thing(memory, "other:b", space, CYRILLIC)
    first = told(memory, 14, about=LATIN)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    hang_on(memory, told(memory, 15, about=LATIN).key, "other:b")
    memory.conn.execute("UPDATE entity SET status = 'hidden' WHERE id = 'other:b'")
    memory.restore([OWN], "owner", f"fact:{first.key}")
    assert of(memory, first.key) == "other:a"


FELIX, FELIKS = LATIN.split()[0], CYRILLIC.split()[0]


def size(memory, about, kind, value, space=OWN):
    text = f"size {value}"
    return memory.remember(
        person="owner", space=space, statement=text, quote=text, source=MessageSource(42, next(numbers), text),
        entity=about, entity_type=kind, field_kind="number:size", field_value=str(value), external=False,
    )  # fmt: skip


def sizes(memory, space=OWN):
    return sorted((row["entity_name"], row["field_value"]) for row in memory._current([space]))


@BOTH
@pytest.mark.parametrize(
    ("said", "now"),
    [
        ([(FELIX, "person", 38), (FELIKS, "pet", 4), (FELIX, "other", 39)], [(FELIX, "39"), (FELIKS, "4")]),
        ([(FELIX, "person", 38), (FELIX, "other", 39), (FELIKS, "pet", 4)], [(FELIX, "39"), (FELIKS, "4")]),
        ([(FELIX, "person", 38), (FELIX, "other", 39), (FELIX, "person", 40)], [(FELIX, "40")]),
        ([(FELIKS, "pet", 4), (FELIX, "other", 39)], [(FELIX, "39"), (FELIKS, "4")]),
        ([(FELIKS, "pet", 4), (FELIKS, "other", 5), (FELIX, "person", 38)], [(FELIX, "38"), (FELIKS, "5")]),
    ],
)
def test_without_a_kind_it_is_the_thing_written_so_and_the_cat_keeps_its_own(memory, space, said, now):
    """`remember` without about_type says "other": that is no word on what the thing is."""
    thing(memory, "person:a", FAMILYS, FELIX, "person")
    thing(memory, "pet:a", space, FELIKS, "pet")
    for one in said:
        size(memory, *one)
    assert sizes(memory) == now


def test_without_a_kind_nothing_of_the_familys_cat_goes_to_the_member(memory):
    thing(memory, "person:a", FAMILYS, FELIX, "person")
    thing(memory, "pet:a", FAMILYS, FELIKS, "pet")
    size(memory, FELIKS, "pet", 4, FAMILYS)
    assert size(memory, FELIX, "other", 39, FAMILYS).status == "remembered"
    assert sizes(memory, FAMILYS) == [(FELIX, "39"), (FELIKS, "4")]


def test_a_thing_of_the_kind_said_comes_before_one_only_written_so(memory):
    thing(memory, "pet:a", OWN, FELIKS, "pet")
    thing(memory, "person:a", FAMILYS, FELIX, "person")
    size(memory, FELIKS, "pet", 4)
    assert size(memory, FELIKS, "person", 38).status == "remembered"
    assert sizes(memory) == [(FELIX, "38"), (FELIKS, "4")]


def test_the_same_words_of_somebody_of_a_members_short_name_are_a_fact_of_their_own(memory):
    memory.members = [MARIA]
    thing(memory, "person:a", FAMILYS, MARIA, "person")
    thing(memory, "person:b", FAMILYS, MASHA, "person")  # the plumber
    record(memory.conn, "ev1", chat_id=42, message_id=1)

    def read(about):
        return memory.remember(
            person="owner", space=FAMILYS, statement="allergic to nuts", quote="allergic to nuts", entity=about,
            source=RecordSource("ev1", 1, "allergic to nuts"), entity_type="person", external=True, reading=True,
        )  # fmt: skip

    first = read(MARIA)
    assert [read(MASHA).status, read(MASHA).status] == ["remembered", "same"]
    memory.conn.execute("UPDATE fact SET status = 'hidden' WHERE key != ?", (first.key,))
    memory.forget([FAMILYS], "owner", f"fact:{first.key}")
    assert read(MASHA).status == "forgotten"  # the record's own words, whoever they are of


def test_the_value_of_the_cat_does_not_keep_the_plumbers_away(memory):
    """One name in one script, two kinds."""
    thing(memory, "pet:a", OWN, MASHA, "pet")
    thing(memory, "person:a", FAMILYS, MASHA, "person")
    size(memory, MASHA, "pet", 4)
    plumber = size(memory, MASHA, "person", 38)
    memory.forget([OWN], "owner", f"fact:{plumber.key}")
    memory.restore([OWN], "owner", f"fact:{plumber.key}")
    assert sizes(memory) == [(MASHA, "38"), (MASHA, "4")]


def test_a_thing_of_no_kind_written_so_hides_no_person_written_so(memory):
    thing(memory, "other:a", OWN, FELIX)
    thing(memory, "pet:a", OWN, FELIKS, "pet")
    thing(memory, "person:a", FAMILYS, FELIX, "person")
    size(memory, FELIKS, "pet", 4)
    size(memory, FELIX, "other", 39)
    assert sizes(memory) == [(FELIX, "39"), (FELIKS, "4")]


def test_the_one_thing_written_so_is_meant_whatever_its_kind(memory):
    """As it always was: a model may call a clinic a person once and an organisation the next time."""
    thing(memory, "org:a", FAMILYS, FELIX, "organization")
    assert meant(memory, FELIX, FAMILYS, kind="person") == ["org:a"]
    assert meant(memory, FELIKS, FAMILYS, kind="person") == []


@ORDERS
def test_a_thing_of_no_kind_may_be_the_person_and_keeps_the_old_value_away(memory, own, familys):
    thing(memory, own, OWN, LATIN)
    thing(memory, familys, FAMILYS, CYRILLIC, "person")
    first = told(memory, 14, about=LATIN)
    memory.forget([OWN], "owner", f"fact:{first.key}")
    hang_on(memory, told(memory, 15, about=LATIN).key, familys)
    with pytest.raises(Refused, match="another value is current now"):
        memory.restore([OWN], "owner", f"fact:{first.key}")

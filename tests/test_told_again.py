"""#1089: what a person keeps to themselves of a message does not go to the family when the model remembers it once more
from there without `private`: named by the message, typed or spoken, or by the recording; also what they forgot since,
and a value they corrected. The rest of the same sentence still goes to the family."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.knowledge import MessageSource
from klepa_core.still_says import only_without_it
from test_memory_tools import call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_spoken_secret import familys, voice

OPERATION = {"statement": "Nora has an operation on 14 March", "quote": "I have an operation on 14 March"}
GUESTS = {"statement": "The guests come on 14 March", "quote": "The guests come on 14 March"}
BOTH = "The guests come on 14 March, and only for me: I have an operation on 14 March"
WHOLE = {"quote": BOTH}
HER_DAY = {"about": "operation", "field": "date", "what": "day", "value": "--03-14"}
THEIR_DAY = {"about": "guests", "field": "date", "what": "visit", "value": "--03-14"}


def told(stand, how, words=BOTH):
    """The message, typed or spoken, and how the model names it in a later turn. The members' names tell nothing."""
    stand[0].names.update({"owner": "Nora", "member": "Felix"})
    if how == "typed":
        turn(stand, OWNER, "run-1", words, 12)
    else:
        voice(stand, words)
    return {"record": "voice12"} if how == "record" else {"message": 12}


def later(stand, words="what did I tell you this morning?"):
    turn(stand, OWNER, "run-2", words, 30)


WAYS = pytest.mark.parametrize("how", ["typed", "message", "record"])


@WAYS
@pytest.mark.parametrize("in_the_same_turn", [True, False])
def test_what_they_keep_stays_theirs(mem, how, in_the_same_turn):  # noqa: F811
    named = told(mem, how)
    key = call(mem, "remember", OPERATION | {"private": True})["fact"]
    if not in_the_same_turn:
        later(mem)
    again = call(mem, "remember", OPERATION | named, run_id="run-1" if in_the_same_turn else "run-2")
    assert (again["status"], again["space"], again["fact"]) == ("same", "personal", key)
    assert familys(mem) == []


@WAYS
@pytest.mark.parametrize("kept", [{}, WHOLE, HER_DAY, WHOLE | HER_DAY])
@pytest.mark.parametrize("theirs", [{}, WHOLE, THEIR_DAY, WHOLE | THEIR_DAY])
def test_the_familys_half_of_the_sentence_is_not_held_back(mem, how, kept, theirs):  # noqa: F811
    named = told(mem, how)
    call(mem, "remember", OPERATION | kept | {"private": True})
    later(mem)
    assert call(mem, "remember", GUESTS | theirs | named, run_id="run-2")["space"] == "shared"
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]


@WAYS
@pytest.mark.parametrize(
    "again",
    [
        {"statement": "Something awaits her in March", "quote": OPERATION["quote"]},  # says nothing of its own quote
        {"statement": "Something awaits her in March", "quote": BOTH},
        {"statement": "Something awaits her", "quote": "an operation on 14 March"},
        {"statement": "The guests come though an operation is near", "quote": BOTH},  # tells both
        {"statement": "Nora tiene algo el 14 de marzo", "quote": OPERATION["quote"]},  # another language
    ],
)
def test_in_doubt_it_stays_theirs(mem, how, again):  # noqa: F811
    named = told(mem, how)
    call(mem, "remember", OPERATION | {"private": True})
    later(mem)
    assert call(mem, "remember", again | named, run_id="run-2")["space"] == "personal"


@WAYS
@pytest.mark.parametrize(
    ("words", "kept", "again"),
    [
        ("I have an operation at the clinic on 14 March", "Nora has an operation on 14 March",
         "Nora will be at the clinic on 14 March"),
        ("imam operaciju u bolnici 14. marta", "Nora ima operaciju 14. marta", "Nora je u bolnici 14. marta"),
    ],
)  # fmt: skip
def test_the_same_words_told_by_another_of_their_words(mem, how, words, kept, again):  # noqa: F811
    named = told(mem, how, f"Only for me: {words}")
    call(mem, "remember", {"statement": kept, "quote": words, "private": True})
    later(mem)
    assert call(mem, "remember", {"statement": again, "quote": words} | named, run_id="run-2")["space"] == "personal"
    assert familys(mem) == []


@WAYS
def test_kept_in_another_language_it_is_known_by_its_quote(mem, how):  # noqa: F811
    named = told(mem, how)
    call(mem, "remember", OPERATION | {"statement": "Irá al quirófano", "private": True})
    later(mem)
    assert call(mem, "remember", OPERATION | named, run_id="run-2")["space"] == "personal"


@WAYS
def test_kept_and_then_forgotten_it_does_not_come_back_for_the_family(mem, how):  # noqa: F811
    named = told(mem, how)
    key = call(mem, "remember", OPERATION | {"private": True})["fact"]
    turn(mem, OWNER, "run-f", "forget the operation", 29)
    call(mem, "forget", {"item": key}, run_id="run-f")
    later(mem)
    again = call(mem, "remember", OPERATION | named, run_id="run-2")
    assert (again["status"], again["space"], again["fact"]) == ("forgotten", "personal", key)
    assert familys(mem) == []
    assert "with undo" in again["say"]
    call(mem, "forget", {"item": key, "undo": True}, run_id="run-2")  # the way back it names works, for them alone
    assert mem[0].knowledge.kept_of("owner", [], OWNER, 12)[0].hidden is False
    assert familys(mem) == []


def test_what_no_person_had_forgotten_is_not_called_forgotten(mem):  # noqa: F811
    """Their own copy also goes when they open the fact to everyone; nobody asked to forget it."""
    told(mem, "typed")
    key = call(mem, "remember", OPERATION | {"private": True})["fact"][5:]
    mem[0].knowledge.drop_own("owner", [key])
    later(mem)
    assert call(mem, "remember", OPERATION | {"message": 12}, run_id="run-2")["status"] == "remembered"


CODE = {"about": "safe", "field": "id", "what": "code"}


@WAYS
def test_a_value_they_corrected_does_not_go_to_the_family(mem, how):  # noqa: F811
    named = told(mem, how, "Only for me: the code of the safe is 1234")
    old = CODE | {"statement": "The code of the safe is 1234", "quote": "the code of the safe is 1234", "value": "1234"}
    new = CODE | {"statement": "The code of the safe is 5678", "quote": "the code of the safe is 5678", "value": "5678"}
    call(mem, "remember", old | {"private": True})
    turn(mem, OWNER, "run-c", "Only for me: the code of the safe is 5678", 20)
    call(mem, "remember", new | {"private": True}, run_id="run-c")
    later(mem)
    again = call(mem, "remember", old | named, run_id="run-2")
    assert again["space"] == "personal"
    assert "5678" in again["say"]
    assert "1234" not in again["say"]  # what holds now, not what they corrected
    assert familys(mem) == []


@WAYS
def test_their_own_for_everyone_opens_it(mem, how):  # noqa: F811
    named = told(mem, how)
    call(mem, "remember", OPERATION | {"private": True})
    later(mem, "Tell everyone about my operation")
    for _ in range(2):  # told once more it is the family's, and no secret again
        again = call(mem, "remember", OPERATION | named | {"for_everyone": True}, run_id="run-2")
        assert again["space"] == "shared"
    assert call(mem, "remember", OPERATION | named, run_id="run-2")["space"] == "shared"


@WAYS
def test_what_the_family_was_told_in_other_words_is_no_secret_again(mem, how):  # noqa: F811
    named = told(mem, how)
    call(mem, "remember", OPERATION | {"private": True})
    later(mem, "Tell everyone about my operation")
    known = OPERATION | {"statement": "On 14 March Nora has an operation"}
    call(mem, "remember", known | named | {"for_everyone": True}, run_id="run-2")
    assert call(mem, "remember", known | named, run_id="run-2")["space"] == "shared"


def test_the_models_wish_is_not_their_word(mem):  # noqa: F811
    told(mem, "typed")
    call(mem, "remember", OPERATION | {"private": True})
    later(mem)
    again = call(mem, "remember", OPERATION | {"message": 12, "for_everyone": True}, run_id="run-2")
    assert "do not say plainly" in again["say"]
    assert familys(mem) == []


def test_said_anew_in_another_message_it_is_what_they_say_now(mem):  # noqa: F811
    told(mem, "typed")
    call(mem, "remember", OPERATION | {"private": True})
    turn(mem, OWNER, "run-2", "I have an operation on 14 March", 30)
    assert call(mem, "remember", OPERATION, run_id="run-2")["space"] == "shared"


def twice(
    stand, how, fact=OPERATION, first=BOTH, second="Only for me, I say it again: I have an operation on 14 March"
):
    """Kept from one message and once more from another, 15. The model names the second in a later turn."""
    told(stand, how, first)
    key = call(stand, "remember", fact | {"private": True})["fact"]
    if how == "typed":
        turn(stand, OWNER, "run-t", second, 15)
    else:
        voice(stand, second, 15, run="run-t")
    again = call(stand, "remember", fact | {"private": True}, run_id="run-t")
    assert (again["status"], again["space"], again["fact"]) == ("same", "personal", key)
    later(stand)
    return key, {"record": "voice15"} if how == "record" else {"message": 15}


@WAYS
@pytest.mark.parametrize("day", [{}, HER_DAY])
@pytest.mark.parametrize("message", ["first", "second"])
def test_kept_twice_it_stays_theirs_from_either_message(mem, how, day, message):  # noqa: F811
    """#1090"""
    key, named = twice(mem, how, OPERATION | day)
    if message == "first":
        named = {"record": "voice12"} if how == "record" else {"message": 12}
    for fact in (OPERATION | day, OPERATION):
        again = call(mem, "remember", fact | named, run_id="run-2")
        assert (again["status"], again["space"], again["fact"]) == ("same", "personal", key)
    assert familys(mem) == []


@WAYS
def test_kept_twice_and_forgotten_it_does_not_come_back(mem, how):  # noqa: F811
    key, named = twice(mem, how)
    call(mem, "forget", {"item": key}, run_id="run-2")
    assert call(mem, "remember", OPERATION | named, run_id="run-2")["status"] == "forgotten"
    assert familys(mem) == []


@WAYS
def test_kept_twice_the_rest_of_the_second_message_is_the_familys(mem, how):  # noqa: F811
    _, named = twice(mem, how, second=BOTH)
    assert call(mem, "remember", GUESTS | named, run_id="run-2")["space"] == "shared"


def said_in(stand, key):
    """Each way it was said, and in which message."""
    return [
        tuple(row) for row in stand[0].conn.execute(
            "SELECT s.statement, s.field_value, s.message_id FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id "
            "WHERE k.fact_key = ? ORDER BY s.rowid", (key[5:],),
        )
    ]  # fmt: skip


def versions(stand, key):
    return (
        stand[0]
        .conn.execute(
            "SELECT version, statement, field_value, source_message_id FROM fact WHERE key = ? ORDER BY version",
            (key[5:],),
        )
        .fetchall()
    )


def test_only_another_message_is_written_down(mem):  # noqa: F811
    """Not the same one again, and what the fact says stays."""
    words = "I have an operation on 14 March 2027"
    fact = OPERATION | HER_DAY | {"value": "2027-03-14", "quote": words}
    key, _ = twice(mem, "typed", fact, words, f"again: {words}")
    turn(mem, OWNER, "run-3", "only for me, my operation is on 14 March", 31)
    other = {"statement": "Nora's operation is on 14 March", "quote": "my operation is on 14 March"} | HER_DAY
    for _ in range(2):
        assert call(mem, "remember", other | {"private": True}, run_id="run-3")["status"] == "same"
    said = (OPERATION["statement"], "2027-03-14")
    assert [tuple(row) for row in versions(mem, key)] == [(1, *said, 12)]
    assert said_in(mem, key) == [(*said, 12), (*said, 15), (other["statement"], "--03-14", 31)]


def test_what_the_family_says_twice_is_written_once(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", GUESTS["quote"], 12)
    key = call(mem, "remember", GUESTS)["fact"]
    turn(mem, OWNER, "run-2", GUESTS["quote"], 15)
    assert call(mem, "remember", GUESTS, run_id="run-2")["status"] == "same"
    assert len(versions(mem, key)) == 1


def test_a_paper_that_says_otherwise_still_does_when_they_say_it_again(mem):  # noqa: F811
    """What a paper says against the fact stands beside its row, and so beside the new one."""
    told(mem, "typed")
    key = call(mem, "remember", OPERATION | HER_DAY | {"private": True})["fact"][5:]
    conn = mem[0].conn
    row = dict(conn.execute("SELECT * FROM fact WHERE key = ?", (key,)).fetchone())
    row |= {"key": "paper", "conflict_with": row.pop("id"), "status": "extracted", "field_value": "--03-15"}
    conn.execute(f"INSERT INTO fact({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    turn(mem, OWNER, "run-2", "only for me: I have an operation on 14 March", 15)
    call(mem, "remember", OPERATION | HER_DAY | {"private": True}, run_id="run-2")
    beside = conn.execute(
        "SELECT now.version FROM fact JOIN fact now ON now.id = fact.conflict_with WHERE fact.key = 'paper'"
    ).fetchone()
    assert beside[0] == 1


def test_a_yearly_day_kept_twice_stays_yearly(mem):  # noqa: F811
    words = "I have an operation on 14 March every year"
    fact = OPERATION | HER_DAY | {"quote": words, "repeat": "yearly"}
    twice(mem, "typed", fact, words, f"again: {words}")
    repeats = mem[0].conn.execute("SELECT repeat FROM keeping_said").fetchall()
    assert [row[0] for row in repeats] == ["yearly", "yearly"]


def test_opened_to_everyone_twice_it_is_written_once(mem):  # noqa: F811
    """`asked` is also their word that it is for everyone, and that needs no second row."""
    for message in (12, 15):
        source = MessageSource(OWNER, message, OPERATION["quote"])
        done = mem[0].knowledge.remember(person="owner", space="shared", source=source, external=False, asked=True,
                                         **OPERATION)  # fmt: skip
    assert (done.status, done.version) == ("same", 1)


@pytest.mark.parametrize("day", [{}, HER_DAY])
def test_kept_after_their_own_paper_said_it(mem, day):  # noqa: F811
    """Their word takes the place of the paper's, with a field or without, and holds from the message."""
    box = mem[0]
    store(box.conn, "letter", "owner", "letter.pdf")
    box.conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'letter'")
    read_as(box.conn, "letter", OPERATION["quote"])
    told(mem, "typed")
    key = call(mem, "remember", OPERATION | day | {"record": "letter"})["fact"]
    assert call(mem, "remember", OPERATION | day | {"private": True})["fact"] == key
    later(mem)
    again = call(mem, "remember", OPERATION | day | {"message": 12}, run_id="run-2")
    assert (again["status"], again["space"], again["fact"]) == ("same", "personal", key)
    assert familys(mem) == []
    assert box.conn.execute("SELECT status FROM fact WHERE superseded_by IS NULL").fetchone()[0] == "confirmed"


@pytest.mark.parametrize("day", [{}, HER_DAY])
def test_kept_from_a_family_paper_and_then_said_it_stays_theirs_from_the_paper(mem, day):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "letter.pdf")
    read_as(mem[0].conn, "letter", OPERATION["quote"])
    told(mem, "typed", "Only for me, what the letter says")
    call(mem, "remember", OPERATION | day | {"record": "letter", "private": True})
    turn(mem, OWNER, "run-b", "Only for me: I have an operation on 14 March", 15)
    call(mem, "remember", OPERATION | day | {"private": True}, run_id="run-b")
    later(mem)
    assert call(mem, "remember", OPERATION | day | {"record": "letter"}, run_id="run-2")["space"] == "personal"
    assert familys(mem) == []


def test_kept_twice_and_opened_from_the_first_message_leaves_no_own_copy(mem):  # noqa: F811
    mine = OPERATION | HER_DAY | {"statement": "Nora has her operation on 14 March", "private": True}
    told(mem, "typed")
    call(mem, "remember", mine)
    turn(mem, OWNER, "run-b", BOTH, 15)
    call(mem, "remember", mine, run_id="run-b")
    later(mem, "Tell everyone about my operation")
    call(mem, "remember", OPERATION | HER_DAY | {"message": 12, "for_everyone": True}, run_id="run-2")
    own = (
        mem[0]
        .conn.execute("SELECT status FROM fact WHERE space_id = 'personal:owner' AND superseded_by IS NULL")
        .fetchall()
    )
    assert [row[0] for row in own] == ["hidden"]


@pytest.mark.parametrize("day", [{}, HER_DAY])
def test_forgotten_after_they_said_what_their_own_paper_says_the_paper_does_not_bring_it_back(mem, day):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "letter.pdf", private=True)
    read_as(mem[0].conn, "letter", OPERATION["quote"])
    told(mem, "typed")
    key = call(mem, "remember", OPERATION | day | {"record": "letter"})["fact"]
    assert call(mem, "remember", OPERATION | day | {"private": True})["fact"] == key
    turn(mem, OWNER, "run-f", "forget my operation", 20)
    call(mem, "forget", {"item": key}, run_id="run-f")
    turn(mem, OWNER, "run-r", "read the letter once more", 25)
    assert call(mem, "remember", OPERATION | day | {"record": "letter"}, run_id="run-r")["status"] == "forgotten"


def test_a_value_of_a_family_paper_they_corrected_is_held_and_not_named(mem):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "letter.pdf")
    read_as(mem[0].conn, "letter", "the code of the safe is 1234")
    old = CODE | {"statement": "The code of the safe is 1234", "quote": "the code of the safe is 1234", "value": "1234"}
    new = CODE | {"statement": "The code of the safe is 5678", "quote": "the code of the safe is 5678", "value": "5678"}
    told(mem, "typed", "Only for me, what the letter says")
    call(mem, "remember", old | {"record": "letter", "private": True})
    turn(mem, OWNER, "run-c", "Only for me: the code of the safe is 5678", 20)
    call(mem, "remember", new | {"private": True}, run_id="run-c")
    later(mem)
    again = call(mem, "remember", old | {"record": "letter"}, run_id="run-2")
    assert again["space"] == "personal"
    assert "5678" in again["say"]
    assert "1234" not in again["say"]


def test_what_their_word_took_from_a_family_paper_is_still_of_that_paper(mem):  # noqa: F811
    """The paper's own words are not shown to the others, and the giver may take the kept part out of a family text."""
    box, letter = mem[0], "The guests come on 14 March. I have an operation on 14 March."
    store(box.conn, "letter", "owner", "letter.pdf")
    read_as(box.conn, "letter", letter)
    told(mem, "typed", "What the letter says of me is only for me")
    guests = call(mem, "remember", GUESTS | {"quote": letter, "record": "letter"})["fact"][5:]
    key = call(mem, "remember", OPERATION | {"record": "letter", "private": True})["fact"][5:]
    row = box.conn.execute("SELECT * FROM fact WHERE key = ?", (guests,)).fetchone()
    before, after = "Bring the papers. I have an operation on 14 March.", "Bring the papers."
    assert row["space_id"] == "shared"
    for said_too in (False, True):
        if said_too:
            turn(mem, OWNER, "run-b", "Only for me: I have an operation on 14 March", 15)
            call(mem, "remember", OPERATION | {"private": True}, run_id="run-b")
            assert len(versions(mem, "fact:" + key)) == 2  # her own word now: no new reading takes it away
        assert box.knowledge._told_by_quote(row, "member")
        assert only_without_it(box.conn, "owner", before, after)
    box.knowledge.forget(["personal:owner"], "owner", f"fact:{key}")
    assert box.knowledge._told_by_quote(row, "member")  # forgotten is not told to the others either (#1108)
    assert not only_without_it(box.conn, "owner", before, after)


@pytest.mark.parametrize("day", [{}, HER_DAY])
@pytest.mark.parametrize("said_too", [False, True])
def test_forgotten_after_they_said_it_the_journal_still_names_their_paper(mem, day, said_too):  # noqa: F811
    """A restore from an older backup sets that paper aside, or reading it again would bring the fact back."""
    store(mem[0].conn, "letter", "owner", "letter.pdf", private=True)
    read_as(mem[0].conn, "letter", OPERATION["quote"])
    turn(mem, OWNER, "run-1", "Only for me: I have an operation on 14 March", 12)
    key = call(mem, "remember", OPERATION | day | {"record": "letter"})["fact"]
    if said_too:
        call(mem, "remember", OPERATION | day | {"private": True})
    call(mem, "forget", {"item": key})
    named = mem[0].conn.execute("SELECT source FROM privacy_journal WHERE item = ?", (key,)).fetchone()
    assert named[0] == "letter"


def test_what_the_family_corrected_and_forgot_sets_no_paper_aside(mem):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "letter.pdf")
    read_as(mem[0].conn, "letter", GUESTS["quote"])
    turn(mem, OWNER, "run-1", GUESTS["quote"], 12)
    key = call(mem, "remember", GUESTS | THEIR_DAY | {"record": "letter"})["fact"]
    assert call(mem, "remember", GUESTS | THEIR_DAY)["fact"] == key
    call(mem, "forget", {"item": key})
    assert mem[0].conn.execute("SELECT source FROM privacy_journal WHERE item = ?", (key,)).fetchone()[0] is None


def test_forgotten_after_they_said_it_their_paper_brings_it_back_in_no_other_words(mem):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "letter.pdf", private=True)
    read_as(mem[0].conn, "letter", OPERATION["quote"])
    turn(mem, OWNER, "run-1", "Only for me, my operation: it is on 14 March", 12)
    key = call(mem, "remember", OPERATION | HER_DAY | {"record": "letter"})["fact"]
    said = {"statement": OPERATION["statement"], "quote": "my operation: it is on 14 March", "private": True}
    assert call(mem, "remember", said | HER_DAY)["fact"] == key
    knowledge = mem[0].knowledge
    assert [one[0] for one in knowledge.said_of("letter", "personal:owner")] == [key[5:]]
    call(mem, "forget", {"item": key})
    assert knowledge.said_of("letter", "personal:owner") == []  # not what they keep any more
    later(mem)
    again = OPERATION | HER_DAY | {"statement": "An operation awaits Nora on 14 March", "about": "clinic"}
    assert call(mem, "remember", again | {"record": "letter"}, run_id="run-2")["status"] == "forgotten"


def test_for_the_family_a_paper_counts_while_the_fact_stands_on_it(mem):  # noqa: F811
    """The family's facts get no version for being said again, so what they corrected is no longer the paper's."""
    store(mem[0].conn, "letter", "owner", "letter.pdf")
    read_as(mem[0].conn, "letter", GUESTS["quote"])
    turn(mem, OWNER, "run-1", "The guests come on 15 March", 12)
    key = call(mem, "remember", GUESTS | THEIR_DAY | {"record": "letter"})["fact"]
    new = {"statement": "The guests come on 15 March", "quote": "The guests come on 15 March", "value": "--03-15"}
    assert call(mem, "remember", GUESTS | THEIR_DAY | new)["fact"] == key
    knowledge = mem[0].knowledge
    assert knowledge.said_of("letter", "shared") == []
    call(mem, "forget", {"item": key})
    assert knowledge._put_out("letter", "shared") == []
    entity = mem[0].conn.execute("SELECT entity_id FROM fact WHERE key = ?", (key[5:],)).fetchone()[0]
    assert knowledge._forgotten("letter", entity, "date:visit", "--03-15", "shared", new["statement"]) is None


LETTER = "The guests come on 14 March. I have an operation on 14 March. The heating is serviced in May."


def kept_and_forgotten(stand, fact=OPERATION, said_too=False):
    """Kept from the family's letter, then forgotten; the letter itself stays the family's."""
    store(stand[0].conn, "letter", "owner", "letter.pdf")
    read_as(stand[0].conn, "letter", LETTER)
    told(stand, "typed", "What the letter says of me is only for me: I have an operation on 14 March")
    key = call(stand, "remember", fact | {"record": "letter", "private": True})["fact"]
    if said_too:
        call(stand, "remember", fact | {"private": True})
    turn(stand, OWNER, "run-f", "forget my operation", 20)
    call(stand, "forget", {"item": key}, run_id="run-f")
    later(stand)
    return key


@pytest.mark.parametrize("day", [{}, HER_DAY])
@pytest.mark.parametrize("said_too", [False, True])
@pytest.mark.parametrize("again", [{}, {"statement": "Something awaits her in March"}, {"quote": LETTER}])
def test_kept_from_a_family_paper_and_forgotten_it_does_not_go_to_the_family(mem, day, said_too, again):  # noqa: F811
    """#1101"""
    key = kept_and_forgotten(mem, OPERATION | day, said_too)
    done = call(mem, "remember", OPERATION | day | again | {"record": "letter"}, run_id="run-2")
    assert (done["status"], done["space"], done["fact"]) == ("forgotten", "personal", key)
    assert familys(mem) == []
    call(mem, "forget", {"item": key, "undo": True}, run_id="run-2")  # the way back it names, for them alone
    assert call(mem, "remember", OPERATION | day | {"record": "letter"}, run_id="run-2")["space"] == "personal"
    assert familys(mem) == []


@pytest.mark.parametrize(
    "fact",
    [
        GUESTS,
        GUESTS | {"quote": LETTER},
        {
            "statement": "La calefacción se revisa pronto",
            "quote": "The heating is serviced in May",
        },  # says nothing of it
    ],
)
def test_the_rest_of_that_paper_is_the_familys(mem, fact):  # noqa: F811
    kept_and_forgotten(mem)
    assert call(mem, "remember", fact | {"record": "letter"}, run_id="run-2")["space"] == "shared"


def test_forgotten_and_then_kept_again_from_that_paper(mem):  # noqa: F811
    kept_and_forgotten(mem)
    done = call(mem, "remember", OPERATION | {"record": "letter", "private": True}, run_id="run-2")
    assert (done["status"], done["space"]) == ("remembered", "personal")


def test_forgotten_and_then_opened_to_everyone_from_that_paper(mem):  # noqa: F811
    kept_and_forgotten(mem)
    turn(mem, OWNER, "run-3", "Tell everyone about my operation", 40)
    done = call(mem, "remember", OPERATION | {"record": "letter", "for_everyone": True}, run_id="run-3")
    assert done["space"] == "shared"


def test_the_model_may_not_open_what_they_forgot(mem):  # noqa: F811
    kept_and_forgotten(mem)
    done = call(mem, "remember", OPERATION | {"record": "letter", "for_everyone": True}, run_id="run-2")
    assert done["status"] == "forgotten"
    assert familys(mem) == []


def test_what_the_family_knows_is_not_called_forgotten(mem):  # noqa: F811
    kept_and_forgotten(mem)
    turn(mem, OWNER, "run-3", "Tell everyone: I have an operation on 14 March", 40)
    call(mem, "remember", OPERATION | {"for_everyone": True}, run_id="run-3")
    done = call(mem, "remember", OPERATION | {"record": "letter"}, run_id="run-3")
    assert (done["status"], done["space"]) == ("same", "shared")


def test_the_paper_itself_is_found_by_all_and_read_by_them_as_before(mem):  # noqa: F811
    """To the others the letter is found and sent, and Klepa does not say that sentence of it (#1108)."""
    kept_and_forgotten(mem)
    for who, run in ((OWNER, "run-o"), (MEMBER, "run-m")):
        turn(mem, who, run, "what does the letter say?", 50)
        assert ("operation" in str(call(mem, "get", {"id": "letter"}, run_id=run))) is (who == OWNER)
        assert "letter" in str(call(mem, "search", {"query": "operation"}, run_id=run))


@pytest.mark.parametrize("again", [{}, {"statement": "Something awaits her in March"}])
def test_what_the_family_had_before_is_named_by_its_own_copy(mem, again):  # noqa: F811
    """Kept from the others once they had it from the letter, then forgotten: to put it back is to give it back."""
    store(mem[0].conn, "letter", "owner", "letter.pdf")
    read_as(mem[0].conn, "letter", LETTER)
    told(mem, "typed", "What does the letter say?")
    shared = call(mem, "remember", OPERATION | {"record": "letter"})["fact"]
    turn(mem, OWNER, "run-k", "The operation is only for me", 15)
    mine = call(mem, "remember", OPERATION | {"record": "letter", "private": True}, run_id="run-k")["fact"]
    turn(mem, OWNER, "run-f", "forget my operation", 20)
    call(mem, "forget", {"item": mine}, run_id="run-f")
    later(mem)
    done = call(mem, "remember", OPERATION | again | {"record": "letter"}, run_id="run-2")
    assert (done["status"], done["space"], done["fact"]) == ("forgotten", "shared", shared)
    assert familys(mem) == []


def test_what_another_member_keeps_and_forgot_is_not_named_to_them(mem):  # noqa: F811
    kept_and_forgotten(mem)
    turn(mem, MEMBER, "run-m", "what does the letter say?", 50)
    done = call(mem, "remember", OPERATION | {"record": "letter"}, run_id="run-m")
    assert (done["status"], "fact" in done) == ("withheld", False)
    assert familys(mem) == []


def test_opened_to_everyone_since_it_is_not_called_forgotten_in_other_words(mem):  # noqa: F811
    kept_and_forgotten(mem)
    turn(mem, OWNER, "run-3", "Tell everyone: I have an operation on 14 March", 40)
    call(mem, "remember", OPERATION | {"for_everyone": True}, run_id="run-3")
    turn(mem, OWNER, "run-4", "what does the letter say?", 50)
    other = OPERATION | {"statement": "On 14 March Nora will have an operation", "record": "letter"}
    done = call(mem, "remember", other, run_id="run-4")
    assert (done["status"], done["space"]) == ("remembered", "shared")


def test_the_part_the_family_knows_is_not_called_forgotten(mem):  # noqa: F811
    """They forgot more than they opened since."""
    kept_and_forgotten(mem, OPERATION | {"statement": "Nora has an operation on 14 March and is afraid of it"})
    turn(mem, OWNER, "run-3", "Tell everyone: I have an operation on 14 March", 40)
    call(mem, "remember", OPERATION | {"for_everyone": True}, run_id="run-3")
    turn(mem, OWNER, "run-4", "what does the letter say?", 50)
    done = call(mem, "remember", OPERATION | {"record": "letter"}, run_id="run-4")
    assert (done["status"], done["space"]) == ("same", "shared")

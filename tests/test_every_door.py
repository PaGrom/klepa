"""#1104: what somebody keeps to themselves, against every door that gives something to the family's memory. Each state
is reached by the steps a person takes. Each source it was kept of holds it back at each of its doors, in the same words
and in others, and lets the other fact of that source through. A source nobody spoke of stays the family's with all it
says."""

import pytest

from helpers import OWNER, SPACES, reader_of
from klepa_core import db, restore
from klepa_core.knowledge import MessageSource
from test_memory_tools import call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_reader import extraction_run
from test_spoken_secret import familys, voice

TEXT = "The guests come on 14 March. I have an operation on 14 March. The heating is serviced in May."
KEPT = {"statement": "Nora has an operation on 14 March", "quote": "I have an operation on 14 March"}
DAY = {"about": "operation", "field": "date", "what": "day", "value": "--03-14"}
GUESTS = {"statement": "The guests come on 14 March", "quote": "The guests come on 14 March"}
IN_OTHER_WORDS = {"statement": "Something awaits her in March"}
PAPERS = ("letter", "card")
NAMED = {"message": {"message": 12}, "voice": {"record": "voice13"}} | {one: {"record": one} for one in PAPERS}


class Person:
    """Nora, who writes; each step is a message of hers and the turn that answers it."""

    def __init__(self, stand, fact):
        self.stand, self.fact, self.at, self.key = stand, fact, 20, ""
        stand[0].names.update({"owner": "Nora", "member": "Felix"})
        stand[0].readers = {reader_of(space): space for space in SPACES}
        turn(stand, OWNER, "run-12", TEXT, 12)
        voice(stand, TEXT, 13, run="run-13")
        for paper, day in (("letter", "2026-10-05"), ("card", "2026-10-01")):
            store(stand[0].conn, paper, "owner", f"{paper}.pdf", received=f"{day}T10:00:00Z", path=f"{paper}.pdf")
            read_as(stand[0].conn, paper, TEXT)

    def says(self, words, tool, params):
        self.at += 1
        turn(self.stand, OWNER, f"run-{self.at}", words, self.at)
        return call(self.stand, tool, params, run_id=f"run-{self.at}")

    def do(self, step):
        what, _, source = step.partition(" ")
        if what == "keep":
            done = self.says("my operation is only for me", "remember", self.fact | NAMED[source] | {"private": True})
            assert done["space"] == "personal", done
            self.key = done["fact"]
        elif what == "caution":  # Core keeps it by itself, for they have read a paper of their own (#1034)
            store(self.stand[0].conn, "own", "owner", "own.pdf", private=True, path="own.pdf")
            read_as(self.stand[0].conn, "own", "a page")
            self.says("what does my paper say?", "get", {"id": "own"})
            fact = self.fact | {"statement": "Nora has an operation on 14 March, says her doctor"}
            done = call(self.stand, "remember", fact | NAMED[source], run_id=f"run-{self.at}")
            assert done["space"] == "personal", done
            self.key = done["fact"]
        elif what == "forget":
            self.says("forget my operation", "forget", {"item": self.key})
        elif what == "undo":
            self.says("no, keep it in mind", "forget", {"item": self.key, "undo": True})
        else:
            words = f"tell everyone: {KEPT['quote']}"
            self.says(words, "remember", self.fact | {"for_everyone": True})

    def tells_again(self, door, fact):
        """The model comes to it once more and leaves `private` out."""
        how, _, source = door.partition(" ")
        if how == "turn":
            return self.says("what was there?", "remember", fact | NAMED[source])
        self.at += 1
        run, record = f"ext-{self.at}", NAMED[source]["record"]
        extraction_run(self.stand[0].conn, record, "shared", run_id=run, text_hash=run)
        return call(self.stand, "remember", fact | {"record": record}, run_id=run)


STATES = {  # the steps, and the sources that hold it back after them
    "kept of a message": (["keep message"], {"message"}),
    "kept of a paper": (["keep letter"], {"letter"}),
    "kept of a message, then of a paper": (["keep message", "keep letter"], {"message", "letter"}),
    "kept of a paper, then of a message": (["keep letter", "keep message"], {"message", "letter"}),
    "kept of two papers": (["keep letter", "keep card"], {"letter", "card"}),
    "kept of an older paper last": (["keep card", "keep letter"], {"letter", "card"}),
    "forgotten": (["keep letter", "forget"], {"letter"}),
    "of two sources, forgotten": (["keep message", "keep letter", "forget"], {"message", "letter"}),
    "of two papers, forgotten": (["keep letter", "keep card", "forget"], {"letter", "card"}),
    "forgotten and back": (["keep message", "keep letter", "forget", "undo"], {"message", "letter"}),
    "forgotten and kept again": (["keep letter", "forget", "keep letter"], {"letter"}),
    "forgotten, then kept of another": (["keep letter", "forget", "keep message"], {"message", "letter"}),
    "kept by caution, forgotten": (["caution message", "forget"], {"message"}),
    "kept by caution, then asked for": (["caution message", "keep letter"], {"message", "letter"}),
    "opened to everyone": (["keep message", "keep letter", "open"], set()),
    "forgotten, then opened": (["keep letter", "forget", "open"], set()),
}
DOORS = ("turn message", "turn letter", "turn card", "reading letter", "reading card")


def the_family_knows(stand):
    return {row[0] for row in familys(stand)}


@pytest.mark.parametrize("field", [{}, DAY], ids=["words", "day"])
@pytest.mark.parametrize("again", [{}, IN_OTHER_WORDS], ids=["same", "other"])
@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("state", STATES)
def test_every_door(mem, state, door, again, field):  # noqa: F811
    steps, held_by = STATES[state]
    nora = Person(mem, KEPT | field)
    for step in steps:
        nora.do(step)
    opened, before = "open" in steps[-1], the_family_knows(mem)
    assert before == ({KEPT["statement"]} if opened else set())
    nora.tells_again(door, KEPT | field | again)
    if not opened:
        told = the_family_knows(mem) != set()
        assert told is (door.partition(" ")[2] not in held_by)
    nora.tells_again(door, GUESTS)
    of_that_day = door.startswith("reading") and door.partition(" ")[2] in held_by  # a reading holds all of it back
    if not of_that_day and "caution" not in steps[0]:  # Core's caution keeps the guests too (#1034)
        assert GUESTS["statement"] in the_family_knows(mem)


def room(paper, number):
    words = f"The dentist sees you in room {number}"
    fact = {
        "statement": f"The dentist is in room {number}",
        "quote": words,
        "about": "dentist",
        "field": "other",
        "what": "room",
    }
    return words, fact | {"value": str(number), "record": paper}


@pytest.mark.parametrize("forget", [False, True])
@pytest.mark.parametrize("papers", [("letter", "card"), ("card", "letter")])
def test_asked_of_a_paper_with_another_value_it_is_kept_of_that_one_too(mem, papers, forget):  # noqa: F811
    """`remember` answers `older` for the older letter's room, and nothing of it is a fact: they asked all the same."""
    nora = Person(mem, KEPT)
    said = {}
    for number, paper in enumerate(papers, 12):
        words, said[paper] = room(paper, number)
        mem[0].conn.execute("UPDATE evidence_text SET text = ? WHERE evidence_id = ?", (words, paper))
        nora.key = nora.says("the room is only for me", "remember", said[paper] | {"private": True})["fact"]
    if forget:
        nora.do("forget")
    for paper in papers:
        for how in ("turn", "reading"):
            nora.tells_again(f"{how} {paper}", said[paper])
            assert the_family_knows(mem) == set()


def test_of_a_paper_another_member_sent_it_holds_in_their_own_turn(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    mem[0].conn.execute("UPDATE evidence SET authenticated_subject = 'member' WHERE id = 'letter'")
    nora.do("keep letter")
    nora.tells_again("turn letter", KEPT)
    assert the_family_knows(mem) == set()


def test_core_kept_it_they_forgot_it_and_took_that_back(mem):  # noqa: F811
    """Then it is only Core's caution again, which holds nothing back."""
    nora = Person(mem, KEPT)
    for step in ("caution message", "forget", "undo"):
        nora.do(step)
    assert mem[0].conn.execute("SELECT COUNT(*) FROM keeping").fetchone()[0] == 0
    assert mem[0].conn.execute("SELECT COUNT(*) FROM keeping_said").fetchone()[0] == 0


def test_told_to_everyone_with_the_same_day_in_other_words_it_is_open(mem):  # noqa: F811
    nora = Person(mem, KEPT | DAY)
    nora.do("keep letter")
    other = {"statement": "Everybody may know of the operation on 14 March", "for_everyone": True}
    nora.says(f"tell everyone: {KEPT['quote']}", "remember", KEPT | DAY | other)
    assert mem[0].conn.execute("SELECT until IS NOT NULL FROM keeping").fetchone()[0] == 1


def test_what_their_word_only_touches_is_named_and_stays_theirs(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    kept = "Nora has an operation on 14 March and is afraid of it"
    nora.says("only for me", "remember", KEPT | {"statement": kept, "record": "letter", "private": True})
    done = nora.says(f"tell everyone: {KEPT['quote']}", "remember", KEPT | {"for_everyone": True})
    assert done["space"] == "shared"
    assert kept in done["say"]
    assert mem[0].conn.execute("SELECT until FROM keeping").fetchone()[0] is None


def before_the_table(conn):
    """The database as schema 62 left it: the facts, and the versions of #1090 for each message."""
    later = [made.split()[2] for made in reversed(db.SCHEMA_V67) if made.startswith("CREATE TABLE")]
    for table in (
        "keeping_said",
        "keeping",
        "mail_paper",
        "mail_answer",
        "mail_payee",
        "mail_muted",
        "module_account",
        "item_summary",
        "news_told",
        "news_unit",
        "reaction",
        "sent_answer",
        "watch",
        *later,
    ):
        conn.execute(f"DROP TABLE {table}")
    for table in ("item", "reminder"):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN text_at")
    conn.execute("ALTER TABLE item DROP COLUMN payer")
    conn.execute("DELETE FROM schema_version WHERE version >= 64")


@pytest.mark.parametrize("door", ["turn message", "turn letter", "reading letter"])
@pytest.mark.parametrize("state", ["kept of a paper, then of a message", "of two sources, forgotten", "forgotten"])
def test_what_stood_in_the_facts_is_held_after_the_migration(mem, state, door):  # noqa: F811
    steps = {"of two sources, forgotten": ["keep letter", "keep message", "forget"]}.get(state, STATES[state][0])
    nora = Person(mem, KEPT | DAY)
    for step in steps:
        nora.do(step)
    before_the_table(mem[0].conn)
    assert db.migrate(mem[0].conn) == 75
    nora.tells_again(door, KEPT | DAY | IN_OTHER_WORDS)
    assert the_family_knows(mem) == (
        set() if door.partition(" ")[2] in STATES[state][1] else {"Something awaits her in March"}
    )


@pytest.mark.parametrize("steps", [["keep letter"], ["keep letter", "keep message", "forget"]])
def test_a_migration_made_twice_gives_the_same_ids(mem, steps):  # noqa: F811
    """A restore of a snapshot from before the table migrates again: the signed journal names these ids (#1120)."""
    nora, found = Person(mem, KEPT), []
    for step in steps:
        nora.do(step)
    for _ in range(2):
        before_the_table(mem[0].conn)
        db.migrate(mem[0].conn)
        found.append(
            [tuple(row) for row in mem[0].conn.execute("SELECT id, evidence_id FROM keeping_said ORDER BY id")]
        )
    assert found[0] == found[1]
    assert found[0] != []


def test_the_migration_makes_a_secret_only_of_what_somebody_asked_for(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    conn = mem[0].conn
    nora.do("keep message")
    asked = nora.key
    nora.do("open")  # their own copy goes without a "forget"
    nora.says("the guests are only for me", "remember", GUESTS | NAMED["message"] | {"private": True})
    row = dict(conn.execute("SELECT * FROM fact WHERE statement = ?", (GUESTS["statement"],)).fetchone())
    extraction = extraction_run(conn, "card", "shared")
    for key, change in {
        "read": {"source_kind": "record", "source_evidence_id": "card"},  # from before schema 62, by a reading
        "brought": {"migrated_from": "old notes"},
        "cautious": {"by_core": 1},
    }.items():
        new = row | {"key": key, "id": None} | change
        conn.execute(f"INSERT INTO fact({', '.join(new)}) VALUES ({', '.join('?' * len(new))})", tuple(new.values()))
    conn.execute("INSERT INTO extraction_fact(extraction_id, fact_key) VALUES (?, 'read')", (extraction,))
    before_the_table(conn)
    db.migrate(conn)
    found = {row[0]: row[1] for row in conn.execute("SELECT fact_key, until IS NOT NULL FROM keeping")}
    assert found == {asked.removeprefix("fact:"): 1, row["key"]: 0}


def test_a_restore_sets_both_records(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    nora.do("keep letter")
    entry = {"item": nora.key, "action": "hide", "person_id": "owner"}
    for action, gone in (("hide", 1), ("unhide", 0)):
        assert restore._apply(mem[0].conn, entry | {"action": action}) == "applied"
        assert mem[0].conn.execute("SELECT forgotten_at IS NOT NULL FROM keeping").fetchone()[0] == gone


@pytest.mark.parametrize("day", [False, True])
def test_another_fact_of_that_day_told_to_everyone_opens_nothing(mem, day):  # noqa: F811
    """Both are in the quote, and only one of them is for everybody: the other is neither opened nor asked about."""
    nora = Person(mem, KEPT | (DAY if day else {}))
    nora.do("keep letter")
    words = f"Tell everyone: {GUESTS['quote']}. But {KEPT['quote']} stays between us"
    guests = GUESTS | {"quote": words, "for_everyone": True} | (DAY | {"about": "guests"} if day else {})
    done = nora.says(words, "remember", guests)
    assert done["space"] == "shared"
    assert "operation" not in done.get("say", "")
    nora.tells_again("turn letter", nora.fact)
    assert the_family_knows(mem) == {GUESTS["statement"]}


def read_by_a_reading(stand, by_core):
    """Their own voice message, private since; the background reading took the fact from it."""
    conn = stand[0].conn
    conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'voice13'")
    extraction_run(conn, "voice13", "personal:owner", run_id="ext-v", text_hash="v")
    key = call(stand, "remember", KEPT | {"record": "voice13"}, run_id="ext-v")["fact"]
    conn.execute("UPDATE fact SET by_core = ? WHERE key = ?", (by_core, key.removeprefix("fact:")))
    return key


@pytest.mark.parametrize("migrated", [None, "before", "after"])
@pytest.mark.parametrize("by_core", [0, 1])
def test_what_a_reading_took_and_they_forgot_is_held(mem, by_core, migrated):  # noqa: F811
    """`by_core` is 0 for all that is from before schema 62. The migration comes before the "forget", or after it."""
    nora = Person(mem, KEPT)
    nora.key = read_by_a_reading(mem, by_core)
    for step in ("before", "forget", "after"):
        if step == "forget":
            nora.do(step)
        elif step == migrated:
            before_the_table(mem[0].conn)
            db.migrate(mem[0].conn)
    assert nora.says("what did I say?", "remember", KEPT | {"message": 13})["status"] == "forgotten"
    assert the_family_knows(mem) == set()


def test_what_a_reading_took_of_their_own_recording_before_schema_62_is_held(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    read_by_a_reading(mem, 0)
    before_the_table(mem[0].conn)
    db.migrate(mem[0].conn)
    nora.says("what did I say?", "remember", KEPT | {"message": 13})
    assert the_family_knows(mem) == set()


def test_what_core_kept_is_asked_for_once_it_was_forgotten(mem):  # noqa: F811
    """To keep it again takes the "forget" back, and it is no longer only Core's caution."""
    nora = Person(mem, KEPT)
    store(mem[0].conn, "own", "owner", "own.pdf", private=True, path="own.pdf")
    read_as(mem[0].conn, "own", TEXT)
    nora.key = nora.says("what does it say?", "remember", KEPT | {"record": "own"})["fact"]
    nora.do("forget")
    again = nora.says("that is only for me", "remember", KEPT | {"record": "own", "private": True})
    assert (again["status"], again["fact"]) == ("remembered", nora.key)
    kept = mem[0].conn.execute("SELECT forgotten_at, until FROM keeping").fetchall()
    assert [tuple(row) for row in kept] == [(None, None)]


def test_each_message_about_a_present_is_known_by_its_words(mem):  # noqa: F811
    """The second says where it lies (#1073)."""
    ring = {"about": "Felix", "field": "other", "what": "present", "value": "ring", "private": True}
    nora = Person(mem, KEPT)
    second = "the ring for Felix is ready, it lies in the blue cupboard"
    for words, value in (("I am giving Felix a ring", "ring"), (second, "Ring")):
        nora.says(f"Only for me: {words}", "remember", ring | {"statement": words, "quote": words, "value": value})
    found = [row["quote"] for row in mem[0].knowledge.kept_since("owner", 0)]
    assert len(found) == 2


def test_asked_for_later_it_is_kept_where_the_caution_kept_it_too(mem):  # noqa: F811
    nora = Person(mem, KEPT | DAY)
    for step in ("caution message", "keep letter"):
        nora.do(step)
    said = {tuple(row) for row in mem[0].conn.execute("SELECT message_id, evidence_id FROM keeping_said")}
    assert said == {(12, None), (None, "letter")}


@pytest.mark.parametrize("forget", [False, True])
def test_read_from_their_own_recording_and_then_asked_for_it_is_held_there_too(mem, forget):  # noqa: F811
    nora = Person(mem, KEPT)
    read_by_a_reading(mem, 1)
    nora.key = nora.says("only for me: I have an operation on 14 March", "remember", KEPT | {"private": True})["fact"]
    if forget:
        nora.do("forget")
    done = nora.says("what did I say?", "remember", KEPT | {"message": 13})
    assert done["status"] == ("forgotten" if forget else "same")
    assert the_family_knows(mem) == set()


@pytest.mark.parametrize("door", ["turn letter", "reading letter"])
@pytest.mark.parametrize("day", [{}, DAY])
def test_told_to_everyone_and_then_forgotten_altogether_it_is_held_again(mem, day, door):  # noqa: F811
    """The family's fact and their own copy: "forget it" never means "tell the others"."""
    nora = Person(mem, KEPT | day)
    nora.do("keep letter")
    everyone = nora.says(
        "Tell everyone: I have an operation on 14 March", "remember", nora.fact | {"for_everyone": True}
    )
    for key in (everyone["fact"], nora.key):
        nora.says("forget my operation altogether", "forget", {"item": key})
    nora.tells_again(door, nora.fact | IN_OTHER_WORDS)
    assert the_family_knows(mem) == set()


@pytest.mark.parametrize("migrated", [None, "before", "after"])
def test_what_a_reading_took_from_their_own_paper_and_they_forgot_is_held(mem, migrated):  # noqa: F811
    """The paper was theirs alone when it was read, and is the family's now."""
    nora, conn = Person(mem, KEPT), mem[0].conn
    conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'letter'")
    extraction_run(conn, "letter", "personal:owner", run_id="ext-l", text_hash="l")
    nora.key = call(mem, "remember", KEPT | {"record": "letter"}, run_id="ext-l")["fact"]
    conn.execute("UPDATE evidence SET space_id = 'shared' WHERE id = 'letter'")
    for step in ("before", "forget", "after"):
        if step == "forget":
            nora.do(step)
        elif step == migrated:
            before_the_table(conn)
            db.migrate(conn)
    assert [row[0] for row in conn.execute("SELECT evidence_id FROM keeping_said")] == ["letter"]
    nora.tells_again("turn letter", KEPT | IN_OTHER_WORDS)
    assert the_family_knows(mem) == set()


def test_what_only_core_kept_holds_no_other_paper(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    nora.do("caution message")
    assert mem[0].conn.execute("SELECT COUNT(*) FROM keeping").fetchone()[0] == 0


def test_their_own_copy_that_goes_for_the_familys_holds_nothing_back(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    nora.do("keep message")
    knowledge = mem[0].knowledge
    told = knowledge.remember(
        person="owner", space="shared", statement=KEPT["statement"], source=MessageSource(OWNER, 12, TEXT),
        quote=KEPT["quote"], external=False,
    )  # fmt: skip
    knowledge.drop_own_copies("owner", told.key)
    assert mem[0].conn.execute("SELECT until IS NOT NULL FROM keeping").fetchone()[0] == 1


def test_kept_once_more_it_is_open_no_longer(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    nora.do("keep letter")
    mem[0].knowledge.open_kept("owner", [nora.key.removeprefix("fact:")])
    nora.do("keep letter")
    assert [row[0] for row in mem[0].conn.execute("SELECT until FROM keeping")] == [None]
    nora.tells_again("turn letter", KEPT | IN_OTHER_WORDS)
    assert the_family_knows(mem) == set()


@pytest.mark.parametrize("door", ["turn letter", "reading letter"])
def test_what_the_family_has_already_is_held_back_by_nobody(mem, door):  # noqa: F811
    nora = Person(mem, KEPT)
    for step in ("keep letter", "open", "keep letter"):
        nora.do(step)
    assert the_family_knows(mem) == {KEPT["statement"]}
    nora.tells_again(door, KEPT | IN_OTHER_WORDS)
    assert the_family_knows(mem) == {KEPT["statement"], IN_OTHER_WORDS["statement"]}


@pytest.mark.parametrize(("door", "told"), [("turn letter", True), ("reading letter", False)])
def test_the_same_day_at_another_place_is_enough_for_a_reading_alone(mem, door, told):  # noqa: F811
    """It has nobody to ask, and cannot know that the guests are something else."""
    nora = Person(mem, KEPT | DAY)
    nora.do("keep letter")
    nora.tells_again(door, GUESTS | DAY | {"about": "guests"})
    assert (GUESTS["statement"] in the_family_knows(mem)) is told


def test_told_to_everyone_with_a_word_more_it_is_open(mem):  # noqa: F811
    """A fact without a field: there is no value to go by, only that the new one says all of it."""
    nora = Person(mem, KEPT)
    nora.do("keep letter")
    more = {"statement": f"{KEPT['statement']}, as all may know", "for_everyone": True}
    nora.says(f"tell everyone: {KEPT['quote']}", "remember", KEPT | more)
    assert [row[0] is None for row in mem[0].conn.execute("SELECT until FROM keeping")] == [False]


def test_what_the_family_had_first_is_kept_and_not_called_forgotten(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    assert nora.tells_again("turn letter", KEPT)["space"] == "shared"
    nora.do("keep letter")
    done = nora.tells_again("turn letter", KEPT)
    assert (done["status"], done["space"], done["fact"]) == ("same", "personal", nora.key)
    assert the_family_knows(mem) == set()


def test_a_letters_fact_nobody_keeps_needs_no_word_about_it(mem):  # noqa: F811
    nora = Person(mem, KEPT)
    fact = GUESTS | {"record": "letter", "for_everyone": True}
    done = nora.says(f"tell everyone: {GUESTS['quote']}", "remember", fact)
    assert (done["space"], "say" in done) == ("shared", False)

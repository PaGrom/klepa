"""#1120: what somebody kept of a family letter after the snapshot. The signed journal says that something is kept of
it, and never what; after a restore nothing of that letter is told to the others or read into the family's memory."""

import json

import pytest

from helpers import OWNER
from klepa_core import keeping, restore
from klepa_core.privacy import PrivacyJournal
from test_every_door import GUESTS, IN_OTHER_WORDS, KEPT, TEXT, Person, the_family_knows
from test_letter_for_others import reads, takes
from test_memory_tools import call, mem  # noqa: F401  (mem is a fixture)

KEY = b"k" * 32


@pytest.fixture
def nora(mem):  # noqa: F811
    person = Person(mem, KEPT)
    mem[0].knowledge.journal = PrivacyJournal(mem[0].conn, KEY)
    return person


def entries(stand):
    rows = stand[0].conn.execute("SELECT * FROM privacy_journal WHERE item LIKE 'keep:%' ORDER BY seq").fetchall()
    return [dict(row) for row in rows]


def told_by_the_journal(stand):
    return [(row["action"], row["source"]) for row in entries(stand)]


@pytest.mark.parametrize(("steps", "said"), [
    (["keep letter"], [("hide", "letter")]),
    (["keep message"], []),  # with no paper: a restore loses the message too
    (["keep letter", "keep letter"], [("hide", "letter")]),
    (["keep letter", "keep card"], [("hide", "letter"), ("hide", "card")]),
    (["keep letter", "forget", "undo"], [("hide", "letter")]),
    (["keep letter", "open"], [("hide", "letter"), ("unhide", "letter")]),
    (["keep letter", "open", "keep letter"], [("hide", "letter"), ("unhide", "letter"), ("hide", "letter")]),
])  # fmt: skip
def test_the_journal_says_that_something_is_kept_of_a_paper(mem, nora, steps, said):  # noqa: F811
    for step in steps:
        nora.do(step)
    assert told_by_the_journal(mem) == said
    text = json.dumps(entries(mem))
    assert not any(word in text for word in ("operation", "14 March"))
    keeping.journalled(mem[0].conn, mem[0].knowledge.journal)  # at each start: nothing twice
    assert told_by_the_journal(mem) == said


def test_what_the_migration_made_is_written_at_the_start(mem, nora):  # noqa: F811
    mem[0].knowledge.journal = None
    nora.do("keep letter")
    assert entries(mem) == []
    keeping.journalled(mem[0].conn, PrivacyJournal(mem[0].conn, KEY))
    assert told_by_the_journal(mem) == [("hide", "letter")]


def restored(stand, upto=None):
    """The snapshot is from before all of it: the letter came back by its card, and the journal is applied."""
    conn, journal = stand[0].conn, entries(stand)
    for table in ("keeping_said", "keeping"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("UPDATE fact SET status = 'hidden' WHERE space_id LIKE 'personal:%'")
    return [restore._apply(conn, entry) for entry in journal[:upto]]


def test_after_a_restore_nothing_of_the_letter_is_told_to_the_others(mem, nora):  # noqa: F811
    nora.do("keep letter")
    assert restored(mem) == ["applied"]
    page = reads(mem)
    assert (page["text"], "not_told" in page) == ("", True)
    assert reads(mem, who=OWNER, run="hers")["text"] == TEXT
    assert reads(mem, "card", run="card")["text"] == TEXT


@pytest.mark.parametrize("fact", [KEPT, KEPT | IN_OTHER_WORDS, GUESTS])
def test_nor_read_into_the_familys_memory(mem, nora, fact):  # noqa: F811
    nora.do("keep letter")
    restored(mem)
    assert nora.tells_again("reading letter", fact)["status"] == "left out"
    assert takes(mem, fact)["status"] == "withheld"
    assert the_family_knows(mem) == set()
    assert nora.tells_again("reading card", fact)["space"] == "shared"


def test_opened_since_it_is_open(mem, nora):  # noqa: F811
    for step in ("keep letter", "open"):
        nora.do(step)
    assert restored(mem) == ["applied", "applied"]
    assert reads(mem)["text"] == TEXT


def test_a_keeping_the_snapshot_has_stands_as_the_journal_says(mem, nora):  # noqa: F811
    for step in ("keep letter", "open", "keep letter"):
        nora.do(step)
    conn, journal = mem[0].conn, entries(mem)
    for entry, open_now in zip(journal, (False, True, False), strict=True):
        assert restore._apply(conn, entry) == "applied"
        assert (conn.execute("SELECT until FROM keeping").fetchone()[0] is not None) is open_now
    assert conn.execute("SELECT COUNT(*) FROM keeping_said WHERE statement IS NULL").fetchone()[0] == 0

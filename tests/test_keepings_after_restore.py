"""#1120: what somebody kept of a family letter after the snapshot. The signed journal says that something is kept of
it, and never what; after a restore nothing of that letter is told to the others or read into the family's memory."""

import json
from datetime import UTC
from types import SimpleNamespace

import pytest

from helpers import MEMBER, OWNER
from klepa_core import held, keeping, restore
from klepa_core.db import transaction
from klepa_core.host.tools import ToolRefused
from klepa_core.locale import available_locales, load_locale
from klepa_core.privacy import PrivacyJournal
from test_every_door import GUESTS, IN_OTHER_WORDS, KEPT, TEXT, Person, the_family_knows
from test_letter_for_others import arrives, asked, reads, takes
from test_memory_tools import mem  # noqa: F401  (mem is a fixture)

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


def test_an_opening_alone_closes_nothing(mem, nora):  # noqa: F811
    """The snapshot is from between the two, and the keeping went with its fact."""
    for step in ("keep letter", "open"):
        nora.do(step)
    [_, opening] = entries(mem)
    restored(mem, upto=0)
    assert restore._apply(mem[0].conn, opening) == "unmatched"
    assert reads(mem)["text"] == TEXT


def test_kept_of_a_paper_that_the_snapshot_has_merged_it_is_of_that_one(mem, nora):  # noqa: F811
    nora.do("keep letter")
    [entry] = entries(mem)
    restored(mem, upto=0)
    conn = mem[0].conn
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(merged_record)")}
    values = {"old_id": "twin", "into_id": "letter"} | dict.fromkeys(columns - {"old_id", "into_id"}, "x")
    conn.execute(
        f"INSERT INTO merged_record({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", (*values.values(),)
    )
    assert restore._apply(conn, entry | {"source": "twin"}) == "applied"
    assert reads(mem)["text"] == ""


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


# ---- its keeper is told, and can open it ----
def undo(stand, who=OWNER, record="letter", message=95):
    return asked(stand, who, "forget", {"item": f"keep:{record}", "undo": True}, run=f"u{message}", message=message)


def test_the_keeper_sees_that_it_is_closed_and_opens_it(mem, nora):  # noqa: F811
    nora.do("keep letter")
    restored(mem)
    assert reads(mem, who=OWNER, run="hers")["closed_to_others"]["item"] == "keep:letter"
    assert "closed_to_others" not in reads(mem, run="his")
    assert undo(mem)["status"] == "restored"
    assert reads(mem, run="after")["text"] == TEXT
    assert "closed_to_others" not in reads(mem, who=OWNER, run="hers2")
    assert told_by_the_journal(mem)[-1] == ("unhide", "letter")  # a next restore does not close it again


def test_nobody_else_opens_it_or_learns_whose_it_is(mem, nora):  # noqa: F811
    nora.do("keep letter")
    restored(mem)
    with pytest.raises(ToolRefused) as refused:
        undo(mem, who=MEMBER)
    with pytest.raises(ToolRefused) as nothing:
        undo(mem, who=MEMBER, record="card", message=96)
    assert str(refused.value) == str(nothing.value)
    assert reads(mem, run="still")["text"] == ""


def test_only_an_undo_opens_it(mem, nora):  # noqa: F811
    nora.do("keep letter")
    restored(mem)
    with pytest.raises(ToolRefused):
        asked(mem, OWNER, "forget", {"item": "keep:letter"}, run="no-undo", message=97)
    assert reads(mem)["text"] == ""


def test_with_its_words_it_is_opened_by_its_fact_and_not_so(mem, nora):  # noqa: F811
    nora.do("keep letter")
    assert "closed_to_others" not in reads(mem, who=OWNER, run="hers")
    with pytest.raises(ToolRefused):
        undo(mem)


@pytest.mark.parametrize("code", sorted(available_locales()))
def test_the_keeper_is_told_once_by_which_papers(mem, nora, code):  # noqa: F811
    for step in ("keep letter", "keep card"):
        nora.do(step)
    restored(mem)
    conn = mem[0].conn
    conn.execute("UPDATE evidence SET original_name = 'clinic.pdf' WHERE id = 'letter'")
    sent = {}
    outbox = SimpleNamespace(enqueue_text=lambda key, chat, text, **_: sent.setdefault((key, chat), text))
    for _ in range(2):  # at each start: the outbox knows its key
        keeping.tell_lost(conn, outbox, {"owner": 11, "member": 12}, load_locale(code), UTC)
    [((_, chat), text)] = sent.items()
    assert chat == 11
    assert "clinic.pdf" in text
    assert "{" not in text


def test_nothing_is_lost_and_nobody_is_told(mem, nora):  # noqa: F811
    nora.do("keep letter")
    keeping.tell_lost(mem[0].conn, SimpleNamespace(), {"owner": 11}, load_locale("en"), UTC)


# ---- what the review found -------------------------------------------------------------------------------------------
def test_it_counts_from_when_it_was_kept_not_from_the_restore(mem, nora, monkeypatch):  # noqa: F811
    """Olga sends the same letter in after Nora kept something of it: that gives nobody the rest, before or after."""
    nora.do("keep letter")
    arrives(mem, "olga", "2027-02-01T10:00:00Z")
    assert reads(mem)["text"] != TEXT
    monkeypatch.setattr(restore.time, "time", lambda: 1_803_000_000)  # in February 2027, after Olga
    restored(mem)
    assert reads(mem, run="after")["text"] == ""


def test_kept_of_the_message_the_paper_came_in_is_of_the_paper(mem, nora):  # noqa: F811
    mem[0].conn.execute("UPDATE evidence SET chat_id = ?, message_id = 12 WHERE id = 'letter'", (OWNER,))
    nora.do("keep message")
    assert told_by_the_journal(mem) == [("hide", "letter")]
    restored(mem)
    assert reads(mem)["text"] == ""


def test_a_family_facts_quote_does_not_say_it_either(mem, nora):  # noqa: F811
    words = TEXT.partition("14 March. ")[2]
    takes(mem, {"statement": "The heating is serviced in May", "quote": words, "about": "heating"}, who=OWNER)
    nora.do("keep letter")
    now = mem[0].clock()
    mem[0].knowledge.clock = lambda: now + held.SECONDS + 1
    restored(mem)
    for n, (tool, asks) in enumerate((("recall", {"about": "heating"}), ("search", {"query": "heating"}))):
        told = json.dumps(asked(mem, MEMBER, tool, asks, run=f"q{n}", message=83 + n))
        assert "heating" in told
        assert "operation" not in told


def test_kept_again_in_the_same_words_it_has_them_back(mem, nora):  # noqa: F811
    nora.do("keep letter")
    [row] = mem[0].conn.execute("SELECT id FROM keeping_said").fetchall()
    restored(mem)
    mem[0].conn.execute("UPDATE fact SET status = 'confirmed' WHERE space_id = 'personal:owner'")
    with transaction(mem[0].conn):
        keeping.forgotten(mem[0].conn, nora.key.removeprefix("fact:"), 1.0)
    assert [tuple(one) for one in mem[0].conn.execute("SELECT id, statement IS NULL FROM keeping_said")] == [
        (row[0], 0)
    ]


def test_the_keeper_sees_it_on_a_paper_that_is_not_read_too(mem, nora):  # noqa: F811
    nora.do("keep letter")
    restored(mem)
    mem[0].conn.execute("UPDATE job SET state = 'failed' WHERE evidence_id = 'letter'")
    assert "closed_to_others" in asked(mem, OWNER, "get", {"id": "letter"}, run="unread", message=90)


def test_a_photo_without_a_name_is_told_by_its_day_and_opening_one_tells_nothing_again(mem, nora):  # noqa: F811
    for step in ("keep letter", "keep card"):
        nora.do(step)
    restored(mem)
    conn, sent = mem[0].conn, {}
    conn.execute("UPDATE evidence SET original_name = NULL, kind = 'photo', received_at = '2027-01-09T10:00:00Z'")
    outbox = SimpleNamespace(enqueue_text=lambda key, chat, text, **_: sent.setdefault((key, chat), text))
    keeping.tell_lost(conn, outbox, {"owner": 11}, load_locale("en"), UTC)
    [text] = sent.values()
    assert "photo 09.01.2027" in text
    assert "letter" not in text
    undo(mem, record="card")
    assert (reads(mem, "card")["text"], reads(mem, run="still")["text"]) == (TEXT, "")  # that one alone
    keeping.tell_lost(conn, outbox, {"owner": 11}, load_locale("en"), UTC)
    assert len(sent) == 1


def test_another_record_of_the_message_does_not_take_the_letters_place(mem, nora):  # noqa: F811
    conn = mem[0].conn
    conn.execute("UPDATE evidence SET chat_id = ?, message_id = 12 WHERE id = 'letter'", (OWNER,))
    nora.do("keep message")
    conn.execute("UPDATE evidence SET chat_id = ?, message_id = 12 WHERE id = 'card'", (OWNER,))
    keeping.journalled(conn, mem[0].knowledge.journal)
    assert told_by_the_journal(mem) == [("hide", "letter")]
    restored(mem)
    assert reads(mem)["text"] == ""


def test_a_version_used_again_after_a_restore_takes_no_other_papers_place(mem, nora):  # noqa: F811
    """The snapshot has version 1; the version 2 of before was of the letter, the one of after is of the card."""
    conn = mem[0].conn
    nora.do("keep card")
    key = nora.key.removeprefix("fact:")
    conn.execute("DELETE FROM keeping_said")
    conn.execute("DELETE FROM keeping")
    conn.execute("INSERT INTO keeping(id, person_id, since) VALUES (99, 'owner', 1)")
    lost = "INSERT INTO keeping_said(id, keeping_id, evidence_id, at) VALUES (?, 99, 'letter', 1)"
    conn.execute(lost, (f"{key}-1",))
    with transaction(conn):
        keeping.forgotten(conn, key, 2.0)
    assert reads(mem)["text"] == ""
    kept = conn.execute("SELECT evidence_id, statement IS NULL FROM keeping_said ORDER BY evidence_id").fetchall()
    assert [tuple(row) for row in kept] == [("card", 0), ("letter", 1)]


def test_a_paper_whose_day_is_no_time_does_not_stop_the_start(mem, nora):  # noqa: F811
    nora.do("keep letter")
    restored(mem)
    sent = []
    mem[0].conn.execute("UPDATE evidence SET received_at = 'once', original_name = NULL")
    outbox = SimpleNamespace(enqueue_text=lambda key, chat, text, **_: sent.append(text))
    keeping.tell_lost(mem[0].conn, outbox, {"owner": 11}, load_locale("en"), UTC)
    assert ": file." in sent[0]


@pytest.mark.parametrize(("channel", "source"), [("telegram", "card"), ("core", "letter")])
def test_of_two_records_of_a_message_it_is_the_first_that_somebody_sent(mem, nora, channel, source):  # noqa: F811
    """Core's own record, a PDF it made of the photos, comes last."""
    conn = mem[0].conn
    conn.execute("UPDATE evidence SET chat_id = ?, message_id = 12 WHERE id IN ('letter', 'card')", (OWNER,))
    conn.execute("UPDATE evidence SET channel = ? WHERE id = 'card'", (channel,))
    nora.do("keep message")
    assert told_by_the_journal(mem) == [("hide", source)]

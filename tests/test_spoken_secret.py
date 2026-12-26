"""#1032: a voice message is no different from a text. When its speaker keeps something out of it to themselves, the
recording becomes theirs alone: what the family should know of it stays the family's as a fact."""

from __future__ import annotations

import json

import pytest

from helpers import record
from test_memory_tools import MEMBER, NOW, OWNER, SEQ, call, mem  # noqa: F401  (mem is a fixture)
from test_tools import read_as

SAID = "The guests come on 5 March, and only for me: I am giving Felix a ring"
RING = {"statement": "Nora is giving Felix a ring", "quote": "I am giving Felix a ring", "private": True}
GUESTS = {"statement": "The guests come on 5 March", "quote": "The guests come on 5 March"}


def voice(stand, words, message=12, *, run="run-1", chat=OWNER, tags=(), name=None):
    """A voice message with this transcript, and the turn that answers it."""
    box, queue, _ = stand
    name = name or f"voice{message}"
    record(box.conn, name, chat_id=chat, message_id=message, kind="voice", tags=tags)
    read_as(box.conn, name, words, kind="voice")
    sent = queue.enqueue_attachment(chat, [(next(SEQ), message, name)])
    answer(stand, sent, run, chat)
    return name


def answer(stand, host_message, run, chat=OWNER):
    stand[0].conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run, chat, chat, NOW, host_message, NOW, NOW + 600),
    )


def whose(stand, name="voice12"):
    return stand[0].conn.execute("SELECT space_id FROM evidence WHERE id = ?", (name,)).fetchone()[0]


def seen_by_felix(stand, *words):
    """Everything Felix can find, as one text."""
    voice(stand, "what is new", 90 + len(words), run="run-felix", chat=MEMBER)
    found = [call(stand, "recall", {}, run_id="run-felix")]
    found += [call(stand, "search", {"query": word}, run_id="run-felix") for word in words]
    return json.dumps(found, ensure_ascii=False)


@pytest.mark.parametrize("facts", [(RING, GUESTS), (GUESTS, RING)])
def test_the_recording_is_theirs_and_the_familys_half_stays_the_familys(mem, facts):  # noqa: F811
    voice(mem, SAID)
    spaces = {fact["quote"]: call(mem, "remember", fact)["space"] for fact in facts}
    assert spaces == {RING["quote"]: "personal", GUESTS["quote"]: "shared"}
    assert whose(mem) == "personal:owner"
    seen = seen_by_felix(mem, "ring", "guests")
    assert "5 March" in seen
    assert "ring" not in seen.replace('"query": "ring"', "")


def test_a_voice_message_with_nothing_private_stays_the_familys(mem):  # noqa: F811
    voice(mem, "The guests come on 5 March")
    call(mem, "remember", GUESTS)
    assert whose(mem) == "shared"


def test_a_forwarded_voice_message_stays_where_it_is(mem):  # noqa: F811
    from klepa_core.host.tools import ToolRefused

    voice(mem, SAID, tags=("forwarded",))
    with pytest.raises(ToolRefused):
        call(mem, "remember", RING)
    assert whose(mem) == "shared"


def test_asked_for_later_it_moves_too(mem):  # noqa: F811
    """ "What I told you by voice this morning, keep it for me": the message the words came from."""
    voice(mem, "I am giving Felix a ring")
    call(mem, "remember", {k: v for k, v in RING.items() if k != "private"})
    assert whose(mem) == "shared"
    voice(mem, "keep that for me", 13, run="run-2")
    call(mem, "remember", RING | {"message": 12}, run_id="run-2")
    assert (whose(mem), whose(mem, "voice13")) == ("personal:owner", "shared")


def test_the_same_again_moves_it_when_they_ask(mem):  # noqa: F811
    """The fact is theirs already (by Core's caution), and they ask for the recording now."""
    voice(mem, "I am giving Felix a ring")
    mem[0].knowledge.disclose(
        person="owner", run_id="run-0", tool="get", kind="record", item="x", space="personal:owner"
    )
    first = call(mem, "remember", RING | {"statement": "Nora is giving Felix a gold ring", "private": False})
    assert (first["space"], whose(mem)) == ("personal", "shared")
    again = call(mem, "remember", RING | {"statement": "Nora is giving Felix a gold ring"})
    assert (again["status"], whose(mem)) == ("same", "personal:owner")


def test_the_folders_copy_moves_and_nothing_reads_it_in_the_background(mem):  # noqa: F811
    voice(mem, SAID)
    conn = mem[0].conn
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    conn.execute("INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
                 "VALUES ('voice12', 'h', 'shared', 'queued', 0)")  # fmt: skip
    call(mem, "remember", RING)
    assert conn.execute("SELECT copy_state FROM evidence WHERE id = 'voice12'").fetchone()[0] == "pending"
    assert conn.execute("SELECT state FROM extraction").fetchone()[0] == "cancelled"
    assert conn.execute("SELECT evidence_id FROM no_extract").fetchone()[0] == "voice12"


def test_the_journal_says_so_for_a_restore(mem):  # noqa: F811
    voice(mem, SAID)
    call(mem, "remember", RING)
    row = mem[0].conn.execute("SELECT action, item, space_id, person_id, detail FROM privacy_journal").fetchone()
    assert tuple(row) == ("hide", "record:voice12", "personal:owner", "owner", None)


def test_nothing_moves_when_the_fact_is_not_kept(mem, monkeypatch):  # noqa: F811
    """Whole or not at all: a stop in the middle leaves neither the fact nor the move."""
    voice(mem, SAID)
    monkeypatch.setattr(mem[0].knowledge.journal, "record", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        call(mem, "remember", RING)
    assert whose(mem) == "shared"
    assert mem[0].conn.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 0


# ---- what the background reading had told the family already ---------------------------------------------------------
def read_before(stand, *facts, name="voice12"):
    """The background reading was quicker than the turn: these facts are the family's, from the record."""
    from klepa_core.knowledge import RecordSource

    box = stand[0]
    text = box.conn.execute("SELECT text FROM evidence_text WHERE evidence_id = ?", (name,)).fetchone()[0]
    run = box.conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES (?, 'h', 'shared', 'done', 0)",
        (name,),
    ).lastrowid
    keys = []
    for fact in facts:
        done = box.knowledge.remember(
            person="owner", space="shared", source=RecordSource(name, 1, text), external=True, **fact
        )
        box.conn.execute("INSERT INTO extraction_fact(extraction_id, fact_key) VALUES (?, ?)", (run, done.key))
        keys.append(done.key)
    return keys


def familys(stand):
    return [
        tuple(row)
        for row in stand[0].conn.execute(
            "SELECT statement, version FROM fact WHERE space_id = 'shared' AND superseded_by IS NULL "
            "AND status != 'hidden' ORDER BY statement"
        )
    ]


OF_RING = {"statement": "Nora gives Felix a ring", "quote": "I am giving Felix a ring"}


def test_what_the_reading_told_the_family_leaves_its_memory(mem):  # noqa: F811
    voice(mem, SAID)
    read_before(mem, OF_RING, GUESTS)
    call(mem, "remember", RING)
    assert familys(mem) == []  # the guests too, until the turn says them itself
    call(mem, "remember", GUESTS)
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]
    assert "ring" not in seen_by_felix(mem, "guests")


def test_what_the_turn_told_the_family_stays(mem):  # noqa: F811
    """Also when the answer was only that it is known already."""
    voice(mem, SAID)
    read_before(mem, OF_RING, GUESTS)
    assert call(mem, "remember", GUESTS)["status"] == "same"
    call(mem, "remember", RING)
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]


def test_an_older_value_of_the_familys_comes_back_as_a_new_version(mem):  # noqa: F811
    """Never the old version itself: the next change would fail on its number."""
    from test_memory_tools import turn

    size = {"entity": "Felix", "field_kind": "number:ring size", "statement": "Felix's ring size is {}"}
    asked = {"about": "Felix", "field": "number", "what": "ring size"}
    store_said = "Felix's ring size is 60"
    record(mem[0].conn, "note", chat_id=OWNER, message_id=5)
    read_as(mem[0].conn, "note", store_said)
    [key] = read_before(mem, size | {"statement": store_said, "quote": store_said, "field_value": "60"}, name="note")
    voice(mem, "Felix's ring size is 62, only for me")
    said = "Felix's ring size is 62"
    assert read_before(mem, size | {"statement": said, "quote": said, "field_value": "62"}) == [key]
    call(mem, "remember", asked | {"statement": said, "quote": said, "value": "62", "private": True})
    assert familys(mem) == [(store_said, 3)]
    turn(mem, OWNER, "run-3", "Felix's ring size is 61", 20)
    now = asked | {"statement": "Felix's ring size is 61", "quote": "Felix's ring size is 61", "value": "61"}
    assert call(mem, "remember", now, run_id="run-3")["status"] == "updated"
    assert familys(mem) == [("Felix's ring size is 61", 4)]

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


@pytest.mark.parametrize("read", [True, False])
def test_no_later_pass_reads_it_again(mem, read):  # noqa: F811
    """What left the family's memory with it is in no journal as forgotten (#1058): nothing may take it once more."""
    from klepa_core.host import extraction

    voice(mem, SAID)
    conn = mem[0].conn
    if read:
        read_before(mem, OF_RING, GUESTS)
    call(mem, "remember", RING)
    conn.execute("UPDATE evidence_text SET text = text || '.', created_at = 9e9")  # the transcript was made anew
    assert extraction.backfill(conn, lambda: NOW) == 0
    assert extraction.next_ready(conn, NOW + 10**6) is None
    assert familys(mem) == []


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


# ---- one turn, in any order, and what the answer says ---------------------------------------------------------------
@pytest.mark.parametrize("facts", [(RING, GUESTS), (GUESTS, RING)])
def test_a_voice_message_named_as_a_record_is_their_own_words_too(mem, facts):  # noqa: F811
    """Else the guests, told after the move, would go where the record is: to its speaker alone."""
    voice(mem, SAID)
    spaces = {fact["quote"]: call(mem, "remember", fact | {"record": "voice12"})["space"] for fact in facts}
    assert spaces == {RING["quote"]: "personal", GUESTS["quote"]: "shared"}
    assert whose(mem) == "personal:owner"
    kinds = mem[0].conn.execute("SELECT DISTINCT source_kind, source_message_id FROM fact").fetchall()
    assert [tuple(row) for row in kinds] == [("message", 12)]


def test_a_forwarded_voice_message_named_as_a_record_stays_a_record(mem):  # noqa: F811
    voice(mem, SAID, tags=("forwarded",))
    assert call(mem, "remember", GUESTS | {"record": "voice12"})["space"] == "shared"
    assert mem[0].conn.execute("SELECT source_kind FROM fact").fetchone()[0] == "record"
    assert call(mem, "remember", RING | {"record": "voice12"})["space"] == "personal"
    assert whose(mem) == "shared"


def test_somebody_elses_voice_message_stays_a_record(mem):  # noqa: F811
    voice(mem, SAID, 30, run="run-felix", chat=MEMBER)
    voice(mem, "keep what Felix said about the ring for me", 13)
    call(mem, "remember", RING | {"record": "voice30"})
    assert whose(mem, "voice30") == "shared"


def test_the_answer_says_that_the_recording_is_theirs_too(mem):  # noqa: F811
    voice(mem, SAID)
    assert "the voice message itself is theirs alone now" in call(mem, "remember", RING)["say"]
    again = call(mem, "remember", RING | {"statement": "Nora has a ring for Felix"})
    assert "voice message" not in again["say"]  # said once


def by_caution(stand, run="run-0"):
    stand[0].knowledge.disclose(
        person="owner", run_id=run, tool="get", kind="record", item="ev-own", space="personal:owner"
    )


MORE = {"statement": "Nora is giving Felix a gold ring", "quote": "I am giving Felix a ring"}


def test_by_caution_the_answer_says_the_recording_is_open(mem):  # noqa: F811
    voice(mem, "I am giving Felix a ring")
    by_caution(mem)
    said = call(mem, "remember", MORE)["say"]
    assert "the voice message itself is still open to the family" in said
    assert "again with message 12, private" in said
    assert whose(mem) == "shared"


def test_by_caution_nothing_is_said_of_a_recording_that_is_none_or_is_theirs(mem):  # noqa: F811
    from test_memory_tools import turn

    turn(mem, OWNER, "run-t", "I am giving Felix a ring", 40)
    by_caution(mem)
    assert "voice message" not in call(mem, "remember", MORE, run_id="run-t")["say"]
    voice(mem, SAID)
    call(mem, "remember", RING | {"statement": "Nora gives a ring"})
    assert "voice message" not in call(mem, "remember", MORE | {"statement": "Nora has a silver ring for him"})["say"]


def test_a_recording_of_their_own_is_no_reason_for_caution(mem):  # noqa: F811
    """What they said themselves is nothing they were given: the next ordinary sentence is the family's."""
    voice(mem, SAID)
    call(mem, "remember", RING)
    mem[0].knowledge.disclose(
        person="owner", run_id="run-2", tool="served", kind="record", item="voice12", space="personal:owner"
    )
    assert not mem[0].knowledge.saw_own_personal("owner", 0)
    by_caution(mem)
    assert mem[0].knowledge.saw_own_personal("owner", 0)


def test_a_forwarded_voice_message_kept_private_still_is_one(mem):  # noqa: F811
    record(mem[0].conn, "theirs", chat_id=OWNER, message_id=50, kind="voice", tags=("forwarded",))
    mem[0].conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'theirs'")
    mem[0].knowledge.disclose(
        person="owner", run_id="r", tool="served", kind="record", item="theirs", space="personal:owner"
    )
    assert mem[0].knowledge.saw_own_personal("owner", 0)


# ---- asked for later: what was made of it meanwhile ------------------------------------------------------------------
def test_what_the_family_still_reads_of_it_is_named(mem):  # noqa: F811
    voice(mem, SAID)
    conn = mem[0].conn
    thing = conn.execute(
        "INSERT INTO matter(space_id, state, title, notes, created_by, created_at, updated_at) "
        "VALUES ('shared', 'open', 'Birthday', 'Nora is giving Felix a ring', 'klepa', 0, 0)"
    ).lastrowid
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, 'voice12', 'klepa', 0)",
        (thing,),
    )
    voice(mem, "keep the ring for me", 13, run="run-2")
    said = call(mem, "remember", RING | {"message": 12}, run_id="run-2")["say"]
    assert f"the family still reads it in m{thing}" in said
    assert conn.execute("SELECT COUNT(*) FROM matter_record").fetchone()[0] == 0


def test_a_day_the_recording_had_moved_goes_back(mem):  # noqa: F811
    day = {"entity": "party", "field_kind": "date:party"}
    record(mem[0].conn, "note", chat_id=OWNER, message_id=5)
    read_as(mem[0].conn, "note", "the party is on 2027-03-05")
    [key] = read_before(mem, day | {"statement": "the party is on 2027-03-05", "quote": "the party is on 2027-03-05",
                                    "field_value": "2027-03-05"}, name="note")  # fmt: skip
    voice(mem, "the party is on 2027-03-09, only for me")
    said = "the party is on 2027-03-09"
    read_before(mem, day | {"statement": said, "quote": said, "field_value": "2027-03-09"})
    told = []
    mem[0].knowledge.date_changed = lambda *change: told.append(change)
    call(mem, "remember", {"statement": said, "quote": said, "about": "party", "field": "date", "what": "party",
                           "value": "2027-03-09", "private": True})  # fmt: skip
    assert told == [(key, 2, key, 3, "2027-03-05")]


def test_another_fact_of_the_same_key_does_not_give_the_secret_back(mem):  # noqa: F811
    """What the turn once told of the ring was another value: the reading's new one is no word of theirs."""
    said = "Felix's ring size is {}"
    size = {"entity": "Felix", "field_kind": "number:ring size"}
    asked = {"about": "Felix", "field": "number", "what": "ring size"}
    record(mem[0].conn, "note", chat_id=OWNER, message_id=5)
    read_as(mem[0].conn, "note", said.format(60))
    voice(mem, "Felix's ring size is 62, only for me")
    old, new = ({"statement": said.format(n), "quote": said.format(n)} for n in (60, 62))
    call(mem, "remember", asked | old | {"value": "60", "record": "note"})
    read_before(mem, size | new | {"field_value": "62"})
    call(mem, "remember", asked | new | {"value": "62", "private": True})
    assert [row[0] for row in familys(mem)] == [said.format(60)]


def test_the_value_that_comes_back_is_not_from_another_secret_recording(mem):  # noqa: F811
    said = "Felix's ring size is {}"
    size = {"entity": "Felix", "field_kind": "number:ring size"}
    asked = {"about": "Felix", "field": "number", "what": "ring size"}
    values = {"note": 58, "voice11": 60, "voice12": 62}
    record(mem[0].conn, "note", chat_id=OWNER, message_id=5)
    read_as(mem[0].conn, "note", said.format(58))
    voice(mem, "Felix's ring size is 60, only for me", 11, run="run-0")
    voice(mem, "Felix's ring size is 62, only for me", 12)
    facts = {name: {"statement": said.format(n), "quote": said.format(n)} for name, n in values.items()}
    for name, n in values.items():
        read_before(mem, size | facts[name] | {"field_value": str(n)}, name=name)
    for name, run in (("voice11", "run-0"), ("voice12", "run-1")):
        call(mem, "remember", asked | facts[name] | {"value": str(values[name]), "private": True}, run_id=run)
    assert [row[0] for row in familys(mem)] == [said.format(58)]


def test_what_felix_said_himself_stays_the_familys(mem):  # noqa: F811
    from test_memory_tools import turn

    voice(mem, SAID)
    read_before(mem, OF_RING, GUESTS)
    turn(mem, MEMBER, "run-felix2", GUESTS["quote"], 21)
    assert call(mem, "remember", GUESTS, run_id="run-felix2")["status"] == "same"
    call(mem, "remember", RING)
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]


def test_what_the_turn_told_stays_after_the_weekly_tidying_too(mem):  # noqa: F811
    voice(mem, SAID)
    read_before(mem, OF_RING, GUESTS)
    call(mem, "remember", GUESTS)
    mem[0].conn.execute("DELETE FROM host_tool_effect")
    call(mem, "remember", RING)
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]


def test_nobody_else_brings_the_hidden_fact_back(mem):  # noqa: F811
    from klepa_core.host.tools import ToolRefused

    voice(mem, SAID)
    [key] = read_before(mem, OF_RING)
    call(mem, "remember", RING)
    voice(mem, "bring it back", 95, run="run-felix3", chat=MEMBER)
    with pytest.raises(ToolRefused):
        call(mem, "forget", {"item": f"fact:{key}", "undo": True}, run_id="run-felix3")
    assert familys(mem) == []


def test_felixs_own_matter_names_the_recording_no_more(mem):  # noqa: F811
    voice(mem, SAID)
    conn = mem[0].conn
    for space in ("personal:member", "personal:owner"):
        matter = conn.execute(
            "INSERT INTO matter(space_id, state, title, created_by, created_at, updated_at) "
            "VALUES (?, 'open', 'Party', 'klepa', 0, 0)",
            (space,),
        ).lastrowid
        conn.execute(
            "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, 'voice12', 'klepa', 0)",
            (matter,),
        )
    call(mem, "remember", RING)
    left = conn.execute("SELECT m.space_id FROM matter_record r JOIN matter m ON m.id = r.matter_id").fetchall()
    assert [row[0] for row in left] == ["personal:owner"]


def tied_matter(stand, title, notes=""):
    conn = stand[0].conn
    thing = conn.execute(
        "INSERT INTO matter(space_id, state, title, notes, created_by, created_at, updated_at) "
        "VALUES ('shared', 'open', ?, ?, 'klepa', 0, 0)",
        (title, notes),
    ).lastrowid
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, 'voice12', 'klepa', 0)",
        (thing,),
    )
    return f"m{thing}"


def test_what_this_very_call_takes_from_the_family_is_not_called_known(mem):  # noqa: F811
    said = "Felix's ring size is 62"
    voice(mem, said + ", only for me")
    size = {"statement": said, "quote": said}
    read_before(mem, size | {"entity": "Felix", "field_kind": "number:ring size", "field_value": "62"})
    thing = tied_matter(mem, "Birthday", "Ring size of Felix is 62")
    asked = {"about": "Felix", "field": "number", "what": "ring size", "value": "62", "private": True}
    answer = call(mem, "remember", size | asked)["say"]
    assert familys(mem) == []
    assert "the family's memory has this already" not in answer
    assert answer.count(f"{thing} (") == 1  # once, whoever names it


def test_what_left_with_the_recording_is_named_but_for_the_secret(mem):  # noqa: F811
    voice(mem, SAID)
    read_before(mem, OF_RING, GUESTS)
    voice(mem, "keep the ring for me", 13, run="run-2")
    answer = call(mem, "remember", RING | {"message": 12}, run_id="run-2")["say"]
    assert f"with it left the family's memory: “{GUESTS['statement']}”" in answer
    assert OF_RING["statement"] not in answer
    call(mem, "remember", GUESTS | {"message": 12}, run_id="run-2")
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]


@pytest.mark.parametrize("notes", ["Ring for Felix", "Felix gets a ring from Nora", "Gift: ring, for Felix"])
def test_the_familys_thing_that_tells_it_in_other_words_is_named(mem, notes):  # noqa: F811
    mem[0].names.update({"owner": "Nora", "member": "Felix"})
    voice(mem, "Only for me: I am giving Felix a gold ring for his birthday")
    thing, party = tied_matter(mem, "Things", notes), tied_matter(mem, "Felix's birthday")
    quote = "I am giving Felix a gold ring for his birthday"
    answer = call(mem, "remember", {"statement": "Nora gives Felix a gold ring", "quote": quote, "private": True})[
        "say"
    ]
    assert f"{thing} (" in answer
    assert f"{party} (" not in answer  # that he has a birthday is no secret


def test_a_quote_across_the_recording_and_typed_words_says_it_is_open(mem):  # noqa: F811
    from test_spoken_secret_matters import typed_beside

    voice(mem, "The guests come on 5 March")
    typed_beside(mem, "and for me alone: a ring")
    answer = call(mem, "remember", {"statement": "A ring", "quote": "a ring", "private": True})["say"]
    assert whose(mem) == "shared"
    assert "the voice message itself is still open to the family" in answer
    assert "with a quote from the voice message alone" in answer  # the same again would leave it open again


def test_opening_the_record_of_their_own_recording_is_reason_for_caution(mem):  # noqa: F811
    voice(mem, SAID)
    call(mem, "remember", RING)
    since = NOW - 100
    assert not mem[0].knowledge.saw_own_personal("owner", since)
    mem[0].knowledge.disclose(
        person="owner", run_id="run-1", tool="served", kind="record", item="voice12", space="personal:owner"
    )
    assert not mem[0].knowledge.saw_own_personal("owner", since)
    mem[0].knowledge.disclose(
        person="owner", run_id="run-1", tool="get", kind="record", item="voice12", space="personal:owner"
    )
    assert mem[0].knowledge.saw_own_personal("owner", since)


# ---- what must not move, come back or change ------------------------------------------------------------------------
def moved(stand, name):
    from klepa_core import own_voice

    knowledge = stand[0].knowledge
    return own_voice.make_theirs(stand[0].conn, name, "owner", knowledge.events, knowledge.journal)


def test_only_an_open_voice_message_of_their_own_can_move(mem):  # noqa: F811
    conn = mem[0].conn
    record(conn, "letter", chat_id=OWNER, message_id=60)
    record(conn, "felixs", chat_id=MEMBER, message_id=61, kind="voice")
    record(conn, "own", chat_id=OWNER, message_id=62, kind="voice")
    assert (moved(mem, "letter"), moved(mem, "felixs")) == (None, None)
    assert (whose(mem, "letter"), whose(mem, "felixs")) == ("shared", "shared")
    assert moved(mem, "own") is not None
    assert moved(mem, "own") is None  # it is theirs already


@pytest.mark.parametrize("state", ["queued", "running"])
def test_every_reading_and_filing_of_it_is_called_off(mem, state):  # noqa: F811
    voice(mem, SAID)
    conn = mem[0].conn
    conn.execute(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES ('voice12', 1, 'shared', ?, 0)",
        (state,),
    )
    extraction = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES ('voice12', 'h', 'shared', 'done', 0)"
    ).lastrowid
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, 'voice12', 1, ?, 0)",
        (extraction, state),
    )
    call(mem, "remember", RING)
    states = [conn.execute(f"SELECT state FROM {table}").fetchone()[0] for table in ("reading", "extraction", "filing")]
    assert states == ["cancelled", "done", "cancelled"]


SIZE = {"entity": "Felix", "field_kind": "number:ring size"}
ASKED = {"about": "Felix", "field": "number", "what": "ring size"}


def of_size(number):
    said = f"Felix's ring size is {number}"
    return {"statement": said, "quote": said}


def papers(stand, *numbers):
    """Letters the family's memory has these sizes from, in this order."""
    for number in numbers:
        record(stand[0].conn, f"note{number}", chat_id=OWNER, message_id=number)
        read_as(stand[0].conn, f"note{number}", of_size(number)["statement"])
        read_before(stand, SIZE | of_size(number) | {"field_value": str(number)}, name=f"note{number}")


def told_by_voice(stand):
    voice(stand, "Felix's ring size is 62, only for me")
    read_before(stand, SIZE | of_size(62) | {"field_value": "62"})


def test_the_last_value_before_it_comes_back(mem):  # noqa: F811
    papers(mem, 58, 60)
    told_by_voice(mem)
    call(mem, "remember", ASKED | of_size(62) | {"value": "62", "private": True})
    assert [row[0] for row in familys(mem)] == [of_size(60)["statement"]]


def test_a_value_somebody_had_hidden_does_not_come_back(mem):  # noqa: F811
    papers(mem, 58)
    told_by_voice(mem)
    mem[0].conn.execute("UPDATE fact SET status = 'hidden' WHERE statement = ?", (of_size(58)["statement"],))
    assert moved(mem, "voice12") == ([], [of_size(62)["statement"]])  # nothing is back, and that one is gone
    assert familys(mem) == []


def test_a_value_that_stood_against_it_stays_as_it_is(mem):  # noqa: F811
    """What a person had said was never replaced by the reading: there is nothing to bring back."""
    from test_memory_tools import turn

    turn(mem, OWNER, "run-0", of_size(58)["statement"], 9)
    call(mem, "remember", ASKED | of_size(58) | {"value": "58"}, run_id="run-0")
    told_by_voice(mem)
    assert len(familys(mem)) == 2
    call(mem, "remember", ASKED | of_size(62) | {"value": "62", "private": True})
    assert familys(mem) == [(of_size(58)["statement"], 1)]


def test_what_is_somebodys_own_already_stays_theirs(mem):  # noqa: F811
    from klepa_core.knowledge import RecordSource

    voice(mem, SAID)
    mem[0].knowledge.remember(
        person="member", space="personal:member", source=RecordSource("voice12", 1, SAID), external=True, **GUESTS
    )
    call(mem, "remember", RING)
    kept = mem[0].conn.execute("SELECT status FROM fact WHERE space_id = 'personal:member'").fetchall()
    assert [row[0] for row in kept] == ["extracted"]


def test_a_voice_message_sent_with_typed_words_is_the_message_that_carries_it(mem):  # noqa: F811
    from test_memory_tools import turn

    turn(mem, OWNER, "run-t", "and this:", 40)
    voice(mem, SAID, 41)
    mem[0].conn.execute(
        "UPDATE host_message SET joined_to = (SELECT id FROM host_message WHERE message_id = 40) WHERE message_id = 41"
    )
    assert call(mem, "remember", GUESTS | {"record": "voice41"}, run_id="run-t")["space"] == "shared"
    assert mem[0].conn.execute("SELECT source_message_id FROM fact").fetchone()[0] == 40


def test_only_a_persons_word_on_a_recording_makes_a_new_version(mem):  # noqa: F811
    from test_memory_tools import turn

    voice(mem, "The guests come on 5 March")
    read_before(mem, GUESTS)
    record(mem[0].conn, "note", chat_id=OWNER, message_id=5)
    read_as(mem[0].conn, "note", GUESTS["quote"])
    read_before(mem, GUESTS, name="note")  # a paper says the same
    assert familys(mem) == [(GUESTS["statement"], 1)]
    turn(mem, MEMBER, "run-f", GUESTS["quote"], 21)
    call(mem, "remember", GUESTS, run_id="run-f")
    assert familys(mem) == [(GUESTS["statement"], 2)]


def test_a_persons_word_on_what_a_paper_said_leaves_the_fact_with_the_paper(mem):  # noqa: F811
    from test_memory_tools import turn

    record(mem[0].conn, "note", chat_id=OWNER, message_id=5)
    read_as(mem[0].conn, "note", GUESTS["quote"])
    read_before(mem, GUESTS, name="note")
    turn(mem, MEMBER, "run-f", GUESTS["quote"], 21)
    assert call(mem, "remember", GUESTS, run_id="run-f")["status"] == "same"
    assert familys(mem) == [(GUESTS["statement"], 1)]


def test_they_bring_back_what_is_their_own(mem):  # noqa: F811
    from klepa_core.knowledge import RecordSource

    voice(mem, SAID)
    call(mem, "remember", RING)
    own = mem[0].knowledge.remember(
        person="owner", space="personal:owner", source=RecordSource("voice12", 1, SAID), external=True, **GUESTS
    )
    item = {"item": f"fact:{own.key}"}
    call(mem, "forget", item)
    call(mem, "forget", item | {"undo": True})
    assert mem[0].conn.execute("SELECT status FROM fact WHERE key = ?", (own.key,)).fetchone()[0] == "extracted"


def test_somebody_elses_recording_they_were_given_is_reason_for_caution(mem):  # noqa: F811
    record(mem[0].conn, "felixs", chat_id=MEMBER, message_id=50, kind="voice")
    mem[0].conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'felixs'")
    mem[0].knowledge.disclose(
        person="owner", run_id="r", tool="served", kind="record", item="felixs", space="personal:owner"
    )
    assert mem[0].knowledge.saw_own_personal("owner", 0)


# ---- beside what was forgotten (#1058) ------------------------------------------------------------------------------
SPOKEN = "The guests come on 5 March 2027"
VISIT = {"statement": SPOKEN, "quote": SPOKEN}
DAY = {"about": "guests", "field": "date", "what": "visit", "value": "2027-03-05"}
OTHER_WORDS = VISIT | DAY | {"statement": "Visitors arrive on 5 March 2027", "about": "visitors"}


def forgotten(stand, first, told, words=SPOKEN):
    """The family's fact of the recording, by who took it from there, and that they had it forgotten."""
    from test_memory_tools import turn

    voice(stand, words)
    if told == "reading":
        field = {"entity": "guests", "field_kind": "date:visit", "field_value": "2027-03-05"}
        [key] = read_before(stand, VISIT | (field if "field" in first else {}))
    else:
        key = call(stand, "remember", first | ({"record": "voice12"} if told == "record" else {}))["fact"][5:]
    turn(stand, OWNER, "run-f", "forget when the guests come", 29)
    call(stand, "forget", {"item": f"fact:{key}"}, run_id="run-f")
    return key


def asks_what_it_said(stand):
    from test_memory_tools import turn

    turn(stand, OWNER, "run-2", "what did I say in that voice message?", 30)


@pytest.mark.parametrize("told", ["reading", "record", "message"])
@pytest.mark.parametrize(("first", "again"), [(VISIT, VISIT), (VISIT | DAY, VISIT | DAY), (VISIT | DAY, OTHER_WORDS)])
@pytest.mark.parametrize("theirs", [False, True])
def test_what_was_forgotten_of_a_recording_does_not_come_back_by_its_record(mem, told, first, again, theirs):  # noqa: F811
    """Named by its record it is their own words, but a look into an old recording asks for nothing anew."""
    key = forgotten(mem, first, told, SPOKEN + ", and only for me: I am giving Felix a ring")
    if theirs:
        call(mem, "remember", RING)
    asks_what_it_said(mem)
    again = again | {"record": "voice12"}
    answer = call(mem, "remember", again, run_id="run-2")
    assert (answer["status"], answer["fact"]) == ("forgotten", f"fact:{key}")
    assert f"was to forget this ({SPOKEN})" in answer["say"]
    # the model's word that it is for everyone is not the person's
    assert call(mem, "remember", again | {"for_everyone": True}, run_id="run-2")["status"] == "forgotten"
    assert SPOKEN not in json.dumps(call(mem, "recall", {}, run_id="run-2"))
    told_now = call(mem, "remember", again | {"private": True}, run_id="run-2")  # asked for, they have it
    assert (told_now["status"], told_now["space"], whose(mem)) == ("remembered", "personal", "personal:owner")


@pytest.mark.parametrize("told", ["reading", "record"])
@pytest.mark.parametrize("theirs", [False, True])
def test_the_answer_says_a_way_back_that_works(mem, told, theirs):  # noqa: F811
    key = forgotten(mem, VISIT, told, SPOKEN + ", and only for me: I am giving Felix a ring")
    if theirs:
        call(mem, "remember", RING)
    asks_what_it_said(mem)
    said = call(mem, "remember", VISIT | {"record": "voice12"}, run_id="run-2")["say"]
    if "with undo" in said:
        call(mem, "forget", {"item": f"fact:{key}", "undo": True}, run_id="run-2")
    else:
        assert "remember it again with message 12" in said
        call(mem, "remember", VISIT | {"message": 12}, run_id="run-2")
    assert SPOKEN in [row[0] for row in familys(mem)]


def test_another_thing_of_the_same_day_is_not_the_forgotten_one(mem):  # noqa: F811
    words = SPOKEN + " and the plumber on 5 March 2027, and only for me: I am giving Felix a ring"
    forgotten(mem, VISIT | DAY, "reading", words)
    call(mem, "remember", RING)
    asks_what_it_said(mem)
    plumber = {"statement": "The plumber comes on 5 March 2027", "quote": "the plumber on 5 March 2027"}
    answer = call(mem, "remember", plumber | DAY | {"about": "plumber", "record": "voice12"}, run_id="run-2")
    assert (answer["status"], answer["space"]) == ("remembered", "shared")


KEPT = {"statement": "Nora has an operation on the 14th", "quote": "I have an operation on the 14th"}
KEPT_WORDS = "The guests come on 5 March, and only for me: I have an operation on the 14th"


@pytest.mark.parametrize("named", [{"record": "voice12"}, {}])
@pytest.mark.parametrize("later", [True, False])
def test_what_they_keep_of_a_recording_is_not_told_the_family_by_its_record(mem, named, later):  # noqa: F811
    voice(mem, KEPT_WORDS)
    key = call(mem, "remember", KEPT | named | {"private": True})["fact"]
    run = "run-1"
    if later:
        asks_what_it_said(mem)
        run = "run-2"
    answer = call(mem, "remember", KEPT | {"record": "voice12"}, run_id=run)
    assert (answer["status"], answer["space"], answer["fact"]) == ("same", "personal", key)
    assert "to themselves" in answer["say"]
    assert familys(mem) == []
    call(mem, "remember", GUESTS | {"record": "voice12"}, run_id=run)  # the family's half is theirs as before
    assert [row[0] for row in familys(mem)] == [GUESTS["statement"]]


def test_in_other_words_or_at_the_models_wish_it_stays_kept_too(mem):  # noqa: F811
    voice(mem, KEPT_WORDS)
    call(mem, "remember", KEPT | {"private": True})
    asks_what_it_said(mem)
    other = KEPT | {"statement": "An operation awaits Nora on the 14th", "record": "voice12"}
    assert call(mem, "remember", other, run_id="run-2")["space"] == "personal"
    answer = call(mem, "remember", other | {"for_everyone": True}, run_id="run-2")
    assert "do not say plainly" in answer["say"]
    assert familys(mem) == []


def test_what_only_the_caution_kept_goes_to_the_family_from_there(mem):  # noqa: F811
    voice(mem, KEPT_WORDS)
    kept = call(mem, "remember", KEPT | {"private": True})["fact"][5:]
    mem[0].conn.execute("UPDATE fact SET by_core = 1 WHERE key = ?", (kept,))
    for table in ("keeping_said", "keeping"):  # so nobody asked to keep it
        mem[0].conn.execute(f"DELETE FROM {table}")
    asks_what_it_said(mem)
    call(mem, "remember", KEPT | {"record": "voice12"}, run_id="run-2")
    assert [row[0] for row in familys(mem)] == [KEPT["statement"]]


@pytest.mark.parametrize(
    "again",
    [
        {"statement": "Something awaits her soon", "quote": "I have an operation on the 14th"},  # the words alone
        {"statement": "Nora has an operation on the 14th in the clinic", "quote": "only for me"},  # what it says alone
    ],
)
def test_it_is_known_by_its_words_and_by_what_it_says(mem, again):  # noqa: F811
    voice(mem, KEPT_WORDS)
    call(mem, "remember", KEPT | {"private": True})
    asks_what_it_said(mem)
    assert call(mem, "remember", again | {"record": "voice12"}, run_id="run-2")["space"] == "personal"


def test_a_day_they_keep_is_known_by_a_part_of_its_words(mem):  # noqa: F811
    voice(mem, "Only for me: I have an operation on 14 March 2027")
    day = {"about": "operation", "field": "date", "what": "day", "value": "2027-03-14"}
    kept = {"statement": "Nora is operated on 14 March 2027", "quote": "I have an operation on 14 March 2027"}
    call(mem, "remember", kept | day | {"private": True})
    asks_what_it_said(mem)
    again = {"statement": "Something is on that day", "quote": "operation on 14 March 2027", "record": "voice12"}
    assert call(mem, "remember", again, run_id="run-2")["space"] == "personal"


def test_for_everyone_in_their_own_words_opens_what_they_kept(mem):  # noqa: F811
    from test_memory_tools import turn

    voice(mem, KEPT_WORDS)
    call(mem, "remember", KEPT | {"private": True})
    turn(mem, OWNER, "run-2", "Tell everyone about my operation", 30)
    call(mem, "remember", KEPT | {"record": "voice12", "for_everyone": True}, run_id="run-2")
    assert [row[0] for row in familys(mem)] == [KEPT["statement"]]


def test_what_they_keep_comes_before_what_was_forgotten(mem):  # noqa: F811
    """Else the answer names an undo that would give it to the family."""
    forgotten(mem, KEPT, "record", KEPT_WORDS)
    call(mem, "remember", KEPT | {"message": 12, "private": True})
    asks_what_it_said(mem)
    said = call(mem, "remember", KEPT | {"record": "voice12"}, run_id="run-2")
    assert (said["status"], said["space"]) == ("same", "personal")
    assert "undo" not in said["say"]

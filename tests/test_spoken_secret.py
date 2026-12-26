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
        person="owner", run_id="r", tool="get", kind="record", item="theirs", space="personal:owner"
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
    assert f"{thing} (" in answer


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

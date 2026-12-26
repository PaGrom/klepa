"""#1032: a private matter or item made of a voice message makes the recording its speaker's alone too."""

from __future__ import annotations

import pytest

from helpers import record
from test_filing_turn import box, fb, mem  # noqa: F401  (fixtures)
from test_memory_tools import OWNER, SEQ, call
from test_spoken_secret import GUESTS, OF_RING, RING, SAID, read_before, tied_matter, voice, whose


def typed_beside(stand, text, message=14, voice=12):
    """Words typed with a voice message, in one turn."""
    conn, queue, journal = stand[0].conn, *stand[1:]
    update = next(SEQ)
    journal.append_batch(
        [{"update_id": update, "message": {"message_id": message, "chat": {"id": OWNER}, "text": text}}],
        "t",
    )
    queue.enqueue(update, OWNER, message, OWNER, 1)
    conn.execute(
        "UPDATE host_message SET joined_to = (SELECT id FROM host_message WHERE message_id = ?) WHERE message_id = ?",
        (voice, message),
    )


def test_a_private_matter_made_of_it_moves_it(fb):  # noqa: F811
    voice(fb, "make a thing for me alone: the ring for Felix")
    made = call(fb, "matter", {"title": "The ring for Felix", "private": True})
    assert whose(fb) == "personal:owner"
    assert "the voice message itself is theirs alone now" in made["say"]
    assert "voice message" not in call(fb, "matter", {"title": "Another ring", "private": True})["say"]


def test_what_is_written_into_a_private_matter_moves_it(fb):  # noqa: F811
    voice(fb, "make a thing for me alone: a surprise", 11, run="run-0")
    thing = call(fb, "matter", {"title": "A surprise", "private": True}, run_id="run-0")["id"]
    voice(fb, "for the surprise: the ring is in the cellar")
    changed = call(fb, "matter", {"id": thing, "notes": "the ring is in the cellar"})
    assert whose(fb) == "personal:owner"
    assert "the voice message itself is theirs alone now" in changed["say"]
    voice(fb, "close it", 13, run="run-3")  # that tells nothing
    call(fb, "matter", {"id": thing, "close": True}, run_id="run-3")
    assert whose(fb, "voice13") == "shared"


def test_a_private_item_moves_it_and_a_reminder_to_oneself_does_not(fb):  # noqa: F811
    voice(fb, "remind me to call the bank")
    call(fb, "plan", {"text": "Call the bank"})
    assert whose(fb) == "shared"
    voice(fb, "write down for me alone: fetch the ring", 13, run="run-2")
    planned = call(fb, "plan", {"text": "Fetch the ring", "private": True}, run_id="run-2")
    assert whose(fb, "voice13") == "personal:owner"
    assert "the voice message itself is theirs alone now" in planned["say"]


def test_an_item_in_a_private_matter_moves_it(fb):  # noqa: F811
    voice(fb, "make a thing for me alone: a surprise", 11, run="run-0")
    thing = call(fb, "matter", {"title": "A surprise", "private": True}, run_id="run-0")["id"]
    voice(fb, "for the surprise: fetch the ring")
    item = call(fb, "plan", {"text": "Fetch the ring", "matter": thing})["id"]
    assert whose(fb) == "personal:owner"
    voice(fb, "no, fetch the necklace", 13, run="run-3")
    call(fb, "plan", {"id": item, "text": "Fetch the necklace"}, run_id="run-3")
    assert whose(fb, "voice13") == "personal:owner"


@pytest.mark.parametrize("family_first", [True, False])
def test_the_familys_matter_holds_no_recording_the_others_cannot_open(fb, family_first):  # noqa: F811
    voice(fb, SAID)
    calls = [("matter", {"title": "Guests on 5 March", "records": ["voice12"]}), ("remember", RING)]
    for tool, params in calls if family_first else calls[::-1]:
        call(fb, tool, params)
    assert whose(fb) == "personal:owner"
    assert fb[0].conn.execute("SELECT space_id FROM matter").fetchone()[0] == "shared"
    assert fb[0].conn.execute("SELECT COUNT(*) FROM matter_record").fetchone()[0] == 0


def test_another_private_record_is_still_refused_in_a_family_matter(fb):  # noqa: F811
    from klepa_core.host.tools import ToolRefused

    voice(fb, "make a thing of my letter")
    record(fb[0].conn, "letter", chat_id=OWNER, message_id=60)
    fb[0].conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'letter'")
    with pytest.raises(ToolRefused):
        call(fb, "matter", {"title": "A letter", "records": ["letter"]})


def test_words_typed_beside_it_leave_it_open(fb):  # noqa: F811
    """The private thing is of the typed words; the voice message told of the guests."""
    name = voice(fb, "The guests come on 5 March")
    typed_beside(fb, "for me alone: a ring")
    made = call(fb, "matter", {"title": "A ring", "private": True})
    assert "the voice message itself is still open to the family" in made["say"]
    assert whose(fb, name) == "shared"
    call(fb, "remember", {"statement": "a ring for Felix", "quote": "a ring", "private": True})
    assert whose(fb, name) == "shared"
    call(fb, "matter", {"title": "The guests in March", "private": True})
    assert whose(fb, name) == "personal:owner"


def test_nothing_of_a_matter_is_written_when_the_move_fails(fb, monkeypatch):  # noqa: F811
    voice(fb, "make a thing for me alone: the ring for Felix")
    monkeypatch.setattr(fb[0].knowledge.journal, "record", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        call(fb, "matter", {"title": "The ring for Felix", "private": True})
    assert fb[0].conn.execute("SELECT COUNT(*) FROM matter").fetchone()[0] == 0
    assert whose(fb) == "shared"


def test_a_private_matter_that_is_there_already_moves_it_too(fb):  # noqa: F811
    voice(fb, "make a thing for me alone: a surprise", 11, run="run-0")
    call(fb, "matter", {"title": "A surprise", "private": True}, run_id="run-0")
    voice(fb, "for me alone, a surprise: the ring is in the cellar")
    there = call(fb, "matter", {"title": "A surprise", "private": True})
    assert there["status"] == "already there"
    assert whose(fb) == "personal:owner"
    assert "the voice message itself is theirs alone now" in there["say"]


def test_a_matter_that_moves_it_mends_and_names_as_a_fact_does(fb):  # noqa: F811
    voice(fb, SAID)
    read_before(fb, OF_RING, GUESTS)
    thing = tied_matter(fb, "Things", "Nora is giving Felix a ring")
    voice_said = call(fb, "matter", {"title": "The ring for Felix", "private": True})["say"]
    assert f"the family still reads it in {thing}" in voice_said
    assert GUESTS["statement"] in voice_said
    assert OF_RING["statement"] not in voice_said


def test_a_day_goes_back_when_a_matter_moves_it(fb, monkeypatch):  # noqa: F811
    voice(fb, "make a thing for me alone: the ring for Felix")
    back = []
    monkeypatch.setattr(fb[0].knowledge, "came_back", lambda facts: back.append(list(facts)))
    call(fb, "matter", {"title": "The ring for Felix", "private": True})
    assert back == [[]]


def test_a_thing_of_the_familys_moves_nothing(fb):  # noqa: F811
    voice(fb, "make a thing for all of us: the summer party, and buy the lamps for it")
    thing = call(fb, "matter", {"title": "The summer party"})["id"]
    item = call(fb, "plan", {"text": "Buy the lamps", "matter": thing})["id"]
    call(fb, "plan", {"id": item, "text": "Buy the lamps for the summer party"})
    assert whose(fb) == "shared"


def test_a_private_title_in_other_words_moves_the_only_part_of_the_message(fb):  # noqa: F811
    voice(fb, "make a thing for me alone, about what I told you")
    call(fb, "matter", {"title": "Necklace", "private": True})
    assert whose(fb) == "personal:owner"


def test_a_reminder_to_oneself_said_anew_moves_nothing(fb):  # noqa: F811
    voice(fb, "remind me to call the bank", 11, run="run-0")
    item = call(fb, "plan", {"text": "Call the bank"}, run_id="run-0")["id"]
    voice(fb, "no, the post office")
    call(fb, "plan", {"id": item, "text": "Call the post office"})
    assert whose(fb) == "shared"


def test_a_private_thing_said_anew_moves_it_when_they_ask_again(fb):  # noqa: F811
    voice(fb, "for me alone: fetch the ring", 11, run="run-0")
    item = call(fb, "plan", {"text": "Fetch the ring", "private": True}, run_id="run-0")["id"]
    voice(fb, "for me alone: fetch the necklace")
    call(fb, "plan", {"id": item, "text": "Fetch the necklace", "private": True})
    assert whose(fb) == "personal:owner"


def test_put_into_a_private_matter_moves_it_and_a_new_day_does_not(fb):  # noqa: F811
    voice(fb, "for me alone: a surprise, and fetch the ring", 11, run="run-0")
    thing = call(fb, "matter", {"title": "A surprise", "private": True}, run_id="run-0")["id"]
    item = call(fb, "plan", {"text": "Fetch the ring", "private": True}, run_id="run-0")["id"]
    voice(fb, "the ring belongs to the surprise")
    call(fb, "plan", {"id": item, "matter": thing})
    assert whose(fb) == "personal:owner"
    voice(fb, "that is on Friday", 13, run="run-3")
    call(fb, "plan", {"id": item, "date": "2027-01-22"}, run_id="run-3")
    assert whose(fb, "voice13") == "shared"


def test_an_item_of_the_familys_that_tells_it_in_other_words_is_named(fb):  # noqa: F811
    voice(fb, "a thing for all: Things. And for me alone: I am giving Felix a gold ring")
    thing = call(fb, "matter", {"title": "Things", "records": ["voice12"]})["id"]
    item = call(fb, "plan", {"text": "Fetch the ring from the shop", "matter": thing})["id"]
    said = {"statement": "Nora gives Felix a gold ring", "quote": "I am giving Felix a gold ring", "private": True}
    assert call(fb, "remember", said)["say"].count(f"{item} (") == 1

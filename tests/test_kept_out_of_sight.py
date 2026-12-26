"""#1039: what a person asks to keep from the others, out of a record of theirs, leaves the family's memory at once and
without a question; what another member gave stays the family's."""

import contextlib
import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core.forgetting import Forgetting
from klepa_core.host.answers import QuickAnswers
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, read_as, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_private_leaves_the_thing import BOTH, ONLY_ME, ROOM, VISIT
from test_tools import store

LETTER = (
    "Dear Owner and Member, your appointment with the dentist is on 20.01.2027 in room 12. "
    "Bring the insurance card and 12 photos."
)
FACT = ROOM | {"quote": "room 12"}
DAY = {"record": "ev-doc", "page": 1, "statement": "The appointment is on 2027-01-20", "about": "dentist",
       "quote": "your appointment with the dentist is on 20.01.2027 in room 12", "field": "date",
       "value": "2027-01-20"}  # fmt: skip
CARD = {"record": "ev-doc", "page": 1, "statement": "Bring the insurance card", "quote": "Bring the insurance card"}
MINE = FACT | {"private": True}


def letter(fb, *facts, sender="owner"):  # noqa: F811
    """A letter to the family, read by itself, and then the owner's words about it."""
    tools = fb[0]
    tools.answers = QuickAnswers(tools.conn, tools.outbox, None)
    store(tools.conn, "ev-doc", sender, "letter.pdf")
    read_as(tools.conn, "ev-doc", LETTER)
    filing_run(tools.conn, "ev-doc")
    keys = [call(fb, "remember", fact, run_id=early(fb, sender, number))["fact"] for number, fact in enumerate(facts)]
    turn(fb, OWNER, "run-1", ONLY_ME, 10)
    return keys


def early(fb, who, number):  # noqa: F811
    run = f"early-{number}"
    turn(fb, OWNER if who == "owner" else MEMBER, run, "what is in the letter?", 500 + number)
    return run


def heard(fb, person, words="dentist"):  # noqa: F811
    """What Klepa's memory tells a person, and what the search does."""
    run = f"ask-{person}-{words}-{len(rows(fb[0].conn, 'SELECT id FROM host_message'))}"
    turn(fb, OWNER if person == "owner" else MEMBER, run, "what is coming up?", 700 + len(run) + hash(run) % 10_000)
    return json.dumps(
        [call(fb, "recall", {"about": words}, run_id=run), call(fb, "recall", {}, run_id=run)], ensure_ascii=False
    )


def test_it_is_out_of_the_familys_memory_at_once_and_nothing_is_asked(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    assert "room 12" in heard(fb, "member")
    answer = call(fb, "remember", MINE)
    assert (answer["status"], answer["space"]) == ("remembered", "personal")
    assert "ask whether" not in answer["say"]
    assert "anyone may open it" in answer["say"]
    assert "out of the family's memory" in answer["say"]
    assert "room 12" not in heard(fb, "member").lower()
    assert "room 12" in heard(fb, "owner")
    assert rows(fb[0].conn, "SELECT status FROM fact WHERE key = ?", shared[5:]) == [("hidden",)]


def test_every_fact_of_the_record_that_tells_it_goes(fb):  # noqa: F811
    other = FACT | {"statement": "Go to room 12 on the day", "about": "the visit", "field": None, "value": None,
                    "what": None, "quote": "in room 12."}  # fmt: skip
    letter(fb, FACT, {key: one for key, one in other.items() if one is not None}, CARD)
    say = call(fb, "remember", MINE)["say"]
    assert "Go to room 12 on the day" in say  # what else is in it can be told the family again
    assert "without private" in say
    told = heard(fb, "member", "card") + heard(fb, "member")
    assert "oom 12" not in told
    assert "insurance card" in told


def test_a_fact_that_tells_something_else_beside_it_stays_without_its_quote(fb):  # noqa: F811
    """The day's quote holds the room as well: whole or not at all (#1028)."""
    letter(fb, FACT, DAY)
    assert "in room 12" in heard(fb, "member")
    call(fb, "remember", MINE)
    told = heard(fb, "member")
    assert "The appointment is on 2027-01-20" in told
    assert "room 12" not in told
    assert "in room 12" in heard(fb, "owner")


def test_a_date_too(fb):  # noqa: F811
    letter(fb, DAY)
    call(fb, "remember", DAY | {"private": True, "statement": "The dentist sees me on 2027-01-20",
                                "quote": "is on 20.01.2027"})  # fmt: skip
    assert "2027-01-20" not in heard(fb, "member")


def test_the_same_number_of_something_else_is_asked_about_as_before(fb):  # noqa: F811
    photos = CARD | {"statement": "12 photos are needed", "quote": "12 photos", "about": "dentist", "field": "number",
                     "what": "photos", "value": "12"}  # fmt: skip
    letter(fb, photos)
    call(fb, "remember", MINE)
    assert "12 photos" in heard(fb, "member")


@pytest.mark.parametrize("both", [False, True])
def test_what_another_member_sent_stays_the_familys(fb, both):  # noqa: F811
    """The letter names both as its readers; the one it is to be hidden from sent it, or both did."""
    letter(fb, FACT, sender="owner" if both else "member")
    if both:
        fb[0].conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, received_at, authenticated_subject) "
            "VALUES ('k2', 'ev-doc', '2026-10-06T10:00:00Z', 'member')"
        )
    answer = call(fb, "remember", MINE)
    assert answer["space"] == "personal"
    assert "Member" in answer["say"]
    assert "stays the family's" in answer["say"]
    assert "ask whether" not in answer["say"]
    assert "out of the family's memory" not in answer["say"]
    assert "room 12" in heard(fb, "member")


def test_and_nothing_of_it_is_taken_out_of_the_familys_things(fb):  # noqa: F811
    letter(fb, FACT, sender="member")
    visit = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    assert f"{visit} (" not in call(fb, "remember", MINE)["say"]


def test_what_another_member_said_in_their_own_words_stays_too(fb):  # noqa: F811
    """Said again, it left the fact as it was: only the call's answer tells whose word it was."""
    letter(fb, FACT)
    turn(fb, MEMBER, "run-m", "remember, the dentist is in room 12", 20)
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said | {"statement": "the dentist is in room 12"}, run_id="run-m")
    say = call(fb, "remember", MINE)["say"]
    assert "Member" in say
    assert "room 12" in heard(fb, "member")


def test_to_have_it_read_out_is_not_to_give_it(fb):  # noqa: F811
    """The other one's turn took the fact from the letter while they asked about it."""
    letter(fb)
    turn(fb, MEMBER, "run-m", "what is in the letter?", 20)
    call(fb, "remember", FACT, run_id="run-m")
    assert "out of the family's memory" in call(fb, "remember", MINE)["say"]
    assert "room 12" not in heard(fb, "member")


def test_the_familys_own_word_for_it_is_not_called_a_secret(fb):  # noqa: F811
    """A typed fact is for later: until then she says that the family knows it."""
    letter(fb)
    turn(fb, OWNER, "run-0", "the dentist is in room 12", 21)
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said, run_id="run-0")
    say = call(fb, "remember", MINE)["say"]
    assert "the family's memory has this already" in say
    assert "out of the family's memory" not in say


def test_a_background_turn_hides_nothing(fb):  # noqa: F811
    letter(fb, FACT)
    with contextlib.suppress(ToolRefused):
        call(fb, "remember", MINE, run_id="fil-1")
    assert "room 12" in heard(fb, "member")


def test_one_thing_a_message_but_for_those_it_names(fb):  # noqa: F811
    """The owner's rule for what leaves a list: a letter that asks for it all cannot empty the memory."""
    letter(fb, FACT, CARD)
    call(fb, "remember", MINE)  # the message names the room
    assert "ask whether" in call(fb, "remember", CARD | {"private": True})["say"]
    assert "insurance card" in heard(fb, "member", "card")
    turn(fb, OWNER, "run-2", "the room and the insurance card only for me", 30)
    call(fb, "remember", MINE | {"statement": "The dentist sits in room 12"}, run_id="run-2")
    assert "ask whether" not in call(fb, "remember", CARD | {"private": True}, run_id="run-2")["say"]


def test_a_new_reading_does_not_bring_it_back(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "what is in the letter?", 20)
    assert call(fb, "remember", FACT, run_id="run-m")["status"] == "forgotten"
    assert "room 12" not in heard(fb, "member")


# ---- put it back -------------------------------------------------------------------------------------------------
def offered(fb):  # noqa: F811
    answers = fb[0].answers
    assert answers.answered_by(OWNER, 10, "run-1", 900)
    return [row[0] for row in rows(fb[0].conn, "SELECT action FROM button_action ORDER BY rowid")]


def test_core_puts_the_button_under_her_answer(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    assert offered(fb) == ["answer:Put it back"]


@pytest.mark.parametrize("first", [False, True])
def test_beside_what_the_model_offers_itself(fb, first):  # noqa: F811
    letter(fb, FACT)
    own = {"answers": ["Remind me", "No", "Later"]}
    if first:
        call(fb, "offer_answers", own)
    call(fb, "remember", MINE)
    if not first:
        call(fb, "offer_answers", own)
    assert offered(fb) == ["answer:Remind me", "answer:No", "answer:Later", "answer:Put it back"]


def test_the_model_takes_back_its_own_alone(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "offer_answers", {"answers": ["No"]})
    call(fb, "remember", MINE)
    call(fb, "offer_answers", {"answers": []})
    assert offered(fb) == ["answer:Put it back"]


def test_a_turn_run_again_has_the_button_too(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    conn = fb[0].conn
    message = conn.execute("SELECT host_message_id FROM host_run WHERE run_id = 'run-1'").fetchone()[0]
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT 'run-1b', boot_id, chat_id, sender_id, prompt_built_at, ?, registered_at, expires_at "
        "FROM host_run WHERE run_id = 'run-1'",
        (message,),
    )
    fb[0].answers = QuickAnswers(conn, fb[0].outbox, None)  # Core started anew
    again = call(fb, "remember", MINE, run_id="run-1b")
    assert "out of the family's memory" in again["say"]
    assert "_was" not in again
    assert fb[0].answers.answered_by(OWNER, 10, "run-1b", 900)


def test_put_back_the_family_has_it_again_and_no_second_copy_is_kept(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    visit = call(fb, "plan", VISIT | BOTH, run_id="fil-1")["id"]
    fb[0].conn.execute('UPDATE reminder SET recipients = \'["owner", "member"]\'')
    kept = call(fb, "remember", MINE)
    assert shared in kept["say"]
    call(fb, "plan", {"id": visit, "text": "Dentist, bring the card"})
    turn(fb, OWNER, "run-2", "Put it back", 11)
    back = call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert back["status"] == "restored"
    assert "the family's memory has it again" in back["say"]
    assert "room 12" in heard(fb, "member")
    assert rows(fb[0].conn, "SELECT status FROM fact WHERE space_id = 'personal:owner'") == [("hidden",)]
    text = {"id": visit, "text": VISIT["text"]}
    assert call(fb, "plan", text, run_id="run-2")["status"] == "changed"


def test_and_it_can_be_kept_again_after_that(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, OWNER, "run-2", "Put it back", 11)
    call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    turn(fb, OWNER, "run-3", "no, the room only for me after all", 12)
    assert call(fb, "remember", MINE, run_id="run-3")["status"] == "remembered"
    assert "room 12" not in heard(fb, "member")
    assert "room 12" in heard(fb, "owner")


def test_what_they_keep_that_says_more_stays_theirs(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE | {"statement": "The dentist is in room 12, and I dread it"})
    turn(fb, OWNER, "run-2", "Put it back", 11)
    call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert "dread" in heard(fb, "owner")
    assert "dread" not in heard(fb, "member")


@pytest.mark.parametrize("undo", [False, True])
def test_only_who_keeps_it_may_bring_it_back(fb, undo):  # noqa: F811
    """The other one's conversation may still hold its id."""
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "bring back what was hidden", 20)
    with pytest.raises(ToolRefused, match="no such fact"):
        call(fb, "forget", {"item": shared, "undo": undo}, run_id="run-m")
    assert "room 12" not in heard(fb, "member")


def test_with_another_value_there_it_stays_theirs(fb):  # noqa: F811
    [shared] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-m", "the dentist is in room 14 now", 20)
    new = {"statement": "The dentist is in room 14", "quote": "room 14", "value": "14"}
    said = {key: one for key, one in FACT.items() if key not in ("record", "page")}
    call(fb, "remember", said | new, run_id="run-m")
    turn(fb, OWNER, "run-2", "Put it back", 11)
    with pytest.raises(ToolRefused, match="so it is not put back: recall"):
        call(fb, "forget", {"item": shared, "undo": True}, run_id="run-2")
    assert "room 12" in heard(fb, "owner")


# ---- the notes ------------------------------------------------------------------------------------------------------
def looked_through(fb, tmp_path):  # noqa: F811
    tools = fb[0]
    tools.conn.execute("DELETE FROM member_mask")
    tools.conn.executemany(
        "INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", [("owner", 1), ("member", 2)]
    )
    tools.forgetting = tools.knowledge.forgetting = Forgetting(tools.conn, tmp_path, ["owner", "member"])
    return lambda: rows(tools.conn, "SELECT agent, asker FROM note_forget WHERE state != 'undone' ORDER BY agent")


def test_only_the_others_notes_are_looked_through(fb, tmp_path):  # noqa: F811
    [shared] = letter(fb, FACT)
    concerned = looked_through(fb, tmp_path)
    call(fb, "remember", MINE)
    assert concerned() == [("m2", "owner")]
    assert call(fb, "forget", {"item": shared})["status"] == "hidden"  # the model's habit: it is done already
    assert concerned() == [("m2", "owner")]
    turn(fb, OWNER, "run-2", "forget the room altogether", 11)
    call(fb, "forget", {"item": shared}, run_id="run-2")
    assert concerned() == [("m1", "owner"), ("m2", "owner")]


@pytest.mark.parametrize("sender", ["owner", "member"])
def test_another_letter_that_says_it_too(fb, sender):  # noqa: F811
    letter(fb, FACT)
    store(fb[0].conn, "ev-2", sender, "second.pdf")
    read_as(fb[0].conn, "ev-2", "We remind you: the dentist is in room 12.")
    turn(fb, OWNER, "run-0", "what is in the other letter?", 31)
    other = {"record": "ev-2", "page": 1, "statement": ROOM["statement"], "quote": "the dentist is in room 12"}
    assert call(fb, "remember", other, run_id="run-0")["status"] == "remembered"
    say = call(fb, "remember", MINE)["say"]
    assert ("Member gave the family this" in say) is (sender == "member")
    assert ("room 12" in heard(fb, "member")) is (sender == "member")


def test_the_others_own_letter_a_reading_found_it_in_too(fb):  # noqa: F811
    """Known already, the fact kept its first record alone: only the reading tells that theirs says it as well."""
    [shared] = letter(fb, FACT)
    conn = fb[0].conn
    store(conn, "ev-2", "member", "second.pdf")
    read_as(conn, "ev-2", "We remind you: the dentist is in room 12.")
    filing_run(conn, "ev-2", run_id="fil-2")
    reading = conn.execute("SELECT id FROM extraction WHERE evidence_id = 'ev-2'").fetchone()[0]
    conn.execute(
        "INSERT INTO extraction_fact(extraction_id, fact_key, created) VALUES (?, ?, 0)", (reading, shared[5:])
    )
    assert "Member gave the family this" in call(fb, "remember", MINE)["say"]
    assert "room 12" in heard(fb, "member")

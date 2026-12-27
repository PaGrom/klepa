"""#1058: what a person forgot of a paper, or keeps from the others, does not come back when the model takes it from the
paper again in a person's turn, in other words or in another language."""

from helpers import MEMBER, OWNER
from klepa_core.host.letter import HELD
from test_filing_turn import fb  # noqa: F401  (a fixture)
from test_kept_out_of_sight import FACT, MINE, familys, heard, letter
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box  # noqa: F401  (a fixture)
from test_private_leaves_the_thing import ONLY_ME

ITS_ROOM = "your appointment with the dentist is on 20.01.2027 in room 12"


SALA = FACT | {"statement": "El dentista es en la sala 12", "about": "la visita", "what": "sala", "quote": ITS_ROOM}


def test_forgotten_it_is_not_remembered_in_other_words(fb):  # noqa: F811
    """The model takes facts from a paper in anybody's turn. The answer says how they get it back if they ask for it."""
    [room] = letter(fb, FACT)
    call(fb, "forget", {"item": room})
    turn(fb, OWNER, "run-2", "what does the letter say?", 30)
    answer = call(fb, "remember", SALA, run_id="run-2")
    assert (answer["status"], answer["fact"]) == ("forgotten", room)
    assert f"was to forget this ({FACT['statement']})" in answer["say"]
    assert "undo" in answer["say"]
    assert familys(fb) == []


def test_kept_by_another_it_is_no_news_for_who_reads_the_letter(fb):  # noqa: F811
    letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-2", "what does the letter say?", 30)
    answer = call(fb, "remember", SALA, run_id="run-2")
    assert answer == {"status": "withheld", "say": HELD}  # #1108: neither what nor whose
    assert "12" not in heard(fb, "member", "sala")


def test_a_person_may_still_keep_the_rest_of_the_sentence(fb):  # noqa: F811
    [room] = letter(fb, FACT | {"quote": ITS_ROOM})
    call(fb, "forget", {"item": room})
    turn(fb, OWNER, "run-2", "remember when it is", 30)
    day = {"record": "ev-doc", "page": 1, "statement": "The dentist is in January", "quote": ITS_ROOM}
    assert call(fb, "remember", day, run_id="run-2")["status"] == "remembered"


def test_nor_is_the_same_number_of_another_thing_taken_for_it(fb):  # noqa: F811
    """Twelve photos are not room 12."""
    [room] = letter(fb, FACT)
    call(fb, "forget", {"item": room})
    turn(fb, OWNER, "run-2", "how many photos?", 30)
    photos = {"record": "ev-doc", "page": 1, "statement": "12 photos are needed", "quote": "12 photos",
              "about": "dentist", "field": "number", "what": "photos", "value": "12"}  # fmt: skip
    assert call(fb, "remember", photos, run_id="run-2")["status"] == "remembered"


def test_kept_in_other_words_it_is_still_shared_by_their_word(fb):  # noqa: F811
    """The review: the family's fact was hidden for theirs, so "for everyone" was answered with "forgotten"."""
    letter(fb, FACT)
    call(fb, "remember", MINE | {"statement": "The check-up is in room 12", "about": "check-up"})
    turn(fb, OWNER, "run-2", "Remember for everyone: the check-up is in room 12", 30)
    again = FACT | {"statement": "The check-up is in room 12", "about": "check-up", "for_everyone": True}
    answer = call(fb, "remember", again, run_id="run-2")
    assert (answer["status"], answer["space"]) == ("remembered", "shared")
    assert "room 12" in heard(fb, "member", "check-up")


def test_another_fact_kept_private_brings_no_forgotten_one_back(fb):  # noqa: F811
    letter(fb)
    old = call(fb, "remember", MINE)["fact"]
    call(fb, "forget", {"item": old})
    turn(fb, OWNER, "run-2", ONLY_ME, 30)
    xray = MINE | {"statement": "The x-ray is in room 12", "about": "x-ray"}
    answer = call(fb, "remember", xray, run_id="run-2")
    assert answer["status"] == "remembered"
    assert answer["fact"] != old
    assert FACT["statement"] not in heard(fb, "owner")


def given_something(stand):
    """They were shown something of their own before in this session: reason for caution (#1034)."""
    stand[0].knowledge.disclose(
        person="owner", run_id="run-0", tool="get", kind="record", item="x", space="personal:owner"
    )


def test_a_forgotten_fact_stays_so_with_caution_too_and_their_own_words_are_the_familys(fb):  # noqa: F811
    """#1034 and #1058 side by side: the paper's fact is not taken from it again, but what they say themselves is no
    fact of the paper."""
    [room] = letter(fb, FACT)
    call(fb, "forget", {"item": room})
    given_something(fb)
    words = "The dentist is in room 12"
    turn(fb, OWNER, "run-2", words, 30)
    again = call(fb, "remember", SALA, run_id="run-2")
    assert (again["status"], again["fact"]) == ("forgotten", room)
    assert "alone" not in again["say"]  # nothing was kept
    told = call(fb, "remember", {"statement": words, "quote": words}, run_id="run-2")
    assert (told["status"], told["space"]) == ("remembered", "shared")
    kinds = {row[0] for row in fb[0].conn.execute("SELECT kind FROM event_log")}
    assert "memory_present" not in kinds


def test_what_they_forgot_and_keep_to_themselves_again_counts_as_asked_for(fb):  # noqa: F811
    letter(fb)
    old = call(fb, "remember", MINE)["fact"]
    call(fb, "forget", {"item": old})
    given_something(fb)
    turn(fb, OWNER, "run-2", ONLY_ME, 30)
    answer = call(fb, "remember", MINE, run_id="run-2")
    assert (answer["status"], answer["fact"]) == ("remembered", old)
    assert FACT["statement"] in [one.statement for one in fb[0].knowledge.secrets("owner")]

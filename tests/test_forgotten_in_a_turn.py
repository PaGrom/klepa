"""#1058: what a person forgot of a paper, or keeps from the others, does not come back when the model takes it from the
paper again in a person's turn, in other words or in another language."""

import pytest

from helpers import MEMBER, OWNER
from test_filing_turn import fb  # noqa: F401  (a fixture)
from test_kept_out_of_sight import FACT, MINE, familys, heard, letter
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box  # noqa: F401  (a fixture)
from test_private_leaves_the_thing import ONLY_ME

ITS_ROOM = "your appointment with the dentist is on 20.01.2027 in room 12"


@pytest.mark.parametrize("who", ["owner", "member"])
def test_nor_by_a_persons_turn_with_the_same_number_at_the_same_place(fb, who):  # noqa: F811
    """The model takes facts from a paper in anybody's turn; who kept it is no news for the other one."""
    [room] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, OWNER if who == "owner" else MEMBER, "run-2", "what does the letter say?", 30)
    later = {"statement": "El dentista es en la sala 12", "about": "la visita", "what": "sala", "quote": ITS_ROOM}
    answer = call(fb, "remember", FACT | later, run_id="run-2")
    if who == "owner":
        assert answer["fact"] == room
        assert f"was to forget this ({FACT['statement']})" in answer["say"]
        assert "undo" in answer["say"]
    else:
        assert answer == {"status": "forgotten", "space": "shared"}
    assert "12" not in heard(fb, "member", "sala")
    assert len(familys(fb)) == 0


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

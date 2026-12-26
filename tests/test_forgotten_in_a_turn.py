"""#1058: what a person forgot of a paper, or keeps from the others, does not come back when the model takes it from the
paper again in a person's turn, in other words or in another language."""

import pytest

from helpers import MEMBER, OWNER
from test_filing_turn import fb  # noqa: F401  (a fixture)
from test_kept_out_of_sight import FACT, MINE, familys, heard, letter
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box  # noqa: F401  (a fixture)

ITS_ROOM = "your appointment with the dentist is on 20.01.2027 in room 12"


@pytest.mark.parametrize("who", ["owner", "member"])
def test_nor_by_a_persons_turn_with_the_same_number_at_the_same_place(fb, who):  # noqa: F811
    """The model takes facts from a paper in anybody's turn; who kept it is no news for the other one."""
    [room] = letter(fb, FACT)
    call(fb, "remember", MINE)
    turn(fb, OWNER if who == "owner" else MEMBER, "run-2", "what does the letter say?", 30)
    later = {"statement": "El dentista es en la sala 12", "about": "la visita", "what": "sala", "quote": ITS_ROOM}
    answer = call(fb, "remember", FACT | later, run_id="run-2")
    assert answer.get("fact") != room or who == "owner"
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

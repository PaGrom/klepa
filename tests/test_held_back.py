"""#1039: what may tell a kept thing is held back from the others while the person is asked, a day at most."""

import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core import held
from test_filing_turn import fb  # noqa: F401  (fb is a fixture)
from test_kept_out_of_sight import CARD, FACT, LETTER, MINE, familys, heard, letter, of, run_again
from test_memory_tools import call, mem, read_as, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import NOW, box, rows  # noqa: F401  (a fixture)
from test_reader import extraction_run
from test_tools import store

PHOTOS = of("ev-doc", "12 photos are needed", "12 photos", "dentist", "number", "photos", "12")
OTHER_WORDS = of("ev-doc", "Zimmer 12", "in room 12", "dentist", "number", None, "12")


def later(fb, seconds):  # noqa: F811
    fb[0].clock = fb[0].knowledge.clock = lambda: NOW + seconds
    fb[0].conn.execute("UPDATE host_run SET expires_at = ?", (NOW + seconds + 600,))


def test_the_others_are_not_told_it_and_who_was_asked_is(fb):  # noqa: F811
    [photos] = letter(fb, PHOTOS)
    assert "12 photos" in heard(fb, "member")
    answer = call(fb, "remember", MINE)
    assert "Core holds that back from the others" in answer["say"]
    assert photos in answer["say"]
    assert "known to all" not in answer["say"]  # it is not, for now
    assert held.WAS not in answer
    assert "12 photos" not in heard(fb, "member")
    assert "12 photos" in heard(fb, "owner")
    assert familys(fb) == ["12 photos are needed"]  # nothing is hidden: there is nothing to put back


def test_the_search_does_not_tell_it_either(fb):  # noqa: F811
    letter(fb, PHOTOS)
    turn(fb, MEMBER, "find-1", "photos?", 71)
    assert "12 photos are needed" in json.dumps(call(fb, "search", {"query": "photos"}, run_id="find-1"))
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "find-2", "photos?", 72)
    assert "12 photos are needed" not in json.dumps(call(fb, "search", {"query": "photos"}, run_id="find-2"))


def test_the_room_in_another_language_does_not_reach_the_other_one_meanwhile(fb):  # noqa: F811
    """The exam of 26 December: Felix was told the room while Nora was asked."""
    letter(fb, FACT)
    say = call(fb, "remember", OTHER_WORDS | {"private": True})["say"]
    assert "ask whether" in say
    assert "room 12" not in heard(fb, "member")


def test_it_ends_after_a_day(fb):  # noqa: F811
    letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    for seconds, told in ((held.SECONDS - 60, False), (held.SECONDS, True)):
        fb[0].knowledge.clock = lambda seconds=seconds: NOW + seconds
        assert ("12 photos" in heard(fb, "member")) is told


def test_no_that_is_something_else(fb):  # noqa: F811
    [photos] = letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    turn(fb, OWNER, "run-2", "No, keep it", 30)
    later(fb, 60)
    answer = call(fb, "forget", {"item": photos, "undo": True}, run_id="run-2")
    assert (answer["status"], held.WAS in answer) == ("restored", False)
    assert "the others have it again" in answer["say"]
    assert "12 photos" in heard(fb, "member")


def test_what_the_same_answer_frees_stays_free(fb):  # noqa: F811
    """The model sees at once that the photos are no room; it keeps the room in other words then."""
    [photos] = letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    call(fb, "forget", {"item": photos, "undo": True})
    assert "12 photos" in heard(fb, "member")
    say = call(fb, "remember", MINE | {"statement": "The dentist sits in room 12"})["say"]
    assert "Core holds" not in say
    call(fb, "remember", MINE)  # the same call once more
    assert "12 photos" in heard(fb, "member")


def test_yes_forgets_it_and_put_back_it_is_everybodys(fb):  # noqa: F811
    [photos] = letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    turn(fb, OWNER, "run-2", "Yes, forget it", 30)
    later(fb, 60)
    call(fb, "forget", {"item": photos}, run_id="run-2")
    assert familys(fb) == []
    turn(fb, OWNER, "run-3", "bring it back", 31)
    later(fb, 120)
    call(fb, "forget", {"item": photos, "undo": True}, run_id="run-3")
    assert familys(fb) == ["12 photos are needed"]
    assert "12 photos" in heard(fb, "member")


def test_nobody_else_can_end_it(fb):  # noqa: F811
    [photos] = letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    turn(fb, MEMBER, "run-2", "bring it back", 30)
    later(fb, 60)
    answer = call(fb, "forget", {"item": photos, "undo": True}, run_id="run-2")
    assert "the others" not in json.dumps(answer)
    assert "12 photos" not in heard(fb, "member")


@pytest.mark.parametrize("who", [OWNER, MEMBER])
def test_said_for_the_family_again_it_is_not_held(fb, who):  # noqa: F811
    letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    turn(fb, who, "run-2", "remember for us all: 12 photos are needed", 30)
    later(fb, 60)
    assert call(fb, "remember", PHOTOS, run_id="run-2")["space"] == "shared"
    assert "12 photos" in heard(fb, "member")


def test_a_reading_ends_no_hold(fb):  # noqa: F811
    letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    extraction_run(fb[0].conn, "ev-doc", "shared", text_hash="h2")
    later(fb, 60)
    call(fb, "remember", PHOTOS, run_id="ext-1")
    assert "12 photos" not in heard(fb, "member")


def test_what_the_other_one_gave_is_not_held(fb):  # noqa: F811
    letter(fb, PHOTOS, sender="member")
    assert "Core holds" not in call(fb, "remember", MINE)["say"]
    assert "12 photos" in heard(fb, "member")


def test_nor_what_they_said_themselves(fb):  # noqa: F811
    letter(fb, PHOTOS)
    turn(fb, MEMBER, "run-m", "12 photos are needed", 40)
    call(fb, "remember", {key: one for key, one in PHOTOS.items() if key not in ("record", "page")}, run_id="run-m")
    assert "Core holds" not in call(fb, "remember", MINE)["say"]
    assert "12 photos" in heard(fb, "member")


def test_a_letter_holds_back_five_at_most(fb):  # noqa: F811
    things = [f"Thing {name} costs 12 euros" for name in "ABCDEFG"]
    facts = [of("ev-doc", one, None, one[:7], "number", "price", "12") for one in things]
    letter(fb, *facts, text=LETTER + " " + ". ".join(things) + ".")
    say = call(fb, "remember", MINE)["say"]
    assert sum(one in heard(fb, "member", "thing") for one in things) == 2
    assert "Core holds that back" in say
    assert "known to all" in say  # the two others
    assert all(one in say for one in things)


def test_another_run_of_the_message_holds_it_still(fb):  # noqa: F811
    letter(fb, PHOTOS)
    first = call(fb, "remember", MINE)
    run_again(fb)
    assert call(fb, "remember", MINE, run_id="run-1b") == first
    assert "12 photos" not in heard(fb, "member")


def test_a_fact_that_stands_on_the_same_sentence_is_not_asked_about(fb):  # noqa: F811
    """#1061: the family keeps the insurance card, without the sentence that tells the room."""
    text = "Please go to room 12 and bring your insurance card."
    card = CARD | {"quote": text}
    letter(fb, FACT | {"quote": text}, card, text=text)
    say = call(fb, "remember", MINE | {"quote": text})["say"]
    assert CARD["statement"] not in say
    assert "ask whether" not in say
    told = heard(fb, "member", "card")
    assert CARD["statement"] in told
    assert "room 12" not in told


def test_a_day_said_in_part_is_asked_about(fb):  # noqa: F811
    text = "The dentist sees you on 20.01.2027"
    letter(fb, of("ev-doc", "The dentist is in January", text), text=text)
    day = of("ev-doc", "I am seen on 2027-01-20", text, "visit", "date", None, "2027-01-20")
    assert "The dentist is in January" in call(fb, "remember", day | {"private": True})["say"]


def test_the_same_call_once_more_holds_it_no_longer(fb):  # noqa: F811
    letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    later(fb, held.SECONDS - 60)
    call(fb, "remember", MINE)
    fb[0].clock, fb[0].knowledge.clock = lambda: NOW, lambda: NOW + held.SECONDS
    assert "12 photos" in heard(fb, "member")


def test_a_later_message_asks_and_holds_anew(fb):  # noqa: F811
    [photos] = letter(fb, PHOTOS)
    call(fb, "remember", MINE)
    call(fb, "forget", {"item": photos, "undo": True})
    turn(fb, OWNER, "run-2", "the room only for me", 30)
    later(fb, 60)
    assert "Core holds" in call(fb, "remember", MINE, run_id="run-2")["say"]
    assert "12 photos" not in heard(fb, "member")


def test_beside_one_that_goes_it_is_named_once(fb):  # noqa: F811
    letter(fb, FACT, PHOTOS)
    say = call(fb, "remember", MINE)["say"]
    assert "is out of the family's memory now" in say
    assert "Core holds that back" in say
    assert "still has" not in say
    assert familys(fb) == ["12 photos are needed"]
    assert "12 photos" not in heard(fb, "member")


def test_a_second_fact_of_the_message_holds_no_more_than_five_with_the_first(fb):  # noqa: F811
    things = [f"Thing {name} costs 12 euros" for name in "ABCDEFG"]
    facts = [of("ev-doc", one, None, one[:7], "number", "price", "12") for one in things]
    letter(fb, *facts, text=LETTER + " " + ". ".join(things) + ".")
    first = call(fb, "remember", MINE)["say"]
    again = call(fb, "remember", MINE | {"statement": "The dentist sits in room 12"})["say"]
    assert first.partition("Core holds")[0].count("Thing") == again.partition("Core holds")[0].count("Thing") == 7
    assert again.partition("known to all")[0].count("Thing") == 2  # the other five are not known to all
    assert sum(one in heard(fb, "member", "thing") for one in things) == 2


def test_nor_what_they_said_of_another_thing(fb):  # noqa: F811
    studio = {"statement": "12 photos are ready", "quote": "12 photos are ready", "about": "photo studio",
              "field": "number", "what": "photos", "value": "12"}  # fmt: skip
    letter(fb, studio | {"record": "ev-doc", "page": 1}, text=LETTER + " 12 photos are ready.")
    turn(fb, MEMBER, "run-m", "12 photos are ready", 40)
    call(fb, "remember", studio, run_id="run-m")
    assert "Core holds" not in call(fb, "remember", MINE)["say"]
    assert "12 photos are ready" in heard(fb, "member", "photo")


@pytest.mark.parametrize("read", [False, True])
def test_nor_what_another_letter_of_theirs_says(fb, read):  # noqa: F811
    """`read`: it was known from the owner's letter, and a reading of the member's found it too."""
    twelve = of("ev-2", "The dentist: 12", "dentist: 12", "dentist", "number", None, "12")
    letter(fb)
    for record, sender in (("ev-2", "owner" if read else "member"), ("ev-3", "member")):
        store(fb[0].conn, record, sender, f"{record}.pdf")
        read_as(fb[0].conn, record, "The dentist: 12")
    turn(fb, OWNER, "run-0", "what is in it?", 41)
    key = call(fb, "remember", twelve, run_id="run-0")["fact"]
    own = {name: one for name, one in MINE.items() if name != "what"} | {"about": "dentist", "statement": "Go to 12"}
    if read:
        extraction = extraction_run(fb[0].conn, "ev-3", "shared")
        fb[0].conn.execute("INSERT INTO extraction_fact(extraction_id, fact_key, created) VALUES (?, ?, 0)",
                           (extraction, key[5:]))  # fmt: skip
    say = call(fb, "remember", own)["say"]
    assert "The dentist: 12" in say
    assert "Core holds" not in say
    assert "The dentist: 12" in heard(fb, "member")


def test_what_may_be_said_in_another_script_or_with_its_quote_is_asked_about(fb):  # noqa: F811
    text = "Dr. Weber operates, bring the card. The code is 4471. The gate opens with 4471 too."
    veber = of("ev-doc", "The surgeon is called Veber", "Dr. Weber operates, bring the card")
    gate = of("ev-doc", "The gate has a code", "The gate opens with 4471 too")
    letter(fb, veber, gate, text=text)
    name = of("ev-doc", "Weber operates on me", "Dr. Weber operates", "operation", "name", None, "Weber")
    code = of("ev-doc", "My code is 4471", "The code is 4471", "my code", "number", None, "4471")
    assert veber["statement"] in call(fb, "remember", name | {"private": True})["say"]
    assert gate["statement"] in call(fb, "remember", code | {"private": True})["say"]


def test_two_facts_of_one_message_hold_five_together(fb):  # noqa: F811
    things = [f"Thing {name} costs {price} euros" for price in (12, 14) for name in "ABCD"]
    facts = [of("ev-doc", one, None, one[:7] + one[-8:-6], "number", "price", one[-8:-6]) for one in things]
    letter(fb, *facts, text=LETTER + " Then room 14. " + ". ".join(things) + ".")
    call(fb, "remember", MINE)
    call(fb, "remember", MINE | {"statement": "Then to room 14", "quote": "room 14", "value": "14", "about": "x-ray"})
    assert sum(one in heard(fb, "member", "thing") for one in things) == 3

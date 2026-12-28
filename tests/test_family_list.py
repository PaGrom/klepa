"""#1169: what is said for the family's list is the family's, what is not said so stays the person's own, and Core's
answer says who sees it."""

from __future__ import annotations

import contextlib

import pytest

from klepa_core.called import chooses_family, is_plain_list, says_family
from klepa_core.host.asked import MARK, marked
from klepa_core.host.matter_tools import ALONE, FAMILY
from klepa_core.host.tools import ToolRefused
from klepa_core.locale import available_locales, load_locale
from test_memory_tools import MEMBER, OWNER, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (a fixture)

CHORE = {"text": "Clean the bathroom", "todo": True, "remind": []}
ALL = CHORE | {"for_everyone": True}
ASKED = "add cleaning the bathroom to our family list please"


def plan(box, words, params, run="run-1", message=10):  # noqa: F811
    turn(box, OWNER, run, words, message)
    return call(box, "plan", params, run)


def seen_by_the_other(box, message=900):  # noqa: F811
    turn(box, MEMBER, f"look-{message}", "what do we have?", message)
    shown = call(box, "matters", {}, f"look-{message}")
    return [item["text"] for thing in [*shown["matters"], {"items": shown["loose"]}] for item in thing["items"]]


def things(box):  # noqa: F811
    return [tuple(row) for row in box[0].conn.execute("SELECT title, space_id FROM matter ORDER BY id")]


def test_said_to_the_familys_list_it_is_on_a_list_that_both_see(box):  # noqa: F811
    done = plan(box, ASKED, ALL)
    assert (done["status"], done["seen_by"], done["matter"]) == ("planned", FAMILY, "m1")
    assert things(box) == [("Family list", "shared")]
    assert seen_by_the_other(box) == ["Clean the bathroom"]


def test_the_second_chore_goes_to_the_same_list(box):  # noqa: F811
    plan(box, ASKED, ALL)
    done = plan(box, "and the windows, for both of us", ALL | {"text": "Wash the windows"}, "run-2", 11)
    assert (done["matter"], len(things(box))) == ("m1", 1)


@pytest.mark.parametrize("title", ["Our family list", "To-do list", "Household chores", "To-do", "Shared list"])
def test_a_list_the_family_has_already_takes_it(box, title):  # noqa: F811
    turn(box, MEMBER, "other", "make a list", 1)
    call(box, "matter", {"title": "Trip to Rome"}, "other")
    call(box, "matter", {"title": title}, "other")
    assert plan(box, ASKED, ALL)["matter"] == "m2"
    assert len(things(box)) == 2


def test_a_list_of_something_else_or_of_the_persons_own_or_closed_does_not_take_it(box):  # noqa: F811
    turn(box, OWNER, "other", "make lists", 1)
    call(box, "matter", {"title": "Packing list for Rome"}, "other")
    call(box, "matter", {"title": "To-do list", "private": True}, "other")
    closed = call(box, "matter", {"title": "Our list"}, "other")["id"]
    call(box, "matter", {"id": closed, "close": True}, "other")
    assert plan(box, ASKED, ALL)["matter"] == "m4"


def test_a_list_the_call_names_is_the_one(box):  # noqa: F811
    turn(box, OWNER, "other", "make a list", 1)
    call(box, "matter", {"title": "Shopping"}, "other")
    done = plan(box, "milk on our shopping list", ALL | {"text": "Milk", "matter": "m1"})
    assert (done["matter"], done["seen_by"], len(things(box))) == ("m1", FAMILY, 1)


def test_without_a_word_of_the_family_it_stays_the_persons_and_the_answer_says_so(box):  # noqa: F811
    done = plan(box, "add cleaning the bathroom", CHORE)
    assert (done["seen_by"], done["matter"], things(box)) == (ALONE, None, [])
    assert "for_everyone" not in done["say"]
    assert seen_by_the_other(box) == []


def test_a_guess_of_the_model_shares_nothing(box):  # noqa: F811
    done = plan(box, "I must see the doctor about my knee", ALL | {"text": "See the doctor"})
    assert (done["seen_by"], things(box)) == (ALONE, [])
    assert "does not say plainly" in done["say"]
    assert seen_by_the_other(box) == []


def test_private_wins_over_for_everyone(box):  # noqa: F811
    done = plan(box, "a surprise for Nora, not on our list", ALL | {"text": "Buy a ring", "private": True})
    assert (done["seen_by"], things(box), seen_by_the_other(box)) == (ALONE, [], [])


def test_a_forwarded_word_shares_nothing(box):  # noqa: F811
    turn(box, OWNER, "run-1", "put it on our family list", 10, forwarded=True)
    with contextlib.suppress(ToolRefused):
        call(box, "plan", ALL, forwarded=True)
    assert (things(box), seen_by_the_other(box)) == ([], [])


def test_they_spoke_of_the_family_and_the_call_did_not_say_so(box):  # noqa: F811
    done = plan(box, ASKED, CHORE)
    assert done["seen_by"] == ALONE
    assert "with its id and for_everyone" in done["say"]
    moved = call(box, "plan", {"id": done["id"], "for_everyone": True})
    assert (moved["status"], moved["seen_by"], moved["matter"]) == ("changed", FAMILY, "m1")
    assert seen_by_the_other(box) == ["Clean the bathroom"]


def test_one_that_is_there_for_them_alone_is_said_to_be_so_and_can_become_the_familys(box):  # noqa: F811
    there = plan(box, "add cleaning the bathroom", CHORE)["id"]
    again = plan(box, ASKED, ALL, "run-2", 11)
    assert (again["status"], again["id"], again["seen_by"]) == ("already there", there, ALONE)
    assert "with its id, for_everyone" in again["say"]
    assert things(box) == []  # no empty list stays
    assert call(box, "plan", {"id": there, "for_everyone": True}, "run-2")["seen_by"] == FAMILY


def test_one_of_a_family_thing_stays_where_it_is(box):  # noqa: F811
    turn(box, OWNER, "other", "a trip", 1)
    call(box, "matter", {"title": "Trip to Rome"}, "other")
    item = call(box, "plan", CHORE | {"text": "Buy tickets", "matter": "m1"}, "other")["id"]
    done = plan(box, "put the tickets on our list, on Friday", {"id": item, "date": "2027-01-22", "for_everyone": True})
    assert (done["matter"], len(things(box))) == ("m1", 1)


def test_a_refused_call_leaves_no_empty_list(box):  # noqa: F811
    turn(box, OWNER, "run-1", ASKED, 10)
    with pytest.raises(ToolRefused):
        call(box, "plan", {"text": "", "for_everyone": True})
    assert things(box) == []


def test_an_item_is_not_moved_to_the_family_without_their_word(box):  # noqa: F811
    item = plan(box, "add cleaning the bathroom", CHORE)["id"]
    turn(box, OWNER, "run-2", "thanks", 11)
    done = call(box, "plan", {"id": item, "for_everyone": True}, "run-2")
    assert (done["status"], done["seen_by"]) == ("not moved", ALONE)
    assert "does not say plainly" in done["say"]
    assert (things(box), seen_by_the_other(box)) == ([], [])


@pytest.mark.parametrize("before", ["what is on our family list?", "make a trip to Rome, for us", ASKED])
def test_the_word_of_a_message_before_shares_nothing(box, before):  # noqa: F811
    turn(box, OWNER, "run-1", before, 10)
    done = plan(box, "I must see the doctor about my knee", ALL | {"text": "See the doctor"}, "run-2", 11)
    assert (done["seen_by"], seen_by_the_other(box)) == (ALONE, [])


def test_a_word_about_another_thing_moves_no_private_one(box):  # noqa: F811
    turn(box, OWNER, "other", "gifts, only for me", 1)
    call(box, "matter", {"title": "Gift ideas", "private": True}, "other")
    ring = call(box, "plan", CHORE | {"text": "Buy a ring", "matter": "m1"}, "other")["id"]
    params = {"id": ring, "date": "2027-01-20", "for_everyone": True}
    done = plan(box, "put milk on our list, and the ring on 20 January", params)
    assert (done["status"], done["matter"], done["seen_by"]) == ("changed", "m1", ALONE)
    assert "It is private" in done["say"]
    turn(box, MEMBER, "list", "our list", 2)
    call(box, "matter", {"title": "Our list"}, "list")
    done = call(box, "plan", params | {"matter": "m2", "date": "2027-01-21"})  # nor to one the call names
    assert (done["matter"], done["seen_by"]) == ("m1", ALONE)
    assert seen_by_the_other(box) == []


def test_nor_does_a_word_beside_one_told_right_now(box):  # noqa: F811
    turn(box, OWNER, "other", "gifts, only for me", 1)
    call(box, "matter", {"title": "Gift ideas", "private": True}, "other")
    ring = call(box, "plan", CHORE | {"text": "Buy a ring", "matter": "m1"}, "other")["id"]
    call(box, "matter", {"title": "Our list"}, "other")
    now = {"id": ring, "matter": "m2", "remind": [{"time": "now"}], "for_everyone": True}
    done = plan(box, "put milk on our list, and remind me of the ring now", now)
    assert (done["matter"], done["seen_by"]) == ("m1", ALONE)


def press(box, monkeypatch, label, params):  # noqa: F811
    monkeypatch.setattr(box[0].messages, "chosen", lambda *_: label)
    monkeypatch.setattr(box[0].messages, "text", lambda *_, **__: None)
    turn(box, OWNER, "press", label, 50)
    return call(box, "plan", params, "press")


def test_the_button_moves_the_private_one(box, monkeypatch):  # noqa: F811
    ring = plan(box, "a ring, only for me", CHORE | {"text": "Buy a ring", "private": True})["id"]
    done = press(box, monkeypatch, "Both of us", {"id": ring, "for_everyone": True})
    assert (done["status"], done["seen_by"]) == ("changed", FAMILY)


def test_a_button_that_answers_another_question_is_no_order_to_share(box, monkeypatch):  # noqa: F811
    done = press(box, monkeypatch, "Both", CHORE | {"text": "Take the pills"})
    assert done["seen_by"] == ALONE
    assert "for_everyone" not in done["say"]


def cake_of_the_other(box, **more):  # noqa: F811
    turn(box, MEMBER, "other", "remind us both of the cake", 1)
    cake = {"text": "Fetch the cake", "date": "2027-01-20", "time": "10:00", "remind": [{"for": "both"}]}
    return call(box, "plan", cake | more, "other")["id"]


def test_a_word_moves_no_private_thing_that_another_member_made(box):  # noqa: F811
    params = {"id": cake_of_the_other(box, private=True), "date": "2027-01-21", "for_everyone": True}
    done = plan(box, "put the cake on our family list, on the 21st", params)
    assert (done["status"], done["matter"], things(box)) == ("changed", None, [])
    assert "Somebody else made it" in done["say"]  # though both see it


def test_one_of_the_other_member_that_all_see_goes_to_the_list(box):  # noqa: F811
    done = plan(box, "put the cake on our family list", {"id": cake_of_the_other(box), "for_everyone": True})
    assert (done["status"], done["seen_by"]) == ("changed", FAMILY)


def test_there_already_and_no_flag_is_no_order_to_share(box):  # noqa: F811
    plan(box, "add cleaning the bathroom", CHORE)
    again = plan(box, ASKED, CHORE, "run-2", 11)
    assert again["status"] == "already there"
    assert "they want it for the family" not in again["say"]


@pytest.mark.parametrize("label", ["For both of us", "Both of us", "Both", "The whole family"])
def test_a_button_may_say_it_in_few_words(label):
    assert chooses_family(label)


@pytest.mark.parametrize("label", ["Only me", "Not both", "Tomorrow"])
def test_another_button_does_not(label):
    assert not chooses_family(label)


def test_one_the_family_sees_already_is_left_there(box):  # noqa: F811
    item = plan(box, ASKED, ALL)["id"]
    turn(box, OWNER, "run-2", "thanks", 11)
    done = call(box, "plan", {"id": item, "for_everyone": True}, "run-2")
    assert (done["status"], done["seen_by"]) == ("not moved", FAMILY)


def test_the_persons_own_list_named_by_the_call_stays_theirs(box):  # noqa: F811
    turn(box, OWNER, "other", "a list for me", 1)
    call(box, "matter", {"title": "My things", "private": True}, "other")
    done = plan(box, ASKED, ALL | {"matter": "m1"})
    assert (done["matter"], done["seen_by"]) == ("m1", ALONE)
    assert "It is private" in done["say"]
    assert "does not say plainly" not in done["say"]


def test_one_told_right_now_goes_to_no_list_and_nothing_is_asked(box):  # noqa: F811
    now = {"text": "Call the plumber", "remind": [{"time": "now"}], "for_everyone": True}
    done = plan(box, "remind me now to call the plumber, and put it on our family list", now)
    assert things(box) == []
    assert "offer_answers" not in done["say"]


def test_a_new_list_names_what_else_of_the_familys_it_could_have_been(box):  # noqa: F811
    turn(box, OWNER, "other", "make lists", 1)
    call(box, "matter", {"title": "Shopping"}, "other")
    call(box, "matter", {"title": "My secret", "private": True}, "other")
    done = plan(box, "milk on our shopping list", ALL | {"text": "Milk"})
    assert done["list"] == "Family list"
    assert done["family_things"] == [{"id": "m1", "title": "Shopping"}]
    moved = call(box, "plan", {"id": done["id"], "matter": "m1"})
    assert (moved["matter"], moved["seen_by"]) == ("m1", FAMILY)
    assert "family_things" not in plan(box, ASKED, ALL, "run-2", 11)


def test_a_reminder_of_both_names_the_other(box):  # noqa: F811
    call_him = {"text": "Call the plumber", "date": "2027-01-20", "time": "10:00", "remind": [{"for": "both"}]}
    done = plan(box, "remind us both to call the plumber on 20 January at 10:00", call_him)
    assert done["seen_by"] != ALONE
    assert "for_everyone" not in done["say"]


def test_words_written_ahead_wait_when_they_spoke_of_the_family(box):  # noqa: F811
    asked = {"text": "Call mum", "date": "2027-01-16", "time": "10:00", "remind": [{}]}
    assert MARK in marked("plan", asked, plan(box, "remind me tomorrow at 10:00 to call mum", asked))
    other = asked | {"text": "Call the plumber"}
    said = "the plumber, on our family list, remind me tomorrow at 10:00"
    assert MARK not in marked("plan", other, plan(box, said, other, "run-2", 11))


SAYS = [
    "for both",
    "the shared to-do list",
    "our shopping list",
    "a list for the family",
    "on our to-do",
    "do not forget our list",
]
SAYS_NOT = [
    "",
    "add it to my list",
    "our trip. Then the list",
    "dinner with the family on Friday, remind me",
    "Can you listen to our song",
    "put me on the waiting list of our clinic",
    "don't put it on our family list, it is just for me",
    "not for both of us",
    "keep it off our list",
    "you shouldn't put it on our list",
    "What should our son do about his knee",
]


@pytest.mark.parametrize("said", SAYS)
def test_the_family_stands_in_what_was_said(said):
    assert says_family(said)


@pytest.mark.parametrize("said", SAYS_NOT)
def test_the_family_does_not_stand_in_what_was_said(said):
    assert not says_family(said)


@pytest.mark.parametrize("title", ["Listen", "Home listings", "Shopping list", "Trip", "Our house", "Our waiting list"])
def test_a_title_of_something_else_is_no_plain_list(title):
    assert not is_plain_list(title)


@pytest.mark.parametrize("code", available_locales())
def test_the_list_core_makes_is_found_again_in_every_language(code):
    title = load_locale(code).text("family_list")
    assert is_plain_list(title)
    assert says_family(title)

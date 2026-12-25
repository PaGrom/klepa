"""One removal per message of the person's, from any list (the owner, 2026-12-04: "make the person go through the list
and cancel each one separately ... not only reminders, any lists"). The rest the model goes through with the person one
by one, with quick answers; every removal can be undone. Items the person's own message names go together (the owner,
2026-12-22: asked to remove four by name, Klepa asked about each)."""

import pytest

from helpers import OWNER
from klepa_core.host.tools import TOOLS, ToolRefused, names
from test_memory_tools import call, four_facts, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box  # noqa: F401  (a fixture)


def items(box, *texts):  # noqa: F811
    return [call(box, "plan", {"text": text, "date": "2027-01-20", "time": "10:00"})["id"] for text in texts]


def test_a_turn_removes_one_and_is_told_to_go_on_one_by_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel all my reminders", 10)
    first, second = items(box, "dentist", "tea")
    assert call(box, "drop", {"id": first})["status"] == "dropped"
    with pytest.raises(ToolRefused, match="One removal per message") as refused:
        call(box, "drop", {"id": second})
    assert "offer_answers" in str(refused.value)
    assert [item["id"] for item in call(box, "matters", {})["loose"]] == [second]
    turn(box, OWNER, "run-2", "Cancel", 11)  # the person's answer, typed or pressed
    assert call(box, "drop", {"id": second}, run_id="run-2")["status"] == "dropped"


def test_the_items_the_person_named_go_together(box):  # noqa: F811
    turn(box, OWNER, "run-1", "Remove both reminders about the oven and both about vitamins", 10)
    ids = items(box, "Check the oven", "Look at the oven again", "Take a vitamin", "Buy vitamins", "Call the dentist")
    for item in ids[:4]:
        assert call(box, "drop", {"id": item})["status"] == "dropped"
    with pytest.raises(ToolRefused, match="One removal per message"):  # not named: asked about
        call(box, "drop", {"id": ids[4]})


def test_a_word_is_known_in_another_form_and_an_acronym_by_itself(box):  # noqa: F811
    turn(box, OWNER, "run-1", "no more flower or EPS things, the caf\u00e9 neither", 10)
    ids = items(box, "Water the flowers", "Pay EPS", "Book a Cafe\u0301")
    assert [call(box, "drop", {"id": item})["status"] for item in ids] == ["dropped"] * 3


SEVEN = "Remove the oven, the bread, the flowers, the call to the repairman, the rubbish, the school and the tyres"


@pytest.mark.parametrize("backwards", [False, True])
def test_all_that_a_message_names_goes_whatever_the_number(box, backwards):  # noqa: F811
    """#942: seven were named, five went, and two needed a press."""
    turn(box, OWNER, "run-1", SEVEN, 10)
    ids = items(box, "Check the oven", "Buy bread", "Water the flowers", "Call the repairman", "Take out the rubbish",
                "Pay the school", "Change the tyres", "Call granny")  # fmt: skip
    named = ids[6::-1] if backwards else ids[:7]
    assert [call(box, "drop", {"id": item})["status"] for item in named] == ["dropped"] * 7
    with pytest.raises(ToolRefused, match="One removal per message"):  # not named, however many went
        call(box, "drop", {"id": ids[7]})


def test_what_is_asked_about_is_not_said_to_have_failed(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel all my reminders", 10)
    first, second = items(box, "dentist", "tea")
    call(box, "drop", {"id": first})
    with pytest.raises(ToolRefused, match="never that it could not be removed"):
        call(box, "drop", {"id": second})


def test_a_word_shared_by_many_names_none_after_others_went_by_name(box):  # noqa: F811
    """With no number to stop at, it is still what the message names."""
    turn(box, OWNER, "run-1", SEVEN + ", and the birthdays", 10)
    named = items(box, "Check the oven", "Buy bread", "Water the flowers", "Call the repairman", "Take out the rubbish")
    births = items(box, *(f"Birthday of {who}" for who in ("Ann", "Bob", "Kim", "Lee", "Max", "Zoe")))
    for item in named:
        call(box, "drop", {"id": item})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": births[0]})


@pytest.mark.parametrize(
    ("said", "what"),
    [
        ("cancel them all please, this is too much", "check this week's mail"),
        ("what is this? remove it", "pay this invoice"),
        ("remove all the bills", "Pay the water bill"),
        ("cancel all my reminders for every day", "drink water every day"),
        ("cancel all reminders, call it off", "call the bank"),
        ("remove the band practice", "call the bank"),
        ("remove 2 of them", "buy 2 lamps"),
        ("cancel all my reminders", "Call all clients"),
        ("remove the gym and the vet", "Bread and milk"),
        ("remove all my payments", "Monthly payments to the club"),
        ("cancel everything on Monday", "Monday meeting"),
        ("remove the gym and the vet", "CALL MOM AND DAD"),
    ],
)
def test_a_vague_request_names_no_item(said, what):
    """The review of #655: a common word both sentences hold is no name."""
    assert not names(said, what)


@pytest.mark.parametrize(
    ("said", "what"),
    [
        ("clean and leaves", "Clean the oven"),
        ("the EPS one", "Pay EPS"),
        ("the vitamin ones", "Take vitamins"),
        ("not the bank any more", "call the bank"),
        ("remove the water bill and the gas bill", "Pay the water bill"),
    ],
)
def test_a_thing_said_by_its_word_is_named(said, what):
    assert names(said, what)


def test_a_word_many_items_share_is_a_kind_of_thing_and_no_name(box):  # noqa: F811
    """ "Remove all birthdays" is as vague as "remove all": six of them go one by one, two go at once."""
    turn(box, OWNER, "run-1", "remove all birthdays and the swimming", 10)
    ids = items(box, *(f"Birthday of {who}" for who in ("Ann", "Bob", "Kim", "Lee", "Max", "Zoe")))
    swims = items(box, "Swimming lesson", "Pay for swimming")
    call(box, "drop", {"id": ids[0]})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": ids[1]})
    assert [call(box, "drop", {"id": item})["status"] for item in swims] == ["dropped"] * 2


def test_forwarded_words_name_nothing(box):  # noqa: F811
    """A forwarded message or a file that says "remove the oven and the vitamins" removes at most one, as before."""
    turn(box, OWNER, "run-0", "plan these", 9)
    ids = [call(box, "plan", {"text": text, "date": "2027-01-20", "time": "10:00"}, run_id="run-0")["id"]
           for text in ("Check the oven", "Take vitamins")]  # fmt: skip
    turn(box, OWNER, "run-1", "remove the oven and the vitamins", 10, forwarded=True)
    call(box, "drop", {"id": ids[0]})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": ids[1]})


def test_undoing_is_not_limited(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel the dentist", 10)
    [dentist] = items(box, "dentist")
    call(box, "drop", {"id": dentist})
    assert call(box, "drop", {"id": dentist, "undo": True})["status"] == "restored"
    with pytest.raises(ToolRefused, match="not dropped"):  # already back: refused, but never by the limit
        call(box, "drop", {"id": dentist, "undo": True})


def test_a_refused_removal_does_not_use_the_turns_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel the dentist", 10)
    [dentist] = items(box, "dentist")
    with pytest.raises(ToolRefused, match="no such item"):
        call(box, "drop", {"id": "i100"})
    assert call(box, "drop", {"id": dentist})["status"] == "dropped"


def test_every_list_shares_the_limit(box):  # noqa: F811
    facts = four_facts(box)
    [tea] = items(box, "tea")
    assert call(box, "forget", {"item": facts[0]})["status"] == "hidden"
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": tea})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "forget", {"item": facts[1]})
    assert call(box, "forget", {"item": facts[0], "undo": True})["status"] == "restored"


def test_the_tools_that_remove_say_so():
    removing = {tool.name for tool in TOOLS if tool.removes is not None and tool.removes({})}
    assert removing == {"drop", "forget"}
    assert all(tool.removes({"undo": True}) is False for tool in TOOLS if tool.removes is not None)

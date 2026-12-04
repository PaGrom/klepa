"""One removal per message of the person's, from any list (the owner, 2026-12-04: "make the person go through the list
and cancel each one separately ... not only reminders, any lists"). The rest the model goes through with the person one
by one, with quick answers; every removal can be undone."""

import pytest

from helpers import OWNER
from klepa_core.host.tools import TOOLS, ToolRefused
from test_memory_tools import call, four_facts, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_reminder_tools import box  # noqa: F401  (a fixture)


def reminders(box, *texts):  # noqa: F811
    return [call(box, "remind", {"text": text, "date": "2027-01-20", "time": "10:00"})["id"] for text in texts]


def test_a_turn_removes_one_and_is_told_to_go_on_one_by_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel all my reminders", 10)
    first, second = reminders(box, "dentist", "tea")
    assert call(box, "cancel_reminder", {"id": first})["status"] == "cancelled"
    with pytest.raises(ToolRefused, match="One removal per message") as refused:
        call(box, "cancel_reminder", {"id": second})
    assert "offer_answers" in str(refused.value)
    assert [item["id"] for item in call(box, "reminders", {})["reminders"]] == [second]
    turn(box, OWNER, "run-2", "Cancel", 11)  # the person's answer, typed or pressed
    assert call(box, "cancel_reminder", {"id": second}, run_id="run-2")["status"] == "cancelled"


def test_undoing_is_not_limited(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel the dentist", 10)
    [dentist] = reminders(box, "dentist")
    call(box, "cancel_reminder", {"id": dentist})
    assert call(box, "cancel_reminder", {"id": dentist, "undo": True})["status"] == "restored"
    assert call(box, "cancel_reminder", {"id": dentist, "undo": True}) is not None  # already back: still not limited


def test_a_refused_removal_does_not_use_the_turns_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel the dentist", 10)
    [dentist] = reminders(box, "dentist")
    with pytest.raises(ToolRefused, match="no such reminder"):
        call(box, "cancel_reminder", {"id": dentist + 100})
    assert call(box, "cancel_reminder", {"id": dentist})["status"] == "cancelled"


def test_every_list_shares_the_limit(box):  # noqa: F811
    facts = four_facts(box)
    [tea] = reminders(box, "tea")
    assert call(box, "forget", {"item": facts[0]})["status"] == "hidden"
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "cancel_reminder", {"id": tea})
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "forget", {"item": facts[1]})
    assert call(box, "forget", {"item": facts[0], "undo": True})["status"] == "restored"


def test_the_tools_that_remove_say_so():
    removing = {tool.name for tool in TOOLS if tool.removes is not None and tool.removes({})}
    assert removing == {"cancel_reminder", "forget"}
    assert all(tool.removes({"undo": True}) is False for tool in TOOLS if tool.removes is not None)

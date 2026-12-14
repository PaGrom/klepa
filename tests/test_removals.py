"""One removal per message of the person's, from any list (the owner, 2026-12-04: "make the person go through the list
and cancel each one separately ... not only reminders, any lists"). The rest the model goes through with the person one
by one, with quick answers; every removal can be undone."""

import pytest

from helpers import OWNER
from klepa_core.host.tools import TOOLS, ToolRefused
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

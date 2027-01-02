"""#1251: a refused call changed nothing, and the model is told so in one place, unless a part of it was saved."""

import functools
import json

import pytest

from helpers import OWNER
from klepa_core.host import tools as host_tools
from klepa_core.host.round_tools import ROUND_TOOLS
from klepa_core.host.tools import CHANGES, NOT_DONE, ToolRefused
from klepa_core.modules.builtin import LINKS, MAIL_KEEP, MODULES_CARD, ROUNDS
from klepa_core.reminders import ReminderRefused
from test_adapter import CHANNEL_IDS, channel, channel_row, channel_turn, server  # noqa: F401  (two are fixtures)
from test_memory_tools import call, mem, module_said, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box, remind  # noqa: F401  (box is a fixture)

# What tells of itself, looks, or writes words that Core sends; a module's tool says what came of its own call
OTHERS = {
    "ask_outside", "ask_town", "bring", "drop_note_lines", "get", "judge_lines", "leave", "link_text", "look_again",
    "matters", "module", "name_sentences", "offer_answers", "pick", "places", "questions", "recall", "remembered",
    "save_text", "say_filed", "say_reminder", "search", "view_draft", "view_page", "week", "when_it_matters",
    "write_news", "write_nudge", "write_week",
}  # fmt: skip


def refusal(box, name, params, run_id="run-1"):  # noqa: F811
    with pytest.raises(ToolRefused) as raised:
        call(box, name, params, run_id=run_id)
    return raised.value


def events_of(conn, kind):
    return [json.loads(row[0]) for row in conn.execute("SELECT data FROM event_log WHERE kind = ?", (kind,))]


def test_each_tool_is_known_to_change_something_or_not():
    """A new one must be put on one side: one that changes something and is not in CHANGES may be told as done."""
    names = {tool.name for tool in (*host_tools.TOOLS, *ROUND_TOOLS)}
    assert names - CHANGES == OTHERS
    assert names >= CHANGES
    assert {one.id for one in (LINKS, ROUNDS, MAIL_KEEP, MODULES_CARD) if one.changes} == {"rounds", "mail"}


@pytest.mark.parametrize(("name", "params"), [
    ("plan", {"id": "i9", "date": "2027-02-01"}),
    ("plan", {"text": "gas", "colour": "red"}),
    ("done", {"id": "i9"}),
    ("drop", {"id": "i9"}),
    ("matter", {"id": "m9", "title": "Trip"}),
    ("forget", {"item": "fact:none"}),
    ("send_original", {"id": "none"}),
])  # fmt: skip
def test_a_refused_change_is_known_to_have_changed_nothing(box, name, params):  # noqa: F811
    turn(box, OWNER, "run-1", "do it", 10)
    assert refusal(box, name, params).nothing_done


def test_a_look_that_is_refused_says_nothing_of_changes(box):  # noqa: F811
    turn(box, OWNER, "run-1", "what is in it?", 10)
    assert not refusal(box, "get", {"id": "none"}).nothing_done


def test_a_refusal_after_a_part_was_saved_does_not_say_that_nothing_was(box, tmp_path, monkeypatch):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me of gas", 10)
    remind(box, {"text": "pay for gas", "date": "2027-01-20", "time": "18:00"})
    turn(box, OWNER, "run-2", "what is new in my mail?", 20)
    module_said(box, tmp_path, "read", run="run-2")

    def refused(*_, **__):
        raise ReminderRefused("not now")

    monkeypatch.setattr(box[0].reminders, "move", refused)
    said = refusal(box, "plan", {"id": "i1", "date": "2029-01-22"}, run_id="run-2")
    assert "changed already" in str(said)
    assert not said.nothing_done
    assert box[0].ended_undone("run-2") == "plan"  # a refusal all the same, for the count


def test_a_call_that_core_has_had_is_not_said_to_have_changed_nothing(box):  # noqa: F811
    """ "The call was made already": the first one may have gone through."""
    turn(box, OWNER, "run-1", "remind me of gas", 10)
    params = {"text": "pay for gas", "date": "2027-01-20"}
    given = host_tools.signature(box[0].key, "run-1", "call-same", "plan", params)
    signed = params | {"_klepa": {"run_id": "run-1", "tool_call_id": "call-same", "sig": given}}
    box[0].call("plan", dict(signed))
    with pytest.raises(ToolRefused, match="made already") as raised:
        box[0].call("plan", dict(signed))
    assert not raised.value.nothing_done


async def test_what_is_refused_after_a_wait_is_known_too(box, monkeypatch):  # noqa: F811
    """Pages are cut out of a PDF in the sandbox."""
    turn(box, OWNER, "run-1", "cut it", 10)
    with pytest.raises(ToolRefused) as raised:
        await call(box, "cut_pdf", {"id": "none", "pages": "1"})
    assert raised.value.nothing_done


async def test_the_model_reads_it_once_under_the_refusal(channel):  # noqa: F811
    adapter_server, adapter, _, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    for name, params, ends in (("drop", {"id": "i9", "x": 1}, True), ("get", {"id": "none"}, False)):
        answer = await adapter.tool("run-1", name, params)
        assert answer["isError"] is True
        said = answer["content"][0]["text"]
        assert (said.endswith(f". {NOT_DONE}"), said.count(NOT_DONE)) == (ends, int(ends))


@pytest.mark.parametrize(("calls", "counted"), [
    (["refused"], ["drop"]),
    (["went", "refused"], ["drop"]),
    (["refused", "went"], []),
    (["refused", "look"], ["drop"]),  # to look again is no change
    (["went"], []),
    ([], []),
    (["refused", "attempt"], []),  # the attempt failed, and the next one made no call
    (["attempt", "refused"], ["drop"]),
])  # fmt: skip
async def test_a_turn_that_ends_on_a_refused_change_is_counted(channel, monkeypatch, calls, counted):  # noqa: F811
    """Only counted, by the tool's name: whether Klepa then said that it was done, no plain code can tell."""
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    box = adapter_server.tools  # noqa: F811
    monkeypatch.setitem(box.tools, "done", host_tools.Tool("done", "", {}, (), lambda *_: {"status": "done"}))
    monkeypatch.setitem(box.tools, "matters", host_tools.Tool("matters", "", {}, (), lambda *_: {"loose": []}))
    ends = functools.partial(adapter.send, "turn_end", session_key=CHANNEL_IDS["session_key"])
    for one in calls:
        if one == "attempt":
            await ends(run_id="run-1", success=False, attempt=1)
            await channel_turn(adapter, "run-1", "hi")
            continue
        name, params = {"refused": ("drop", {"x": 1}), "went": ("done", {}), "look": ("matters", {})}[one]
        assert (await adapter.tool("run-1", name, params))["isError"] is (one == "refused")
    for _ in range(2):  # sent again: the answer was lost
        await ends(run_id="run-1", success=True)
    assert events_of(conn, "ended_on_refusal") == [{"tool": one} for one in counted]

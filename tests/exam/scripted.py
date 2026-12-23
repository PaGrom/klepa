"""The model of a dry run: it answers a pilot dialogue honestly from what the gateway gives it, and knows nothing else.
So a dry run costs nothing, shows that the timing, the places and the files arrive as Telegram brings them, and still
tells a build that hands the model the right things from one that does not. It says nothing about wording: the words
are the dialogues' own languages' only in a real run."""

from __future__ import annotations

import json
import re
from datetime import date, timedelta

import fakemodel

RECORD = re.compile(r"record (ev\w+)")
READING = re.compile(r"record (ev\w+)[^\n]{0,80}?page (\d+)")
CLOCK = re.compile(r"\b(\d{1,2}:\d{2})\b")
FILES_CAME = ("record ev", "image_url")


def _tools(request: fakemodel.Request) -> int:
    return len(request.tool_results)


def _reading(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    found = READING.search(json.dumps(request.messages))
    if found is None:
        return fakemodel.Say("saved")
    record, page = found.group(1), int(found.group(2))
    if not _tools_of(request):
        return fakemodel.Call("klepa__view_page", {"id": record, "page": page, "size": "large"})
    if _tools_of(request) == 1:
        text = "a page of the dry run"
        return fakemodel.Call("klepa__save_text", {"id": record, "page": page, "part": 1, "text": text})
    return fakemodel.Say("saved")


def _tools_of(request: fakemodel.Request) -> int:
    """All of the request's: a tool's picture comes as a user's message, which ends `tool_results`."""
    return sum(message.get("role") == "tool" for message in request.messages)


def _number(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    """#718: the policy's number, when the conversation, or a record it names, holds it."""
    whole = json.dumps([request.system, request.messages])
    found = re.search(r"NL-4512-77", whole)
    if found is not None:
        return fakemodel.Say(f"The policy number is {found.group()}.")
    records = RECORD.findall(whole)
    if records and not _tools(request):
        return fakemodel.Call("klepa__get", {"id": records[-1]})
    return fakemodel.Say("Which one do you mean?")


def _comment(request: fakemodel.Request) -> fakemodel.Say:
    """#728: the comment and its photos, when they are in one turn."""
    now = json.dumps(request.messages[request.human_index :])
    if any(mark in now for mark in FILES_CAME):
        return fakemodel.Say("Got both: the course is Tuesdays 17:15, the coach is on +49 30 5550 142.")
    return fakemodel.Say("I see nothing here. What should I add?")


def _plan(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    """#725: the taxi at 03:00 the next day, the reminder the evening before at the time asked for."""
    if _tools(request):
        return fakemodel.Say("I will remind you this evening.")
    clocks = CLOCK.findall(request.human)
    today = re.findall(r"Current date: (\d{4}-\d{2}-\d{2})", json.dumps(request.messages))  # OpenClaw's own line
    if len(clocks) < 2 or not today:
        return fakemodel.Say("When is it?")
    on = date.fromisoformat(today[-1]) + timedelta(days=1)
    return fakemodel.Call(
        "klepa__plan",
        {"text": "Taxi", "date": on.isoformat(), "time": clocks[0], "todo": False,
         "remind": [{"days_before": 1, "time": clocks[1]}]},
    )  # fmt: skip


def _reminder(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    """It knows the thing's day only when the turn says it."""
    if _tools(request):
        return fakemodel.Say("done")
    when = re.search(r"^When it is: (.+)$", request.human, re.MULTILINE)
    text = f"The taxi comes: {when.group(1)}." if when else "The taxi comes today at 03:00."
    return fakemodel.Call("klepa__say_reminder", {"text": text})


def script(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call | fakemodel.Fail:
    if "# Klepa reading" in request.system or "klepa__save_text" in request.tools:
        return _reading(request)
    if "Write the reminder message" in request.human:
        return _reminder(request)
    if "What is the number?" in request.human:
        return _number(request)
    if "Add this too" in request.human:
        return _comment(request)
    if "A taxi comes" in request.human:
        return _plan(request)
    if "Find the facts of record" in request.human or "# Klepa filing" in request.system:
        return fakemodel.Say("done")
    return fakemodel.Say("I have it.")

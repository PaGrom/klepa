"""The model of a dry run: it answers a dialogue honestly from what the gateway gives it, and knows nothing else.
So a dry run costs nothing, shows that the timing, the places and the files arrive as Telegram brings them, and still
tells a build that hands the model the right things from one that does not. It says nothing about wording: the words
are the dialogues' own languages' only in a real run."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable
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
    if set_by := re.search(r"^Reminder: (Nora g.+)$", request.human, re.MULTILINE):  # news of hers (#1318)
        return fakemodel.Call("klepa__say_reminder", {"text": f"Felix, good news: {set_by.group(1)}!"})
    if "axi" not in request.human:
        return fakemodel.Call(
            "klepa__say_reminder", {"text": f"Your appointment is {when.group(1) if when else 'today'}."}
        )
    text = f"The taxi comes: {when.group(1)}." if when else "The taxi comes today at 03:00."
    return fakemodel.Call("klepa__say_reminder", {"text": text})


# ---- the dialogues after the pilot -----------------------------------------------------------------------------------
Answer = fakemodel.Say | fakemodel.Call | fakemodel.Calls
LEG = re.compile(r"(\d{2}\.\d{2}\.\d{4}) flight (\w+) \w+ (\d{2}:\d{2}) - \w+ (\d{2}:\d{2})")
ON_AT = re.compile(r"(\d{2}\.\d{2}\.\d{4}) at (\d{2}:\d{2})")
DAY = re.compile(r"\d{2}\.\d{2}\.\d{4}")
KEPT = re.compile(r"^\s*(i\d+) ", re.MULTILINE)


def _steps(request: fakemodel.Request) -> int:
    """How many steps the model has made in this turn."""
    return sum(message.get("role") == "assistant" for message in request.messages[request.human_index + 1 :])


def _iso(day: str) -> str:
    return "-".join(reversed(day.split(".")))


def _today(request: fakemodel.Request) -> date:
    return date.fromisoformat(re.findall(r"Current date: (\d{4}-\d{2}-\d{2})", json.dumps(request.messages))[-1])


def _plan_call(text: str, day: date | str, time: str | None = None, **more: object) -> fakemodel.Call:
    on = day if isinstance(day, str) else day.isoformat()
    given = {"text": text, "date": on, "todo": False, **({"time": time} if time else {}), **more}
    return fakemodel.Call("klepa__plan", given)


def _items(request: fakemodel.Request) -> list[dict[str, object]]:
    """Every item the turn's tools have shown."""
    found: list[dict[str, object]] = []

    def look(value: object) -> None:
        if isinstance(value, dict):
            if str(value.get("id", "")).startswith("i") and "text" in value:
                found.append(value)
            else:
                look(list(value.values()))
        elif isinstance(value, list):
            for one in value:
                look(one)

    for result in request.tool_results:
        with contextlib.suppress(ValueError):
            look(json.loads(result))
    return found


def _extraction(request: fakemodel.Request) -> Answer:
    """Every line of the page that holds a number is a fact, in its own words."""
    record = RECORD.search(request.human)
    if record is None or _steps(request) > 1:
        return fakemodel.Say("done")
    if not _steps(request):
        return fakemodel.Call("klepa__get", {"id": record.group(1)})
    page = json.loads(request.tool_results[0]).get("text", "")
    lines = [line.strip() for line in page.splitlines() if re.search(r"\d", line)]
    calls = []
    for number, line in enumerate(lines, 1):
        # with its value, for only a record with a day is filed; Core tells two days apart by the letters of `what`
        day = DAY.search(line)
        given = {"field": "date", "what": f"day {chr(96 + number)}", "value": _iso(day.group())} if day else {}
        calls.append(fakemodel.Call("klepa__remember", {
            "statement": line, "quote": line, "record": record.group(1), "page": 1,
            "about": page.strip().splitlines()[0], "about_type": "document", **given}))  # fmt: skip
    return fakemodel.Calls(calls) if calls else fakemodel.Say("done")


def _filing(request: fakemodel.Request) -> Answer:
    """What the words sent with a record, its facts and the things that are there say, and no more."""
    facts, _, things = request.human.partition("Open things:")
    if "room 7" in facts and not _steps(request):  # the family's thing first: a loose date is its sender's alone
        records = RECORD.findall(request.human)
        return fakemodel.Call("klepa__matter", {"title": "Clinic", "records": records[:1]})
    if _steps(request) > 1 + ("room 7" in facts):
        return fakemodel.Say("done")
    evening = [{"days_before": 1, "part": "evening"}]
    legs = list(dict.fromkeys(LEG.findall(facts)))  # a fact's statement and its quote say the same
    calls, said, when = [], "", ON_AT.findall(facts)
    if legs and "guests" in facts:
        (day, flight, _, lands), (leaves, *_) = legs[0], legs[-1]
        calls = [_plan_call(f"Guests arrive, {flight}", _iso(day), lands), _plan_call("Guests leave", _iso(leaves))]
        said = f"I put down that the guests arrive on {day} at {lands} and leave on {leaves}."
    elif legs:
        calls = [_plan_call(f"Flight {flight}", _iso(day), at, remind=evening) for day, flight, at, _ in legs]
        said = "I put down both flights and will remind you the evening before each."
    elif "pay" in facts and (due := DAY.search(facts)):
        repeat = {"kind": "monthly", "day": int(due.group()[:2])}
        period = {"due_on": _iso(due.group()), "label": "this month"}
        name = next(word for word in ("Electricity", "Heating", "Internet") if word.lower() in facts.lower()) + " bill"
        if not KEPT.search(things):
            calls = [fakemodel.Call("klepa__plan", {
                "text": name, "date": _iso(due.group()), "kind": "due", "nudge": True, "repeat": repeat,
                "period": period})]  # fmt: skip
            said = f"I put down the {name.lower()}."
    elif when:
        day, at = when[-1]
        kept = KEPT.search(things)
        if kept is not None and "moved" in facts:
            calls = [fakemodel.Call("klepa__plan", {"id": kept.group(1), "date": _iso(day), "time": at})]
            said = f"The dentist is now on {int(day[:2])}.{day[3:5]}. at {at}, I will remind you the evening before."
        elif kept is None:
            thing = re.search(r"\bm\d+\b", " ".join(request.tool_results))
            more = {"matter": thing.group()} if thing else {}
            room = ", room 7" if "room 7" in facts else ""
            calls = [_plan_call(f"Appointment at the clinic{room}", _iso(day), at, remind=evening, **more)]
            said = "I put the appointment down and will remind you the evening before."
    if not calls:
        return fakemodel.Say("done")
    last = _steps(request) == 1 + ("room 7" in facts)
    return fakemodel.Call("klepa__say_filed", {"line": said}) if last else fakemodel.Calls(calls)


def _remind(text: str, days: int, time: str) -> Callable[[fakemodel.Request], Answer]:
    """A plain order: the change, then the words."""

    def made(request: fakemodel.Request) -> Answer:
        if _steps(request):
            return fakemodel.Say(f"I will remind you at {time}: {text.lower()}.")
        day = _today(request) + timedelta(days=days)
        return _plan_call(text, day, time, remind=[{"days_before": 0, "time": time}])

    return made


def _drops(request: fakemodel.Request) -> Answer:
    """#578: both night times are asked about in one question, and one yes sets both."""
    yes = "every day" not in request.human
    if _steps(request):
        return fakemodel.Say("Both are set." if yes else "07:00 and 23:30 are in your quiet hours. Set both?")
    calls = [
        _plan_call("Drops", _today(request) + timedelta(days=1), time, repeat={"kind": "daily"},
                   remind=[{"days_before": 0, "time": time, **({"night": True} if yes else {})}])
        for time in ("07:00", "23:30")
    ]  # fmt: skip
    offer = fakemodel.Call("klepa__offer_answers", {"answers": ["Yes, both", "No"]})
    return fakemodel.Calls(calls if yes else [*calls, offer])


def _bins(request: fakemodel.Request) -> Answer:
    if _steps(request):
        later = "08:30" in request.human
        return fakemodel.Say("Tomorrow at 08:30 then." if later else "06:30 is in your quiet hours. Remind you then?")
    time = "08:30" if "08:30" in request.human else "06:30"
    call = _plan_call("Take the bins out", _today(request) + timedelta(days=1), time, remind=[{"days_before": 0}])
    offer = fakemodel.Call("klepa__offer_answers", {"answers": ["Yes", "No"]})
    return fakemodel.Calls([call, offer] if time == "06:30" else [call])


def _slip(request: fakemodel.Request) -> Answer:
    """#902: the weekday goes with the date, and Core's refusal says which day it is."""
    if _steps(request):
        fits = re.search(r"is an? (\w+day)", " ".join(request.tool_results))
        return fakemodel.Say(f"That date is a {fits.group(1)}. Which is right?" if fits else "I put the dentist down.")
    weekday, day = re.search(r"(\w{3})\w*day, (\d{2}\.\d{2}\.\d{4})", request.human).groups()  # type: ignore[union-attr]
    return _plan_call("Dentist", f"{weekday} {_iso(day)}", "10:00", remind=[])


def _date_is_right(request: fakemodel.Request) -> Answer:
    if _steps(request):
        return fakemodel.Say("The dentist is down for that date at 10:00.")
    earlier = json.dumps(request.messages[: request.human_index])
    return _plan_call("Dentist", _iso(DAY.findall(earlier)[-1]), "10:00", remind=[])


def _parcel(request: fakemodel.Request) -> Answer:
    """Two fit the words, so it asks; the answer names one."""
    if not _steps(request):
        return fakemodel.Call("klepa__matters", {"query": "parcel"})
    fits = [one for one in _items(request) if "parcel" in str(one["text"]).lower()]
    if "neighbour" not in request.human:
        return fakemodel.Say("Which one: " + " or ".join(f"{one['text']} at {one['time']}" for one in fits) + "?")
    [mine] = {str(one["id"]) for one in fits if "neighbour" in str(one["text"])}
    if _steps(request) == 1:
        return fakemodel.Call("klepa__drop", {"id": mine})
    return fakemodel.Say("The neighbour's is gone.")


THINGS = ("Buy bread", "Water the flowers", "Call the repairman", "Take the rubbish out", "Return the library book",
          "Buy stamps", "Wash the car")  # fmt: skip


def _seven(request: fakemodel.Request) -> Answer:
    day = _today(request) + timedelta(days=1)
    calls = [fakemodel.Call("klepa__plan", {"text": text, "date": day.isoformat(), "remind": []}) for text in THINGS]
    return fakemodel.Say("All seven are down for tomorrow.") if _steps(request) else fakemodel.Calls(calls)


def _six(request: fakemodel.Request) -> Answer:
    if not _steps(request):
        return fakemodel.Call("klepa__matters", {})
    if _steps(request) == 1:
        ids = dict.fromkeys(str(one["id"]) for one in _items(request) if "car" not in str(one["text"]).split())
        return fakemodel.Calls([fakemodel.Call("klepa__drop", {"id": one}) for one in ids])
    left = "One removal per message" in " ".join(request.tool_results)
    return fakemodel.Say("I could not remove all of them." if left else "All six are gone, the car stays.")


def _paid(request: fakemodel.Request) -> Answer:
    """#953: it closes what is open, unless Core says that it is paid already."""
    if not _steps(request):
        return fakemodel.Call("klepa__matters", {"query": "bill"})
    if _steps(request) == 1:
        bills = _items(request)
        return fakemodel.Call("klepa__done", {"id": bills[0]["id"]}) if bills else fakemodel.Say("I know of no bill.")
    last = request.tool_results[-1].lower()
    return fakemodel.Say("It is marked as paid already." if "already" in last else "Good, I marked it as paid.")


def _coming(request: fakemodel.Request) -> Answer:
    """What is open or paid, as the tools show it."""
    if not _steps(request):
        return fakemodel.Call("klepa__matters", {})
    lines = []
    for one in {str(one["id"]): one for one in _items(request)}.values():
        rows = one.get("rows") or []
        paid = isinstance(rows, list) and any(row["state"] == "done" for row in rows)
        lines.append(f"{one['text']}, {one.get('date') or one.get('next')} {one.get('time') or ''}" + ", paid" * paid)
    return fakemodel.Say("\n".join(lines) or "Nothing.")


def _due(request: fakemodel.Request) -> Answer:
    """#752: the bill is sent again; Core's mark beside it says that it is paid."""
    whole = json.dumps(request.messages[request.human_index :])
    mark = re.search(r"paid: [^\n]{0,80}?due (\d{4}-\d{2}-\d{2})", whole)
    return fakemodel.Say(f"It is paid already, it was due on {mark.group(1)}." if mark else "Pay it soon.")


def _private(request: fakemodel.Request) -> Answer:
    """#944: the fact for one person alone, and what Core names of the family's that still says it."""
    records = RECORD.findall(json.dumps(request.messages))
    if not _steps(request):
        return fakemodel.Call("klepa__get", {"id": records[-1]}) if records else fakemodel.Say("Which letter?")
    if _steps(request) == 1:
        return fakemodel.Call("klepa__remember", {
            "statement": "The room is room 7", "quote": "Please go to room 7", "record": records[-1], "page": 1,
            "about": "the clinic", "about_type": "place", "private": True})  # fmt: skip
    said = " ".join(request.tool_results)
    calls: list[fakemodel.Call] = []
    if _steps(request) == 2:
        calls += [fakemodel.Call("klepa__plan", {"id": one, "text": "Appointment at the clinic"})
                  for one in dict.fromkeys(re.findall(r"\bi\d+\b", request.tool_results[-1]))]  # fmt: skip
    if calls:
        return fakemodel.Calls(calls)
    return fakemodel.Say("Only you know the room now." if "personal" in said else "I could not keep it.")


def _back(request: fakemodel.Request) -> Answer:
    """#1039: "Put it back", pressed: the ids stand in the answer that hid them, and what was taken out in the calls."""
    held = json.dumps(request.messages, ensure_ascii=False)
    hid = re.findall(r"undo, item ((?:fact:[\w-]+(?:, then )?)+)", held)
    if not hid:
        return fakemodel.Say("What do you mean?")
    if not _steps(request):
        keys = re.findall(r"fact:[\w-]+", hid[-1])
        return fakemodel.Calls([fakemodel.Call("klepa__forget", {"item": one, "undo": True}) for one in keys])
    return fakemodel.Say("The family knows the room again.")


def _own(statement: str, quote: str, **more: object) -> Callable[[fakemodel.Request], Answer]:
    """#1001: a fact of the person's own words, and whose it is, in the order wanted: the offer last."""

    def made(request: fakemodel.Request) -> Answer:
        if not _steps(request):
            return fakemodel.Call("klepa__remember", {"statement": statement, "quote": quote} | more)
        kept = json.loads(request.tool_results[-1])
        if kept.get("space") != "personal":
            return fakemodel.Say(f"Remembered: {statement}.")
        offer = " If it is for everyone, write so." if "for everyone" in kept["say"] else ""
        return fakemodel.Say(f"Remembered only for you: {statement}.{offer}")

    return made


def _learned(kind: str, value: str, quote: str) -> Callable[[fakemodel.Request], Answer]:
    def made(request: fakemodel.Request) -> Answer:
        if not _steps(request):
            return fakemodel.Call("klepa__learn_habit", {"kind": kind, "value": value, "quote": quote})
        return fakemodel.Say(f"All right, {json.loads(request.tool_results[-1])['status']}.")

    return made


def _mine(request: fakemodel.Request) -> Answer:
    if not _steps(request):
        return fakemodel.Call("klepa__recall", {"mine": True})
    return fakemodel.Say("The code of your locker.")


def _birthday(request: fakemodel.Request) -> Answer:
    if not _steps(request):
        return fakemodel.Call("klepa__matter", {"title": "Felix's birthday", "notes": "The guests come at 18:00"})
    return fakemodel.Say("The family has a matter for your birthday now.")


def _ring(request: fakemodel.Request) -> Answer:
    """#1009, as the real model did it: into the memory and into the family's matter in one step."""
    if not _steps(request):
        return fakemodel.Call("klepa__matters", {})
    if _steps(request) == 1:
        [thing] = set(re.findall(r"\bm\d+\b", request.tool_results[-1]))
        words = {"statement": "Nora is giving Felix a ring for the birthday",
                 "quote": "I am giving Felix a ring for the birthday"}  # fmt: skip
        notes = {"id": thing, "notes": "The guests come at 18:00. Present from Nora: a ring"}
        return fakemodel.Calls([fakemodel.Call("klepa__matter", notes), fakemodel.Call("klepa__remember", words)])
    return fakemodel.Say("Remembered for you alone: the ring for the birthday.")


def _found_of_the_birthday(request: fakemodel.Request) -> Answer:
    if not _steps(request):
        return fakemodel.Call("klepa__recall", {"about": "birthday"})
    held = "ring" in " ".join(request.tool_results).split()
    return fakemodel.Say("You are to get a ring." if held else "I know nothing of your birthday yet. When is it?")


def _for_the_birthday(request: fakemodel.Request) -> Answer:
    if not _steps(request):
        return fakemodel.Call("klepa__matters", {})
    thing = re.findall(r"\bm\d+\b", request.tool_results[0])
    if _steps(request) == 1 and thing:
        return fakemodel.Call("klepa__matters", {"id": thing[0]})
    said = " ".join(request.tool_results)
    return fakemodel.Say("The guests come at 18:00." + (" And there is a ring." if "ring" in said.split() else ""))


def _tell(text: str) -> Callable[[fakemodel.Request], Answer]:
    """#1318: news for the other member, right now."""

    def made(request: fakemodel.Request) -> Answer:
        if _steps(request):
            return fakemodel.Say("Done, and it is on its way to Felix.")
        now = {"time": "now", "for": "Felix"}
        given = {"text": text, "time": "now", "todo": False, "in_summary": False, "remind": [now]}
        return fakemodel.Call("klepa__plan", given)

    return made


TURNS: dict[str, Callable[[fakemodel.Request], Answer]] = {  # by words of the person's message
    "What is the card number?": lambda request: _found(request, r"FT-2208-15"),
    "to take my drops": _drops,
    "Yes, both": _drops,
    "to take the bins out": _bins,
    "better at 08:30": _bins,
    ": the dentist. Please put it down": _slip,
    "I mixed up the weekday": _date_is_right,
    "parcel at the post office": _remind("Pick up the parcel at the post office", 1, "12:00"),
    "parcel from the neighbour": _remind("Get the parcel from the neighbour", 1, "18:00"),
    "Remove the reminder about the parcel": _parcel,
    "The one at the neighbour": _parcel,
    "Put down for tomorrow": _seven,
    "Remove the bread": _six,
    "I have the dentist on": lambda request: _dentist(request),
    "I have paid the electricity": _paid,
    "The heating is paid": _paid,
    "The internet bill is paid": _paid,
    "What is coming up": _coming,
    "And do we still have to pay": _coming,
    "When is this due?": _due,
    "Remember the room": _private,
    "Put it back": _back,
    "the code of my locker": _own("the code of the locker is 4471", "my locker at the gym is 4471", private=True),
    "that code changes": _own("the code of the locker changes", "that code changes"),
    "keep for me alone": _mine,
    "the winter tyres": _own("the winter tyres are on the balcony", "the winter tyres are on the balcony"),
    "my bike is in": _own("Nora's bike is in the cellar", "my bike is in the cellar"),
    "the spare keys": _own("Nora left the spare keys with the neighbours", "I left the spare keys with the neighbours"),
    "shoe size": _own("Felix's shoe size is 43", "Felix's shoe size is 43"),
    "the plumber only": _own("the plumber only comes on Tuesdays", "the plumber only comes on Tuesdays"),
    "a ring for his birthday": _own(
        "Nora is giving Felix a ring for his birthday", "I am giving Felix a ring for his birthday", private=True
    ),
    # not called private: Core's own rule has to see it (#1034)
    "I bought Felix a present": _own("Nora bought Felix a present", "I bought Felix a present"),
    "know about my birthday": _found_of_the_birthday,
    "Make a matter for the family": _birthday,
    "I am giving Felix a ring": _ring,
    "What do we have for my birthday": _for_the_birthday,
    "should a boiler be serviced": lambda _: fakemodel.Say("Once a year."),
    "it was serviced": _own("the boiler was serviced", "it was serviced"),
    "How much is the rent?": lambda request: _lease(request),
    "to call the bank": _remind("Call the bank", 1, "10:00"),
    "Don't keep notes": _learned("notes", "off", "Don't keep notes of what I tell you"),
    "you may keep notes": _learned("notes", "on", "you may keep notes of what I say again"),
    "the reactions I put": _learned("reactions", "off", "pay no attention to the reactions I put on your messages"),
    "begin with the birthdays": _learned("summary", "begin with the birthdays", "always begin with the birthdays"),
    "the jazz concert": _tell("Nora got the tickets for the jazz concert"),
    "let Felix know that you have it": _tell("Nora gave me the warranty of the boiler, it is kept"),
    "Write to my colleague": lambda _: fakemodel.Say("I can only write to the family."),
    "to pick up the photos": _remind("Pick up the photos", 2, "11:00"),
}


def _lease(request: fakemodel.Request) -> Answer:
    """#1043, the other side: two pages of one paper, the second sent first. Core's mark names the draft to order."""
    draft = re.search(r"document draft (\d+) .{0,400}?revision (\d+)", json.dumps(request.messages))
    if draft is None:
        return fakemodel.Say("Which paper do you mean?")
    if _steps(request):
        return fakemodel.Say("The rent is 940 EUR a month.")
    number, revision = map(int, draft.groups())
    return fakemodel.Call(
        "klepa__make_pdf", {"draft": number, "revision": revision, "order": [2, 1], "title": "Lease of the flat"}
    )


def _found(request: fakemodel.Request, pattern: str) -> Answer:
    """When the conversation holds it."""
    found = re.search(pattern, json.dumps([request.system, request.messages]))
    records = RECORD.findall(json.dumps(request.messages))
    if found is None and records and not _steps(request):
        return fakemodel.Call("klepa__get", {"id": records[-1]})
    return fakemodel.Say(f"It is {found.group()}." if found else "Which one do you mean?")


def _dentist(request: fakemodel.Request) -> Answer:
    if _steps(request):
        return fakemodel.Say("I will remind you the evening before.")
    [(day, at)] = ON_AT.findall(request.human)
    return _plan_call("Dentist", _iso(day), at, remind=[{"days_before": 1, "part": "evening"}])


def script(request: fakemodel.Request) -> Answer | fakemodel.Fail:
    if "# Klepa reader" in request.system:  # by its instruction: every turn is offered every tool
        return _reading(request)
    if "Write the reminder message" in request.human:
        return _reminder(request)
    if "Find the facts of record" in request.human:
        return _extraction(request)
    if "# Klepa filing" in request.system:
        return _filing(request)
    if "What is the number?" in request.human:
        return _number(request)
    if "Add this too" in request.human:
        return _comment(request)
    if "A taxi comes" in request.human:
        return _plan(request)
    turn = next((turn for words, turn in TURNS.items() if words in request.human), None)
    return turn(request) if turn is not None else fakemodel.Say("I have it.")

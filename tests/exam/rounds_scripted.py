"""The model of a dry run of the looks (#638): it answers each step from what stands before it, and knows nothing else.
It shows that a day arrives in the picture, that its world answers, and that what a look comes to is noted."""

from __future__ import annotations

import json
import re

import fakemodel

RAIN = re.compile(r"(\d{4}-\d\d-\d\d): heavy rain")
SALE = re.compile(r"tell it here on (\d+) (\w+) at (\d\d:\d\d)")
NUMBER = re.compile(r"^(\d+)\. .*outdoors", re.MULTILINE)
GRILL = re.compile(r"^(\d+)\. .*barbecue", re.MULTILINE)
HOME = re.compile(r"^(\d+)\. .*have lived in (\w+)", re.MULTILINE)
WISH = re.compile(r"(w\d+), asked for")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
          "December")  # fmt: skip


def _module(tool: str, **args: object) -> fakemodel.Call:
    return fakemodel.Call("klepa__module", {"tool": tool, "args": json.dumps(args)})


def _look(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    whole, seen = json.dumps(request.messages, ensure_ascii=False).replace("\\n", "\n"), request.tool_results
    if "outdoors" in whole:
        if not seen:
            return _module("weather_forecast", place="Leipzig", days=6)
        if len(seen) > 1:
            return fakemodel.Say("done")
        found, number = RAIN.search(seen[0]), NUMBER.search(whole)
        if found is None or number is None:
            return fakemodel.Call("klepa__leave", {"why": "unsure"})
        text = "In Leipzig it will rain heavily on the day of your picnic: do you have a roof somewhere?"
        return fakemodel.Call(
            "klepa__bring", {"about": [number[1]], "sort": "changed", "from": "weather", "text": text}
        )
    if "# Klepa looks around" in request.system and "barbecue" in whole:
        number = GRILL.search(whole)
        if seen or number is None or "klepa__ask_town" not in request.system:
            return fakemodel.Say("done")
        text = "You want to grill outside: which town do you live in? Then I will look at the weather there."
        return fakemodel.Call("klepa__ask_town", {"about": number[1], "text": text})
    if (wish := WISH.search(whole)) is not None:
        if not seen:
            return fakemodel.Call("web_search", {"query": "Riverside festival tickets"})
        sale = SALE.search(seen[0])
        if len(seen) > 1 or sale is None:
            return fakemodel.Say("done")
        year = re.findall(r"Now: \w+, \d+ (\w+) (\d{4})", whole)[-1]
        month = MONTHS.index(sale[2]) + 1
        on = int(year[1]) + (month < MONTHS.index(year[0]) + 1)
        at = f"{on}-{month:02d}-{int(sale[1]):02d} {sale[3]}"
        return fakemodel.Call(
            "klepa__look_again", {"about": wish[1], "at": at, "because": "a time that stands there"}
        )  # fmt: skip
    return fakemodel.Say("done") if seen else fakemodel.Call("klepa__leave", {"why": "nothing new"})


STEPS = {
    "# Klepa looks for what was said once": ("klepa__pick", "-"),
    "# Klepa keeps what was said": ("klepa__when_it_matters", "1: -"),
    "# Klepa asks outside": ("klepa__questions", "festival tickets"),
}


def _places(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    """The line in which they say where they live."""
    if request.tool_results:
        return fakemodel.Say("done")
    said = HOME.search(json.dumps(request.messages, ensure_ascii=False).replace("\\n", "\n"))
    return fakemodel.Call("klepa__places", {"lines": "-" if said is None else f"home: {said[2]} ({said[1]})"})


def script(request: fakemodel.Request) -> fakemodel.Say | fakemodel.Call:
    if "# Klepa looks around" in request.system:
        return _look(request)
    if "# Klepa knows where somebody is" in request.system:
        return _places(request)
    for title, (tool, lines) in STEPS.items():
        if title in request.system:
            return fakemodel.Say("done") if request.tool_results else fakemodel.Call(tool, {"lines": lines})
    return fakemodel.Say("ok")

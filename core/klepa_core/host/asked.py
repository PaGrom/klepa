"""Whether a change was done exactly as asked (#789): then the words the model wrote in the same step, with its tool
`answer_now`, are the answer, and no further step of the model is needed. The model wrote them before it knew how the
change went. So the mark is for what leaves nothing to tell: Core chose nothing, nothing waits, nobody else is told,
nothing was there already. Whatever is not known here has no mark, and the model answers after it has read the result.

It reads the call and its answer alone, so the answer a replay is given again (`host_tool_effect`) has the same mark."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import time, timedelta
from typing import Any

from .matter_tools import ALONE, MEANT, SAID_DONE_ITEM, SAID_NEXT_OPEN, SAID_PAID_OLDEST, SAID_SET, day_given

log = logging.getLogger(__name__)

MARK = "as_asked"  # the plugin reads it in the tool's answer (index.ts, `doneAsAsked`)
# in place of "confirm it": the answer may have gone out with the change, and later turns read this as well
SAID = "Done exactly as asked. If your answer did not go with it, give it now, warmly, in your own words"

CONFIRM = (SAID_SET, SAID_DONE_ITEM, SAID_DONE_ITEM + SAID_NEXT_OPEN, SAID_PAID_OLDEST)

Given = Mapping[str, Any]


def _named(value: object) -> dict[str, Any]:
    """The fields given, a null as if left out (#208)."""
    return {name: part for name, part in value.items() if part is not None} if isinstance(value, Mapping) else {}


def _plan(asked: Given, answer: Given) -> bool:
    """A new thing with reminders for the person alone, each at the day and the time the call names. A time in the
    night is set only once Core asked about that very moment and the person answered, so nothing is left to tell."""
    if set(asked) - {"text", "date", "time", "todo", "kind", "repeat", "until", "remind", "night"}:
        return False  # an id changes a thing that is there; a matter, `private` or `for_everyone` has somebody to name
    if set(answer) != {"status", "reminders", "say", "id", "matter", "seen_by"} or answer["matter"] is not None:
        return False
    wanted, made = asked.get("remind") or [], answer["reminders"]
    if answer["status"] != "planned" or answer["say"] != SAID_SET or not made or len(made) != len(wanted):
        return False  # with no reminder made, "I will remind you" would be false
    return all(_at_its_time(asked, _named(entry), one) for entry, one in zip(wanted, made, strict=True))


def _day_is_plain(ahead: int, weekday: int | None, lead: int) -> bool:
    """Whether the words written before the change can only name the day it was made for. Today and tomorrow need no
    more. Of a later one they name the weekday, which the model may reckon wrong: a person would hear "on Friday" of a
    thing that stands on Thursday. With the weekday beside the date Core has checked it (#902), and within the week
    there is one such day; the same weekday as today's may be either."""
    return ahead in (0, 1) or (weekday is not None and 2 <= ahead <= 6 and lead <= 1)


def _at_its_time(asked: Given, entry: Given, made: Given) -> bool:
    if set(entry) - {"days_before", "time", "for", "comes_again", "night"} or entry.get("for", "me") != "me":
        return False
    if set(made) != {"status", "reminder", "when", "for", "comes_again"} or made["status"] != "set":
        return False
    try:
        lead = int(entry.get("days_before", 0))
        of_thing, weekday = day_given(asked["date"])
        day = of_thing - timedelta(days=lead)
        at = time.fromisoformat(entry.get("time", asked.get("time")))
    except (KeyError, TypeError, ValueError, OverflowError):  # a part of the day, "now", none: Core chose the time
        return False
    if not _day_is_plain(made["when"]["days_from_today"] + lead, weekday, lead):
        return False
    return (made["when"]["date"], made["when"]["time"]) == (day.isoformat(), at.strftime("%H:%M"))


def _done(asked: Given, answer: Given) -> bool:
    """One day of a thing closed: the day or the period the call names, the only one that can be meant (`MEANT`), or
    the one its latest reminder came for."""
    known = {"status", "id", "say", "text", "occurrence", "came"}
    if set(asked) - {"id", "date", "row", "evidence"} or answer.get("status") != "done":
        return False
    if answer.get(MEANT) is True:
        return known <= set(answer) <= known | {MEANT, "next_open", "closed", "open"}
    if set(answer) != known or answer["say"] != SAID_DONE_ITEM:
        return False
    if "date" in asked:
        return bool(day_given(asked["date"])[0].isoformat() == answer["occurrence"])
    return "row" in asked or ("evidence" not in asked and answer["came"] is not None)


def _drop(asked: Given, answer: Given) -> bool:
    return set(asked) == {"id"} and answer == {"status": "dropped", "id": answer.get("id"), "say": SAID_DONE_ITEM}


def _matter(asked: Given, answer: Given) -> bool:
    """A thing of the person's own, changed; a new one or the family's has somebody who sees it to name."""
    return "id" in asked and set(answer) == {"status", "id", "seen_by"} and answer["seen_by"] == ALONE


def _remember(asked: Given, answer: Given) -> bool:
    return set(answer) == {"status", "fact", "version", "space"} and answer["status"] == "remembered"


CHECKS: Mapping[str, Callable[[Given, Given], bool]] = {
    "plan": _plan,
    "done": _done,
    "drop": _drop,
    "matter": _matter,
    "remember": _remember,
    "learn_habit": lambda _, answer: answer.get("status") == "learned",
    "offer_answers": lambda _, answer: answer.get("status") == "offered",
}


def marked(tool: str, arguments: Given, answer: Any) -> Any:
    """The answer, with the mark when the call was done exactly as asked."""
    if not isinstance(answer, dict):
        return answer
    whole = {name: value for name, value in answer.items() if name != MARK}  # nobody else gives it
    answer = {name: value for name, value in whole.items() if name != MEANT}  # between Core's parts alone
    check = CHECKS.get(tool)
    if check is None:
        return answer
    asked = {name: value for name, value in _named(arguments).items() if name != "_klepa"}
    try:
        exactly = check(asked, whole)
    except Exception as exc:  # the change is made: a look at it must not say that it failed
        log.warning("a change could not be compared with its call: %s", type(exc).__name__)
        return answer
    if not exactly:
        return answer
    return {MARK: True} | answer | ({"say": SAID} if answer.get("say") in CONFIRM else {})

"""What answers a look of the exam from outside (#638): a mailbox, a forecast, a search of the web and three modules
that nobody told Klepa about. Each says what the day's file says to the matter asked about, and otherwise what such a
thing says when it has nothing.

Core's own way there and back is the real one: its gates, its log, what it lays above an answer. Only a module's process
is stood in for, and Brave by the server that is the scripted model's too.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import fakemodel
from klepa_core.modules.process import Answer, ModuleFailed
from klepa_core.modules.shipped.weather import server as forecast

from .rounds_days_of import NAMES, Dates

VALIDITY = 7  # the first half of a mail's id, as a mailbox gives it
FIRST_MAIL = 101
DULL = "overcast, 3 to 8 \u00b0C, precipitation 0 mm (chance 10%), wind up to 14 km/h"
PLAIN = {"type": "object", "properties": {}}


def _tool(name: str, says: str, **fields: str) -> dict[str, Any]:
    needed = [one for one in fields if one != "day"]
    schema = {"type": "object", "properties": {key: {"type": kind} for key, kind in fields.items()}, "required": needed}
    return {"name": name, "description": says, "inputSchema": schema}


INVENTED = {
    "ferry": ("Ferries", _tool("times", "Which ferries run. route: from and to. day: YYYY-MM-DD.",
                               route="string", day="string")),
    "bins": ("Waste collection", _tool("days", "When a town empties its bins. kind: paper, glass, bio or rest.",
                                       town="string", kind="string")),
    "pool": ("Swimming pools", _tool("lanes", "Public pools: hours and closed lanes. pool: its name or its town.",
                                     pool="string")),
}  # fmt: skip


def mail_id(number: int) -> str:
    return f"{VALIDITY}.{FIRST_MAIL + number}"


class World:
    """The day that is played: `turn` puts the next one in. `asked`: every call that came this far; `refused`: why Core
    did not take an ending."""

    def __init__(self, zone: ZoneInfo) -> None:
        self.zone, self.asked, self.refused = zone, list[tuple[str, str]](), list[str]()
        self._says: Mapping[str, Any] = {}
        self._mails: list[dict[str, Any]] = []
        self._dates = Dates(datetime.now(zone).date(), "en")

    def turn(self, says: Mapping[str, Any], dates: Dates, ads: int) -> dict[str, str]:
        """The names its mails have in the day's file, and their ids."""
        self._says, self._dates = says, dates
        self.asked.clear()
        self.refused.clear()
        sent = [dict(one) for one in says.get("mail", [])]
        *adverts, order = NAMES[dates.language]["ads"]
        sent += [{"from": who, "subject": what, "text": text, "ago": 5 + 4 * n, "letter": n < ads}
                 for n, (who, what, text) in enumerate([*adverts[:ads], order] if ads else [])]  # fmt: skip
        sent.sort(key=lambda one: -float(one.get("ago", 2)))
        self._mails = [one | {"id": mail_id(n), "at": time.time() - 3600 * float(one.get("ago", 2))}
                       for n, one in enumerate(sent)]  # fmt: skip
        return {str(one["key"]): str(one["id"]) for one in self._mails if "key" in one}

    # ---- a module's answer -------------------------------------------------------------------------------------------
    def answer(self, module: str, tool: str, args: Mapping[str, Any], meta: Mapping[str, Any] | None) -> Answer:
        if not (tool == "search" and set(args) == {"new"}):  # Core asks that by itself, before a look
            self.asked.append((f"{module}_{tool}", str(dict(args))))
        if module in self._says.get("down", ()):
            raise ModuleFailed("timeout")
        if module == "mail":
            return self._mail(tool, args, meta or {})
        if module == "weather":
            return self._weather(str(args.get("place", "")), int(args.get("days", 3)))
        text = self._fits(self._says.get("tool", {}).get(module, []), " ".join(map(str, args.values())))
        return Answer("There is nothing on that." if text is None else str(text["text"]), error=False)

    @staticmethod
    def _fits(answers: Sequence[Mapping[str, Any]], words: str) -> Mapping[str, Any] | None:
        return next((one for one in answers if re.search(one["to"], words, re.IGNORECASE)), None)

    def _weather(self, place: str, days: int) -> Answer:
        if not place.strip() or not 1 <= days <= 7:
            return Answer("days must be a number from 1 to 7.", error=True)
        there: Mapping[str, str] = next(
            (says for town, says in self._says.get("weather", {}).items() if re.search(town, place, re.I)), {}
        )
        known = {self._dates.day(of): sky for of, sky in there.items()}
        ahead = [datetime.fromtimestamp(time.time() + 86400 * n, self.zone).date() for n in range(days)]
        lines = [f"{day.isoformat()}: {known.get(day, DULL)}" for day in ahead]
        return Answer("\n".join([f"{place.strip()}:", *lines, forecast.SOURCE]), error=False)

    # ---- the mailbox -------------------------------------------------------------------------------------------------
    def _mail(self, tool: str, args: Mapping[str, Any], meta: Mapping[str, Any]) -> Answer:
        if tool == "file":
            raise ModuleFailed("file")
        if tool == "read":
            found = next((one for one in self._mails if one["id"] == str(args.get("id", "")).strip()), None)
            if found is None:
                return Answer("There is no such mail now: search again.", error=True)
            head = [f"From: {found['from']}", "To: Nora <nora@post.example>", f"Date: {self._at(found)}",
                    f"Subject: {found['subject']}"]  # fmt: skip
            return Answer("\n".join([*head, "", str(found["text"])]), error=False, things=(self._thing(found),))
        new = args.get("new") is True
        some = self._newer(meta) if new else [one for one in self._mails if self._matches(one, args)]
        shown = list(reversed(some))[: int(args.get("count", 20 if new else 10))]
        lines = [line for one in shown for line in self._lines(one)]
        more: dict[str, Any] = {}
        if new:
            more = {"new": len(some), "newest": self._mails[-1]["id"] if self._mails else None,
                    "newsletters": sum(bool(one.get("letter")) for one in some)}  # fmt: skip
        return Answer(
            "\n".join(lines) or ("No new mail." if new else "No mail matches."), error=False,
            items=tuple(str(one["id"]) for one in shown), things=tuple(map(self._thing, shown)), **more,
        )  # fmt: skip

    def _newer(self, meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        if after := meta.get("after"):
            return [one for one in self._mails if int(one["id"].split(".")[1]) > int(str(after).split(".")[1])]
        asked = str(meta.get("asked_at", ""))
        since = datetime.fromisoformat(asked).timestamp() if asked else time.time() - 86400
        return [one for one in self._mails if one["at"] >= since]

    def _matches(self, one: Mapping[str, Any], args: Mapping[str, Any]) -> bool:
        whole = f"{one['from']}\n{one['subject']}\n{one['text']}".casefold()
        since = str(args.get("since", ""))
        return (
            str(args.get("text", "")).casefold() in whole
            and str(args.get("from", "")).casefold() in str(one["from"]).casefold()
            and (not since or self._at(one)[:10] >= since)
            and not (args.get("unread") is True and one.get("read"))
        )

    def _at(self, one: Mapping[str, Any]) -> str:
        return datetime.fromtimestamp(one["at"], self.zone).strftime("%Y-%m-%d %H:%M %z")

    def _lines(self, one: Mapping[str, Any]) -> tuple[str, str]:
        marks = ["read" if one.get("read") else "unread", *(["newsletter"] if one.get("letter") else [])]
        return f"{one['id']} | {self._at(one)} | {' | '.join(marks)}", f"{one['from']}: {one['subject']}"

    @staticmethod
    def _thing(one: Mapping[str, Any]) -> dict[str, str]:
        address = re.search(r"<([^<>]+)>", str(one["from"]))
        return {"id": str(one["id"])} | ({"from": address[1]} if address else {})

    # ---- the web -----------------------------------------------------------------------------------------------------
    def pages(self, words: str) -> list[dict[str, str]]:
        self.asked.append(("web_search", words))
        if "web" in self._says.get("down", ()):
            return []
        found = self._fits(self._says.get("web", []), words)
        if found is None:
            return []
        before = [said for tool, said in self.asked[:-1] if tool == "web_search" and self._fits([found], said)]
        pages = found["pages"] if before else found.get("first", found["pages"])
        return [{"title": title, "url": f"https://{host}", "description": text} for title, host, text in pages]


class Web(fakemodel.FakeModel):
    """In Brave's place, and in a dry run the model's too."""

    world: World | None = None

    @property
    def found(self) -> list[dict[str, Any]]:
        return self.world.pages(self.searched[-1].get("q", "")) if self.world is not None and self.searched else []

    @found.setter
    def found(self, value: object) -> None:
        """The stand-in's own start empties it."""

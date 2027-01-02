"""`klepa_news` (#1267): "what is new?" at any time. It reads the changelog that came with this Klepa and gives each
person what is for them. A member never hears of a thing that is off for them, nor that somebody else has it; the owner
hears that it is off, with the card that turns it on."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta, tzinfo
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__, changelog
from .changelog import OWNER, REACTIONS, WEB_SEARCH, Line
from .events import EventLog
from .host.tools import ToolRefused
from .links.desk import Said
from .locale import Locale
from .modules.hub import RESULT_CHARS
from .releases import newer
from .whatsnew import REPAIRS, named, names_in

if TYPE_CHECKING:
    from .modules.store import ModuleStore

DAYS = 366
LINES = 40  # as many, filled up with repairs; a month has over a hundred lines, two thirds of them repairs
NEW_LINES = 100  # but all that is new, up to these: else the repairs of a week push out the new things of a month
_CARDS = {"links": "links", "rounds": "rounds", WEB_SEARCH: "search"}  # what modules_card calls it; a module: all
# Said before the lines: after them alone the real model told of twenty things at once (played 2027-01-02).
PICK = (
    "Do not go through the list. Choose the two to four things that matter most to this person: a short point each, of "
    "one line below and no more, without headings or groups. Then ask in one sentence whether to tell more. When they "
    "ask for the rest, tell the next four or five in the same way, and ask again."
)
ALL = "Tell them each of these, shortly."
AGAIN = "Now two to four short points, or the next four or five when they asked for the rest, and the question."
FEW = 4
AROUND_CHARS = 1_200  # of an answer, for what stands above and below the lines
TELL = (
    "Answer as in a talk, in their language and your own words. Say only what stands here, promise nothing beyond it, "
    "and name no version, date or count unless they ask. Where it says that something is on for them, do not speak of "
    "turning it on. A name in quotes is what the chat shows."
)
UNREAD = "You cannot tell now what is new: the list could not be read. Say so."


def has(store: ModuleStore, person: str, need: str, *, searchers: Collection[str], reactions: bool) -> bool:
    """This person has what a line needs, and it is on. Of a name nobody knows: no."""
    if need == REACTIONS:
        return reactions
    if need == WEB_SEARCH:
        return person in searchers
    if need == "rounds":  # given is not on: they may not have answered yet, or declined
        sql = "SELECT 1 FROM round_pref WHERE person_id = ? AND on_since IS NOT NULL"
        return store.conn.execute(sql, (person,)).fetchone() is not None
    return person in store.people(need) or need in store.builtins_of(person)


def _listed(shown: list[tuple[Line, str]]) -> str:
    parts = []
    for (version, day), those in groupby(shown, key=lambda one: (one[0].version, one[0].day)):
        parts.append("\n".join([f"{version}, {day}", *(text for _, text in those)]))
    return "\n\n".join(parts)


def _left_out(found: list[Line], shown: list[Line]) -> str:
    left = [line for line in found if line not in shown]
    repairs = sum(line.kind in REPAIRS for line in left)
    counts = ((repairs, "repair"), (len(left) - repairs, "older thing"))
    said = " and ".join(f"{count} {name}{'s' if count > 1 else ''}" for count, name in counts if count)
    if not said:
        return ""
    how = [f"Not shown here: {said} of those days."]
    if repairs:
        how.append("A few days alone show more repairs.")
    if len(left) > repairs:  # the days always end today
        how.append("The older things cannot be had here: fewer days do not show them.")
    return " ".join(how)


class NewsDesk:
    def __init__(
        self,
        events: EventLog,
        owner: str,
        has: Callable[[str, str], bool],
        *,
        locale: Locale,
        zone: tzinfo,
        offer: Callable[[], str | None] = lambda: None,
        card: Callable[[], bool] = lambda: False,
        path: Path | None = None,
        version: str = __version__,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.events, self.owner, self.has = events, owner, has
        self.locale, self.zone = locale, zone
        self.offer = offer  # the newer version whose card waits for the owner's press
        self.card = card  # the owner can be sent a card that turns a thing on
        self.path, self.version, self.clock = path, version, clock

    async def ask(self, person_id: str, chat_id: int, row_id: int, attempt: str, args: dict[str, Any]) -> Said:
        days = int(args["days"])
        if not 1 <= days <= DAYS:
            raise ToolRefused(f"days: a number from 1 to {DAYS}.", reason="news days")
        try:
            lines = await asyncio.to_thread(changelog.read, self.path)
        except (OSError, ValueError) as exc:
            self.events.log("news_unread", {"error": type(exc).__name__})
            return Said(UNREAD)
        names: Mapping[str, tuple[str, bool]] = {}
        if self.locale.code != "en":
            try:
                names = await asyncio.to_thread(names_in, self.locale)
            except Exception as exc:  # the lines go all the same
                self.events.log("news_names_failed", {"error": type(exc).__name__})
        return Said(self._answer(person_id, days, self.theirs(person_id, lines), names))

    def theirs(self, person: str, lines: list[Line] | None = None) -> list[Line]:
        """What is for this person, of the versions up to this one: the newest first, a repair last in its version."""
        found = [
            line
            for line in (changelog.read(self.path) if lines is None else lines)
            if not newer(line.version, self.version) and line.is_for(lambda need: self._on(person, need))
        ]
        return [
            line
            for _, those in groupby(found, key=lambda line: line.version)
            for line in sorted(those, key=lambda line: line.kind in REPAIRS)
        ]

    def _on(self, person: str, need: str) -> bool:
        return person == self.owner if need == OWNER else self.has(person, need)

    def _answer(self, person: str, days: int, lines: list[Line], names: Mapping[str, tuple[str, bool]]) -> str:
        first = (datetime.fromtimestamp(self.clock(), self.zone).date() - timedelta(days=days)).isoformat()
        found = [line for line in lines if line.day >= first]
        if found:
            head = f"What is new for them in the last {days} days, by the version it came with:"
        elif lines:
            found = [line for line in lines if line.version == lines[0].version]
            head = f"Nothing new for them in the last {days} days. The newest before that:"
        else:
            head = "Nothing new for them."
        shown = [(line, f"- {named(line.text, names)}{self._stands(person, line)}") for line in self._shown(found)]
        while len(listed := _listed(shown)) > RESULT_CHARS - AROUND_CHARS:
            repairs = [one for one in shown if one[0].kind in REPAIRS]
            shown.remove((repairs or shown)[-1])
        parts = [head, listed] if shown else [head]
        if left := _left_out(found, [line for line, _ in shown]):
            parts.append(left)
        if person == self.owner and (waiting := self.offer()) is not None:
            parts.append(f"Version {waiting} is out and not installed yet: its card waits in their service chat.")
        if len(shown) > FEW:
            return "\n\n".join([f"{TELL} {PICK}", *parts, AGAIN])
        return "\n\n".join([f"{TELL} {ALL}" if shown else TELL, *parts])

    @staticmethod
    def _shown(found: list[Line]) -> list[Line]:
        """In their order: what is new, and the newest repairs while there is room."""
        new = [line for line in found if line.kind not in REPAIRS][:NEW_LINES]
        repairs = [line for line in found if line.kind in REPAIRS][: max(0, LINES - len(new))]
        return [line for line in found if line in new or line in repairs]

    def _stands(self, person: str, line: Line) -> str:
        """Whether they have what the line speaks of now: "off until you turn it on" was true on the day it came."""
        needs = [names - {OWNER} for names in line.needs if names != {OWNER}]
        if not needs:
            return ""
        off = [name for names in needs if not any(self._on(person, one) for one in names) for name in sorted(names)]
        if not off:
            return " (on for them)"
        if off[0] == REACTIONS or not self.card():
            return " (off for them)"
        return f" (off for them; modules_card {_CARDS.get(off[0], 'all')} sends the card for it)"

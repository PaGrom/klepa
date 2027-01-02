"""A look itself (#638): one run on the rounds' agent, with the picture of now as its text and this person's own box.

The box is put together at each look: what of Core's own reads, every module they linked that reads or asks, the web
search where they have it. Nothing in it changes anything, and the agent being shown a tool decides nothing: Core asks
here whether it is in this person's box.

It ends with one of three words of hers (`endings.py`). What it was shown is kept in memory for that (`shown.py`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import replace
from datetime import datetime
from datetime import time as time_of_day
from typing import TYPE_CHECKING, Any

from ..events import EventLog
from ..host.tools import Outside, ToolRefused
from ..host.websearch import WEB_SEARCH, WebSearches
from ..modules.released import RELEASED
from ..recurrence import in_quiet_hours
from . import BOX
from .again import Again, Unfit, moment_of
from .ask_town import INSTRUCTION as TOWN_QUESTION
from .ask_town import AskTown
from .box import Box, Turn
from .clean import Clean, canonical, texts, web_line
from .clock import LATE_SECONDS, NOT_STARTED
from .endings import ASK_TOWN, ENDINGS, SAY_DONE, Endings
from .instruction import look_instruction
from .mark import NOT_NOW, Marks
from .pick import UNSERVED_SECONDS, Picking
from .picture import Pictures
from .shown import OWN as FAMILYS
from .shown import PAPER, Shown, of_search
from .still import Still, of_module
from .store import REFUSED, without

if TYPE_CHECKING:
    from ..modules.hub import ModuleHub
    from .new import New
    from .send import Sending

OWN = ("matters", "recall", "remembered", "search", "get")
LOOK_TOOLS = frozenset({*BOX, "remembered", "ask_outside", *ENDINGS, ASK_TOWN})
NO_SEARCH = "The web cannot be searched in this look. Go on without it, and guess nothing."
NO_ENDING = "no ending"  # `round.why` of a run that said nothing
RETRY_SECONDS = 300.0  # what held it up is hardly over at once
ASK_SECONDS = 60.0  # what the clock has against it is asked again after this
NO_TOOL = "There is no such tool in this look. {these}"
KEPT = "That one is kept, so nothing is asked outside about it. Go on without asking."
NOT_SAID = "Nothing is asked outside about that one: its words are not the family's own. Go on without asking about it."
OF_PAPER = (
    "That one is from a paper, so nothing is asked outside about it. If one of the family's own plans belongs to it, "
    "ask about that plan. Else go on without asking."
)


class Look:
    """`hub` and `searches`: None where the family has no modules, or no search; `searchers`: who has it."""

    def __init__(
        self,
        picking: Picking,
        own_box: Box,
        news: New | None,
        clean: Clean,
        events: EventLog,
        *,
        hub: ModuleHub | None = None,
        searches: WebSearches | None = None,
        searchers: Collection[str] = (),
        wake: Callable[[], None] = lambda: None,
        quiet: tuple[time_of_day, time_of_day] = (time_of_day(22), time_of_day(7)),
        language: str = "English",
        web_title: str = "web search",
    ) -> None:
        self.picking, self.box, self.news, self.clean, self.events = picking, own_box, news, clean, events
        self.pictures: Pictures = own_box.pictures
        self.marks: Marks = own_box.marks
        self.conn: sqlite3.Connection = own_box.conn
        self.hub, self.searches, self.searchers, self.wake = hub, searches, searchers, wake
        self._new: dict[int, asyncio.Task[list[str]]] = {}  # what is new, asked for before the look begins
        self._text: dict[int, str] = {}  # the picture of a look that is on, for the host may ask for it twice
        self._searched: dict[tuple[str, str], tuple[str, str | None]] = {}
        self._old: dict[int, list[str]] = {}  # the keys of the remarks laid into its picture
        self._waits: dict[int, float] = {}  # one that could not start: not before this
        self._cleared: set[int] = set()  # one of these that may begin
        # what the clock has against a round of this person now, but for this one itself
        self.against: Callable[[str, int], Awaitable[str | None]] | None = None
        self.shown, self.language, self.web_title = Shown(), language, web_title
        self.still = Still(own_box.own, own_box.days, own_box.paper, clock=self.pictures.clock)
        self.again = Again(self.pictures, self.marks, self.still, quiet)
        self.town = AskTown(self.conn, self.pictures.places, clock=self.pictures.clock)
        self.endings = Endings(own_box, self.shown, self.again, self.town, events)
        self.sending: Sending | None = None  # what takes a find to its person

    def join(self, hub: ModuleHub, news: New) -> None:
        """The modules are there."""
        self.hub, self.news, self.still.hub, hub.saw = hub, news, hub, news.saw
        if self.sending is not None:
            self.sending.hub, hub.link_gone = hub, self.sending.link_ended

    # ---- as a step of the reader -------------------------------------------------------------------------------------
    def next(self, served: Collection[str]) -> tuple[int, str] | None:
        """The next round whose picking is over and whose news have come, and whose it is."""
        for row in self.conn.execute(
            "SELECT * FROM round WHERE state = 'queued' AND near_sha IS NOT NULL ORDER BY queued_at, id"
        ).fetchall():
            number, person = int(row["id"]), str(row["person_id"])
            if person not in served or person not in self.pictures.chats:
                if self.pictures.clock() - float(row["queued_at"]) > UNSERVED_SECONDS:
                    self._end(number, "failed", "no reader")
                continue
            if int(row["attempts"]) and not self._in_time(row):
                self._end(number, "failed", NOT_STARTED)
                continue
            if int(row["attempts"]) and number not in self._cleared:
                continue
            if self.news is None:
                return number, person
            if number not in self._new:
                self._new[number] = asyncio.create_task(self.news.look(number, person))
                self._new[number].add_done_callback(lambda _: self.wake())
            elif self._new[number].done():
                return number, person
        return None

    async def may_begin(self, number: int, person: str, tried: bool) -> bool:
        """Whether a queued one waits for nothing but its turn. One that could not start waits its minutes, and then
        for whatever the clock would have a new one wait for (#1260)."""
        if not tried:
            return True
        self._cleared.discard(number)
        if self.pictures.clock() < self._waits.get(number, 0.0):
            return False
        if self.against is not None and await self.against(person, number) is not None:
            self._waits[number] = self.pictures.clock() + ASK_SECONDS
            return False
        self._cleared.add(number)
        return True

    def started(self, number: int, message: int) -> None:
        self.conn.execute(
            "UPDATE round SET state = 'running', host_message_id = ?, started_at = ?, attempts = attempts + 1 "
            "WHERE id = ?",
            (message, self.pictures.clock(), number),
        )

    def prompt(self, number: int) -> str:
        if number not in self._text:
            task, lines = self._new.pop(number, None), list[str]()
            if task is not None and task.done() and not task.cancelled():
                if (failed := task.exception()) is None:
                    lines = task.result()
                else:  # she goes on without it
                    self.events.log("look_news_failed", {"error": type(failed).__name__})
            person, old = self._person(number), self.picking.picked(number)
            first = self.again.first(number, person)
            picture = self.pictures.make(person, old=old, news=lines, first=first)
            letters = {its[1]: key for key, _ in first if (its := of_module(key)) is not None}
            self.box.shown(number, picture.numbers | letters)
            self._old[number] = [remark.key for remark, _ in old]
            self.shown.add(number, picture.text)
            self._text[number] = picture.text
        return self._text[number]

    def note(self, number: int, lines: str) -> dict[str, object]:
        raise ToolRefused("a look has no one answer")

    def over(self, number: int, how: str) -> None:
        """The run is over. What it ended with stands, whatever became of the run after."""
        row = self.conn.execute("SELECT * FROM round WHERE id = ?", (number,)).fetchone()
        if row is None or row["state"] != "running":
            return
        if row["ending"] is not None:
            self._end(number, "done", row["why"])
        elif how == NOT_STARTED and self._in_time(row):
            self._put_back(number)
        else:
            self._end(number, "failed", NO_ENDING if how == "ok" else how)

    def _in_time(self, row: sqlite3.Row) -> bool:
        """Whether one that could not start may still be tried: as long as the clock would begin it (#1260)."""
        now, slot, zone = self.pictures.clock(), str(row["slot"]), self.pictures.zone
        due = float(row["queued_at"])
        if slot.startswith("again:"):
            its = self.conn.execute(
                "SELECT at FROM round_again WHERE id = ?", (slot.removeprefix("again:"),)
            ).fetchone()
            due = due if its is None else float(its["at"])
        else:
            with contextlib.suppress(Unfit):
                due = moment_of(slot, zone).timestamp()
        quiet = in_quiet_hours(datetime.fromtimestamp(now, zone), self.again.quiet, zone)
        return now < due + LATE_SECONDS and not quiet

    def _put_back(self, number: int) -> None:
        """Nothing of it ran. It waits, with what was picked for it and what was put off to it, and begins as a new one:
        with a picture of then."""
        self.conn.execute("UPDATE round SET state = 'queued', started_at = NULL WHERE id = ?", (number,))
        self._waits[number] = self.pictures.clock() + RETRY_SECONDS
        self._cleared.discard(number)
        self._let_go(number, well=False)
        self.events.log("look_put_back", {})

    def _end(self, number: int, state: str, why: str | None) -> None:
        self.conn.execute(
            "UPDATE round SET state = ?, why = ?, ended_at = ?, picture = NULL WHERE id = ?",
            (state, why, self.pictures.clock(), number),
        )
        well = state == "done" and why != REFUSED  # else all of it may come again
        self._waits.pop(number, None)
        self._cleared.discard(number)
        self._let_go(number, well=well)
        self.again.ended(number, self._person(number), well=well)
        self.events.log("look_over", {"state": state, "why": why})

    def _let_go(self, number: int, *, well: bool) -> None:
        """What is in hand of a look that is on."""
        if (task := self._new.pop(number, None)) is not None:
            task.cancel()
        self._text.pop(number, None)
        self._old.pop(number, None)
        self._searched.clear()  # one look is on at a time
        self.shown.ended(number)
        self.endings.ended(number)
        self.marks.ended(number)
        self.clean.cut(number)
        if self.news is not None:
            self.news.ended(number, well=well)

    def recover(self) -> None:
        """What was cut short does not begin anew: nothing counts as looked at, and the next time looks again. One that
        had ended already did so well."""
        for row in self.conn.execute("SELECT id FROM round WHERE state = 'running'").fetchall():
            self.over(int(row["id"]), "restart")

    def _person(self, number: int) -> str:
        return str(self.conn.execute("SELECT person_id FROM round WHERE id = ?", (number,)).fetchone()[0])

    # ---- the box -----------------------------------------------------------------------------------------------------
    def sees(self, person: str) -> tuple[list[str], bool]:
        """What it looks at besides the family's own, as they read it, and whether anything asks outside."""
        found, out = self.outside(person), without(self.conn, person)
        modules = {} if self.hub is None else self.hub.for_round(person, out)
        titles = [
            one.title.lower() if one.sha256 in RELEASED.get(one.id, {}) else one.title for one, _ in modules.values()
        ]
        if self.may_search(person) and WEB_SEARCH not in out:
            titles.append(self.web_title)
        return list(dict.fromkeys(titles)), "query" in found.values()

    def may_search(self, person: str) -> bool:
        return self.searches is not None and person in self.searchers

    def outside(self, person: str) -> dict[str, str]:
        """The tools of this person's box that are not Core's own, each with its class."""
        out = without(self.conn, person)
        modules = {} if self.hub is None else self.hub.for_round(person, out)
        found = {name: str(module.tools[its]["class"]) for name, (module, its) in modules.items()}
        if (
            self.may_search(person)
            and WEB_SEARCH not in out
            and self.searches is not None
            and self.searches.over_round_limit(person, "") is None
        ):
            found[WEB_SEARCH] = "query"
        return found

    def told(self, number: int, run_id: str) -> tuple[str, list[str]]:
        """What the run is told, and what it may call by the gateway's names. The run begins, or once more."""
        self.marks.attempt(number, run_id)
        person = self._person(number)
        found = self.outside(person)
        names = [f"klepa__{name}" for name in OWN]
        names += ["klepa__module"] if found.keys() - {WEB_SEARCH} else []
        names += [WEB_SEARCH] if WEB_SEARCH in found else []
        names += ["klepa__ask_outside"] if "query" in found.values() else []
        names += [f"klepa__{name}" for name in ENDINGS]
        part = "" if self.hub is None else self.hub.round_part(person, without(self.conn, person))
        town = ""
        if self.town.may(person):
            names.append(f"klepa__{ASK_TOWN}")
            town = TOWN_QUESTION.format(language=self.language)
        return look_instruction(self.language) + town + part, names

    def called(self, turn: Turn, name: str, params: dict[str, Any]) -> Any:
        """One call of one of Core's tools."""
        if name not in LOOK_TOOLS:
            raise ToolRefused(NO_TOOL.format(these=f"It has: {', '.join(sorted(LOOK_TOOLS))}."), reason="round tool")
        if name == "bring":
            return self.endings.bring(turn, params, old=self._old.get(turn.number, ()), hub=self.hub, news=self.news)
        if name in (*ENDINGS, ASK_TOWN):  # it may always end, however many calls it had
            return getattr(self.endings, name)(turn, params)
        if self.marks.over(turn.number):
            raise ToolRefused(SAY_DONE, reason="round over")
        self.marks.count(turn.number, turn.step)
        if name in OWN:
            answer = getattr(self.box, name)(turn, params)
            source = PAPER if name in ("search", "get") else FAMILYS
            self.shown.add(turn.number, json.dumps(answer, ensure_ascii=False), source)
            return answer
        return self._module(turn, params) if name == "module" else self._ask_outside(turn, params)

    def found(self, turn: Turn, text: str) -> None:
        """What a search of the web brought, as the plugin hands it over before the model reads it. Only how much it was
        is noted for good: enough to tell a search that found nothing from a look that made nothing of it (#1307)."""
        if not self.marks.over(turn.number):
            piece = of_search(text)
            self.shown.put(turn.number, piece)
            self.events.log("look_found", {"look": turn.number, "results": piece.results, "chars": len(text)})

    async def _module(self, turn: Turn, params: Mapping[str, Any]) -> Outside:
        tool, found = str(params["tool"]), {} if self.hub is None else self.hub.for_round(
            turn.person, without(self.conn, turn.person))  # fmt: skip
        if self.hub is None or tool not in found:
            these = f"These are: {', '.join(found)}." if found else "There are no modules."
            raise ToolRefused(NO_TOOL.format(these=these), reason="round tool")
        module, _ = found[tool]

        def gate(cls: str, args: Mapping[str, Any]) -> None:
            if cls != "query":
                self.marks.read(turn.number)
                return
            words = canonical(args)
            self.marks.may_ask(turn.number, turn.step, tool, words, texts(args), fields=True)
            self.marks.asked(turn.number, turn.step, tool, words)

        marks = {} if self.news is None else self.news.marks(turn.person).get(module.id, {})
        answer = await self.hub.call(
            turn.person, turn.run_id, tool, str(params["args"]), marks=marks, round_id=turn.number, gate=gate
        )
        if not answer.error:
            self.shown.add(turn.number, answer.text, module.id)
            if self.news is not None and (known := self.news.known(turn.person, turn.number, module.id, answer.text)):
                return replace(answer, text=known + answer.text)
        return answer

    def search(self, turn: Turn, call_id: str, query: object) -> str | None:
        """Whether this search of the web may leave: None, or what the model reads instead. The same call asked again,
        for the first answer was lost, gets the same."""
        key = (turn.run_id, call_id)
        if key in self._searched and self._searched[key][0] == str(query):
            return self._searched[key][1]
        try:
            self._search(turn, call_id, query)
            said = None
        except ToolRefused as refused:
            said = str(refused)
        self._searched[key] = (str(query), said)
        return said

    def _search(self, turn: Turn, call_id: str, query: object) -> None:
        if self.marks.over(turn.number):
            raise ToolRefused(SAY_DONE)
        self.marks.count(turn.number, turn.step)
        if self.searches is None or WEB_SEARCH not in self.outside(turn.person):
            raise ToolRefused(NO_SEARCH)
        words = str(query).strip()
        self.marks.may_ask(turn.number, turn.step, WEB_SEARCH, words, [query])
        if self.searches.ask(turn.person, turn.run_id, call_id, query, a_round=True) is not None:
            raise ToolRefused(NO_SEARCH)
        self.marks.asked(turn.number, turn.step, WEB_SEARCH, words)

    # ---- the clean step ----------------------------------------------------------------------------------------------
    async def _ask_outside(self, turn: Turn, params: Mapping[str, Any]) -> dict[str, Any]:
        """Questions about one matter, written by a run that saw nothing else (`clean.py`)."""
        tool, found = str(params["tool"]), self.outside(turn.person)
        if found.get(tool) != "query":
            asks = ", ".join(name for name, cls in found.items() if cls == "query")
            raise ToolRefused(f"That one asks nothing outside. These do: {asks or 'none'}.", reason="round tool")
        key, seen = self.box.matter(turn, str(params["about"]))
        if not seen.own or seen.kept:
            why, said = ("kept", KEPT) if seen.kept else ("paper", OF_PAPER) if seen.paper else ("not said", NOT_SAID)
            self.marks.turned_down(turn.number, tool, key, why)
            raise ToolRefused(said, reason=f"round about {why}")
        line = self.box.line(turn, key, seen)
        schema, described = None, web_line()
        if tool != WEB_SEARCH:
            assert self.hub is not None
            module, name = self.hub.for_round(turn.person, without(self.conn, turn.person))[tool]
            schema, described = module.tools[name]["schema"], self.hub.line(module, name)
        questions = await self.clean.write(turn.number, turn.person, key, line, described, schema)
        if not questions:
            raise ToolRefused(NOT_NOW, reason="round clean")
        for one in questions:
            self.marks.offer(turn.number, tool, key, one)
        how = "as query" if tool == WEB_SEARCH else "as args"
        return {"tool": tool, "questions": questions, "say": f"Put those you need to {tool}, word for word {how}."}

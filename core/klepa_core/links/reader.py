"""The runs of the model that read a page (#737), in a lane of their own (host/lane.py): a turn of the person's waits in
`read` for what a page says, and the run gives back one text (`say`), which Core checks. Between them go the runs that
judge the lines of a watched page (#1125, `judge`): no person waits for these, so they make way."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any

from ..host.lane import DELETE_WAIT_MAX_SECONDS, DELETE_WAIT_SECONDS, LAUNCH_SECONDS, Asked, Lane
from ..host.tools import ToolRefused
from ..host.turns import link_key
from .look import Look
from .sentence import LIMIT, LIMIT_WITH_QUESTION, checked, page_text, worth_reading

__all__ = ["DELETE_WAIT_MAX_SECONDS", "DELETE_WAIT_SECONDS", "LAUNCH_SECONDS", "LinkReader"]


@dataclass(eq=False)
class _Page(Asked):
    limit: int
    words: str = field(repr=False)


STATES = ("so", "not_yet", "not_here", "walled")
MOST_NAMED = 3
Accept = Callable[[str, list[int]], str | None]  # what is wrong with an answer, in words for the model


@dataclass(eq=False)
class _Lines(Asked):
    count: int  # the lines it was given, numbered from 1
    accept: Accept


class LinkReader(Lane[_Page | _Lines]):
    def __init__(
        self,
        conn: sqlite3.Connection,
        *given: Any,
        names: Callable[[], Collection[str] | None],  # None: not known yet, and then no job starts
        **more: Any,
    ) -> None:
        def used() -> bool:
            """Whether there was a look, by the rows kept: where nobody has links, the gateway is asked nothing."""
            rows = "SELECT 1 FROM link_look UNION ALL SELECT 1 FROM watch LIMIT 1"
            return conn.execute(rows).fetchone() is not None

        super().__init__(*given, key=link_key, used=used, **more)
        self.names = names

    def ready(self) -> bool:
        return self.names() is not None

    async def read(
        self, look_id: int, person_id: str, seen: Look, question: str | None, until: float
    ) -> tuple[str, str]:
        """How the reading ended, by `until` at the latest, and what the page says when that is "ok"."""
        if (ending := self._stopped(person_id)) is not None:
            return ending, ""
        if not worth_reading(seen):
            return "nothing", ""
        words = "\n".join((seen.site, seen.title, seen.description, seen.text, question or ""))
        limit, result = LIMIT_WITH_QUESTION if question else LIMIT, asyncio.get_running_loop().create_future()
        return await self.ask(_Page(person_id, page_text(seen, question), until, result, limit, words))

    def say(self, host_message_id: int, text: str) -> None:
        page = self.waited(host_message_id)
        if not isinstance(page, _Page):
            raise ToolRefused("this run judges lines: judge_lines", reason="link judges")
        said = text
        if len(text) <= 4 * page.limit:  # what is taken out may make it shorter
            said = checked(text, names=self.names() or (), known=page.words)
        if len(said) > page.limit:
            raise ToolRefused(f"Too long: at most {page.limit} characters. Say it shorter.", reason="link long")
        self.answered(host_message_id, "ok" if said else "nothing", said)

    # --- a watched page ---

    async def judge(self, person_id: str, text: str, count: int, until: float, accept: Accept) -> tuple[str, str]:
        """How it ended, and when that is "ok" what it is by these lines, as JSON: the state, and the numbers of the
        lines that say so."""
        if (ending := self._stopped(person_id)) is not None:
            return ending, ""
        result = asyncio.get_running_loop().create_future()
        return await self.ask(_Lines(person_id, text, until, result, count, accept, patient=True))

    def judges(self, host_message_id: int) -> bool:
        job = self._jobs.get(host_message_id)
        return job is not None and isinstance(job.asked, _Lines)

    def judged(self, host_message_id: int, state: str, lines: list[int]) -> None:
        asked = self.waited(host_message_id)
        if not isinstance(asked, _Lines):
            raise ToolRefused("this run reads a page: link_text", reason="link reads")
        named = list(dict.fromkeys(lines))
        wrong = asked.accept(state, named) if state in STATES else f"state: one of {', '.join(STATES)}."
        if any(type(one) is not int or not 1 <= one <= asked.count for one in lines):
            wrong = f"lines: numbers from 1 to {asked.count}, as they stand before the lines."
        elif len(named) > MOST_NAMED:
            wrong = "lines: three at most, those that say it best."
        if wrong is not None:
            raise ToolRefused(wrong, reason="link judged")
        self.answered(host_message_id, "ok", json.dumps([state, named]))

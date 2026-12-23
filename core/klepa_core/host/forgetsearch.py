"""When a member's notes search may be used again after a line left a note (#627; docs/architecture.md: Forgetting a
thing).

OpenClaw's `memory_search` answers from an index and does not wait for it to be refreshed; after the gateway's start
nothing refreshes it before somebody asks. So a line that is out of its file can still be found. From the line's
removal the search is refused to the member's turns (host/adapter.py), and Core asks the gateway for the line itself,
which also gets the index refreshed, until the answer proves it gone.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from typing import Any

from ..aio import sleep_or_stop
from ..events import EventLog
from ..forgetting import ASKED, Forgetting, same_line
from .gatewaycall import failure

log = logging.getLogger(__name__)

TICK_SECONDS = 1.0
FAST_SECONDS, FAST_FOR = 2.0, 60.0  # the index is refreshed in a few seconds
SLOW_SECONDS = 30.0  # it is not: OpenClaw cannot, or not yet
ALERT_AFTER = 600.0
SEARCH_OFF = (  # as the model reads it; it may be off for long
    "Your notes cannot be searched just now. Answer without them, and do not search them again in this answer."
)


class ForgetSearch:
    """`search`: the gateway's `memory.search` for an agent. `ready`: whether the gateway runs. `alert`: tells the
    owner, by the alert's name."""

    def __init__(
        self,
        forgetting: Forgetting,
        search: Callable[[str, str], Awaitable[Mapping[str, Any]]],
        ready: Callable[[], bool],
        alert: Callable[[str], object],
        events: EventLog,
        *,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.forgetting = forgetting
        self.search = search
        self.ready = ready
        self.alert = alert
        self.events = events
        self.mono = mono
        self._last: float | None = None  # the last tick with a gateway: time without one counts for nothing
        self._waited: dict[str, float] = {}  # how long each agent's index was asked in vain
        self._next: dict[str, float] = {}  # and when it is asked again
        self._failed: dict[str, dict[str, str]] = {}  # its last failure, written down once

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.tick()
            await sleep_or_stop(stop, TICK_SECONDS)

    async def tick(self) -> None:
        now = self.mono()
        if not self.ready():
            self._last = None
            return
        passed, self._last = 0.0 if self._last is None else now - self._last, now
        lines = self.forgetting.unproven()
        self._waited = {agent: self._waited[agent] + passed if agent in self._waited else 0.0 for agent in lines}
        self._next = {agent: at for agent, at in self._next.items() if agent in lines}
        self._failed = {agent: why for agent, why in self._failed.items() if agent in lines}
        due = [agent for agent in lines if now >= self._next.get(agent, now)]
        for agent in due:
            self._next[agent] = now + (FAST_SECONDS if self._waited[agent] < FAST_FOR else SLOW_SECONDS)
            if self._waited[agent] > ALERT_AFTER:
                self.alert("notes_search_off")
        await asyncio.gather(*(self._prove(agent, lines[agent]) for agent in due))

    async def _prove(self, agent: str, rows: Sequence[sqlite3.Row]) -> None:
        each: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            each.setdefault(str(row["line"]), []).append(row)
        for line, same in each.items():
            asked = line.strip()[:ASKED]
            try:
                answer = await self.search(agent, asked) if asked else {"results": []}
            except Exception as exc:  # its text may hold the line
                why = failure(exc)
                if self._failed.get(agent) != why:
                    self._failed[agent] = why
                    self.events.log("notes_search_unproven", why)
                return
            if not _fresh(answer):
                return  # about the others it would say the same
            found = any(same_line(text, line) for text in _lines(answer["results"]))
            if not found or self.forgetting.stands(agent, line):
                self.forgetting.unfound(same)
        if not self.forgetting.search_off(agent):
            for kept in (self._waited, self._next, self._failed):  # the next forget's is a time of its own
                kept.pop(agent, None)
            self.events.log("notes_search_on", None)


def _fresh(answer: Mapping[str, Any]) -> bool:
    """A search of the notes as they are now. OpenClaw warns of an index it knows to be behind, or that it rebuilds."""
    return isinstance(answer.get("results"), list) and not answer.get("stale") and not answer.get("warning")


def _lines(value: object) -> Iterator[str]:
    """Every line of text anywhere in what was found."""
    if isinstance(value, str):
        yield from value.split("\n")
    elif isinstance(value, Mapping):
        for each in value.values():
            yield from _lines(each)
    elif isinstance(value, list):
        for each in value:
            yield from _lines(each)

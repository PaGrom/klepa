"""The looks at the watched pages (#1125): four a day for each, one page at a time, beside the looks of people's turns.

Core opens the page and compares; only when it cannot tell by itself does a run of the model judge the new lines, twice
a day for a page and six times for a person at most. What is so is looked at once more ten minutes later. What is to be
told waits in `watch.tell`. No log and no exception here holds an address, a word of a page or of the person."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from typing import Any
from zoneinfo import ZoneInfo

from ..aio import sleep_or_stop
from ..db import transaction
from ..events import EventLog
from ..links.look import Look, look
from ..links.price import Own
from ..links.reader import Accept
from ..recurrence import in_quiet_hours, place, quiet_end
from .judge import question, wrong
from .place import Found, Page, Place, after, compare, mark
from .say import Saying

log = logging.getLogger(__name__)
TICK_SECONDS = 60.0
LOOKS = 4  # a day
SPREAD = 45  # minutes: each watch by its number, so that not all leave at once
APART = 3600.0  # a look made up for late is not followed by the next at once
AGAIN = 600.0  # the second look, and the next try of a run that made way for a person
JUDGE_SECONDS = 60.0
RUNS, PERSON_RUNS = 2, 6  # a day
MOST_USED = 85.0  # percent of the plan's five hours
UNREAD_SECONDS, UNREAD_LOOKS = 3 * 86400.0, 6
SEEN_DAYS = 30


def next_slot(after: float, watch: int, quiet: tuple[time_of_day, time_of_day], zone: ZoneInfo) -> float:
    """The next of a day's four moments, spread over the hours outside the quiet ones: 9, 13, 17 and 21 o'clock where
    these are from 23 to 8, and up to 45 minutes later."""
    today = datetime.fromtimestamp(after, zone).date()
    days = (today + timedelta(days=step) for step in (-1, 0, 1, 2))
    return next(at for day in days for at in _slots(day, watch, quiet, zone) if at > after + APART)


def next_day(after: float, watch: int, quiet: tuple[time_of_day, time_of_day], zone: ZoneInfo) -> float:
    """The first of tomorrow's."""
    return _slots(datetime.fromtimestamp(after, zone).date() + timedelta(days=1), watch, quiet, zone)[0]


def _slots(day: date, watch: int, quiet: tuple[time_of_day, time_of_day], zone: ZoneInfo) -> list[float]:
    begins = place(day, quiet[1], zone).timestamp()
    ends = place(day, quiet[0], zone).timestamp()
    if ends <= begins:
        ends = place(day + timedelta(days=1), quiet[0], zone).timestamp()
    part = (ends - begins) / 15  # an hour, of the usual fifteen
    return [begins + part * (1 + 4 * number + watch % SPREAD / 60) for number in range(LOOKS)]


async def has_internet() -> bool:
    """Whether anything can be reached at all: Telegram, which Core speaks to all the time."""
    try:
        async with asyncio.timeout(5):
            _, writer = await asyncio.open_connection("api.telegram.org", 443)
        writer.close()
    except (OSError, TimeoutError):
        return False
    return True


class Watching:
    """`judge`: LinkReader.judge. `used`: how much of the plan's five hours is used, in percent; None: nobody can tell,
    and then the run goes, for it was asked for."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        say: Saying,
        judge: Callable[[str, str, int, float, Accept], Awaitable[tuple[str, str]]],
        events: EventLog,
        *,
        has: Callable[[str], bool],
        paused: Callable[[], bool],
        used: Callable[[], Awaitable[float | None]],
        forbidden: Collection[str],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        look: Callable[..., Awaitable[Look]] = look,
        online: Callable[[], Awaitable[bool]] = has_internet,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.say, self.judge, self.events = conn, say, judge, events
        self.has, self.paused, self.used, self.forbidden = has, paused, used, forbidden
        self.zone, self.quiet, self.look, self.online, self.clock = zone, quiet, look, online, clock

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.tick()
            await sleep_or_stop(stop, TICK_SECONDS)

    async def tick(self) -> None:
        self._taken()
        now = self.clock()
        self.conn.execute(
            "UPDATE watch SET state = 'ended', why = 'day', tell = 'day', ended_at = ?, next_at = NULL "
            "WHERE state = 'on' AND until_at <= ?",
            (now, now),
        )
        if self._quiet_end() is not None or self.paused():
            return
        self.say.restored()
        due = "SELECT id FROM watch WHERE state = 'on' AND next_at <= ? ORDER BY next_at, id"
        for row in self.conn.execute(due, (now,)).fetchall():
            if self._quiet_end() is not None or self.paused():
                return
            await self._safely(int(row["id"]))

    def _taken(self) -> None:
        """Also when they were taken while Core was off: what has links is looked at, not the moment they go."""
        rows = self.conn.execute("SELECT DISTINCT person_id FROM watch WHERE state IN ('on', 'so', 'restored')")
        for person in [str(row["person_id"]) for row in rows.fetchall()]:
            if not self.has(person):
                with transaction(self.conn):
                    self.say.taken(person, self._quiet_end())

    def _quiet_end(self) -> float | None:
        now = datetime.fromtimestamp(self.clock(), self.zone)
        return quiet_end(now, self.quiet, self.zone).timestamp() if in_quiet_hours(now, self.quiet, self.zone) else None

    # ---- one look ----------------------------------------------------------------------------------------------------
    async def _safely(self, watch: int) -> None:
        try:
            came = await self._one(watch)
        except Exception as failed:  # its words may hold the page's
            log.warning("a look at a watched page failed: %s", type(failed).__name__)
            self._set(watch, next_at=self._next(watch))
            came = "failed"
            self.events.log("watch_failed", {"error": type(failed).__name__})
        self.events.log("watch_look", {"watch": watch, "came": came})

    async def _one(self, watch: int) -> str:
        """What came of it, in one word."""
        if (row := self._on(watch)) is None:
            return "over"
        seen = await self.look(
            str(row["address"]), question=None, whole=True, events=self.events, forbidden=self.forbidden
        )
        if seen.ending == "unreachable" and not await self.online():
            self._set(watch, next_at=self._next(watch))
            return "offline"
        if (row := self._on(watch)) is None:
            return "over"
        if seen.ending == "gone":
            return self._gone(row)
        if seen.ending != "ok" or not seen.text or seen.site != row["host"]:  # an address may change hands
            return self._unread(row)
        page = Page(tuple(seen.text.split("\n")), seen.own)
        digest = mark("\n".join(page.lines))
        wall = json.loads(row["wall"] or "null")
        if wall is not None and wall[0] == digest:  # the same again is judged once
            return self._no_page(row, str(wall[1]), digest)
        place = Place.read(str(row["place"]))
        known: dict[str, str] = json.loads(row["seen"])
        found = compare(row["what"], place, known.keys(), page, row["below"])
        known = self._still_there(known, page)
        if row["so"] is not None and (came := self._second(row, found, page, known)) is not None:
            return came
        if found.kind == "ask":
            return await self._judge(row, found, page, known, digest)
        if found.kind == "so":
            return self._first(row, found.place.lines, found.place.own, page, known)
        self._read(watch, place=found.place.kept(), seen=json.dumps(known), asks_at=None, next_at=self._next(watch))
        return found.kind

    def _still_there(self, known: Mapping[str, str], page: Page) -> dict[str, str]:
        """The marks with the day each last stood there, without those that have been gone for thirty days."""
        today = self._today()
        since = (date.fromisoformat(today) - timedelta(days=SEEN_DAYS)).isoformat()
        there = {mark(line) for line in page.lines}
        return {one: today if one in there else day for one, day in known.items() if one in there or day >= since}

    # ---- is it so ----------------------------------------------------------------------------------------------------
    def _first(
        self, row: sqlite3.Row, lines: tuple[str, ...], own: Own | None, page: Page, known: Mapping[str, str]
    ) -> str:
        """It is so, and must be so once more. The place stays the one it was until then. `own`: of the page's data,
        when Core says so by itself."""
        was = Place.read(str(row["place"]))
        so = {
            "lines": lines,
            "was": was.lines,
            "price": own.price if own is not None else None,
            "before": was.own.price if own is not None and was.own is not None else None,
            "cur": own.currency if own is not None else None,
        }
        at = self.clock()
        self._read(
            int(row["id"]), so=json.dumps(so, ensure_ascii=False), so_at=at, seen=json.dumps(known), next_at=at + AGAIN
        )
        return "so"

    def _second(self, row: sqlite3.Row, found: Found, page: Page, known: dict[str, str]) -> str | None:
        """What said so must stand there yet: the price of the data, with its line, or the lines a run named. None: a
        run must judge it, for Core can tell by itself no more."""
        watch, so = int(row["id"]), json.loads(row["so"])
        marked = {mark(line) for line in page.lines}
        stands = all(mark(line) in marked for line in so["lines"])
        if so["price"] is not None:
            if found.kind == "ask":
                self._set(watch, so=None, so_at=None)
                return None
            stands = stands and found.kind == "so"
        elif not so["lines"]:  # the stock, by the data alone
            stands = page.own is not None and page.own.there is True
        if stands:
            self._read(watch, state="so", tell="so", seen=json.dumps(known), asks_at=None, next_at=None)
            return "so again"
        for line in so["lines"]:  # else its coming back would tell nobody
            known.pop(mark(line), None)
        self._read(watch, so=None, so_at=None, seen=json.dumps(known), next_at=self._next(watch))
        return "not so again"

    async def _judge(self, row: sqlite3.Row, found: Found, page: Page, known: dict[str, str], digest: str) -> str:
        watch, person, what, below = int(row["id"]), str(row["person_id"]), row["what"], row["below"]
        waits = row["asks_at"] if row["asks_at"] is not None else self.clock()
        # nobody knows yet whether it is a page of the thing: a wall may have a line that is another one each time
        self._set(watch, asks_at=waits, next_at=self._then(row))
        if not self._may_run(watch, person, float(waits)):
            return "enough"
        used = await self.used()
        if used is not None and used > MOST_USED:
            return "limit"
        if self._on(watch) is None:
            return "over"
        asked = question(str(row["words"]), what, below, str(row["host"]), str(row["title"] or ""), page, found)

        def accept(state: str, lines: list[int]) -> str | None:
            shown = [page.lines[asked.at[one - 1]] for one in lines if 1 <= one <= len(asked.at)]
            return wrong(state, shown, what, below, asked.turned)

        ending, answer = await self.judge(person, asked.text, len(asked.at), self.clock() + JUDGE_SECONDS, accept)
        if (row := self._on(watch)) is None:  # type: ignore[assignment]
            return "over"
        if ending == "later":
            self._set(watch, next_at=self.clock() + AGAIN)
            return "later"
        if ending in ("paused", "off"):
            return "not judged"
        today = self._today()
        self._set(watch, runs=self._runs(row) + 1, runs_day=today)
        if ending != "ok":
            return "not judged"
        state, numbers = json.loads(answer)
        if state in ("not_here", "walled"):
            return self._no_page(row, state, digest)
        known |= {mark(page.lines[at]): today for at in asked.at}
        named = [asked.at[one - 1] for one in numbers]
        if state == "so":
            lines = tuple(page.lines[at] for at in named)
            return self._first(row, lines, None, page, known)
        left = any(mark(page.lines[at]) not in known for at in found.new)
        now = after(found, page, named, what, asked.at).kept()
        asks_at = waits if left else None
        self._read(watch, place=now, seen=json.dumps(known), asks_at=asks_at, next_at=self._next(watch))
        return "not yet"

    def _may_run(self, watch: int, person: str, waits: float) -> bool:
        """A run is kept for each page of theirs that has waited longer for one."""
        today = self._today()
        rows = self.conn.execute(
            "SELECT id, state, asks_at, CASE WHEN runs_day = ? THEN runs ELSE 0 END AS had FROM watch "
            "WHERE person_id = ?",
            (today, person),
        ).fetchall()
        own = next(int(row["had"]) for row in rows if row["id"] == watch)
        before = sum(
            row["state"] == "on"
            and row["had"] < RUNS
            and row["asks_at"] is not None
            and (float(row["asks_at"]), row["id"]) < (waits, watch)
            for row in rows
        )
        return own < RUNS and sum(int(row["had"]) for row in rows) + before < PERSON_RUNS

    def _runs(self, row: sqlite3.Row) -> int:
        return int(row["runs"]) if row["runs_day"] == self._today() else 0

    # ---- no page -----------------------------------------------------------------------------------------------------
    def _no_page(self, row: sqlite3.Row, state: str, digest: str) -> str:
        self._set(int(row["id"]), wall=json.dumps([digest, state]), asks_at=None)
        return self._gone(row) if state == "not_here" else self._unread(row)

    def _unread(self, row: sqlite3.Row) -> str:
        """No answer, no entry, or a wall. After three days she says so once, and looks once a day from then on."""
        watch, now, failed = int(row["id"]), self.clock(), int(row["failed"]) + 1
        told = row["unread_told_at"]
        if told is None and failed >= UNREAD_LOOKS and now - float(row["ok_at"]) >= UNREAD_SECONDS:
            told = now
            self._set(watch, tell="unread")
        self._set(watch, failed=failed, unread_told_at=told)
        self._set(watch, next_at=self._then(row, told))
        return "unread"

    def _gone(self, row: sqlite3.Row) -> str:
        """Not there on two days running, and it is over."""
        watch, today = int(row["id"]), self._today()
        if row["gone_on"] == (date.fromisoformat(today) - timedelta(days=1)).isoformat():
            self._set(watch, state="ended", why="gone", tell="gone", next_at=None, ended_at=self.clock())
            return "gone for good"
        self._set(watch, gone_on=today, failed=int(row["failed"]) + 1, next_at=self._then(row))
        return "gone"

    # ---- the row -----------------------------------------------------------------------------------------------------
    def _on(self, watch: int) -> sqlite3.Row | None:
        row = self.conn.execute("SELECT * FROM watch WHERE id = ? AND state = 'on'", (watch,)).fetchone()
        return row  # type: ignore[no-any-return]

    def _read(self, watch: int, **changed: Any) -> None:
        """The page was read: what was said of its not opening is over, also when it waits to be told."""
        self.conn.execute("UPDATE watch SET tell = NULL WHERE id = ? AND state = 'on' AND tell = 'unread'", (watch,))
        self._set(watch, ok_at=self.clock(), failed=0, unread_told_at=None, gone_on=None, wall=None, **changed)

    def _set(self, watch: int, **changed: Any) -> None:
        """Only while it is on: it may have been stopped or forgotten since the look began."""
        names = ", ".join(f"{name} = ?" for name in changed)
        self.conn.execute(f"UPDATE watch SET {names} WHERE id = ? AND state = 'on'", (*changed.values(), watch))

    def _then(self, row: sqlite3.Row, told: float | None = None) -> float:
        """The next look: tomorrow's first, once it was told that the page does not open."""
        watch = int(row["id"])
        if told is None and row["unread_told_at"] is None:
            return self._next(watch)
        return next_day(self.clock(), watch, self.quiet, self.zone)

    def _next(self, watch: int) -> float:
        return next_slot(self.clock(), watch, self.quiet, self.zone)

    def _today(self) -> str:
        return datetime.fromtimestamp(self.clock(), self.zone).date().isoformat()

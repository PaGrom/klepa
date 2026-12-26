"""`links_look` and the lane of its looks (#737). The turn that asks waits for nothing: Core takes the link by its
number, and one look at a time runs beside it. No refusal, log or event here holds an address or a question."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from ..aio import until_stopped, wake_or_stop
from ..db import transaction
from ..events import EventLog
from ..host.tools import ToolRefused
from .look import Look, look
from .rule import one_time, read
from .sent import MAX_LINKS

log = logging.getLogger(__name__)
DAY = 86_400.0
DAY_LIMIT = 30  # looks for one person
QUESTION_CHARS = 200
WAIT_SECONDS = 60.0  # a look that did not begin by then is not begun: the person waits for it
FORGET_EVERY = 3600.0
KEEP_DAYS = 30

SAID = (
    "Core is looking, and will tell the person itself. Say in one plain sentence what you did, nothing about the page."
)
_ASK = "Ask the person in a few words what it is."
_NEVER_WAS = ("stopped", "failed", "busy", "paused", "off")  # endings of a row that no look stands behind


class Asked(Protocol):
    def of(self, person_id: str, telegram_id: int, chat_id: int, row_id: int) -> list[str]: ...


class LinkDesk:
    def __init__(
        self,
        conn: sqlite3.Connection,
        asked: Asked,
        events: EventLog,
        *,
        members: Mapping[int, str],
        has: Callable[[str], bool],
        paused: Callable[[], bool],
        forbidden: Collection[str],
        read: Callable[[int, str, int, Look, str | None], None],
        look: Callable[..., Awaitable[Look]] = look,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.asked, self.events = conn, asked, events
        self.people = {person: telegram_id for telegram_id, person in members.items()}
        self.has = has  # may this person have links looked at now?
        self.paused = paused
        self.forbidden = forbidden
        self.read = read  # LinkReader.take: the look, the person, the message that asked, the page, the question
        self.look = look
        self.clock = clock
        self._wake = asyncio.Event()
        self._started = False
        self._unwritten: tuple[int, str] | None = None  # an end that the database did not take
        self._last = 0  # the last look begun: a row stays open while its page is read

    def ask(self, person_id: str, chat_id: int, row_id: int, args: dict[str, Any]) -> str:
        """Takes the link for a look, once for a message and link; ToolRefused when there will be none."""
        link, question = int(args["link"]), str(args.get("question") or "").strip()
        if len(question) > QUESTION_CHARS:
            raise ToolRefused(f"question: at most {QUESTION_CHARS} characters.", reason="link question")
        if not 1 <= link <= MAX_LINKS:
            raise ToolRefused(f"link: a number from 1 to {MAX_LINKS}.", reason="link number")
        before = self.conn.execute(
            "SELECT ending FROM link_look WHERE host_message_id = ? AND link = ?", (row_id, link)
        ).fetchone()
        if before is not None:  # the turn runs again
            if before["ending"] in _NEVER_WAS:
                raise ToolRefused(f"Core could not look at it. {_ASK}", reason="link not looked")
            return SAID
        links = self.asked.of(person_id, self.people[person_id], chat_id, row_id)
        if not links:
            raise ToolRefused(f"Core knows no link in this message. {_ASK}", reason="link none")
        if link > len(links):
            raise ToolRefused(f"There is no link {link}: Core knows of {len(links)}.", reason="link number")
        address = read(links[link - 1])
        if address is None or address.host in {host.lower().removesuffix(".") for host in self.forbidden}:
            raise ToolRefused(f"Klepa does not open this address. {_ASK}", reason="link refused")
        if one_time(address):
            raise ToolRefused(
                "This link looks as if it was made for one person or one use, so Klepa does not open it. Say so, and "
                "ask in a few words what it is.",
                reason="link one time",
            )
        now = self.clock()
        day = self.conn.execute(
            "SELECT COUNT(*) FROM link_look WHERE person_id = ? AND created_at > ?", (person_id, now - DAY)
        ).fetchone()[0]
        if day >= DAY_LIMIT:
            raise ToolRefused(
                f"Klepa has looked at {DAY_LIMIT} links for them since yesterday. {_ASK}", reason="link day"
            )
        self.conn.execute(
            "INSERT INTO link_look(person_id, chat_id, host_message_id, link, address, question, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (person_id, chat_id, row_id, link, address.url, question or None, now),
        )
        self._wake.set()
        return SAID

    async def run(self, stop: asyncio.Event) -> None:
        """One look at a time, the oldest first. What was open when Core stopped is not looked at again."""
        if not self._started:  # not when an error starts the loop anew: a page may be with its reader
            self.conn.execute(
                "UPDATE link_look SET ending = 'stopped', ended_at = ?, question = NULL WHERE ended_at IS NULL",
                (self.clock(),),
            )
            self._started = True
        if self._unwritten is not None:
            self._write(*self._unwritten)
        while not stop.is_set():
            self._wake.clear()
            forget_addresses(self.conn, now=self.clock())
            while not stop.is_set() and (row := self._next()) is not None:
                self._last = int(row["id"])
                seen = await until_stopped(stop, self._look(row))
                if seen is None:  # Core stops: its next start ends the row
                    return
                if isinstance(seen, str):
                    self._write(self._last, seen)
                else:
                    self.read(self._last, row["person_id"], row["host_message_id"], seen, row["question"])
            await wake_or_stop(self._wake, stop, FORGET_EVERY)

    def _next(self) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM link_look WHERE ended_at IS NULL AND id > ? ORDER BY id LIMIT 1", (self._last,)
        ).fetchone()
        return row

    def _write(self, look_id: int, ending: str) -> None:
        self._unwritten = (look_id, ending)
        self.ended(look_id, ending, "")
        self._unwritten = None

    def ended(self, look_id: int, ending: str, text: str) -> None:
        """A look is over, once. `text`, what the page says, goes no further yet: that is the next part of #737."""
        self.conn.execute(
            "UPDATE link_look SET ending = ?, ended_at = ?, question = NULL WHERE id = ? AND ended_at IS NULL",
            (ending, self.clock(), look_id),
        )

    async def _look(self, row: sqlite3.Row) -> str | Look:
        """The page, or how it ended without one."""
        if self.paused():
            return "paused"
        if not self.has(str(row["person_id"])):
            return "off"
        if self.clock() - float(row["created_at"]) > WAIT_SECONDS:
            return "busy"
        try:
            seen = await self.look(
                str(row["address"]), question=row["question"] is not None, events=self.events, forbidden=self.forbidden
            )
        except Exception as exc:  # one look must not end the lane; and never its words, which may hold the address
            log.warning("a look at a link failed: %s", type(exc).__name__)
            return "failed"
        return seen if seen.ending == "ok" else seen.ending


def forget_addresses(conn: sqlite3.Connection, *, now: float) -> None:
    conn.execute("UPDATE link_look SET address = NULL WHERE address IS NOT NULL AND created_at < ?", (now - DAY,))


def forget_old(conn: sqlite3.Connection, *, now: float) -> None:
    """Once a day: the addresses of yesterday, and after 30 days the rows and what the log says of the looks."""
    limit = now - KEEP_DAYS * DAY
    with transaction(conn):
        forget_addresses(conn, now=now)
        conn.execute("DELETE FROM link_look WHERE created_at < ?", (limit,))
        at = datetime.fromtimestamp(limit, UTC).isoformat(timespec="milliseconds")  # as the log writes it
        conn.execute("DELETE FROM event_log WHERE kind = 'link_look' AND at < ?", (at,))

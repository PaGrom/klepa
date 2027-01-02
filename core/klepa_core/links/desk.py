"""`links_look` (#737): the turn that asks waits here until the page was looked at and read, and gets what it is.

All looks of a turn share one time, and one page is opened at a time. What comes back is Core's own words and, apart
from them, the site's. No refusal, log or event here holds an address or a question, and a question is not kept."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from ..aio import sleep_or_stop
from ..db import transaction
from ..events import EventLog
from ..host.tools import ToolRefused
from .look import Look, look
from .rule import Address, one_time, read
from .sent import MAX_LINKS

log = logging.getLogger(__name__)
DAY = 86_400.0
DAY_LIMIT = 30  # looks for one person
QUESTION_CHARS = 200
LOOK_SECONDS = 15.0  # for all looks of a turn, from its first; the plugin gives a tool up after 55 (mcp.ts)
RUNS_KEPT = 100  # attempts of turns whose looks are remembered: far more than can be on at a time
FORGET_EVERY = 3600.0
KEEP_DAYS = 30

SAVING = "If they save the link, write in a few words what it is beside the address. Answer once, in your own words."
ASK = (
    "Say so in your one answer. If they save the link, save it, and ask in the same answer for two or three words on "
    "what it is."
)
# told here, not in every prompt (#1267): only who looks needs it, and sees from it that it was another link
BARE = "a bare name beside a full address is not counted."
ONE_TIME = "This link looks as if it was made for one person or one use, so Klepa does not open it."
_ENDED = {  # no site's name: of a forwarded link it is a stranger's words, and these count as none
    "nothing": "Nothing can be seen there without a sign-in, or nothing that says what it is.",
    "shut": "The site did not let Klepa in: it opens this page to no program, or only to who is signed in.",
    "gone": "The site says that there is no page at this address, or none any more.",
    "unreachable": "The page did not open: no answer came that Klepa can read.",
    "refused": "The page did not open.",
    "file": "There is a file at this address, not a page: Klepa does not open these.",
    "one_time": ONE_TIME,
    "busy": "There was no time to look at the page.",
    "failed": "Klepa could not look at the page.",
    "paused": "Klepa does not look at links now.",
    "off": "Klepa does not look at links now.",
}


class Asked(Protocol):
    def of(self, person_id: str, telegram_id: int, chat_id: int, row_id: int) -> list[str]: ...


@dataclass(frozen=True)
class Said:
    text: str  # Core's words
    outside: str = field(default="", repr=False)  # the site's, which go under the heading of outside text, last


@dataclass
class _Run:
    until: float
    links: set[int] = field(default_factory=set)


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
        read: Callable[[int, str, Look, str | None, float], Awaitable[tuple[str, str]]],
        look: Callable[..., Awaitable[Look]] = look,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.asked, self.events = conn, asked, events
        self.people = {person: telegram_id for telegram_id, person in members.items()}
        self.has = has  # may this person have links looked at now?
        self.paused = paused
        self.forbidden = forbidden
        self.read = read  # LinkReader.read: the look, the person, the page, the question, until when
        self.look = look
        self.clock = clock
        self._runs: dict[str, _Run] = {}
        self._opening = asyncio.Lock()  # one page at a time
        self._started = False

    async def ask(self, person_id: str, chat_id: int, row_id: int, attempt: str, args: dict[str, Any]) -> Said:
        """What the link is, or why that is not known; ToolRefused when there is no look at all."""
        link, question = int(args["link"]), str(args.get("question") or "").strip() or None
        if len(question or "") > QUESTION_CHARS:
            raise ToolRefused(f"question: at most {QUESTION_CHARS} characters.", reason="link question")
        if not 1 <= link <= MAX_LINKS:
            raise ToolRefused(f"link: a number from 1 to {MAX_LINKS}.", reason="link number")
        run = self._runs.get(attempt)
        if run is not None and link in run.links:  # a turn tried again is another attempt: it was told nothing
            raise ToolRefused(
                "You have looked at this link in this turn. Answer from what you were told.", reason="link again"
            )
        address, links = self._address(person_id, chat_id, row_id, link)
        which = f"Link {link} of {links}; {BARE}"
        look_id = self._open(person_id, chat_id, row_id, link, address)
        if run is None:
            run = self._runs[attempt] = _Run(self.clock() + LOOK_SECONDS)
            for old in list(self._runs)[:-RUNS_KEPT]:
                del self._runs[old]
        run.links.add(link)
        ending, said = "stopped", Said("")
        try:
            ending, outside = await self._looked(look_id, person_id, address, question, run.until)
            said = Said(f"{which} {SAVING}", outside) if ending == "ok" else Said(f"{which} {_ENDED[ending]} {ASK}")
        finally:  # also when the turn was cut
            self._end(look_id, ending)
        return said

    def _address(self, person_id: str, chat_id: int, row_id: int, link: int) -> tuple[Address, int]:
        """Which address the number means, and how many there are."""
        links = self.asked.of(person_id, self.people[person_id], chat_id, row_id)
        if not links:
            raise ToolRefused(f"Core knows no link in this message. {ASK}", reason="link none")
        if link > len(links):
            raise ToolRefused(f"There is no link {link}: Core knows of {len(links)}; {BARE}", reason="link number")
        address = read(links[link - 1])
        if address is None or address.host in {host.lower().removesuffix(".") for host in self.forbidden}:
            raise ToolRefused(f"Klepa does not open this address. {ASK}", reason="link refused")
        if one_time(address):
            raise ToolRefused(f"{ONE_TIME} {ASK}", reason="link one time")
        return address, len(links)

    def _open(self, person_id: str, chat_id: int, row_id: int, link: int, address: Address) -> int:
        """The look's row: the message's own from before, when its turn runs again."""
        now = self.clock()
        day = self.conn.execute(
            "SELECT COUNT(*) FROM link_look WHERE person_id = ? AND created_at > ? "
            "AND NOT (host_message_id = ? AND link = ?)",
            (person_id, now - DAY, row_id, link),
        ).fetchone()[0]
        if day >= DAY_LIMIT:
            raise ToolRefused(
                f"Klepa has looked at {DAY_LIMIT} links for them since yesterday. {ASK}", reason="link day"
            )
        row = self.conn.execute(
            "INSERT INTO link_look(person_id, chat_id, host_message_id, link, address, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(host_message_id, link) DO UPDATE SET address = excluded.address, "
            "created_at = excluded.created_at, ended_at = NULL, ending = NULL RETURNING id",
            (person_id, chat_id, row_id, link, address.url, now),
        ).fetchone()
        return int(row["id"])

    async def _looked(
        self, look_id: int, person_id: str, address: Address, question: str | None, until: float
    ) -> tuple[str, str]:
        """How it ended, and what the page says, with whose it is, when that is "ok"."""
        try:
            async with asyncio.timeout(max(0.0, until - self.clock())), self._opening:
                if self.paused():
                    return "paused", ""
                if not self.has(person_id):
                    return "off", ""
                seen = await self.look(address.url, question=question, events=self.events, forbidden=self.forbidden)
            if seen.ending != "ok":
                return seen.ending, ""
            ending, text = await self.read(look_id, person_id, seen, question, until)
            return ending, f"{seen.site} says: {text}" if ending == "ok" else ""
        except TimeoutError:
            return "busy", ""
        except Exception as exc:  # the turn goes on; and never its words, which may hold the address
            log.warning("a look at a link failed: %s", type(exc).__name__)
            return "failed", ""

    def _end(self, look_id: int, ending: str) -> None:
        try:
            self.conn.execute(
                "UPDATE link_look SET ending = ?, ended_at = ? WHERE id = ?", (ending, self.clock(), look_id)
            )
        except sqlite3.Error as exc:  # what was read is told all the same; the next start ends the row
            log.warning("the end of a look was not written: %s", type(exc).__name__)

    async def run(self, stop: asyncio.Event) -> None:
        """The addresses go after a day, also when nobody asks for a look."""
        if not self._started:  # not when an error starts the loop anew: a look may be on
            self.conn.execute(
                "UPDATE link_look SET ending = 'stopped', ended_at = ?, question = NULL WHERE ended_at IS NULL",
                (self.clock(),),
            )
            self._started = True
        while not stop.is_set():
            forget_addresses(self.conn, now=self.clock())
            await sleep_or_stop(stop, FORGET_EVERY)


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

"""Channel mode (v3 phase 1b-6): what the plugin masks in every model request.

OpenClaw tells the model who writes: `{"sender":{"id":"<id>","name":"<first> <last>","username":"<username>"}}`, and
the chat as `telegram:<id>` (the 1b-6 live capture). The provider must not see a member's Telegram id, username or
last name (spec §6, §13); first names go through, as the owner chose. No hook carries the last name alone, so Core
reads each member's from the Bot API (`getChat`) at start and every hour, and hands the table to the plugin in every
heartbeat answer. The plugin replaces each id and username with the member's stand-in, the last name's forms with a
stand-in of its own, and maps them back on the way out. A member whose chat cannot be read keeps what was read
before. There is no table until every member was read once (a table of ids alone would open the plugin's gate with
last names unmasked), and an unread member is asked again every half minute. A chat Telegram does not know (a member
who never wrote the bot) is read as one with no names.

A member who left stays in the table (#703): old conversations, notes and facts name them still. Telegram is not asked
about them; the names they were read with go as past ones, which never take a current member's.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Protocol

from ..aio import sleep_or_stop
from ..alerts import Alerts
from ..config import Member
from ..events import EventLog
from ..telegram.client import Ambiguous, BadRequest, NotSent
from . import standins

log = logging.getLogger(__name__)

REFRESH_SECONDS = 3600.0
RETRY_SECONDS = 30.0  # while a member was never read
CALL_SECONDS = 10.0
UNREAD_ALERT_AFTER = 4  # rounds, half a minute apart: a start that is slow is no news to the owner


class ChatReader(Protocol):
    async def call(self, method: str, params: dict[str, Any], *, timeout: float) -> Any: ...


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


class Masks:
    def __init__(
        self,
        members: Iterable[Member],
        api: ChatReader,
        events: EventLog,
        *,
        alerts: Alerts | None = None,
        conn: sqlite3.Connection | None = None,
        roots: tuple[Path, ...] = (),
    ) -> None:
        """With core.db (#494), each member's stand-in is their stored index (standins.py), never renumbered, and every
        form they were read with is kept; `roots` hold the gateway's agents and workspaces, whose indexes stay taken.
        Without it (tests), members are numbered by Telegram id."""
        self.members = sorted(members, key=lambda member: member.telegram_id)
        self.api = api
        self.events = events
        self.alerts = alerts
        self._unread = 0  # rounds in a row with a member's chat not read
        self.conn = conn
        self.roots = roots
        self.read: dict[int, tuple[str, str]] = {}  # telegram id -> (last name, username)
        # worked out by each refresh, as table() runs every heartbeat: person id -> index, and the forms read before
        # with core.db, none until assign() succeeded: an order could name the wrong person
        self.indexes: dict[str, int] | None = (
            None if conn is not None else {member.person_id: k for k, member in enumerate(self.members, start=1)}
        )
        self.past: dict[str, dict[str, list[str]]] = {}
        self.gone: list[tuple[Member, int]] = []  # who left, with their index

    async def refresh(self) -> None:
        unread = reached = False
        for member in self.members:
            try:
                chat = await self.api.call("getChat", {"chat_id": member.telegram_id}, timeout=CALL_SECONDS)
            except BadRequest:  # a chat Telegram does not know: no names to mask, unless some were read before
                self.read.setdefault(member.telegram_id, ("", ""))
                reached = True
                continue
            except Exception as exc:  # the Bot API is away or refuses: keep what was read before
                log.warning("getChat failed: %s", type(exc).__name__)
                unread = True
                reached = reached or not isinstance(exc, (NotSent, Ambiguous))
                continue
            reached = True
            chat = chat if isinstance(chat, dict) else {}
            self.read[member.telegram_id] = (_text(chat.get("last_name")), _text(chat.get("username")))
            if self.conn is not None:
                standins.see(self.conn, member.person_id, *self.read[member.telegram_id], time.time())
        self._unread = self._unread + 1 if unread else 0
        if self._unread == 1:
            self.events.log("names_unread", None)
        # only while Telegram itself is there: a word of a network that was away would come once it is back, and wrong
        if reached and self._unread >= UNREAD_ALERT_AFTER and not self.complete() and self.alerts is not None:
            self.alerts.raise_("names_unread")  # no table: every turn is refused until it comes (#349)
        if self.conn is not None:
            taken = standins.taken_on_disk(*self.roots)
            indexes = standins.assign(self.conn, self.members, taken=taken)
            self.gone = standins.gone(self.conn, self.members, taken=taken)
            self.past = standins.forms(self.conn)
            self.indexes = indexes  # last: the table is served once all of it is there

    def next_wait(self) -> float:
        return REFRESH_SECONDS if self.complete() else RETRY_SECONDS

    def complete(self) -> bool:
        return all(member.telegram_id in self.read for member in self.members)

    def table(self) -> list[dict[str, Any]] | None:
        """Each member's id, stand-in (`member<k>`), name in Klepa, last name and username, and the last names and
        usernames they were read with before; then who left, by the past ones alone. None until every member was read
        once."""
        if not self.complete() or self.indexes is None:
            return None
        past = self.past
        rows = []
        for member, k in [*((member, self.indexes[member.person_id]) for member in self.members), *self.gone]:
            last_name, username = self.read.get(member.telegram_id, ("", ""))
            seen = past.get(member.person_id, {})
            rows.append(
                {
                    "id": str(member.telegram_id),
                    "stand_in": f"member{k}",
                    "name": member.name,
                    "last_name": last_name,
                    "username": username,
                    "last_names": [form for form in seen.get("last_name", []) if form != last_name],
                    "usernames": [form for form in seen.get("username", []) if form != username],
                }
            )
        return rows

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.refresh()
            await sleep_or_stop(stop, self.next_wait())

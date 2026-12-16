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
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import Any, Protocol

from ..aio import sleep_or_stop
from ..config import Member
from ..events import EventLog
from ..telegram.client import BadRequest

log = logging.getLogger(__name__)

REFRESH_SECONDS = 3600.0
RETRY_SECONDS = 30.0  # while a member was never read
CALL_SECONDS = 10.0


class ChatReader(Protocol):
    async def call(self, method: str, params: dict[str, Any], *, timeout: float) -> Any: ...


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


class Masks:
    def __init__(self, members: Iterable[Member], api: ChatReader, events: EventLog) -> None:
        self.members = sorted(members, key=lambda member: member.telegram_id)
        self.api = api
        self.events = events
        self.read: dict[int, tuple[str, str]] = {}  # telegram id -> (last name, username)

    async def refresh(self) -> None:
        unread = False
        for member in self.members:
            try:
                chat = await self.api.call("getChat", {"chat_id": member.telegram_id}, timeout=CALL_SECONDS)
            except BadRequest:  # a chat Telegram does not know: no names to mask, unless some were read before
                self.read.setdefault(member.telegram_id, ("", ""))
                continue
            except Exception as exc:  # the Bot API is away or refuses: keep what was read before
                log.warning("getChat failed: %s", type(exc).__name__)
                unread = True
                continue
            chat = chat if isinstance(chat, dict) else {}
            self.read[member.telegram_id] = (_text(chat.get("last_name")), _text(chat.get("username")))
        if unread:
            self.events.log("names_unread", None)

    def next_wait(self) -> float:
        return REFRESH_SECONDS if self.complete() else RETRY_SECONDS

    def complete(self) -> bool:
        return all(member.telegram_id in self.read for member in self.members)

    def table(self) -> list[dict[str, str]] | None:
        """Each member's id, stand-in (`member<k>`, k by Telegram id), name in Klepa, last name and username; None
        until every member was read once."""
        if not self.complete():
            return None
        rows = []
        for k, member in enumerate(self.members, start=1):
            last_name, username = self.read.get(member.telegram_id, ("", ""))
            rows.append(
                {
                    "id": str(member.telegram_id),
                    "stand_in": f"member{k}",
                    "name": member.name,
                    "last_name": last_name,
                    "username": username,
                }
            )
        return rows

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.refresh()
            await sleep_or_stop(stop, self.next_wait())

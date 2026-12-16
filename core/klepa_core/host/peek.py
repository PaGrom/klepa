"""One-bot channel mode (v3 1b-7b, #322): the owner's System tab while OpenClaw's channel is closed.

In channel mode only OpenClaw polls the family bot. While its channel is closed (the gateway down or stopped, STARTING,
a repair) nothing does, and the owner's Status and Resume presses and texts in the System tab would wait at Telegram.
So Core peeks: `getUpdates` with no offset, which confirms nothing, so every update stays for OpenClaw. Of what it sees,
Core takes only the owner's presses and texts in the System tab, through the channel intake as if the plugin had
handed them over. The intake journals each under the id the plugin's delivery would give it, so OpenClaw's later
delivery of the same update changes nothing.

A peek runs only while the gate has confirmed the channel closed, and under the gate's lock, which the gate's `open`
takes before it writes the token: the channel never opens while a peek asks Telegram, and two pollers never share the
token (Telegram would answer 409).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from typing import Any, Protocol

from ..topics import SERVICE, topic_purpose
from .intake import ChannelIntake, press_update_id, synthetic_update_id

PEEK_EVERY_SECONDS = 3.0
PEEK_WINDOW = 100  # Telegram's most per getUpdates: with no offset, always the oldest unconfirmed ones


class _Gate(Protocol):
    is_open: bool
    quiet: bool
    lock: asyncio.Lock


class _Api(Protocol):
    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]: ...

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> None: ...


class _Events(Protocol):
    def log(self, kind: str, data: dict[str, Any] | None = None) -> None: ...


class ServicePeek:
    def __init__(
        self,
        gate: _Gate,
        api: _Api,
        intake: ChannelIntake,
        owner: int,
        topics: sqlite3.Connection,
        events: _Events,
        *,
        every: float = PEEK_EVERY_SECONDS,
    ) -> None:
        self.gate = gate
        self.api = api
        self.intake = intake
        self.owner = owner
        self.topics = topics  # Klepa's tabs, beside the inbound journal
        self.events = events
        self.every = every

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.tick()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self.every)

    async def tick(self) -> int:
        """Peek once, if the channel is closed for sure; how many of the owner's System-tab updates were taken."""
        if self.gate.is_open or not self.gate.quiet:
            return 0
        async with self.gate.lock:
            if self.gate.is_open or not self.gate.quiet:
                return 0
            try:
                updates = await self.api.get_updates(None, 0)  # no offset: nothing is confirmed
            except Exception as exc:  # the next tick tries again
                self.events.log("service_peek_failed", {"error": type(exc).__name__})
                return 0
        if len(updates) >= PEEK_WINDOW:  # the owner's newer updates may lie past the window until OpenClaw polls
            self.events.log("service_peek_full", {"seen": len(updates)})
        taken = 0
        for update in updates:
            if isinstance(update, dict) and await self._take(update):
                taken += 1
        if taken:
            self.events.log("service_peeked", {"taken": taken})
        return taken

    async def _take(self, update: dict[str, Any]) -> bool:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return await self._press(callback)
        message = update.get("message")
        if isinstance(message, dict) and isinstance(update.get("update_id"), int):
            return await self._text(int(update["update_id"]), message)
        return False

    def _system_tab(self, message: dict[str, Any], sender: object) -> int | None:
        """The System tab's thread, when the message is the owner's own chat's, in that tab, and from the owner."""
        chat = (message.get("chat") or {}).get("id")
        thread = message.get("message_thread_id") if message.get("is_topic_message") is True else None
        if sender != self.owner or chat != self.owner or not isinstance(thread, int):
            return None
        return thread if topic_purpose(self.topics, self.owner, thread) == SERVICE else None

    async def _press(self, callback: dict[str, Any]) -> bool:
        message = callback.get("message") or {}
        callback_id, data = callback.get("id"), callback.get("data")
        thread = self._system_tab(message, (callback.get("from") or {}).get("id"))
        if thread is None or not isinstance(callback_id, str) or not isinstance(data, str):
            return False
        if self.intake.journal.get(press_update_id(self.owner, callback_id)) is not None:
            return False  # taken at an earlier peek: Telegram gives it again until somebody confirms it
        with contextlib.suppress(Exception):  # OpenClaw, which would answer it, is down: the spinner stops
            await self.api.answer_callback_query(callback_id)
        facts = {
            "callback_id": callback_id,
            "data": data,
            "sender_id": str(self.owner),
            "chat_id": str(self.owner),
            "message_id": str(message["message_id"]) if isinstance(message.get("message_id"), int) else None,
            "thread_id": str(thread),
        }
        return await self.intake.press(facts)

    async def _text(self, update_id: int, message: dict[str, Any]) -> bool:
        text, message_id = message.get("text"), message.get("message_id")
        thread = self._system_tab(message, (message.get("from") or {}).get("id"))
        if thread is None or not isinstance(text, str) or not isinstance(message_id, int):
            return False
        # journaled under the id the plugin's delivery always finds: the plugin names the real update id only while it
        # remembers the update, and the intake looks for this one first (review of 1b-7b-3, M1)
        if self.intake.journal.get(synthetic_update_id(self.owner, message_id)) is not None:
            return False
        date = message.get("date")
        facts = {
            "sender_id": str(self.owner),
            "chat_id": str(self.owner),
            "message_id": str(message_id),
            "text": text,
            "date": date * 1000 if isinstance(date, int) else None,
            "thread_id": str(thread),
        }
        await self.intake.dispatch(facts)
        return True

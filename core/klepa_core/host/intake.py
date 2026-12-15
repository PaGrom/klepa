"""Channel mode (v3 phase 1b-2): a message OpenClaw read from the family bot enters Core.

OpenClaw polls Telegram in channel mode, so Core learns of a person's message only from the adapter's before_dispatch.
Core rebuilds the update Telegram sent, journals it, and runs its own gatekeeper on it: members, strangers, commands,
unknown topics and the cancel word keep v2's rules. A member's text becomes a host_message, which is the message's
ledger row: one row per (chat, message id), claimed by the one run that answers it (TurnRegistry).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..buttons import button_id
from ..gatekeeper.service import Gatekeeper
from ..journal import InboundJournal
from ..topics import topic_purpose
from .adapter import as_id
from .answers import ANSWER
from .queue import HostQueue

# A message's own update id when OpenClaw gave none: negative, so it never meets one of Telegram's, and one per message.
SYNTHETIC_BASE = 2**62


def synthetic_update_id(chat_id: int, message_id: int) -> int:
    return -1 - (chat_id * 10_000_000 + message_id) % SYNTHETIC_BASE


def press_update_id(chat_id: int, callback_id: str) -> int:
    """A press's own update id: below every message's synthetic one, and one per chat's Telegram callback (1b-3)."""
    digest = int.from_bytes(hashlib.sha256(f"{chat_id}:{callback_id}".encode()).digest()[:8], "big")
    return -SYNTHETIC_BASE - 1 - digest % (SYNTHETIC_BASE // 2)


def press_update(
    update_id: int, callback_id: str, data: str, sender: int, chat: int, message_id: int | None, thread: int | None
) -> dict[str, Any]:
    """The callback_query Telegram sent OpenClaw, as far as the gatekeeper reads one."""
    message: dict[str, Any] = {"message_id": message_id, "chat": {"id": chat, "type": "private"}}
    if thread is not None:
        message |= {"message_thread_id": thread, "is_topic_message": True}
    callback = {"id": callback_id, "from": {"id": sender, "is_bot": False}, "message": message, "data": data}
    return {"update_id": update_id, "callback_query": callback | {"chat_instance": ""}}


def thread_of_session(session_key: object, chat: int) -> int | None:
    """The topic of OpenClaw's session agent:main:telegram:direct:<chat>:thread:<chat>:<topic>, if it is one."""
    parts = session_key.split(":") if isinstance(session_key, str) else []
    if len(parts) == 8 and parts[5] == "thread" and parts[6] == str(chat) and parts[7].isdigit():
        return int(parts[7])
    return None


class ChannelIntake:
    def __init__(
        self,
        gatekeeper: Gatekeeper,
        journal: InboundJournal,
        queue: HostQueue,
        *,
        clock: Callable[[], float] = time.time,
        holding: Callable[[], bool] = lambda: False,
    ) -> None:
        self.gatekeeper = gatekeeper
        self.journal = journal
        self.queue = queue
        self.clock = clock
        self.holding = holding  # the owner paused Klepa: Core answers, and the message waits for Resume (1b-3)
        self._lock = asyncio.Lock()  # one message at a time through the gatekeeper, as its own loop takes them

    async def dispatch(self, facts: dict[str, Any]) -> bool:
        """True: handled, no turn (Core answered, or nobody may be); False: the turn goes on to the gate, which admits
        it only with this message's ledger row."""
        sender, chat, message_id = (
            as_id(facts.get("sender_id")),
            as_id(facts.get("chat_id")),
            as_id(facts.get("message_id")),
        )
        text = facts.get("text")
        if sender is None or chat is None or message_id is None or not isinstance(text, str):
            # nothing to answer or to give a turn: told, so a change in OpenClaw's facts is seen (the test Klepa's
            # topics, 2026-12-15: <chat>:topic:<topic> left every message unread)
            missing = [
                name for name, value in (("sender", sender), ("chat", chat), ("message", message_id)) if value is None
            ]
            self.gatekeeper.events.log("channel_dispatch_unread", {"missing": missing or ["text"]})
            return True
        if as_id(facts.get("thread_id")) is None:  # the plugin's memory of the update may be gone: the session says,
            # for a topic Klepa made (a plain reply's thread id makes a thread session too)
            thread = thread_of_session(facts.get("session_key"), chat)
            if thread is not None and topic_purpose(self.journal.conn, chat, thread) is not None:
                facts = facts | {"thread_id": thread}
        update_id = as_id(facts.get("update_id"))
        if update_id is None or not self._same(update_id, chat, message_id):
            update_id = synthetic_update_id(chat, message_id)
        async with self._lock:
            if self.journal.get(update_id) is None:
                self.journal.append_batch([self._update(update_id, chat, sender, message_id, text, facts)], self._now())
            if self.journal.state(update_id) == "new":
                await self.gatekeeper.process(update_id, self.journal.get(update_id) or {})
            row = self.queue.conn.execute(
                "SELECT id FROM host_message WHERE chat_id = ? AND message_id = ? AND kind = 'text' "
                "AND answered_at IS NULL AND missed_at IS NULL",  # told lost: the person sends it again
                (chat, message_id),
            ).fetchone()
            if row is None:
                return True
            if self.holding():  # paused: no turn; the hold reply now, and the replay after Resume (spec §7)
                self.queue.conn.execute(
                    "UPDATE host_message SET spooled_at = COALESCE(spooled_at, ?) WHERE id = ?", (self.clock(), row[0])
                )
                return True
            # the run's prompt is this text: its digest pairs the run with this row, as v2's serving does
            self.queue.handed_over(int(row[0]), text)
            return False

    async def press(self, facts: dict[str, Any]) -> bool:
        """Channel mode (1b-3): a press of Core's button, which the plugin took from OpenClaw, goes through the
        gatekeeper as the callback_query Telegram sent: its press path checks the button's row, chat, message and
        expiry, and Core answers through its outbox. OpenClaw already answered the callback itself. Always True: a
        press never reaches the model."""
        callback_id, data = facts.get("callback_id"), facts.get("data")
        sender, chat = as_id(facts.get("sender_id")), as_id(facts.get("chat_id"))
        if not isinstance(callback_id, str) or not callback_id or not isinstance(data, str):
            return True
        if sender is None or chat is None:
            return True
        if self._quick_answer(data):
            # a quick answer from before the switch: its text has no turn to go to in channel mode (review of 1b-3)
            return True
        message_id = as_id(facts.get("message_id"))
        if message_id is None:  # an old bare button: OpenClaw lost the press's message, so it is the button's own
            message_id = self._button_message(data)
        update_id = press_update_id(chat, callback_id)
        update = press_update(update_id, callback_id, data, sender, chat, message_id, as_id(facts.get("thread_id")))
        async with self._lock:
            if self.journal.get(update_id) is None:
                self.journal.append_batch([update], self._now())
            if self.journal.state(update_id) == "new":
                await self.gatekeeper.process(update_id, self.journal.get(update_id) or {})
        return True

    async def settle(self) -> None:
        """At the start: updates journaled but left 'new' by a stop or a failure go through the gatekeeper, as the
        poller's start does in fake_api mode (review of 1b-3, I4)."""
        async with self._lock:
            await self.gatekeeper.process_pending()

    def _quick_answer(self, data: str) -> bool:
        row = self.queue.conn.execute("SELECT action FROM button_action WHERE id = ?", (button_id(data),)).fetchone()
        return row is not None and str(row[0]).startswith(ANSWER)

    def _button_message(self, data: str) -> int | None:
        """The message that carries the button `data` names (ruling of 1b-3: its id is 128 random bits)."""
        row = self.queue.conn.execute(
            "SELECT o.telegram_message_id FROM button_action b JOIN outbound o ON o.idempotency_key = b.outbound_key "
            "WHERE b.id = ?",
            (button_id(data),),
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def _same(self, update_id: int, chat: int, message_id: int) -> bool:
        """The journal has no other message under this update id (a restore may bring back an older journal)."""
        known = (self.journal.get(update_id) or {}).get("message")
        if not isinstance(known, dict):
            return True
        return known.get("message_id") == message_id and (known.get("chat") or {}).get("id") == chat

    def _now(self) -> str:
        return datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _update(
        self, update_id: int, chat: int, sender: int, message_id: int, text: str, facts: dict[str, Any]
    ) -> dict[str, Any]:
        """The update as Telegram sent it to OpenClaw, as far as the gatekeeper reads one."""
        date = facts.get("date")
        seconds = date // 1000 if isinstance(date, int) and not isinstance(date, bool) else int(self.clock())
        message: dict[str, Any] = {
            "message_id": message_id,
            "date": seconds,
            "chat": {"id": chat, "type": "private"},  # OpenClaw takes no group (groupPolicy disabled)
            "from": {"id": sender, "is_bot": False},
        }
        if facts.get("media") is not True:  # a file, a voice note, a sticker: none Core can read yet (1b-5)
            message["text"] = text
        thread = as_id(facts.get("thread_id"))
        if thread is not None:
            message |= {"message_thread_id": thread, "is_topic_message": True}
        return {"update_id": update_id, "message": message}

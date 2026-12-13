"""Topics in the family bot's private chats (docs/architecture.md: Topics).

Telegram gives a bot's private chats tabs (Bot API 9.3). Core turns the mode on once and keeps one topic per member
chat for the conversation; every send of the family bot goes there. The ids live in the inbound journal's file: a
restore swaps core.db for a snapshot up to a day old, and the Bot API cannot list a private chat's topics, so ids kept
in core.db would be forgotten and every tab made again.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from .events import EventLog
from .telegram.client import Ambiguous, NotSent, TelegramError

if TYPE_CHECKING:
    from .telegram.client import BotApi

CHAT = "chat"  # the conversation's topic


class Topics:
    def __init__(
        self, conn: sqlite3.Connection, api: BotApi, names: dict[str, str], members: set[int], events: EventLog
    ) -> None:
        self.conn = conn
        self.api = api
        self.names = names
        self.members = members  # a member's private chat has her Telegram id
        self.events = events
        self.enabled = False
        conn.execute(
            """CREATE TABLE IF NOT EXISTS topic (
                chat_id INTEGER NOT NULL, purpose TEXT NOT NULL, thread_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, purpose))"""
        )
        conn.execute("CREATE TABLE IF NOT EXISTS topic_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    async def start(self) -> bool:
        """Turn topic mode on once per installation; after that only read it, so the owner may turn it off."""
        if self.conn.execute("SELECT 1 FROM topic_state WHERE key = 'turned_on'").fetchone() is None:
            await self.api.call(
                "setMySettings", {"has_topics_enabled": True, "allows_users_to_create_topics": False}, timeout=30
            )
            self.conn.execute("INSERT OR REPLACE INTO topic_state(key, value) VALUES ('turned_on', '1')")
            self.events.log("topics_turned_on")
        me = await self.api.get_me()
        self.enabled = me.get("has_topics_enabled") is True
        return self.enabled

    async def thread(self, chat_id: int, purpose: str = CHAT) -> int | None:
        """The chat's topic for `purpose`, made the first time it is needed; None sends without one."""
        if not self.enabled or chat_id not in self.members:
            return None
        row = self.conn.execute(
            "SELECT thread_id FROM topic WHERE chat_id = ? AND purpose = ?", (chat_id, purpose)
        ).fetchone()
        if row is not None:
            return int(row[0])
        try:
            made = await self.api.call(
                "createForumTopic", {"chat_id": chat_id, "name": self.names[purpose]}, timeout=30
            )
        except (TelegramError, NotSent, Ambiguous) as exc:  # a blocked bot, say: the send goes without a topic
            self.events.log("topic_create_failed", {"purpose": purpose, "error": type(exc).__name__})
            return None
        thread = made.get("message_thread_id") if isinstance(made, dict) else None
        if not isinstance(thread, int):
            self.events.log("topic_create_failed", {"purpose": purpose, "error": "no thread id"})
            return None
        self.conn.execute(
            "INSERT OR REPLACE INTO topic(chat_id, purpose, thread_id) VALUES (?, ?, ?)", (chat_id, purpose, thread)
        )
        self.events.log("topic_made", {"purpose": purpose})
        return thread

    def forget(self, chat_id: int, thread_id: int) -> None:
        """The topic is gone (deleted in Telegram): the next send makes it again."""
        self.conn.execute("DELETE FROM topic WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id))
        self.events.log("topic_lost")

    def purpose_of(self, chat_id: int, thread_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT purpose FROM topic WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id)
        ).fetchone()
        return str(row[0]) if row is not None else None

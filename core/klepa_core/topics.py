"""Topics in the family bot's private chats (docs/architecture.md: Topics).

Telegram gives a bot's private chats tabs (Bot API 9.3). Core turns the mode on once and keeps one topic per member
chat for the conversation; every send of the family bot goes there. The ids live in the inbound journal's file: a
restore swaps core.db for a snapshot up to a day old, and the Bot API cannot list a private chat's topics, so ids kept
in core.db would be forgotten and every tab made again.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from .aio import sleep_or_stop, until_stopped
from .events import EventLog
from .telegram.client import Ambiguous, BadRequest, Conflict, NotSent, TelegramError, TooManyRequests, Unauthorized

if TYPE_CHECKING:
    from .telegram.client import BotApi

CHAT = "chat"  # the conversation's topic
SERVICE = "service"  # the owner's System tab, in one-bot mode
# a tab's icon from Telegram's set (getForumTopicIconStickers), so its name needs no emoji (the owner, 2026-12-13)
ICONS = {CHAT: "\U0001f4ac", SERVICE: "\U0001f916"}
START_RETRY_SECONDS = 60.0  # a start that timed out is tried again on a send after this; one refused at once, at once
START_FIRST_RETRY_SECONDS = (
    2.0  # and on its own, from this, doubling up to the above (the Bot API server may be starting)
)


def tab_of(conn: sqlite3.Connection, chat_id: int) -> int | None:
    """Klepa's own tab in the chat, where the conversation goes on; None when the chat has no tabs."""
    try:
        row = conn.execute("SELECT thread_id FROM topic WHERE chat_id = ? AND purpose = ?", (chat_id, CHAT)).fetchone()
    except sqlite3.OperationalError:  # an install that never had tabs has no such table
        return None
    return None if row is None else int(row[0])


def threads_of(conn: sqlite3.Connection, chat_id: int) -> list[int]:
    """Every topic Klepa made in the chat."""
    try:
        return [int(row[0]) for row in conn.execute("SELECT thread_id FROM topic WHERE chat_id = ?", (chat_id,))]
    except sqlite3.OperationalError:
        return []


def topic_purpose(conn: sqlite3.Connection, chat_id: int, thread_id: int) -> str | None:
    """What Klepa made the chat's topic for, or None: not Klepa's topic, or no topics were ever made."""
    try:
        row = conn.execute(
            "SELECT purpose FROM topic WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return str(row[0]) if row is not None else None


def kept_thread(conn: sqlite3.Connection, chat_id: int, thread_id: int | None) -> int | None:
    """The topic a message was written in; None for Klepa's own tab when it was deleted since: its conversation is the
    chat's, and goes on there or in the tab Klepa has now (#719)."""
    if thread_id is None:
        return None
    try:
        gone = conn.execute("SELECT 1 FROM topic_state WHERE key = ?", (_gone_key(chat_id, thread_id),)).fetchone()
    except sqlite3.OperationalError:
        return thread_id
    return thread_id if gone is None else None


def _gone_key(chat_id: int, thread_id: int) -> str:
    return f"gone:{chat_id}:{thread_id}"


def _no_chat(exc: BadRequest) -> bool:
    """The bot has no chat with the person yet: nothing is wrong with the tabs."""
    description = exc.description.lower()
    return "chat not found" in description or "peer_id_invalid" in description


class Topics:
    def __init__(
        self,
        conn: sqlite3.Connection,
        api: BotApi,
        names: dict[str, str],
        members: set[int],
        events: EventLog,
        *,
        tabbed: set[int] | None = None,
    ) -> None:
        self.conn = conn
        self.api = api
        self.names = names
        self.members = members  # a member's private chat has her Telegram id
        # the chats that get tabs; None: every member's. One-bot mode tabs the owner's chat only (the owner,
        # 2026-12-17): the others stay a plain chat, and a tab made there before is left in Telegram (deleting it
        # deletes its messages), only no longer used
        self.tabbed = tabbed
        self.events = events
        self.enabled = False
        self.started = False  # Telegram answered once this run: `enabled` is what it said
        self.on_refused: Callable[[str], None] | None = None  # Telegram would not turn tabs on, or make one: tell
        self.retry_after = START_RETRY_SECONDS
        self.clock: Callable[[], float] = time.monotonic
        self._next_start = 0.0
        self._told_to_wait = 0.0  # Telegram's own "not before": the start's retries on their own keep it too
        self._start_lock = asyncio.Lock()
        self._make_after: dict[int, float] = {}  # chat -> when Telegram lets a tab be asked for again
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._icons: dict[str, str] | None = None  # emoji -> custom emoji id, read once a run (once it answers)
        self.renaming: asyncio.Task[None] | None = None  # the start's renames, in the background
        conn.execute(
            """CREATE TABLE IF NOT EXISTS topic (
                chat_id INTEGER NOT NULL, purpose TEXT NOT NULL, thread_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, purpose))"""
        )
        conn.execute("CREATE TABLE IF NOT EXISTS topic_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        for (chat,) in conn.execute("SELECT DISTINCT chat_id FROM topic").fetchall():
            if not self.tabs(int(chat)):  # a tab made under the rule before is no tab of Klepa's any more (#393)
                conn.execute("DELETE FROM topic WHERE chat_id = ?", (chat,))

    async def start(self) -> bool:
        """Turn topic mode on once per installation; after that only read it, so the owner may turn it off.
        Raises what Telegram raised; a first turn-on that getMe does not show calls `on_refused`."""
        first = self.conn.execute("SELECT 1 FROM topic_state WHERE key = 'turned_on'").fetchone() is None
        if first:
            await self.api.call(
                "setMySettings", {"has_topics_enabled": True, "allows_users_to_create_topics": False}, timeout=30
            )
        me = await self.api.get_me()
        if first:
            self.conn.execute("INSERT OR REPLACE INTO topic_state(key, value) VALUES ('turned_on', '1')")
            self.events.log("topics_turned_on")
        self.enabled = me.get("has_topics_enabled") is True
        self.started = True
        if first and not self.enabled:  # asked and answered, yet off: refused, not the owner's choice
            self._refused("refused")
        if self.enabled and self.renaming is None:  # one round trip a tab: the start does not wait for them
            self.renaming = asyncio.create_task(self._rename())
        return self.enabled

    async def _rename(self) -> None:
        try:
            await self._rename_all()
        except Exception as exc:  # Core stopped under it (a closed session or database): the next start renames
            self.events.log("topic_rename_failed", {"error": type(exc).__name__})

    async def _rename_all(self) -> None:
        """Tabs whose name is not today's (made by v0.3.9 as "💬 Klepa", or before a change of language) get today's
        name and icon, once (#232 M4). A failure is tried again at the next start."""
        rows = self.conn.execute("SELECT chat_id, purpose, thread_id FROM topic").fetchall()
        for chat_id, purpose, thread in rows:
            chat, thread, name = int(chat_id), int(thread), self.names.get(str(purpose))
            if name is None or self._named(chat, thread) == name:
                continue
            params: dict[str, object] = {"chat_id": chat, "message_thread_id": thread, "name": name}
            icon = await self._icon(str(purpose))
            if icon is None and str(purpose) in ICONS and self._icons is None:
                continue  # the icon set did not answer: the next start renames it with its icon
            if icon is not None:
                params["icon_custom_emoji_id"] = icon
            try:
                await self.api.call("editForumTopic", params, timeout=30)
            except BadRequest as exc:
                description = exc.description.lower()
                if "topic_id_invalid" in description or "thread not found" in description:
                    self.forget(chat, thread)  # deleted: the next send makes it again
                    continue
                if "not modified" not in description:  # refused (a blocked bot, say): not asked again
                    self.events.log("topic_rename_failed", {"purpose": purpose, "error": type(exc).__name__})
            except (TelegramError, NotSent, Ambiguous) as exc:  # no answer: tried again at the next start
                self.events.log("topic_rename_failed", {"purpose": purpose, "error": type(exc).__name__})
                continue
            else:
                self.events.log("topic_renamed", {"purpose": purpose})
            self._record_name(chat, thread, name)

    def _named(self, chat_id: int, thread: int) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM topic_state WHERE key = ?", (f"named:{chat_id}:{thread}",)
        ).fetchone()
        return None if row is None else str(row[0])

    def _record_name(self, chat_id: int, thread: int, name: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO topic_state(key, value) VALUES (?, ?)", (f"named:{chat_id}:{thread}", name)
        )

    async def ensure_started(self) -> None:
        """Start once per run. Without an answer (no network yet, a timeout) it is tried again on a later send; a
        refusal is told once and the run goes on without tabs."""
        if self.started or self.clock() < max(self._next_start, self._told_to_wait):
            return
        async with self._start_lock:
            if self.started or self.clock() < max(self._next_start, self._told_to_wait):
                return
            try:
                await self.start()
            except NotSent as exc:  # refused at once (the Bot API server not up yet): the next send tries again
                self.events.log("topics_not_started", {"error": type(exc).__name__})
            except (Ambiguous, Unauthorized) as exc:  # a timeout costs a send its time; a token the intake alert covers
                self._next_start = self.clock() + self.retry_after
                self.events.log("topics_not_started", {"error": type(exc).__name__})
            except TooManyRequests as exc:  # "come back later" is no refusal (#252, #229)
                self._told_to_wait = self.clock() + (exc.retry_after or 1.0)
                self.events.log("topics_not_started", {"error": type(exc).__name__})
            except Conflict as exc:
                self._next_start = self.clock() + self.retry_after
                self.events.log("topics_not_started", {"error": type(exc).__name__})
            except TelegramError as exc:
                self.started = True
                self._refused(type(exc).__name__)

    async def keep_starting(self, stop: asyncio.Event, first_retry: float = START_FIRST_RETRY_SECONDS) -> None:
        """Try the start again on its own until Telegram answers: the first sends of a run must not wait for a later
        send to bring the tabs (family trial 2026-12-14: the local Bot API server was not up yet)."""
        delay = first_retry
        while not self.started and not stop.is_set():
            # the start at Core's start was the first try
            await sleep_or_stop(stop, max(delay, self._told_to_wait - self.clock()))
            if stop.is_set():
                return
            self._next_start = 0.0  # this loop keeps its own pace
            await until_stopped(stop, self.ensure_started())  # a black-holed network must not hold up a stop
            delay = min(delay * 2, START_RETRY_SECONDS)

    def _refused(self, reason: str) -> None:
        self.events.log("topics_unavailable", {"error": reason})
        if self.on_refused is not None:
            self.on_refused(reason)

    async def thread(self, chat_id: int, purpose: str = CHAT) -> int | None:
        """The chat's topic for `purpose`, made the first time it is needed; None sends without one. Raises when
        Telegram was not reached or said to wait: the send is tried again, instead of landing outside the tab."""
        if not self.tabs(chat_id):
            return None
        await self.ensure_started()
        if not self.enabled:
            return None
        # one tab per chat: the outbox, the host's answers and its typing may all ask for a new chat's at once
        async with self._chat_locks.setdefault(chat_id, asyncio.Lock()):
            return await self._thread(chat_id, purpose)

    def tabs(self, chat_id: int) -> bool:
        """The chat gets tabs: a member's, and one of the tabbed when only some are."""
        return chat_id in self.members and (self.tabbed is None or chat_id in self.tabbed)

    async def _thread(self, chat_id: int, purpose: str) -> int | None:
        row = self.conn.execute(
            "SELECT thread_id FROM topic WHERE chat_id = ? AND purpose = ?", (chat_id, purpose)
        ).fetchone()
        if row is not None:
            return int(row[0])
        wait = self._make_after.get(chat_id, 0.0) - self.clock()
        if wait > 0:  # asked again by every line that waits, Telegram may name a longer wait
            raise TooManyRequests("createForumTopic", 429, "waiting for the tab", wait)
        params: dict[str, object] = {"chat_id": chat_id, "name": self.names[purpose]}
        icon = await self._icon(purpose)
        if icon is not None:
            params["icon_custom_emoji_id"] = icon
        try:
            made = await self.api.call("createForumTopic", params, timeout=30)
        except (NotSent, TooManyRequests) as exc:
            if isinstance(exc, TooManyRequests):
                self._make_after[chat_id] = self.clock() + (exc.retry_after or 1.0)
            self.events.log("topic_create_failed", {"purpose": purpose, "error": type(exc).__name__})
            raise
        except (TelegramError, Ambiguous) as exc:  # a blocked bot, say: the send goes without a topic
            self.events.log("topic_create_failed", {"purpose": purpose, "error": type(exc).__name__})
            if isinstance(exc, BadRequest) and exc.code == 400 and not _no_chat(exc):
                self._refused("tab")
            return None
        thread = made.get("message_thread_id") if isinstance(made, dict) else None
        if not isinstance(thread, int):
            self.events.log("topic_create_failed", {"purpose": purpose, "error": "no thread id"})
            return None
        self.conn.execute(
            "INSERT OR REPLACE INTO topic(chat_id, purpose, thread_id) VALUES (?, ?, ?)", (chat_id, purpose, thread)
        )
        self._record_name(chat_id, thread, self.names[purpose])
        self.events.log("topic_made", {"purpose": purpose})
        return thread

    async def _icon(self, purpose: str) -> str | None:
        """The custom emoji id of the purpose's icon; None makes the tab with Telegram's default icon."""
        if self._icons is None:
            try:
                stickers = await self.api.call("getForumTopicIconStickers", {}, timeout=30)
            except BadRequest as exc:  # refused: kept for the run, not asked for every tab
                self.events.log("topic_icons_failed", {"error": type(exc).__name__})
                stickers = []
            except (TelegramError, NotSent, Ambiguous) as exc:  # no answer: the next tab asks again (#232 M3)
                self.events.log("topic_icons_failed", {"error": type(exc).__name__})
                return None
            self._icons = {
                str(item["emoji"]): str(item["custom_emoji_id"])
                for item in stickers if isinstance(item, dict) and item.get("emoji") and item.get("custom_emoji_id")
            }  # fmt: skip
        emoji = ICONS.get(purpose)
        return None if emoji is None else self._icons.get(emoji)

    def stored(self, chat_id: int, purpose: str) -> int | None:
        """The tab already made, without making one (the watchdog's brief reads it)."""
        row = self.conn.execute(
            "SELECT thread_id FROM topic WHERE chat_id = ? AND purpose = ?", (chat_id, purpose)
        ).fetchone()
        return None if row is None else int(row[0])

    def forget(self, chat_id: int, thread_id: int) -> None:
        """The topic is gone (deleted in Telegram): the next send makes it again. Of the conversation's tab it is kept
        that it was one, for a message written there may still wait for its answer (`kept_thread`)."""
        self.conn.execute(
            "INSERT OR IGNORE INTO topic_state(key, value) SELECT ?, '1' FROM topic WHERE chat_id = ? "
            "AND thread_id = ? AND purpose = ?",
            (_gone_key(chat_id, thread_id), chat_id, thread_id, CHAT),
        )
        self.conn.execute("DELETE FROM topic WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id))
        self.events.log("topic_lost")

    def own_tab(self, chat_id: int, thread_id: int) -> bool:
        """The conversation's tab, or one that was and is gone."""
        return self.purpose_of(chat_id, thread_id) == CHAT or self.kept(chat_id, thread_id) is None

    def kept(self, chat_id: int, thread_id: int | None) -> int | None:
        return kept_thread(self.conn, chat_id, thread_id)

    def purpose_of(self, chat_id: int, thread_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT purpose FROM topic WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id)
        ).fetchone()
        return str(row[0]) if row is not None else None

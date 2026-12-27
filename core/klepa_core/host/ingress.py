"""Channel mode (v3 1b-8, #381): a big file is told at once while it downloads.

OpenClaw handles a Telegram update only once its media is downloaded, and with the own Bot API server a file of a
gigabyte or two takes minutes; Core hears of the message only then. v2 told the person at once that a big file was
downloading (`big_file_downloading`). OpenClaw admits each raw update into its state database before it downloads
anything (`channel_ingress_events`, OpenClaw 2026.12.20) and completes the row after. Core reads that table, read-only,
every few seconds: for a member's own message whose file is over the cloud's 20 MB, it sends v2's line once, as a
reply in the message's topic.

The table is OpenClaw's own, not a contract: its shape is checked once, and if it is not what this reads, Core logs
`ingress_unread` and stops looking. Nothing else depends on it; only the word would not come early. The key keeps the
line once over a restart of Core; in channel mode the gatekeeper takes the file from Core's own copy and says nothing
of its size. Only with an own Bot API server (#137): the cloud's hands a bot no file over 20 MB at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any, Protocol

from ..botapi import CLOUD_MAX_BYTES, LOCAL_MAX_BYTES

log = logging.getLogger(__name__)

EVERY_SECONDS = 2.0
KEEP_SEEN = 1000
SENT_SECONDS = 600.0  # how far back a sent answer's last part is looked for
RECENT_SECONDS = 3600.0  # a download still on its way; an older row OpenClaw left failed is no news
_COLUMNS = {"channel_id", "event_id", "status", "payload_json", "received_at"}
_FILES = ("document", "video", "audio", "voice", "animation", "video_note")


class _Outbox(Protocol):
    def enqueue_text(
        self, key: str, chat_id: int, text: str, reply_to: int | None = None, *, thread: int | None = None
    ) -> bool: ...


class _Events(Protocol):
    def log(self, kind: str, data: dict[str, Any] | None = None) -> None: ...


class IngressWatch:
    def __init__(
        self,
        db_path: Path,
        members: Collection[int],
        outbox: _Outbox,
        text: Callable[[], str],
        events: _Events,
        *,
        every: float = EVERY_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = db_path
        self.members = set(members)
        self.outbox = outbox
        self.text = text
        self.events = events
        self.every = every
        self.clock = clock
        self._unopened = False  # its file would not open: told once
        self.unread = False  # the table is not what this reads: no more asking
        self._seen: OrderedDict[str, None] = OrderedDict()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set() and not self.unread:
            await self.tick()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self.every)

    async def tick(self) -> int:
        """Look once; how many lines were queued. OpenClaw's database is read off the loop; Core's own is written on
        it."""
        if self.unread or not self.db_path.exists():
            return 0
        rows = await asyncio.to_thread(self._read)
        if rows is None:
            self.unread = True
            self.events.log("ingress_unread", None)
            return 0
        told = 0
        for event_id, payload in rows:
            if event_id in self._seen:
                continue
            self._seen[event_id] = None
            while len(self._seen) > KEEP_SEEN:
                self._seen.popitem(last=False)
            if self._tell(payload):
                told += 1
        return told

    def _read(self) -> list[tuple[str, object]] | None:
        """The telegram updates OpenClaw admitted and has not finished; None when its table is not what this reads."""
        try:
            conn = _connect(self.db_path)
        except sqlite3.Error as exc:
            if not self._unopened:
                self._unopened = True
                log.warning("OpenClaw's state database did not open: %s", type(exc).__name__)
            return []
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(channel_ingress_events)")}
            if not columns:
                return []  # not made yet: OpenClaw makes it at its first update
            if not columns >= _COLUMNS:
                return None
            rows: list[tuple[str, object]] = conn.execute(
                "SELECT event_id, payload_json FROM channel_ingress_events WHERE channel_id = 'telegram' "
                "AND status != 'completed' AND received_at > ?",
                (int((self.clock() - RECENT_SECONDS) * 1000),),  # OpenClaw's times are in milliseconds
            ).fetchall()
        except sqlite3.Error:  # busy or locked: the next tick looks again
            return []
        finally:
            conn.close()
        return rows

    def _tell(self, payload: object) -> bool:
        message = _message(payload)
        if message is None:
            return False
        chat = (message.get("chat") or {}).get("id")
        sender = (message.get("from") or {}).get("id")
        message_id = message.get("message_id")
        if chat != sender or chat not in self.members or not isinstance(message_id, int):
            return False
        size = max((_size(message.get(kind)) for kind in _FILES), default=0)
        if size <= CLOUD_MAX_BYTES or size > LOCAL_MAX_BYTES:  # quick to download, or told it is too large
            return False
        thread = message.get("message_thread_id") if message.get("is_topic_message") is True else None
        return self.outbox.enqueue_text(
            f"big:{chat}:{message_id}",
            chat,
            self.text(),
            reply_to=message_id,
            thread=thread if isinstance(thread, int) else None,
        )


def _size(item: object) -> int:
    size = item.get("file_size") if isinstance(item, dict) else None
    return size if isinstance(size, int) and not isinstance(size, bool) else 0


def read_update(db_path: Path, update_id: int) -> dict[str, Any] | None:
    """#353, #364: the message of a Telegram update OpenClaw admitted, while it keeps it: its row completes after the
    dispatch, and its payload goes then. What OpenClaw's hooks leave out is there: a file's own name, its size. None
    when it is not there, or the table is not what this reads."""
    if not db_path.exists():
        return None
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT payload_json FROM channel_ingress_events WHERE channel_id = 'telegram' AND event_id = ?",
            (f"{update_id:016d}",),  # OpenClaw's event id: the update id, zero-padded to 16 digits
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return None if row is None else _message(row[0])


def read_received(db_path: Path, update_id: int) -> float | None:
    """#859: when OpenClaw took a Telegram update in, which is before it looks at the message; None when it is not
    known."""
    if not db_path.exists():
        return None
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT received_at FROM channel_ingress_events WHERE channel_id = 'telegram' AND event_id = ?",
            (f"{update_id:016d}",),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return row[0] / 1000 if row is not None and isinstance(row[0], int) else None


def read_last_sent(db_path: Path, chat: int, after: int) -> int | None:
    """#383: the last message OpenClaw sent into the chat in the last minutes, behind this one: an answer too long for
    one message leaves as several, and OpenClaw tells its plugin of the first alone. Its Telegram channel keeps the id
    of each message it sent. None when there is none, or it cannot be read."""
    if not db_path.exists():
        return None
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT MAX(CAST(value_json ->> '$.messageId' AS INTEGER)) FROM plugin_state_entries "
            "WHERE plugin_id = 'telegram' AND namespace = 'telegram.sent-messages' AND created_at > ? "
            "AND value_json ->> '$.chatId' = ?",
            ((time.time() - SENT_SECONDS) * 1000, str(chat)),
        ).fetchone()
    except sqlite3.Error as exc:  # OpenClaw's own table, not a contract
        log.warning("OpenClaw's sent messages could not be read: %s", type(exc).__name__)
        return None
    finally:
        conn.close()
    return row[0] if isinstance(row[0], int) and row[0] > after else None


def read_album(db_path: Path, chat: int, group: str) -> list[dict[str, Any]]:
    """#388, #560: the messages of an album (Telegram's `media_group_id`) OpenClaw still keeps, in their order. It holds
    each part's row until the dispatch that carries the part ends, so a part of an earlier dispatch is not here."""
    if not db_path.exists():
        return []
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT payload_json FROM channel_ingress_events WHERE channel_id = 'telegram' AND status != 'completed'"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    parts = [
        message
        for message in (_message(row[0]) for row in rows)
        if message is not None
        and message.get("media_group_id") == group
        and (message.get("chat") or {}).get("id") == chat
        and isinstance(message.get("message_id"), int)
    ]
    return sorted(parts, key=lambda message: int(message["message_id"]))


def read_later(db_path: Path, chat: int, after: int) -> list[dict[str, Any]]:
    """#728: the messages of a chat behind `after` that OpenClaw took from Telegram and has not handed over yet, in the
    order sent. It keeps each update here before it looks at it, so a file is known while its comment is handed over."""
    if not db_path.exists():
        return []
    try:
        conn = _connect(db_path)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT payload_json FROM channel_ingress_events WHERE channel_id = 'telegram' "
            "AND status NOT IN ('completed', 'failed')"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    later = [
        message
        for message in (_message(row[0]) for row in rows)
        if message is not None
        and (message.get("chat") or {}).get("id") == chat
        and isinstance(message.get("message_id"), int)
        and int(message["message_id"]) > after
    ]
    return sorted(later, key=lambda message: int(message["message_id"]))


def _connect(db_path: Path) -> sqlite3.Connection:
    """OpenClaw's state database, read-only (a path with ?, # or % is quoted, as a URI needs)."""
    return sqlite3.connect(f"file:{urllib.parse.quote(str(db_path))}?mode=ro", uri=True, timeout=0.2)


def _message(payload: object) -> dict[str, Any] | None:
    """The update's message from OpenClaw's payload: `{"version": 1, "update": {...}}`, or a bare update."""
    try:
        update = json.loads(payload) if isinstance(payload, str) else None
    except ValueError:
        return None
    if isinstance(update, dict) and isinstance(update.get("update"), dict):
        update = update["update"]
    message = update.get("message") if isinstance(update, dict) else None
    return message if isinstance(message, dict) else None

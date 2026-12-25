"""What Core knows of the status card (#858; docs/architecture.md: The status card): the one pinned message in the
owner's service chat that Core edits instead of writing anew. Kept in host_setting, so a restart changes nothing."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, fields

SETTING = "status_card"
KEY = "card:"  # the outbox keys of its sends, edits and pins


@dataclass
class StatusCard:
    bot: str  # message ids are each bot's own: the same number under another bot is another message
    chat_id: int
    key: str | None  # of the send or edit that carries its buttons; None after a restore: it is to be sent anew
    message_id: int | None = None  # None until its send is confirmed
    tab: int | None = None  # the tab it was sent into
    pin: str | None = None  # the outbox key of its pin
    starting: bool = False  # it was made while Klepa was starting: true for a minute only
    slow: bool = False  # it says that Telegram is slow (#999)
    old: int | None = None  # the card it replaces, to be unpinned
    answer: str | None = None  # the outbox key of the answer sent with its last edit: the next card if this one is gone


def _read(conn: sqlite3.Connection) -> StatusCard | None:
    """A state another version wrote must stop neither a press nor a restore: its new fields are left out, and one that
    cannot be read is no card."""
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (SETTING,)).fetchone()
    try:
        value = {} if row is None else json.loads(row[0])
        return StatusCard(**{field.name: value[field.name] for field in fields(StatusCard) if field.name in value})
    except (TypeError, ValueError):
        return None


def load(conn: sqlite3.Connection, bot: str, chat_id: int) -> StatusCard | None:
    """The card of this bot in this chat."""
    card = _read(conn)
    return card if card is not None and (card.bot, card.chat_id) == (bot, chat_id) else None


def save(conn: sqlite3.Connection, card: StatusCard) -> None:
    conn.execute(
        "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SETTING, json.dumps(asdict(card))),
    )


def restored(conn: sqlite3.Connection) -> None:
    """In a restore's transaction: the snapshot's card may have been replaced since, and edits of an unpinned message
    would be seen by nobody. Its buttons are void too. So a new one comes when Klepa runs again."""
    was = _read(conn)
    if was is None:
        conn.execute("DELETE FROM host_setting WHERE key = ?", (SETTING,))
    else:
        save(conn, StatusCard(was.bot, was.chat_id, None, old=was.message_id or was.old))

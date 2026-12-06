"""Members who blocked the family bot (fenced delivery closed, 2026-12-06): a 403 in a member's own chat.

Sends to them are still tried, one quick refused call each, so an unblock made in Telegram's settings without a
message is noticed by the next send that goes through. A message or a press from the person clears it too.
"""

from __future__ import annotations

import sqlite3

from .events import utc_now_iso


def mark(conn: sqlite3.Connection, chat_id: int, person_id: str) -> bool:
    """Record the chat as blocked. True when it was not blocked before."""
    return (
        conn.execute(
            "INSERT INTO blocked_chat(chat_id, person_id, since) VALUES (?, ?, ?) ON CONFLICT(chat_id) DO NOTHING",
            (chat_id, person_id, utc_now_iso()),
        ).rowcount
        == 1
    )


def clear(conn: sqlite3.Connection, chat_id: int) -> bool:
    """The chat takes messages again. True when it was blocked."""
    return conn.execute("DELETE FROM blocked_chat WHERE chat_id = ?", (chat_id,)).rowcount == 1


def blocked_people(conn: sqlite3.Connection) -> list[str]:
    return [str(row[0]) for row in conn.execute("SELECT person_id FROM blocked_chat ORDER BY person_id")]


def member_of_chat(conn: sqlite3.Connection, chat_id: int) -> str | None:
    """The member whose own chat this is: a private chat's id is the person's Telegram id."""
    row = conn.execute("SELECT person_id FROM member WHERE telegram_id = ?", (chat_id,)).fetchone()
    return None if row is None else str(row[0])

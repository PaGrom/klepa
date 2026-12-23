"""A person's own message as a source of Klepa's memory (stage 3a).

Only what a person wrote or said themselves is their own words: a text message they typed, or their own voice
message, never forwarded. A file, a forwarded message or another member's message is data, never a source of a
habit, and a fact from it is a record's fact (the owner, 2026-12-02: behaviour is never learned from documents).
Message text is read from the inbound journal, as the host queue reads it: core.db keeps none.
"""

from __future__ import annotations

import sqlite3

from ..journal import InboundJournal


class OwnMessages:
    def __init__(self, conn: sqlite3.Connection, journal: InboundJournal) -> None:
        self.conn = conn
        self.journal = journal

    def text(self, chat_id: int, message_id: int, telegram_id: int, *, pressed: bool = True) -> str | None:
        """The person's own words in that message of the chat, or None when it is not theirs to give. A burst served
        as one message (a comment with forwards, words sent with a file) gives what of it the person wrote or said.
        `pressed`: a quick answer's words too, which the person chose but the model wrote."""
        carrier = self.conn.execute(
            "SELECT id FROM host_message WHERE chat_id = ? AND message_id = ? AND sender_id = ?",
            (chat_id, message_id, telegram_id),
        ).fetchone()
        if carrier is None:
            return None
        rows = self.conn.execute(
            "SELECT id, kind, source_update_id FROM host_message WHERE (id = ? OR joined_to = ?) AND sender_id = ? "
            "AND forwarded = 0 ORDER BY id",
            (carrier["id"], carrier["id"], telegram_id),
        ).fetchall()
        # Each part of the message in its order: a typed text, or the person's own voice note; a file gives none.
        words = [self._typed(row, pressed) if row["kind"] == "text" else self._spoken(row) for row in rows]
        said = [part for part in words if part is not None]
        return "\n\n".join(said) if said else None

    def _spoken(self, row: sqlite3.Row) -> str | None:
        if row["kind"] != "attachment":
            return None
        items = self.conn.execute(
            "SELECT e.id, e.kind, COALESCE(a.tags, e.tags) AS tags FROM host_message_item i "
            "JOIN evidence e ON e.id = i.evidence_id LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id = ?",
            (row["id"],),
        ).fetchall()
        if len(items) != 1 or items[0]["kind"] != "voice" or "forwarded" in (items[0]["tags"] or ""):
            return None
        pages = self.conn.execute(
            "SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (items[0]["id"],)
        ).fetchall()
        return "\n".join(str(page[0]) for page in pages) if pages else None

    def _typed(self, row: sqlite3.Row, pressed: bool) -> str | None:
        if row["source_update_id"] is None:
            return None
        update = self.journal.get(int(row["source_update_id"])) or {}
        text = (update.get("message") or {}).get("text")
        if "callback_query" in update:  # a quick answer pressed: the person's message is the button's text
            if not pressed:
                return None
            from .answers import answer_text

            text = answer_text(self.conn, update["callback_query"])
        return text if isinstance(text, str) else None


def session_start(conn: sqlite3.Connection, person: str) -> float:
    """When the person's gateway session began: the last time Core forgot it (#93), else the beginning of time."""
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (f"session_forgotten:{person}",)).fetchone()
    try:
        return 0.0 if row is None else float(row[0])
    except ValueError:
        return 0.0

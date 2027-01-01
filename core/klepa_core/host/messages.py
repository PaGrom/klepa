"""A person's own message as a source of Klepa's memory (stage 3a).

Only what a person wrote or said themselves is their own words: a text message they typed, or their own voice
message, never forwarded. A file, a forwarded message or another member's message is data, never a source of a
habit, and a fact from it is a record's fact (the owner, 2026-12-02: behaviour is never learned from documents).
Message text is read from the inbound journal, as the host queue reads it: core.db keeps none.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..journal import InboundJournal
from ..knowledge import quoted_in
from ..still_says import share_a_word


def _read_there(message: dict[str, Any]) -> bool:
    """Whether Core read Telegram's own copy of the message, so a forward would be known (as in `Replay._replay`)."""
    return any(message.get(key) is True for key in ("as_sent", "core_turn")) or "first_name" in (
        message.get("from") or {}
    )


class OwnMessages:
    def __init__(self, conn: sqlite3.Connection, journal: InboundJournal) -> None:
        self.conn = conn
        self.journal = journal

    def text(self, chat_id: int, message_id: int, telegram_id: int, *, strict: bool = False) -> str | None:
        """The person's own words in that message of the chat, or None when it is not theirs to give. A burst served
        as one message (a comment with forwards, words sent with a file) gives what of it the person wrote or said.
        `strict` (#786): only what is surely theirs: no quick answer's text, which the model wrote, none of an inline
        bot, no voice note and none joined to a file's turn whose own copy at Telegram Core could not read, so it may be
        a forward.
        It takes the caption the person typed under their own file too (#795), which is no source of memory and
        removes nothing."""
        rows = self._parts(chat_id, message_id, telegram_id)
        # Each part of the message in its order: a typed text, or the person's own voice note; a file gives none.
        said: list[str] = []
        for row in rows:
            words = (
                [self._typed(row, strict)]
                if row["kind"] == "text"
                else [*(self._captions(row) if strict else ()), self._spoken(row, strict)]
            )
            said += [part for part in words if part is not None]
        return "\n\n".join(said) if said else None

    def waiting(self, chat_id: int, telegram_id: int) -> int | None:
        """#1255: the one message of the chat that waits for its answer, when all of it is surely the person's own:
        typed, or a voice message of theirs, no forward, no press and no file. A prompt is built before Core knows
        which message its run answers, and before the plugin tells of a forward: so with two waiting there is none."""
        rows = self.conn.execute(
            "SELECT m.id, m.kind, m.message_id, m.source_update_id, m.joined_to, m.forwarded, m.sender_id "
            "FROM host_message m JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.chat_id = ? AND m.answered_at IS NULL AND m.missed_at IS NULL AND m.cancelled_at IS NULL",
            (chat_id,),
        ).fetchall()
        if len(rows) != 1 or rows[0]["sender_id"] != telegram_id or rows[0]["forwarded"]:
            return None
        [row] = rows
        joined = self.conn.execute("SELECT 1 FROM host_message WHERE joined_to = ? LIMIT 1", (row["id"],)).fetchone()
        if joined is not None:
            return None
        if row["kind"] == "text":
            update = None if row["source_update_id"] is None else self.journal.get(int(row["source_update_id"]))
            message = (update or {}).get("message") or {}
            theirs = _read_there(message) and "forward_origin" not in message
            words = self._typed(row, True) if theirs else None
        else:
            words = self._spoken(row, True)
        return int(row["message_id"]) if words is not None and words.strip() else None

    def own_parts(self, chat_id: int, message_id: int, telegram_id: int) -> list[tuple[int, str, bool]]:
        """#1031: each part of the message that is surely theirs, as its ledger row, its words and whether it was
        spoken. No captions: a file's words are the file's matter."""
        found = []
        for row in self._parts(chat_id, message_id, telegram_id):
            typed = row["kind"] == "text"
            if typed and not self._no_forward(row):
                continue
            words = self._typed(row, True) if typed else self._spoken(row, True)
            if words is not None and words.strip():
                found.append((int(row["id"]), words, not typed))
        return found

    def _no_forward(self, row: sqlite3.Row) -> bool:
        """A forward would be known: Core read Telegram's own copy, or the text's turn reached the model, before which
        the plugin tells of one."""
        update = None if row["source_update_id"] is None else self.journal.get(int(row["source_update_id"]))
        reached = self.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND reached_model_at IS NOT NULL", (row["id"],)
        ).fetchone()
        return reached is not None or _read_there((update or {}).get("message") or {})

    def _parts(self, chat_id: int, message_id: int, telegram_id: int) -> list[sqlite3.Row]:
        """What was served as this message of the person's, but for what they forwarded, in its order."""
        carrier = self.conn.execute(
            "SELECT id FROM host_message WHERE chat_id = ? AND message_id = ? AND sender_id = ?",
            (chat_id, message_id, telegram_id),
        ).fetchone()
        if carrier is None:
            return []
        return self.conn.execute(
            "SELECT id, kind, source_update_id, joined_to FROM host_message WHERE (id = ? OR joined_to = ?) "
            "AND sender_id = ? AND forwarded = 0 ORDER BY id",
            (carrier["id"], carrier["id"], telegram_id),
        ).fetchall()

    def chosen(self, chat_id: int, message_id: int, telegram_id: int) -> str | None:
        """The text of the quick answer they pressed, when that message is a press (#890). The model wrote it and they
        saw the whole of it: what one press may stand for is the asker's to say."""
        row = self.conn.execute(
            "SELECT source_update_id FROM host_message WHERE chat_id = ? AND message_id = ? AND sender_id = ? "
            "AND kind = 'text' ORDER BY id DESC",
            (chat_id, message_id, telegram_id),
        ).fetchone()
        update = None if row is None or row[0] is None else self.journal.get(int(row[0]))
        if update is None or "callback_query" not in update:
            return None
        from .answers import answer_text

        return answer_text(self.conn, update["callback_query"])

    def _captions(self, row: sqlite3.Row) -> list[str]:
        """What the person typed under the files of this message (#795): under each only when Core read Telegram's own
        copy of it, which was no forward and no inline bot's. A file taken without it may be a forward."""
        found = []
        for sending in self.conn.execute(
            "SELECT a.update_id FROM host_message_item i JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id = ? AND a.update_id IS NOT NULL ORDER BY i.position",
            (row["id"],),
        ).fetchall():
            message = (self.journal.get(int(sending["update_id"])) or {}).get("message") or {}
            caption = message.get("caption")
            theirs = _read_there(message) and "forward_origin" not in message and not message.get("via_bot")
            if theirs and isinstance(caption, str) and caption.strip():
                found.append(caption)
        return found

    def voice(self, chat_id: int, message_id: int, telegram_id: int, quote: str) -> str | None:
        """#1032: the record of the person's own voice message in that message of the chat whose words hold the quote.
        Words typed beside it are no part of it."""
        for row in self._parts(chat_id, message_id, telegram_id):
            record = self._own_voice(row, strict=False)
            if record is not None and quoted_in(quote, self._transcript(record) or ""):
                return record
        return None

    def voices(self, chat_id: int, message_id: int, telegram_id: int) -> list[str]:
        """#1032: the records of all their own voice messages in it."""
        found = (self._own_voice(row, strict=False) for row in self._parts(chat_id, message_id, telegram_id))
        return [record for record in found if record is not None]

    def voice_about(self, chat_id: int, message_id: int, telegram_id: int, text: str) -> str | None:
        """#1032: the record of their own voice message a text comes from that names no quote: the message itself, or,
        where they typed something beside it, the one that has a word in common with it."""
        parts = self._parts(chat_id, message_id, telegram_id)
        for row in parts:
            record = self._own_voice(row, strict=False)
            said = "" if record is None else self._transcript(record) or ""
            if record is not None and (len(parts) == 1 or share_a_word(text, [said])):
                return record
        return None

    def spoken_in(self, chat_id: int, telegram_id: int, record: str) -> int | None:
        """#1032: the message of the chat this record is the person's own voice message of."""
        for row in self.conn.execute(
            "SELECT m.id, m.kind, m.message_id, c.message_id AS carrier FROM host_message_item i "
            "JOIN host_message m ON m.id = i.host_message_id LEFT JOIN host_message c ON c.id = m.joined_to "
            "WHERE i.evidence_id = ? AND m.chat_id = ? AND m.sender_id = ? AND m.forwarded = 0 ORDER BY m.id DESC",
            (record, chat_id, telegram_id),
        ).fetchall():
            if self._own_voice(row, strict=False) is not None:
                return int(row["message_id"] if row["carrier"] is None else row["carrier"])
        return None

    def _spoken(self, row: sqlite3.Row, strict: bool) -> str | None:
        record = self._own_voice(row, strict)
        return None if record is None else self._transcript(record)

    def _transcript(self, record: str) -> str | None:
        pages = self.conn.execute(
            "SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record,)
        ).fetchall()
        return "\n".join(str(page[0]) for page in pages) if pages else None

    def _own_voice(self, row: sqlite3.Row, strict: bool) -> str | None:
        """The record of this part of a message when it is one voice message the person spoke themselves."""
        if row["kind"] != "attachment":
            return None
        items = self.conn.execute(
            "SELECT e.id, e.kind, COALESCE(a.tags, e.tags) AS tags, a.update_id FROM host_message_item i "
            "JOIN evidence e ON e.id = i.evidence_id LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id = ?",
            (row["id"],),
        ).fetchall()
        if len(items) != 1 or items[0]["kind"] != "voice" or "forwarded" in (items[0]["tags"] or ""):
            return None
        sending = None if items[0]["update_id"] is None else self.journal.get(int(items[0]["update_id"]))
        if strict and not _read_there((sending or {}).get("message") or {}):
            return None
        return str(items[0]["id"])

    def _typed(self, row: sqlite3.Row, strict: bool) -> str | None:
        if row["source_update_id"] is None:
            return None
        update = self.journal.get(int(row["source_update_id"])) or {}
        message = update.get("message") or {}
        text = message.get("text")
        if strict and (message.get("via_bot") or (row["joined_to"] is not None and not _read_there(message))):
            return None
        if "callback_query" in update:  # a quick answer pressed: the person's message is the button's text
            if strict:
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

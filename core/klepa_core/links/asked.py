"""Which link a number means for the message a turn answers (#737): the message's own, else those of the message it
answers, else the one looked at last. The journal says for each message which links it has, or nothing where Core could
not read them; then no number means anything, for the person sees links that Core does not."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from ..host.queue import PART_STRIDE
from ..journal import InboundJournal, is_press
from .sent import MAX_LINKS, links_of

LAST_SECONDS = 3600.0  # how long "and how much is it?" means the link looked at last


class AskedLinks:
    def __init__(self, conn: sqlite3.Connection, journal: InboundJournal, clock: Callable[[], float]) -> None:
        self.conn = conn
        self.journal = journal
        self.clock = clock

    def of(self, person_id: str, telegram_id: int, chat_id: int, row_id: int) -> list[str]:
        messages = self._answered(telegram_id, chat_id, row_id)
        if not messages or any(not isinstance(message.get("links"), list) for message in messages):
            return []
        if own := [link for message in messages for link in message["links"]]:
            return own[:MAX_LINKS]
        if answering := [message for message in messages if message.get("answers")]:
            return self._replied(telegram_id, chat_id, answering[0])
        return self._last(person_id, telegram_id, chat_id, row_id)

    def _answered(self, telegram_id: int, chat_id: int, row_id: int) -> list[dict[str, Any]]:
        """The messages the row stands for, in the order sent: its own, and the texts that came with its files. By the
        message's id: a text held for the files has a row older than theirs."""
        rows = self.conn.execute(
            "SELECT id, kind, message_id, source_update_id FROM host_message WHERE (id = ? OR joined_to = ?) "
            "AND chat_id = ? AND sender_id = ?",
            (row_id, row_id, chat_id, telegram_id),
        ).fetchall()
        found = []
        for row in sorted(rows, key=lambda row: int(row["message_id"]) % PART_STRIDE):
            found += [self._journaled(update) for update in self._updates(row)]
        return found

    def _updates(self, row: sqlite3.Row) -> list[Any]:
        if row["kind"] == "text":
            return [row["source_update_id"]]
        rows = self.conn.execute(
            "SELECT a.update_id FROM host_message_item i LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id = ? ORDER BY i.position",
            (row["id"],),
        )
        return [item["update_id"] for item in rows]

    def _journaled(self, update_id: Any) -> dict[str, Any]:
        """Never a press's: its message is Klepa's, with the button."""
        update = None if update_id is None else self.journal.get(int(update_id))
        message = (update or {}).get("message")
        return message if isinstance(message, dict) else {}

    def _replied(self, telegram_id: int, chat_id: int, message: dict[str, Any]) -> list[str]:
        """Only of a message the person sent themself. Telegram's copy has it as it is now, changed since perhaps. An
        album's part may lack the words there, and the journal has them. Of a file Core does not know what it answers."""
        copy = message.get("reply_to_message")
        if (
            not isinstance(copy, dict)
            or type(target := copy.get("message_id")) is not int
            or not _of(copy, telegram_id)
        ):
            return []
        if "text" in copy or "caption" in copy:
            return links_of(copy)
        rows = self.conn.execute(
            "SELECT source_update_id FROM host_message WHERE chat_id = ? AND message_id = ? AND kind = 'text' "
            "UNION ALL SELECT update_id FROM arrival WHERE chat_id = ? AND message_id = ?",
            (chat_id, target, chat_id, target),
        ).fetchall()
        for known in (self._journaled(row[0]) for row in rows):
            if isinstance(known.get("links"), list) and _of(known, telegram_id):
                return [str(link) for link in known["links"]]
        return []

    def _last(self, person_id: str, telegram_id: int, chat_id: int, row_id: int) -> list[str]:
        """The link looked at last, unless the person sent since then a link nobody looked at, or a message whose links
        are not known: they mean that one."""
        last = self.conn.execute(
            "SELECT address, host_message_id FROM link_look WHERE person_id = ? AND address IS NOT NULL "
            "AND created_at > ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (person_id, self.clock() - LAST_SECONDS),
        ).fetchone()
        if last is None:
            return []
        since = self.conn.execute(
            "SELECT id, kind, source_update_id FROM host_message WHERE chat_id = ? AND sender_id = ? AND id > ? "
            "AND id != ? AND COALESCE(joined_to, 0) NOT IN (?, ?)",
            (chat_id, telegram_id, last["host_message_id"], row_id, last["host_message_id"], row_id),
        ).fetchall()
        for update in (update for row in since for update in self._updates(row)):
            if update is not None and is_press(self.journal.get(int(update))):
                continue
            if self._journaled(update).get("links") != []:
                return []
        return [str(last["address"])]


def _of(message: dict[str, Any], telegram_id: int) -> bool:
    sender = message.get("from")
    return isinstance(sender, dict) and sender.get("id") == telegram_id

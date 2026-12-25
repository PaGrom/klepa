"""Inbound journal (docs/architecture.md: Intake): every Telegram update is stored durably before it is acknowledged.

It lives in its own SQLite file, so restoring core.db from a snapshot never touches it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .db import connect, transaction


def message_of(update: Mapping[str, Any] | None) -> dict[str, Any]:
    """The Telegram message of a journaled update: a press's is the one that carries the button (#384)."""
    known = update or {}
    message = known.get("message") or (known.get("callback_query") or {}).get("message")
    return message if isinstance(message, dict) else {}


def is_press(update: Mapping[str, Any] | None) -> bool:
    """The update is a press of a button, not a message."""
    return isinstance((update or {}).get("callback_query"), dict)


def thread_of(message: Mapping[str, Any]) -> int | None:
    """The topic a message was written in, None in the chat's root conversation."""
    thread = message.get("message_thread_id")
    return thread if message.get("is_topic_message") is True and isinstance(thread, int) else None


class InboundJournal:
    def __init__(self, path: Path) -> None:
        self.conn = connect(path)
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS inbound_update (
                update_id INTEGER PRIMARY KEY,
                received_at TEXT NOT NULL,
                raw TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','done','rejected','failed')),
                note TEXT)"""
        )
        # what waits is looked for at every text and every tick; the rest is every update of the family's (#366)
        self.conn.execute("CREATE INDEX IF NOT EXISTS inbound_new ON inbound_update(update_id) WHERE state = 'new'")

    def append_batch(self, updates: list[dict[str, Any]], received_at: str) -> list[int]:
        """Store a getUpdates batch in one durable transaction; return the ids that are new."""
        new_ids: list[int] = []
        with transaction(self.conn):
            for update in updates:
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO inbound_update(update_id, received_at, raw) VALUES (?,?,?)",
                    (int(update["update_id"]), received_at, json.dumps(update, ensure_ascii=False)),
                )
                if cursor.rowcount == 1:
                    new_ids.append(int(update["update_id"]))
        return new_ids

    def pending(self) -> list[tuple[int, dict[str, Any]]]:
        rows = self.conn.execute("SELECT update_id, raw FROM inbound_update WHERE state='new' ORDER BY update_id")
        return [(row["update_id"], json.loads(row["raw"])) for row in rows]

    def received_since(self, cutoff: str) -> list[dict[str, Any]]:
        """The updates that arrived since `cutoff` (an ISO time like received_at), whatever became of them."""
        rows = self.conn.execute("SELECT raw FROM inbound_update WHERE received_at >= ?", (cutoff,))
        return [json.loads(row["raw"]) for row in rows]

    def get(self, update_id: int) -> dict[str, Any] | None:
        """One journaled update, whatever its state."""
        row = self.conn.execute("SELECT raw FROM inbound_update WHERE update_id=?", (update_id,)).fetchone()
        if row is None:
            return None
        update = json.loads(row["raw"])
        return update if isinstance(update, dict) else None

    def state(self, update_id: int) -> str | None:
        row = self.conn.execute("SELECT state FROM inbound_update WHERE update_id=?", (update_id,)).fetchone()
        return row["state"] if row else None

    def mark(self, update_id: int, state: str, note: str | None = None) -> None:
        self.conn.execute("UPDATE inbound_update SET state=?, note=? WHERE update_id=?", (state, note, update_id))

    def mark_many(self, update_ids: Iterable[int], state: str, note: str | None = None) -> None:
        """Mark several updates in one transaction: all of them or none."""
        with transaction(self.conn):
            self.conn.executemany(
                "UPDATE inbound_update SET state=?, note=? WHERE update_id=?",
                [(state, note, update_id) for update_id in update_ids],
            )

    def next_offset(self) -> int | None:
        row = self.conn.execute("SELECT MAX(update_id) AS last FROM inbound_update").fetchone()
        return None if row["last"] is None else int(row["last"]) + 1

    def last_message_at(self) -> str | None:
        """When a person last wrote to Klepa (#865): not a press, not a stranger's update, and not what the owner writes
        to the service part, whose rows say so from the moment they are handed over."""
        rows = self.conn.execute(
            "SELECT update_id, received_at FROM inbound_update WHERE state != 'rejected' "
            "AND COALESCE(note, '') NOT IN ('service', 'service_cancelled') ORDER BY received_at DESC"
        )
        for row in rows:  # one by one: the rows' texts are not all read for the newest
            if "message" in (self.get(row["update_id"]) or {}):
                return str(row["received_at"])
        return None

    def pending_older_than(self, cutoff: str) -> int:
        """How many updates still wait to be handled that arrived before `cutoff` (an ISO time like received_at)."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM inbound_update WHERE state='new' AND received_at < ?", (cutoff,)
        ).fetchone()
        return int(row[0])

    def close(self) -> None:
        self.conn.close()

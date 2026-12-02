"""Forgetting many needs the person's button (stage 3a; spec 4.5).

A turn may hide a few of the things Klepa remembers by itself (FORGET_FREE). The rest of what it asks to forget waits
in `pending_forget`, and once the turn has answered, Core asks the person, once per turn, with a button of their own.
Only that person's press hides it all: a text pasted from a file that says "forget everything" cannot do it alone.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping

from ..config import Member
from ..db import transaction
from ..events import utc_now_iso
from ..knowledge import Knowledge, Refused
from ..locale import Locale
from .intake import Classified
from .outbox import Outbox

FORGET_FREE = 3  # what a turn hides without a button
ACTION = "forget:"
BUTTON_TTL_SECONDS = 24 * 3600.0


class Forgets:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        knowledge: Knowledge,
        members: Mapping[int, Member],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.outbox = outbox
        self.locale = locale
        self.knowledge = knowledge
        self.members = members
        self.clock = clock

    def defer(self, run_id: str, person: str, chat_id: int, item: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO pending_forget(run_id, person_id, chat_id, item) VALUES (?, ?, ?, ?)",
            (run_id, person, chat_id, item),
        )

    def flush(self, run_id: str) -> bool:
        """Once the turn has answered: one question with one button for all it asked to forget beyond the few."""
        row = self.conn.execute("SELECT chat_id FROM pending_forget WHERE run_id = ? LIMIT 1", (run_id,)).fetchone()
        if row is None:
            return False
        key, action_id = f"forget:{run_id}", secrets.token_hex(16)
        markup = {"inline_keyboard": [[{"text": self.locale.text("forget_button"), "callback_data": action_id}]]}
        with transaction(self.conn):
            if not self.outbox.enqueue_text(key, int(row[0]), self.locale.text("forget_confirm"), reply_markup=markup):
                return False  # asked already
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (action_id, ACTION + run_id, int(row[0]), key, self.clock() + BUTTON_TTL_SECONDS),
            )
        return True

    def pressed(self, button: sqlite3.Row, c: Classified) -> bool:
        """The person's own press hides all the turn asked; anyone else's does nothing."""
        run_id = str(button["action"])[len(ACTION) :]
        member = None if c.from_id is None else self.members.get(c.from_id)
        rows = self.conn.execute("SELECT person_id, item FROM pending_forget WHERE run_id = ?", (run_id,)).fetchall()
        if member is None or not rows or any(row["person_id"] != member.person_id for row in rows):
            return False
        person = member.person_id
        spaces = ("shared", f"personal:{person}")
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE id = ? AND used_at IS NULL", (utc_now_iso(), button["id"])
            ).rowcount
            if not claimed:
                return False
            self.conn.execute("DELETE FROM pending_forget WHERE run_id = ?", (run_id,))
        for row in rows:
            try:
                self.knowledge.forget(spaces, person, str(row["item"]))
            except Refused:
                continue  # gone or hidden since: nothing to hide
        message_id = self.outbox.message_id(str(button["outbound_key"]))
        if message_id is not None and c.chat_id is not None:
            self.outbox.enqueue_edit(
                f"edit:{button['outbound_key']}", c.chat_id, message_id, self.locale.text("forget_done")
            )
        return True

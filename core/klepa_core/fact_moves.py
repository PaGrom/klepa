"""Bills PR 2a: a deadline's fact got another date. Core moves each open item bound to it, and the item's reminders with
it, by the same number of days, and tells the item's creator once, with "Put back" to put it back (design
2026-12-21-klepa-bills-and-summaries-design.md; the question it replaces asked first, stage 4b part 2)."""

from __future__ import annotations

import secrets
import sqlite3
import time as _time
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta

from . import matters, periods
from .buttons import callback_data
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .locale import Locale
from .recurrence import Rule, next_occurrence
from .reminders import ReminderRefused, Reminders

ACTION = "fact_back:"
BACK_TTL_SECONDS = 7 * 86400  # "Put back" works for a week


class FactMoves:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        reminders: Reminders,
        events: EventLog,
        *,
        clock: Callable[[], float] = _time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.members = conn, outbox, locale, members
        self.reminders, self.events, self.clock = reminders, events, clock

    def changed(self, old_key: str, old_version: int, new_key: str, new_version: int, new_date: str) -> int:
        """The fact's new date: each open item bound to an older version moves by the gap and binds to the new one; its
        creator is told once. A date standing in conflict with a person's word moves nothing. The items moved."""
        clash = self.conn.execute(
            "SELECT conflict_with FROM fact WHERE key = ? AND version = ?", (new_key, new_version)
        ).fetchone()
        if clash is not None and clash[0] is not None:
            return 0
        new = date.fromisoformat(new_date)
        moved = 0
        items = self.conn.execute(
            "SELECT * FROM item WHERE fact_key = ? AND fact_version <= ? AND state = 'open' ORDER BY id",
            (old_key, old_version),
        ).fetchall()
        for row in items:
            old = self._shown(row)
            if old is None:
                continue
            self._shift(row, new - old)
            matters.update_item(self.conn, int(row["id"]), self.clock(), fact_key=new_key, fact_version=new_version)
            moved += 1
            if old != new:
                self._tell(row, old, new, f"fact_moved:{row['id']}:{new_key}:{new_version}")
            self.events.log("fact_moved", {"item": int(row["id"]), "days": (new - old).days})
        return moved

    def back_pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """ "Put back" by the item's creator: the item and its reminders go back to the day they stood on."""
        parts = str(button["action"])[len(ACTION) :].split(":")
        if len(parts) != 2 or not parts[0].isdigit():
            return False
        try:
            back = date.fromisoformat(parts[1])
        except ValueError:
            return False
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (int(parts[0]),)).fetchone()
        if row is None or person is None or row["created_by"] != person or row["state"] != "open":
            return False
        now = self._shown(row)
        if now is None:
            return False
        key = str(button["outbound_key"])
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                (str(self.clock()), key),
            ).rowcount
        if not claimed:
            return False
        chat = self.members[person].telegram_id
        self.outbox.retire_buttons(key, chat, self.outbox.button_of(key, ACTION))
        self._shift(row, back - now)
        self.outbox.enqueue_text(
            f"fact_moved_back:{key}", chat,
            self.locale.text("fact_moved_back").format(date=back.strftime("%d.%m.%Y")),
            reply_to=self.outbox.message_id(key),
        )  # fmt: skip
        self.events.log("fact_moved_back", {"item": int(row["id"])})
        return True

    # ---- helpers -----------------------------------------------------------------------------------------------------
    def _today(self) -> date:
        return datetime.fromtimestamp(self.clock(), self.reminders.zone).date()

    def _shown(self, row: sqlite3.Row) -> date | None:
        """The day the item stands on: a one-off's own; a repeat's next one from today (as the fact's date is told)."""
        if row["on_date"] is None:
            return None
        start = date.fromisoformat(str(row["on_date"]))
        rule = None if row["rule"] is None else Rule.from_json(str(row["rule"]))
        if rule is None or rule.kind == "once":
            return start
        zone = self.reminders.zone
        after = datetime.combine(self._today(), time(0), zone) - timedelta(seconds=1)
        found = next_occurrence(rule, start, time(0), zone, after)
        return None if found is None else found.astimezone(zone).date()

    def _shift(self, row: sqlite3.Row, delta: timedelta) -> None:
        """The item and its active reminders by `delta`: each reminder keeps its lead; one Core cannot move (its time
        passed, or quiet hours for an exact one) stays as it was; a repeat's rows follow."""
        if not delta:
            return
        item = int(row["id"])
        on_date = date.fromisoformat(str(row["on_date"])) + delta
        matters.update_item(self.conn, item, self.clock(), on_date=on_date.isoformat())
        for reminder in self.conn.execute(
            "SELECT id, created_by, start_date FROM reminder WHERE item_id = ? AND state = 'active' ORDER BY id",
            (item,),
        ).fetchall():
            start = date.fromisoformat(str(reminder["start_date"])) + delta
            try:
                self.reminders.move(str(reminder["created_by"]), int(reminder["id"]), start, None)
            except ReminderRefused:  # QuietHours too
                self.events.log("fact_move_reminder_kept", {"reminder": int(reminder["id"])})
        if row["rule"] is not None and Rule.from_json(str(row["rule"])).kind != "once":
            periods.reanchored(self.conn, item, self._today(), self.reminders.zone, self.clock())

    def _tell(self, row: sqlite3.Row, old: date, new: date, key: str) -> None:
        creator = self.members.get(str(row["created_by"]))
        if creator is None:
            return
        token = secrets.token_hex(16)
        label = self.locale.text("fact_back_button")
        text = self.locale.text("fact_moved").format(text=row["text"], date=new.strftime("%d.%m.%Y"))
        markup = {"inline_keyboard": [[{"text": label, "callback_data": callback_data(token)}]]}
        with transaction(self.conn):
            if not self.outbox.enqueue_text(key, creator.telegram_id, text, reply_markup=markup):
                return
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (token, f"{ACTION}{row['id']}:{old.isoformat()}", creator.telegram_id, key,
                 self.clock() + BACK_TTL_SECONDS),
            )  # fmt: skip

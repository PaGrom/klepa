"""Bills PR 2a: a deadline's fact got another date. Core moves each open item bound to it, and the item's reminders with
it, by the same number of days, and tells the item's creator once, with "Put back" to put it back (design
2026-12-21-klepa-bills-and-summaries-design.md; the question it replaces asked first, stage 4b part 2), and whoever else
the item reminds, with no button (#896)."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time as _time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time, timedelta

from . import matters, periods
from .buttons import callback_data
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .locale import Locale
from .recurrence import (
    Rule,
    anchored,
    date_parts,
    ends_short_month,
    first_with,
    in_quiet_hours,
    month_day,
    next_occurrence,
    occurrence_for,
    quiet_end,
)
from .reminders import ReminderRefused, Reminders, for_right_now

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
        creator is told once. A date standing in conflict with a person's word moves nothing, nor does a paper's date
        a thing changed since that paper came (#1010). The items moved."""
        fact = self.conn.execute(
            "SELECT conflict_with, field_value, repeat, source_evidence_id FROM fact WHERE key = ? AND version = ?",
            (new_key, new_version),
        ).fetchone()
        if fact is not None and fact["conflict_with"] is not None:
            return 0
        new = date.fromisoformat(new_date)
        value = "" if fact is None else str(fact["field_value"] or "").strip()
        parts = date_parts(value)
        # the 31st, where `new_date` is 28 February (#469); None for that very date, which names no other day
        day = None if parts is None or value == new_date else parts[2]
        whole = parts is not None and parts[0] is not None and fact is not None and fact["repeat"] is not None
        written = date.fromisoformat(value) if whole else None  # one date of a repeat: an invoice's
        before = self.conn.execute(
            "SELECT field_value FROM fact WHERE key = ? AND version = ?", (old_key, old_version)
        ).fetchone()
        stood = "" if before is None else str(before[0] or "").strip()
        # 28 February, then 28 March: a move only for an item that comes on the 31st (`_follow`)
        same = date.fromisoformat(stood) if written and ends_short_month(stood) else None
        if same is not None and written is not None and same.day != written.day:
            same = None
        moved = 0
        items = self.conn.execute(
            "SELECT * FROM item WHERE fact_key = ? AND fact_version <= ? AND state = 'open' ORDER BY id",
            (old_key, old_version),
        ).fetchall()
        paper = None if fact is None or fact["source_evidence_id"] is None else str(fact["source_evidence_id"])
        for row in items:
            try:  # the fact is kept already: one item's failure is no failure of the model's call (#599)
                if paper is not None and (newer := matters.newer_than(self.conn, row, paper)) is not None:
                    what = {"item": int(row["id"]), "newer": newer, "what": ["date"]}
                    self.events.log("old_paper_left", what)
                    continue
                if not self._follow(row, new, day, written, same, new_key, new_version):
                    continue
                moved += 1
                if paper is not None:  # whose word the day is now (#1010)
                    matters.by_paper(self.conn, int(row["id"]), paper)
                else:
                    matters.by_person(self.conn, int(row["id"]), self.clock())
            except Exception as exc:
                self.events.log("fact_move_failed", {"item": int(row["id"]), "error": type(exc).__name__})
        return moved

    def _follow(
        self, row: sqlite3.Row, new: date, day: int | None, written: date | None, same: date | None, new_key: str,
        new_version: int,
    ) -> int:  # fmt: skip
        old = self._shown(row)
        if old is None:
            return 0
        # February's invoice of a bill due on the 31st says the 28th: its own day, whenever it is read
        own = written is not None and self._own_day(row, written)
        own = own or (same is not None and not self._own_day(row, same))  # it stands on a day the person chose
        there = self.reminders.on_item(int(row["id"]))
        lines = None if own else self._shift(row, old, new, day)
        matters.update_item(self.conn, int(row["id"]), self.clock(), fact_key=new_key, fact_version=new_version)
        if lines is not None:
            key, first = f"fact_moved:{row['id']}:{new_key}:{new_version}", self._first_new(row, old, new)
            self._tell(row, old, first, key, lines)
            self._tell_others(row, there, first, key)
        self.events.log("fact_moved", {"item": int(row["id"]), "days": (new - old).days})
        return 1

    def back_pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """ "Put back" by the item's creator: the item and its reminders go back to the day they stood on."""
        parts = str(button["action"])[len(ACTION) :].split(":")
        if len(parts) not in (2, 3) or not all(part.isdigit() for part in (parts[0], *parts[2:])):
            return False
        try:
            back = date.fromisoformat(parts[1])
        except ValueError:
            return False
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (int(parts[0]),)).fetchone()
        if row is None or person is None or row["created_by"] != person:
            return False
        key, chat = str(button["outbound_key"]), self.members[person].telegram_id
        now = self._shown(row) if row["state"] == "open" else None
        if now is None:  # the item is over: the button has nothing to put back
            if self._spent(key):
                self.outbox.retire_buttons(key, chat)
            return False
        if not self._spent(key):
            return False
        there = self.reminders.on_item(int(row["id"]))
        try:
            lines = self._shift(row, now, back, int(parts[2]) if len(parts) == 3 else None)
            matters.by_person(self.conn, int(row["id"]), self.clock())
        except Exception:
            self.conn.execute("UPDATE button_action SET used_at = NULL WHERE outbound_key = ?", (key,))
            raise
        self.outbox.retire_buttons(key, chat, self.outbox.button_of(key, ACTION))
        self.outbox.enqueue_text(
            f"fact_moved_back:{key}", chat,
            "\n".join([self.locale.text("fact_moved_back").format(date=back.strftime("%d.%m.%Y")), *(lines or [])]),
            reply_to=self.outbox.message_id(key),
        )  # fmt: skip
        self._tell_others(row, there, back, key, put_back=True)
        self.events.log("fact_moved_back", {"item": int(row["id"])})
        return True

    # ---- helpers -----------------------------------------------------------------------------------------------------
    def _spent(self, key: str) -> bool:
        """The message's button is used by this press; False when it was already."""
        return bool(
            self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                (str(self.clock()), key),
            ).rowcount
        )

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

    @staticmethod
    def _month_day(row: sqlite3.Row) -> int | None:
        """The day of the month the item's repeat comes on; None for a one-off and a repeat by days or weeks."""
        if row["rule"] is None:
            return None
        return month_day(Rule.from_json(str(row["rule"])), date.fromisoformat(str(row["on_date"])))

    def _own_day(self, row: sqlite3.Row, day: date) -> bool:
        """Whether a date is one of the days of the item's repeat by the month as they are now."""
        if self._month_day(row) is None:
            return False
        start = date.fromisoformat(str(row["on_date"]))
        rule = Rule.from_json(str(row["rule"]))
        return occurrence_for(rule, start if rule.kind == "months" else day, 0, day) == day

    def _first_new(self, row: sqlite3.Row, old: date, new: date) -> date:
        """The first of the item's days that a move changed: `new`, or, when that is the date it stood on (the 28th
        and the 31st in February), the next one."""
        if old != new:
            return new
        after = datetime.combine(new, time(23, 59), self.reminders.zone)
        moved = self.conn.execute("SELECT rule, on_date FROM item WHERE id = ?", (row["id"],)).fetchone()
        rule, start = Rule.from_json(str(moved["rule"])), date.fromisoformat(str(moved["on_date"]))
        found = next_occurrence(rule, start, time(0), self.reminders.zone, after)
        return new if found is None else found.date()

    def _shift(self, row: sqlite3.Row, old: date, target: date, day: int | None) -> list[str] | None:
        """The item from the day it stands on (`old`) to `target`: a one-off and its reminders by the gap, each
        keeping its lead; a repeat on the new day itself, its rule anchored there and each reminder its lead before it
        (the final review's I2, I3); a repeat's rows follow. `day`: the target's true day of the month, which a short
        month may have cut (#469); None when the target is as it reads. A reminder Core cannot move stays, unless it
        would now come after the item's day: then it goes (I4). A reminder that waits for a button goes off (#614).
        What the person is told of these; None when nothing moved."""
        item = int(row["id"])
        rule = None if row["rule"] is None else Rule.from_json(str(row["rule"]))
        repeat = rule is not None and rule.kind != "once"
        stood = self._month_day(row)
        if old == target and (day is None or stood in (None, day)):
            return None
        fields: dict[str, object] = {"on_date": target.isoformat()}
        first = target
        if repeat:
            assert rule is not None
            first = first_with(rule, target, day)
            fields = {"on_date": first.isoformat(), "rule": anchored(rule, target, day).to_json()}
        matters.update_item(self.conn, item, self.clock(), **fields)
        zone, dropped = self.reminders.zone, False
        for reminder in self.conn.execute(
            "SELECT * FROM reminder WHERE item_id = ? AND state = 'active' ORDER BY id",
            (item,),
        ).fetchall():
            if for_right_now(reminder):  # it goes out in a moment, wherever its thing is (#824); a repeat's is of today
                if not repeat:
                    self.reminders.leave_behind(int(reminder["id"]), target)
                continue
            lead, own = int(reminder["days_before"]), None
            if repeat:
                start = first - timedelta(days=lead)
                own = Rule.from_json(str(reminder["rule"]))
                own = anchored(own, target, day) if own.kind in ("monthly", "yearly") else None
                if old == target:  # the days after it alone are new: this one, paid or reminded of, stays as it is
                    self.reminders.reanchor(int(reminder["id"]), start, own)
                    continue
            else:
                start = date.fromisoformat(str(reminder["start_date"])) + (target - old)
            try:
                self.reminders.move(str(reminder["created_by"]), int(reminder["id"]), start, None, rule=own)
            except ReminderRefused:  # QuietHours too
                if date.fromisoformat(str(reminder["start_date"])) > target:  # it would come after the day
                    creator = str(reminder["created_by"])
                    self.reminders.cancel(creator, int(reminder["id"]), item_too=False, by=creator)
                    dropped = True
                self.events.log("fact_move_reminder_kept", {"reminder": int(reminder["id"]), "dropped": dropped})
        if repeat:
            periods.reanchored(self.conn, item, self._today(), zone, self.clock())
        lines = ["fact_reminder_dropped"] if dropped else []
        if self.reminders.forget_asked(None, item):  # #614: a press would set a reminder on the old day
            lines.append("fact_button_off")
        return [self.locale.text(line) for line in lines]

    def _tell_others(
        self, row: sqlite3.Row, there: Sequence[sqlite3.Row], day: date, key: str, *, put_back: bool = False
    ) -> None:
        """#896: whoever else the item reminds hears of its new day too, and of "Put back": once, after the quiet hours,
        with no button. `there`: its reminders before. The move is made by now, so nothing here may fail it."""
        try:
            left = {int(one["id"]) for one in self.reminders.on_item(int(row["id"]))}
            went = {who for one in there if int(one["id"]) not in left for who in json.loads(one["recipients"])}
            now = datetime.fromtimestamp(self.clock(), self.reminders.zone)
            quiet, zone = self.reminders.quiet, self.reminders.zone
            morning = quiet_end(now, quiet, zone).timestamp() if in_quiet_hours(now, quiet, zone) else None
            for person in self._others(row, there, key):
                theirs = f"{key}:{person}"
                untold = put_back and (self.outbox.withdraw(theirs) or self.outbox.state(theirs) == "FAILED")
                if untold and person not in went:  # nothing has changed for them
                    continue
                answers = self.outbox.message_id(theirs) if put_back else None
                text = self.locale.text("fact_moved" if answers is None else "fact_moved_back")
                lines = [text.format(text=row["text"], date=day.strftime("%d.%m.%Y"))]
                lines += [self.locale.text("fact_reminder_dropped")] if person in went else []
                self.outbox.enqueue_text(
                    f"fact_moved_back:{theirs}" if put_back else theirs, self.members[person].telegram_id,
                    "\n".join(lines), reply_to=answers, not_before=morning,
                )  # fmt: skip
        except Exception as exc:
            self.events.log("fact_move_untold", {"item": int(row["id"]), "error": type(exc).__name__})

    def _others(self, row: sqlite3.Row, there: Sequence[sqlite3.Row], key: str) -> list[str]:
        """Whom the item reminds beside its creator, or was told of this move, if they may see it."""
        people = {who for one in there for who in json.loads(one["recipients"])}
        owner = next(person for person, member in self.members.items() if member.role == "owner")
        people.add(matters.bill_person(row, owner))  # whose morning line a bill is; of anything else its creator
        people |= {person for person in self.members if self.outbox.state(f"{key}:{person}") is not None}
        people &= self.members.keys() - {str(row["created_by"])}
        return sorted(person for person in people if matters.item_visible(self.conn, person, row))

    def _tell(self, row: sqlite3.Row, old: date, new: date, key: str, lines: list[str]) -> None:
        creator = self.members.get(str(row["created_by"]))
        if creator is None:
            return
        token = secrets.token_hex(16)
        label = self.locale.text("fact_back_button")
        text = self.locale.text("fact_moved").format(text=row["text"], date=new.strftime("%d.%m.%Y"))
        text = "\n".join([text, *lines])
        day = self._month_day(row)
        action = f"{ACTION}{row['id']}:{old.isoformat()}" + ("" if day is None else f":{day}")
        markup = {"inline_keyboard": [[{"text": label, "callback_data": callback_data(token)}]]}
        with transaction(self.conn):
            if not self.outbox.enqueue_text(key, creator.telegram_id, text, reply_markup=markup):
                return
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (token, action, creator.telegram_id, key, self.clock() + BACK_TTL_SECONDS),
            )
        for older in self.conn.execute(  # an earlier move's button would put the item on the day before last (#599)
            "SELECT outbound_key FROM button_action WHERE substr(action, 1, ?) = ? AND used_at IS NULL "
            "AND outbound_key != ?",
            (len(f"{ACTION}{row['id']}:"), f"{ACTION}{row['id']}:", key),
        ).fetchall():
            if self._spent(str(older[0])):
                self.outbox.retire_buttons(str(older[0]), creator.telegram_id)

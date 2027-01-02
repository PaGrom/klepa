"""Bills PR 2b: a nudged bill (`item.nudge = 1`) reminds its one person two days before each open period's due day
and every morning from that day until it is paid (never the day before). All of one person's bills of a morning make
one message, written by the model in a turn like the week summary's, or Core's template after ten minutes; a ✅ per
bill closes exactly the periods its line stood for (design 2026-12-21-klepa-bills-and-summaries-design.md, R2.0.1-3,
R2.6, R3.4, R4.5, R5.1). Nothing here touches `reminder` rows: a nudged bill has none."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time as _time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from datetime import time as time_of_day

from . import matters, payments
from .aio import sleep_or_stop
from .buttons import callback_data, named_labels
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.served import clean
from .locale import Locale
from .periods import end_day, expected
from .recurrence import in_quiet_hours
from .reminders import Reminders

NUDGE_AT = time_of_day(9, 0)  # local: with the week summary, which goes first on a Monday
LEAD_DAYS = 2  # two days before; then from the due day on
NUDGE_TURN_SECONDS = 600.0  # the model's text, or the template after this
BUTTON_SECONDS = 24 * 3600.0  # the next morning brings a new message
NUDGE_ACTION = "nudge_paid:"
TEXT_CHARS = 1000
TEMPLATE_CHARS = 4000  # inside Telegram's 4096 for one message
TICK_SECONDS = 30.0
KEPT = (  # a bill still nudged and kept: open, its thing open, the period within its end (queue and send alike)
    "r.state = 'open' AND i.state = 'open' AND i.nudge = 1 AND i.kind = 'due' "
    f"AND (i.end_date IS NULL OR {end_day('r', 'i.nudge')} <= i.end_date) "
    "AND (i.matter_id IS NULL OR EXISTS (SELECT 1 FROM matter m WHERE m.id = i.matter_id AND m.state = 'open'))"
)


class NudgeRefused(Exception):
    """A nudge's write the turn must fix: the message says what."""


class Nudges:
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
        self.owner = next(person for person, member in members.items() if member.role == "owner")
        self.turns = False  # a reader writes the text; without one Core's template goes at once

    # ---- the morning's nudges ----------------------------------------------------------------------------------------
    def due_rows(self, person: str, today: date) -> dict[int, list[sqlite3.Row]]:
        """The person's open periods due this morning, by item, oldest first: two days before their day, and from
        their day on. A bill no longer kept (cancelled, its thing closed, a period after its end) has none."""
        found: dict[int, list[sqlite3.Row]] = {}
        for row in self.conn.execute(
            "SELECT r.*, i.space_id, i.nudge, i.source, i.created_by, i.payer "
            "FROM due_period r JOIN item i ON i.id = r.item_id "
            f"WHERE {KEPT} AND (r.due_on <= ? OR r.due_on = ?) ORDER BY r.item_id, r.due_on, r.cycle",
            (today.isoformat(), (today + timedelta(days=LEAD_DAYS)).isoformat()),
        ):
            if matters.bill_person(row, self.owner) == person:
                found.setdefault(int(row["item_id"]), []).append(row)
        return found

    def queue(self, day: str) -> int:
        """The daily job at 09:00: one nudge for each person with bills due, once a day. How many were queued."""
        today = date.fromisoformat(day)
        queued = 0
        self.conn.execute(  # the bills of one who is a member no more go back to whose they were (#1250)
            "UPDATE item SET payer = NULL WHERE payer NOT IN (SELECT value FROM json_each(?))",
            (json.dumps(list(self.members)),),
        )
        for person in self.members:
            try:  # one person's broken bills leave the others theirs
                due = self.due_rows(person, today)
            except Exception as exc:
                self.events.log("nudge_failed", {"error": type(exc).__name__})
                continue
            if not due:
                continue
            for item in due:  # a bill filed minutes ago is told of first (#726); the nudge waits for nothing
                self.reminders.before_firing(item, self.clock())
            texts = {item: self._text(person, item) for item in due}
            template = self._fitted([self.line(texts[i], due[i]) for i in due])
            with transaction(self.conn):
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO bill_nudge(person_id, day, template, state, queued_at) "
                    "VALUES (?, ?, ?, 'queued', ?)",
                    (person, day, template, self.clock()),
                )
                if not cursor.rowcount:
                    continue
                for item, rows in due.items():
                    self.conn.execute(
                        "INSERT INTO bill_nudge_line(nudge_id, item_id, row_ids, text) VALUES (?, ?, ?, ?)",
                        (cursor.lastrowid, item, json.dumps([int(row["id"]) for row in rows]), texts[item]),
                    )
            queued += 1
        if queued:
            self.events.log("nudge_queued", {"nudges": queued})
        return queued

    async def on_day(self, day: str) -> None:
        """The daily job's form of `queue`."""
        self.queue(day)

    def _text(self, person: str, item: int) -> str:
        """The bill's words for this person (#1153)."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        return self.reminders.named_to(person, row, str(row["text"]))

    def _doubt(self, periods: Sequence[int], before: float | None = None) -> sqlite3.Row | None:
        """What a silent filing was not sure of about one of a bill's periods (#851): the oldest not asked yet, one a
        message, so that the bill's button answers it alone. `before`: known when Klepa's words were begun."""
        return next(
            (
                doubt
                for doubt in payments.doubts(self.conn, periods, ("pending",))
                if before is None or float(doubt["created_at"]) <= before
            ),
            None,
        )

    def line(self, text: str, rows: list[sqlite3.Row]) -> str:
        """Core's line for a bill: its text, and its periods when it has several or a named one; with the question
        whether one of them is paid (#851)."""
        doubt = self._doubt([int(row["id"]) for row in rows])
        if len(rows) == 1 and not rows[0]["label"]:
            line = str(self.locale.text("nudge_line").format(text=text))
        else:
            named = self.locale.text("nudge_and").join(self._period(row) for row in rows)
            line = str(self.locale.text("nudge_periods").format(text=text, periods=named))
        return line if doubt is None else f"{line}\n{doubt['question']}"

    def _period(self, row: sqlite3.Row) -> str:
        day = date.fromisoformat(str(row["due_on"]))
        if row["label"]:
            return str(row["label"])
        said = f"{day:%d.%m}"
        return self.locale.text("about_day").format(day=said) if expected(self.conn, row) else said  # #1046

    def _fitted(self, bills: list[str]) -> str:
        """Core's own text: the header and a line per bill, as many as one message holds."""
        text = str(self.locale.text("nudge_header"))
        for kept in range(len(bills), 0, -1):
            more = [self.locale.text("summary_more").format(n=len(bills) - kept)] if kept < len(bills) else []
            text = "\n".join([self.locale.text("nudge_header"), *bills[:kept], *more])
            if len(text) <= TEMPLATE_CHARS:
                break
        return text[:TEMPLATE_CHARS]

    # ---- the turn ----------------------------------------------------------------------------------------------------
    def _lines(self, nudge: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM bill_nudge_line WHERE nudge_id = ? ORDER BY id", (nudge,)).fetchall()

    def turn_text(self, nudge: int) -> str:
        """The nudge turn's message: each bill by id with its periods and how they stand today, as data, cleaned of
        Core's and the gateway's marks."""
        row = self.conn.execute("SELECT * FROM bill_nudge WHERE id = ?", (nudge,)).fetchone()
        if row is None:
            return ""
        today = date.fromisoformat(str(row["day"]))
        member = self.members.get(str(row["person_id"]))
        name = clean(member.name) if member is not None else "the person"
        lines = []
        for line in self._lines(nudge):
            doubt = self._doubt([int(ident) for ident in json.loads(line["row_ids"])])
            for ident in json.loads(line["row_ids"]):
                period = self.conn.execute("SELECT * FROM due_period WHERE id = ?", (ident,)).fetchone()
                if period is None:
                    continue
                due = date.fromisoformat(str(period["due_on"]))
                when = "due today" if due == today else (
                    f"due in {(due - today).days} days" if due > today else f"{(today - due).days} days late"
                )  # fmt: skip
                day = f"due {due.isoformat()}"
                if expected(self.conn, period):  # #1046: as firm as any, but for the day
                    day = f"usually due about {due.isoformat()}: no paper names the day"
                    when = f"{when}, by the usual day, and not marked paid"
                parts = [f"n{line['id']}", str(line["text"]), str(period["label"] or due.isoformat()), day, when]
                if doubt is not None and int(doubt["row_id"]) == int(ident):
                    parts.append(f"maybe paid: {doubt['question']}")
                lines.append("- " + " | ".join(" ".join(clean(part).split()) for part in parts))
        head = (
            f"The bills {name} pays, this morning ({today.isoformat()} {today.strftime('%A')}). A line per period; "
            "lines with one id are one bill. Write the message and call klepa__write_nudge with it and every id, "
            "each once, then answer with the one word: done."
        )
        return head + "\n\n" + "\n".join(lines)

    def write(self, nudge: int, text: str, ids: Sequence[str]) -> None:
        """The turn's text, kept only when it names exactly the nudge's bills."""
        row = self.conn.execute("SELECT state FROM bill_nudge WHERE id = ?", (nudge,)).fetchone()
        if row is None or row["state"] != "running":
            raise NudgeRefused(
                "the nudge is written" if row is not None and row["state"] == "written" else "the nudge is over"
            )
        listed = {f"n{line['id']}" for line in self._lines(nudge)}
        if set(ids) != listed or len(ids) != len(listed):
            raise NudgeRefused("ids: every listed id, each once, and no other")
        text = text.strip()
        if not text or len(text) > TEXT_CHARS:
            raise NudgeRefused(f"text: the message, at most {TEXT_CHARS} characters")
        self.conn.execute(
            "UPDATE bill_nudge SET state = 'written', text = ?, ended_at = ? WHERE id = ? AND state = 'running'",
            (text, self.clock(), nudge),
        )
        self.events.log("nudge_written", {})

    # ---- sending -----------------------------------------------------------------------------------------------------
    def _theirs(self, line: sqlite3.Row, person: str) -> bool:
        """Nobody took the bill over since the line was made (#1250)."""
        item = self.conn.execute("SELECT * FROM item WHERE id = ?", (line["item_id"],)).fetchone()
        return item is not None and matters.bill_person(item, self.owner) == person

    def _live(self, line: sqlite3.Row) -> list[int]:
        """The line's periods still to pay: open, of a bill still kept and nudged."""
        return [
            int(ident)
            for ident in json.loads(line["row_ids"])
            if self.conn.execute(
                f"SELECT 1 FROM due_period r JOIN item i ON i.id = r.item_id WHERE r.id = ? AND {KEPT}",
                (ident,),
            ).fetchone()
        ]

    def send_pending(self) -> int:
        """Nudges ready to go: written ones as written, the others as Core's template; never in quiet hours, never
        after their day, and after the person's week summary. A bill paid meanwhile is left out, and then Core's
        template goes in place of a text that named it. How many were sent."""
        now = self.clock()
        zone = self.reminders.zone
        today = datetime.fromtimestamp(now, zone).date().isoformat()
        dropped = self.conn.execute(
            "UPDATE bill_nudge SET state = 'dropped', ended_at = ? WHERE day < ? AND sent_at IS NULL "
            "AND state NOT IN ('sent', 'dropped')",
            (now, today),
        ).rowcount
        if dropped:
            self.events.log("nudge_dropped", {"nudges": dropped})
        if self.turns:
            self.conn.execute(
                "UPDATE bill_nudge SET state = 'cancelled', error = 'no turn in time', ended_at = ? "
                "WHERE state IN ('queued', 'running') AND queued_at + ? <= ?",
                (now, NUDGE_TURN_SECONDS, now),
            )
        else:
            self.conn.execute(
                "UPDATE bill_nudge SET state = 'cancelled', error = 'no turns', ended_at = ? "
                "WHERE state IN ('queued', 'running')",
                (now,),
            )
        if in_quiet_hours(datetime.fromtimestamp(now, zone), self.reminders.quiet, zone):
            return 0
        rows = self.conn.execute(
            "SELECT * FROM bill_nudge n WHERE state IN ('written', 'failed', 'cancelled') AND sent_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM week_summary w WHERE w.person_id = n.person_id AND w.sent_at IS NULL "
            "AND w.state NOT IN ('sent', 'dropped') AND w.week_start > date(n.day, '-7 days')) ORDER BY id"
        ).fetchall()
        sent = 0
        for row in rows:  # each person's on its own: one that fails holds no other
            try:
                sent += self._send(row, now)
            except Exception as exc:  # logged by its kind, tried again next pass
                self.events.log("nudges_failed", {"step": "send", "error": type(exc).__name__})
        return sent

    def _send(self, nudge: sqlite3.Row, now: float) -> int:
        member = self.members.get(str(nudge["person_id"]))
        lines = self._lines(int(nudge["id"]))
        live = {
            int(line["id"]): self._live(line) if self._theirs(line, str(nudge["person_id"])) else [] for line in lines
        }
        kept = [line for line in lines if live[int(line["id"])]]
        whole = all(live[int(line["id"])] == [int(i) for i in json.loads(line["row_ids"])] for line in lines)
        bills: list[str] = []  # Core's own lines, when they go in place of the written text
        if nudge["state"] == "written" and whole:
            text = str(nudge["text"])
        else:
            rows = {
                int(line["id"]): [
                    self.conn.execute("SELECT * FROM due_period WHERE id = ?", (ident,)).fetchone()
                    for ident in live[int(line["id"])]
                ]
                for line in kept
            }
            bills = [self.line(str(line["text"]), rows[int(line["id"])]) for line in kept]
            text = self._fitted(bills)
        # the questions in it: a bill's button then closes the period asked about and no other, and says which (#851)
        begun = None if bills or nudge["started_at"] is None else float(nudge["started_at"])
        asked = {ident: doubt for ident in live if (doubt := self._doubt(live[ident], begun)) is not None}
        names, only = [], False
        for line in kept:
            ident, name = int(line["id"]), str(line["text"])
            if ident in asked and len(live[ident]) > 1:
                live[ident], only = [int(asked[ident]["row_id"])], True
                row = self.conn.execute("SELECT * FROM due_period WHERE id = ?", (live[ident][0],)).fetchone()
                name = self.locale.text("nudge_periods").format(text=name, periods=self._period(row))
                name = name.removeprefix("• ")
            names.append(name)
        key = f"nudge:{nudge['person_id']}:{nudge['day']}"
        sent = 0
        with transaction(self.conn):
            if kept and member is not None:
                markup, buttons = [], []
                labels, numbered = named_labels(
                    self.locale.text("nudge_paid_button"),
                    None if only else self.locale.text("nudge_paid_alone"),
                    names,
                    TEMPLATE_CHARS - len(text) - 2,
                    numbers=True,
                )
                if numbered and bills and not only:  # each bill once: its line takes the number
                    text = self._fitted([f"{n}. {bill.removeprefix('• ')}" for n, bill in enumerate(bills, 1)])
                elif numbered:
                    text = "\n".join([text, "", *numbered])
                for line, label in zip(kept, labels, strict=True):
                    token = secrets.token_hex(16)
                    markup.append([{"text": label, "callback_data": callback_data(token)}])
                    buttons.append((token, f"{NUDGE_ACTION}{line['id']}"))
                    self.conn.execute(  # a press closes these, no more (R4.5)
                        "UPDATE bill_nudge_line SET row_ids = ? WHERE id = ?",
                        (json.dumps(live[int(line["id"])]), line["id"]),
                    )
                if self.outbox.enqueue_text(key, member.telegram_id, text, reply_markup={"inline_keyboard": markup}):
                    sent = 1
                    self.conn.executemany(  # asked once: the next morning only reminds
                        "UPDATE payment_question SET state = 'asked', asked_at = ? WHERE id = ?",
                        [(now, doubt["id"]) for doubt in asked.values() if not bills or doubt["question"] in text],
                    )
                    for token, action in buttons:
                        self.conn.execute(
                            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (token, action, member.telegram_id, key, now + BUTTON_SECONDS),
                        )
            self.conn.execute("UPDATE bill_nudge SET state = 'sent', sent_at = ? WHERE id = ?", (now, nudge["id"]))
        self.events.log(
            "nudge_sent" if sent else "nudge_empty",
            {"written": nudge["state"] == "written" and whole, "bills": len(kept)},
        )
        return sent

    # ---- the press ---------------------------------------------------------------------------------------------------
    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """A bill's ✅: the periods its line stood for are paid, by the person it nudges; once."""
        ident = str(button["action"])[len(NUDGE_ACTION) :]
        if not ident.isdigit() or person is None:
            return False
        line = self.conn.execute(
            "SELECT l.*, n.person_id, n.sent_at FROM bill_nudge_line l JOIN bill_nudge n ON n.id = l.nudge_id "
            "WHERE l.id = ?",
            (int(ident),),
        ).fetchone()
        if line is None or str(line["person_id"]) != person:
            return False
        now = self.clock()
        with transaction(self.conn):
            if not self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE id = ? AND used_at IS NULL", (str(now), button["id"])
            ).rowcount:
                return False
            for period in json.loads(line["row_ids"]):
                row = self.conn.execute("SELECT * FROM due_period WHERE id = ?", (period,)).fetchone()
                if row is not None and row["state"] == "open":
                    doubt = next(  # only what this very message asked: a plain reminder's press proves no receipt
                        (one for one in payments.doubts(self.conn, [int(period)], ("asked",))
                         if one["asked_at"] == line["sent_at"]),
                        None,
                    )  # fmt: skip
                    self.reminders.close_occurrence(int(row["item_id"]), str(row["cycle"]), person, now, by_klepa=False,
                                                    evidence=None if doubt is None else doubt["record"])  # fmt: skip
                    if doubt is not None:
                        self.conn.execute(
                            "UPDATE payment_question SET state = 'yes', answered_at = ? WHERE id = ?",
                            (now, doubt["id"]),
                        )
        self.outbox.retire_buttons(str(button["outbound_key"]), int(button["chat_id"]), str(button["id"]))
        self.events.log("nudge_paid", {"periods": len(json.loads(line["row_ids"]))})
        return True

    def settle_lines(self) -> int:
        """A bill paid another way (a receipt, «paid» in words) is ticked on the morning's message; one cancelled
        meanwhile, and what a day's buttons did not take, only greys (#603). How many."""
        now = self.clock()
        settled = 0
        greyed: dict[str, int] = {}  # one edit per message for those with no tick
        for button in self.conn.execute(
            "SELECT b.*, l.row_ids, l.id AS line FROM button_action b JOIN bill_nudge_line l "
            "ON b.action = ? || l.id WHERE b.used_at IS NULL AND b.expires_at > ? AND b.action LIKE ?",
            (NUDGE_ACTION, now - BUTTON_SECONDS, f"{NUDGE_ACTION}%"),
        ).fetchall():
            live = self._live(button)
            if float(button["expires_at"]) > now and live:
                continue
            with transaction(self.conn):
                if not self.conn.execute(
                    "UPDATE button_action SET used_at = ? WHERE id = ? AND used_at IS NULL", (str(now), button["id"])
                ).rowcount:
                    continue
            settled += 1
            key, chat = str(button["outbound_key"]), int(button["chat_id"])
            if not live and self._paid(button):  # a part still open is no paid bill
                self.outbox.retire_buttons(key, chat, str(button["id"]))
            else:
                greyed[key] = chat
        for key, chat in greyed.items():
            self.outbox.retire_buttons(key, chat)
        return settled

    def _paid(self, line: sqlite3.Row) -> bool:
        return any(
            self.conn.execute("SELECT 1 FROM due_period WHERE id = ? AND state = 'done'", (ident,)).fetchone()
            for ident in json.loads(line["row_ids"])
        )

    # ---- the loop ----------------------------------------------------------------------------------------------------
    def tick(self) -> None:
        """Each step on its own: one that fails holds no other."""
        for step in (self.send_pending, self.settle_lines):
            try:
                step()
            except Exception as exc:
                self.events.log("nudges_failed", {"step": step.__name__, "error": type(exc).__name__})

    async def run(self, stop: asyncio.Event) -> None:
        """Sends what is ready, also while no reader runs and after quiet hours."""
        while not stop.is_set():
            self.tick()
            await sleep_or_stop(stop, TICK_SECONDS)

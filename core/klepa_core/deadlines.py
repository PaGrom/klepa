"""Stage 4b part 2: deadlines from documents (spec 6.3; design 2026-12-05-klepa-stage4b-deadlines-design.md).

The archive's deadlines are offered once per space. Core picks the candidates: current date facts of the space within
the next half year that no reminder is bound to and no offer named. A background turn of the space's reader peer reads
them and calls `offer_deadline` for each real deadline, in Klepa's words, with a proposed moment; it can set nothing.
When the turn ends Core sends each offer as a message of its own with Core's buttons, to the space's people; one press
answers an offer for all of them, and «Remind me» or «Both of us» sets the reminder, bound to the fact. When the fact
later gets another date, the reminder's creator is asked whether to move it; Core never moves it by itself.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from . import matters
from .buttons import callback_data
from .config import Member
from .db import transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .host.answers import rows
from .host.served import clean
from .locale import Locale
from .recurrence import Rule, in_quiet_hours, next_date, smallest_gap
from .reminders import ReminderRefused, Reminders

DIGEST_DAYS = 183  # the coming half year
DIGEST_EVERY_DAYS = 30  # #429: a space's digest comes back each month, with what is new since
MAX_CANDIDATES = 40
MAX_OFFERS = 20
LINE_CHARS = 200
OFFER_TTL_SECONDS = 7 * 86400.0
BIND_WINDOW_SECONDS = 1800.0  # #143: a record shown to the reminder's maker this soon before it, the one it was for
DEFAULT_TIME = "09:00"
ACTION = "deadline:"  # deadline:<me|both|no>:<offer>
FACT_ACTION = "fact_change:"  # fact_change:<move|keep>:<reminder>:<key>:<version>
_ISO = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


# A note keeps when someone asked to be reminded ("date:reminder", "date:reminder to book …"): that moment is no
# deadline of the record, so no offer, no week line and no binding takes it (the owner, 2026-12-07).
ASKED_REMINDER_KINDS = "date:reminder%"


class OfferRefused(Exception):
    """An offer Core does not keep, and why, for the digest's model."""


class Deadlines:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        reminders: Reminders,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.outbox = outbox
        self.locale = locale
        self.members = members
        self.zone = zone
        self.quiet = quiet
        self.reminders = reminders
        self.events = events
        self.clock = clock

    # ---- what the digest looks at ------------------------------------------------------------------------------------
    def candidates(self, space: str) -> list[str]:
        """The space's deadlines worth offering, nearest first: current date facts after today within the half year (a
        repeat by its next day), none bound to a reminder or named by an offer, none a digest showed before, none a
        member's yearly date (#429: a member's birthday is theirs to ask for; their passport's expiry is a deadline)."""
        today = self._today()
        until = today + timedelta(days=DIGEST_DAYS)
        unclaimed = (
            "f.space_id = ? AND f.superseded_by IS NULL AND f.status != 'hidden' AND f.conflict_with IS NULL "
            "AND f.field_kind LIKE 'date%' AND f.field_kind NOT LIKE ? "
            "AND NOT EXISTS (SELECT 1 FROM reminder r JOIN item i ON i.id = r.item_id "
            "WHERE i.fact_key = f.key AND r.state = 'active') "
            "AND NOT EXISTS (SELECT 1 FROM deadline_offer o WHERE o.fact_key = f.key) "
            "AND NOT EXISTS (SELECT 1 FROM deadline_offer o, json_each(o.also) j WHERE j.value = f.key) "
            "AND NOT EXISTS (SELECT 1 FROM deadline_considered c WHERE c.fact_key = f.key) "
            "AND NOT (f.repeat IS 'yearly' AND EXISTS (SELECT 1 FROM entity e WHERE e.id = f.entity_id "
            "AND e.person_id IS NOT NULL))"
        )
        found: list[tuple[str, int, str]] = [
            (str(row["field_value"]), int(row["id"]), str(row["key"]))
            for row in self.conn.execute(
                f"SELECT f.id, f.key, f.field_value FROM fact f WHERE {unclaimed} AND f.repeat IS NULL "
                "AND f.field_value GLOB ? AND f.field_value > ? AND f.field_value <= ?",
                (space, ASKED_REMINDER_KINDS, _ISO, today.isoformat(), until.isoformat()),
            )
        ]
        for row in self.conn.execute(
            f"SELECT f.id, f.key, f.field_value, f.repeat FROM fact f WHERE {unclaimed} AND f.repeat IS NOT NULL",
            (space, ASKED_REMINDER_KINDS),
        ):
            day = next_date(str(row["field_value"]), str(row["repeat"]), today)
            if day is not None and day <= until:
                found.append((day.isoformat(), int(row["id"]), str(row["key"])))
        return [key for _, _, key in sorted(found)[:MAX_CANDIDATES]]

    def considered(self, digest: int) -> None:
        """#429: what a done digest listed is not listed again, offered or not: it showed it to the model once. A
        digest that used all its offers had no room for the rest: only what it offered counts (review M5)."""
        row = self.conn.execute("SELECT state, candidates FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        if row is None or row["state"] != "done":
            return
        offered = self._offered(digest)
        listed = json.loads(row["candidates"])
        full = len({str(item["fact_key"]) for item in self._offers(digest)}) >= MAX_OFFERS
        self.conn.executemany(
            "INSERT OR IGNORE INTO deadline_considered(fact_key, digest_id, at) VALUES (?, ?, ?)",
            [(key, digest, self.clock()) for key in listed if not full or key in offered],
        )

    def quiet_now(self) -> bool:
        """The family's quiet hours: no digest then, so none of its messages comes at night."""
        return in_quiet_hours(self._now(), self.quiet, self.zone)

    # ---- the digest's tool -------------------------------------------------------------------------------------------
    def offer(
        self,
        digest: int,
        fact: str,
        line: str,
        text: str,
        date: str,
        time: str | None,
        also: Sequence[str],
        todo: bool = True,
    ) -> int:
        """One deadline offered with a reminder's text and moment, checked and kept until the turn ends. `todo` false:
        an appointment or event, whose reminder comes once without ✅ and ⏰ (the owner's check of 2026-12-14)."""
        row = self.conn.execute("SELECT * FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        if row is None or row["state"] != "running":
            raise OfferRefused("the digest is over")
        listed = set(json.loads(row["candidates"]))
        key = fact.removeprefix("fact:")
        merged = [item.removeprefix("fact:") for item in also]
        if key not in listed or any(item not in listed or item == key for item in merged):
            raise OfferRefused("not one of the listed deadlines")
        offered = self._offered(digest)
        if key in offered or any(item in offered for item in merged):
            raise OfferRefused("offered already")
        line, text = line.strip(), text.strip()
        if not line or len(line) > LINE_CHARS or "\n" in line or "\r" in line:
            raise OfferRefused(f"line: one line of at most {LINE_CHARS} characters")
        if not text or len(text) > LINE_CHARS:
            raise OfferRefused(f"text: what to remind of, at most {LINE_CHARS} characters")
        if len({str(item["fact_key"]) for item in self._offers(digest)}) >= MAX_OFFERS:
            raise OfferRefused(f"at most {MAX_OFFERS} offers in a digest")
        current = self.conn.execute(
            "SELECT key, version, field_value, repeat FROM fact WHERE key = ? AND superseded_by IS NULL "
            "AND status != 'hidden'",
            (key,),
        ).fetchone()
        repeat = None if current is None else current["repeat"]
        next_day = None if current is None else next_date(str(current["field_value"]), repeat, self._today())
        if next_day is None:
            raise OfferRefused("that deadline changed since it was listed: skip it")
        deadline = next_day.isoformat()  # a repeat's next day (#429)
        day = _date(date)
        if day is None or not self._today() < day <= next_day:
            raise OfferRefused(f"date: YYYY-MM-DD after today and on or before the deadline {deadline}")
        rule = _rule(repeat, next_day)
        gap = None if rule is None else smallest_gap(rule, next_day)
        if gap is not None and (next_day - day).days >= gap:  # it must come before the next one's day (#265)
            raise OfferRefused(f"date: at most {gap - 1} days before")
        at = DEFAULT_TIME if time is None else time
        try:
            clock = time_of_day.fromisoformat(at)
        except ValueError:
            raise OfferRefused("time: HH:MM") from None
        if len(at) != 5:
            raise OfferRefused("time: HH:MM")
        if in_quiet_hours(datetime.combine(day, clock, self.zone), self.quiet, self.zone):
            begin, end = (moment.strftime("%H:%M") for moment in self.quiet)
            raise OfferRefused(f"time: in quiet hours; pick one from {end} to {begin}")
        cursor = self.conn.execute(
            "INSERT INTO deadline_offer(digest_id, space_id, fact_key, fact_version, also, line, text, remind_date, "
            "remind_time, deadline, state, created_at, todo, repeat) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'offered', ?, ?, ?)",
            (
                digest,
                row["space_id"],
                key,
                int(current["version"]),
                json.dumps(merged),
                clean(line),
                clean(text),
                day.isoformat(),
                at,
                deadline,
                self.clock(),
                int(todo),
                repeat,
            ),
        )
        self.events.log("deadline_offered", {"digest": digest})
        return int(cursor.lastrowid or 0)

    def digest_text(self, digest: int) -> str:
        """The digest turn's message: the space's candidates not offered yet, each by its fact id, with what memory
        holds of it. What documents said is cleaned of Core's and the gateway's marks: it is data."""
        row = self.conn.execute("SELECT * FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        if row is None:
            return ""
        keys = self.remaining(digest)
        lines = []
        for key in keys:
            fact = self.conn.execute(
                "SELECT f.*, e.original_name FROM fact f LEFT JOIN evidence e ON e.id = f.source_evidence_id "
                "WHERE f.key = ? AND f.superseded_by IS NULL",
                (key,),
            ).fetchone()
            if fact is None:
                continue
            value = f"{fact['field_kind']} {fact['field_value']}"
            if fact["repeat"] is not None:  # #429: a date that comes back, with the day it comes next
                every = "every year" if fact["repeat"] == "yearly" else "every month"
                coming = next_date(str(fact["field_value"]), str(fact["repeat"]), self._today())
                value += f" ({every}, next {'?' if coming is None else coming.isoformat()})"
            parts = [
                f"fact:{key}",
                value,
                clean(str(fact["statement"])),
                "quote: " + clean(str(fact["quote"])),
            ]
            if fact["original_name"]:
                parts.append("record: " + clean(str(fact["original_name"])))
            lines.append("- " + " | ".join(" ".join(part.split()) for part in parts))  # one line per fact
        whose = "the family's shared documents" if row["space_id"] == "shared" else "one person's own documents"
        names = [clean(self.members[person].name) for person in self._people(str(row["space_id"]))]
        if len(names) > 1:  # who gets them: a reminder's text never names its own reader (the owner, 2026-12-06)
            who = f"Its reminders go to one of {', '.join(names)}, or to both."
        else:
            who = f"Its reminders go to {', '.join(names) or 'its owner'}."
        head = (
            f"Deadlines found in {whose}. {who} Today is {self._today().isoformat()}. For each real deadline call "
            "klepa__offer_deadline once, then answer with the one word: done."
        )
        return head + "\n\n" + "\n".join(lines)

    def remaining(self, digest: int) -> list[str]:
        """The digest's candidates it has not offered yet."""
        row = self.conn.execute("SELECT candidates FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        offered = self._offered(digest)
        return [] if row is None else [key for key in json.loads(row["candidates"]) if key not in offered]

    def send_pending(self) -> int:
        """Digests that ended and were not sent yet: one that ended in quiet hours, or whose send a stop cut off (the
        final review's I1 and I2). How many messages were queued."""
        rows = self.conn.execute(
            "SELECT id FROM deadline_digest WHERE state IN ('done', 'failed') AND sent_at IS NULL ORDER BY id"
        ).fetchall()
        return sum(self.send(int(row["id"])) for row in rows)

    def send(self, digest: int) -> int:
        """The digest's offers to the space's people, once: a header, then each offer by its deadline, with Core's
        buttons; never in quiet hours (they wait for `send_pending`). How many messages were queued."""
        row = self.conn.execute("SELECT * FROM deadline_digest WHERE id = ?", (digest,)).fetchone()
        if row is None or row["sent_at"] is not None or self.quiet_now():
            return 0
        space = str(row["space_id"])
        offers = [item for item in self._offers(digest) if item["state"] == "offered"]
        people = self._people(space)
        both = space == "shared" and len(people) > 1 and self.reminders.for_others
        kinds = ("me", "both", "no") if both else ("me", "no")
        sent = 0
        with transaction(self.conn):
            for person in people if offers else []:
                chat = self.members[person].telegram_id
                header = "deadline_digest_shared" if space == "shared" else "deadline_digest_personal"
                sent += self.outbox.enqueue_text(f"deadline_digest:{digest}:{person}", chat, self.locale.text(header))
                for item in offers:
                    sent += self._send_offer(item, person, kinds)
            self.conn.execute("UPDATE deadline_digest SET sent_at = ? WHERE id = ?", (self.clock(), digest))
        self.events.log("deadline_digest_sent", {"offers": len(offers), "people": len(people)})
        return sent

    def _send_offer(self, item: sqlite3.Row, person: str, kinds: Sequence[str]) -> int:
        key = f"deadline_offer:{item['id']}:{person}"
        chat = self.members[person].telegram_id
        actions = [(secrets.token_hex(16), f"{ACTION}{kind}:{item['id']}") for kind in kinds]
        labels = [self.locale.text(f"deadline_{kind}_button") for kind in kinds]
        buttons = [
            {"text": label, "callback_data": callback_data(data)}
            for label, (data, _) in zip(labels, actions, strict=True)
        ]
        if not self.outbox.enqueue_text(
            key, chat, str(item["line"]), reply_markup={"inline_keyboard": rows(buttons, labels)}
        ):
            return 0
        for data, action in actions:
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (data, action, chat, key, self.clock() + OFFER_TTL_SECONDS),
            )
        return 1

    # ---- a press under an offer --------------------------------------------------------------------------------------
    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """«Remind me», «Both of us» or «No need» under an offer, by one of its space's people: the first press answers
        it for everyone it went to."""
        kind, _, ident = str(button["action"])[len(ACTION) :].partition(":")
        item = self.conn.execute("SELECT * FROM deadline_offer WHERE id = ?", (int(ident) if ident.isdigit() else -1,))
        item = item.fetchone()
        if item is None or person is None or person not in self._people(str(item["space_id"])):
            return False
        if kind not in ("me", "both", "no"):
            return False
        now = self.clock()
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE deadline_offer SET state = ?, answered_by = ? WHERE id = ? AND state = 'offered'",
                ("declined" if kind == "no" else "accepted", person, item["id"]),
            ).rowcount
            if not claimed:
                return False
            self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE used_at IS NULL AND action IN (?, ?, ?)",
                (str(now), *(f"{ACTION}{each}:{item['id']}" for each in ("me", "both", "no"))),
            )
            for each in self._people(str(item["space_id"])):
                self._mark(item, each, kind, person)
        self.events.log("deadline_answered", {"offer": int(item["id"]), "kind": kind})
        if kind != "no":
            self._set(item, person, kind)
        return True

    def _set(self, item: sqlite3.Row, person: str, kind: str) -> None:
        """The reminder the press asked for, bound to the deadline's fact; told under the person's message."""
        recipients = list(self.members) if kind == "both" else [person]
        chat = self.members[person].telegram_id
        message = self.outbox.message_id(f"deadline_offer:{item['id']}:{person}")
        has = self.conn.execute(  # set since in conversation: one reminder for a deadline (the final review's M8)
            "SELECT 1 FROM reminder r JOIN item i ON i.id = r.item_id WHERE i.fact_key = ? AND r.state = 'active'",
            (item["fact_key"],),
        ).fetchone()
        if has is not None:
            self.events.log("deadline_already_set", {"offer": int(item["id"])})
            return
        remind = date.fromisoformat(str(item["remind_date"]))
        occurrence = date.fromisoformat(str(item["deadline"]))
        rule = _rule(item["repeat"], occurrence) or Rule("once")
        try:
            created = self.reminders.create(
                creator=person,
                recipients=recipients,
                text=str(item["text"]),
                rule=rule,
                start=remind,
                days_before=0 if rule.kind == "once" else (occurrence - remind).days,  # on its day each time (#429)
                at=time_of_day.fromisoformat(str(item["remind_time"])),
                exact=False,  # a flexible moment the model proposed: quiet hours make it wait, never refuse it
                night_ok=False,
                private=str(item["space_id"]) != "shared",
                run_id=None,
                fact=(str(item["fact_key"]), int(item["fact_version"])),
                source="document",
                until_done=bool(item["todo"]),
            )
        except ReminderRefused as exc:  # told, never silent
            self.events.log("reminder_refused_at_press", {"reason": str(exc)})
            self.outbox.enqueue_text(
                f"reminder_not_set:deadline:{item['id']}", chat, self.locale.text("reminder_not_set"), reply_to=message
            )
            return
        text = self.locale.text("reminder_set").format(
            when=self.reminders.when(created.first), who=self.reminders.who(person, recipients)
        )
        self.outbox.enqueue_text(f"reminder_set:{created.id}", chat, text, reply_to=message)
        current = self.conn.execute(  # the deadline moved since it was offered: asked at once (the final review's M4)
            "SELECT version, field_value FROM fact WHERE key = ? AND superseded_by IS NULL AND status != 'hidden'",
            (item["fact_key"],),
        ).fetchone()
        due = (  # a repeat's next day, as its offer's deadline (the final review's M2)
            None if current is None else next_date(str(current["field_value"]), item["repeat"], self._today())
        )
        if (
            current is not None
            and due is not None
            and int(current["version"]) != int(item["fact_version"])
            and due.isoformat() != str(item["deadline"])
        ):
            self.fact_changed(
                str(item["fact_key"]),
                int(item["fact_version"]),
                str(item["fact_key"]),
                int(current["version"]),
                due.isoformat(),
            )

    def _mark(self, item: sqlite3.Row, person: str, kind: str, presser: str) -> None:
        """The person's copy of the offer keeps its buttons in sight, disabled, the pressed one marked: with what it
        said on the presser's, with the presser's name on the others'."""
        key = f"deadline_offer:{item['id']}:{person}"
        mark = None if person == presser else self.members[presser].name
        self.outbox.retire_buttons(
            key, self.members[person].telegram_id, self.outbox.button_of(key, f"{ACTION}{kind}:"), mark
        )

    # ---- the deadline's fact changes ---------------------------------------------------------------------------------
    def fact_changed(self, old_key: str, old_version: int, new_key: str, new_version: int, new_date: str) -> None:
        """A deadline's fact got another date: each active reminder bound to it asks its creator, once, whether to
        move it. Core never moves it by itself."""
        found = self.conn.execute(
            "SELECT r.* FROM reminder r JOIN item i ON i.id = r.item_id "
            "WHERE i.fact_key = ? AND i.fact_version <= ? AND r.state = 'active'",
            (old_key, old_version),
        ).fetchall()
        shown = date.fromisoformat(new_date).strftime("%d.%m.%Y")
        for row in found:
            creator = self.members.get(str(row["created_by"]))
            if creator is None:
                continue
            key = f"reminder_fact:{row['id']}:{new_key}:{new_version}"
            ident = f"{row['id']}:{new_key}:{new_version}"
            kinds = ("move", "keep")
            actions = [(secrets.token_hex(16), f"{FACT_ACTION}{kind}:{ident}") for kind in kinds]
            labels = [self.locale.text(f"reminder_fact_{kind}_button") for kind in kinds]
            buttons = [
                {"text": label, "callback_data": callback_data(data)}
                for label, (data, _) in zip(labels, actions, strict=True)
            ]
            text = self.locale.text("reminder_fact_changed").format(text=row["text"], date=shown)
            with transaction(self.conn):
                if not self.outbox.enqueue_text(
                    key, creator.telegram_id, text, reply_markup={"inline_keyboard": rows(buttons, labels)}
                ):
                    continue
                for data, action in actions:
                    self.conn.execute(
                        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (data, action, creator.telegram_id, key, self.clock() + OFFER_TTL_SECONDS),
                    )
            self.events.log("reminder_fact_changed", {"reminder": int(row["id"])})

    # ---- #143: a reminder set from a document, bound to its deadline once found -----------------------------------
    def bind_found(self, evidence_id: str) -> None:
        """A record's facts were just found: an unbound reminder set by someone shown the record shortly before binds to
        its one deadline on or after the reminder, if there is exactly one. Nothing is asked or said."""
        rows = self.conn.execute(
            "SELECT r.* FROM reminder r JOIN item i ON i.id = r.item_id "
            "WHERE r.state = 'active' AND i.fact_key IS NULL AND EXISTS (SELECT 1 FROM "
            "disclosure_log d WHERE d.kind = 'record' AND d.item = ? AND d.person_id = r.created_by "
            "AND d.at BETWEEN r.created_at - ? AND r.created_at)",
            (evidence_id, BIND_WINDOW_SECONDS),
        ).fetchall()
        for row in rows:
            self._bind(row, [evidence_id])

    def bind_new(self, reminder: int) -> None:
        """A reminder set without a fact: bound at once when a record its maker was just shown already has its one
        deadline on or after it."""
        row = self.conn.execute(
            "SELECT r.* FROM reminder r JOIN item i ON i.id = r.item_id "
            "WHERE r.id = ? AND i.fact_key IS NULL AND r.state = 'active'",
            (reminder,),
        ).fetchone()
        if row is None:
            return
        records = [
            str(item[0])
            for item in self.conn.execute(
                "SELECT DISTINCT item FROM disclosure_log WHERE kind = 'record' AND person_id = ? "
                "AND at BETWEEN ? AND ?",
                (row["created_by"], float(row["created_at"]) - BIND_WINDOW_SECONDS, float(row["created_at"])),
            )
        ]
        self._bind(row, records)

    def _bind(self, row: sqlite3.Row, records: Sequence[str]) -> None:
        if not records:
            return
        start = date.fromisoformat(str(row["start_date"]))
        marks = ",".join("?" * len(records))
        found = self.conn.execute(
            "SELECT key, version FROM fact WHERE superseded_by IS NULL AND status != 'hidden' "
            "AND conflict_with IS NULL "
            f"AND field_kind LIKE 'date%' AND field_kind NOT LIKE ? AND field_value GLOB ? AND field_value >= ? "
            f"AND field_value <= ? AND source_evidence_id IN ({marks})",
            (ASKED_REMINDER_KINDS, _ISO, start.isoformat(), (start + timedelta(days=365)).isoformat(), *records),
        ).fetchall()
        if len({str(item["key"]) for item in found}) != 1:
            return  # none, or more than one deadline it could be: left unbound, nobody asked
        matters.bind_fact(self.conn, int(row["id"]), str(found[0]["key"]), int(found[0]["version"]))
        self.events.log("reminder_bound_later", {"reminder": int(row["id"])})

    def changed_pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """«Move it» or «Keep it» under a changed deadline's question, by the reminder's creator. Moving keeps the
        reminder as far before the deadline as it was; a moment Core cannot keep is told, and nothing changes."""
        parts = str(button["action"])[len(FACT_ACTION) :].split(":")
        if len(parts) != 4 or parts[0] not in ("move", "keep") or not parts[1].isdigit() or not parts[3].isdigit():
            return False
        kind, reminder, new_key, new_version = parts[0], int(parts[1]), parts[2], int(parts[3])
        row = self.conn.execute(
            "SELECT r.*, i.fact_key AS bound_key, i.fact_version AS bound_version FROM reminder r "
            "JOIN item i ON i.id = r.item_id WHERE r.id = ?",
            (reminder,),
        ).fetchone()
        if row is None or person is None or row["created_by"] != person or row["state"] != "active":
            return False
        current = self.conn.execute(  # an older version's question never undoes a newer one's (the final review's M3)
            "SELECT 1 FROM fact WHERE key = ? AND version = ? AND superseded_by IS NULL AND status != 'hidden'",
            (new_key, new_version),
        ).fetchone()
        if current is None:
            return False
        key = str(button["outbound_key"])
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                (str(self.clock()), key),
            ).rowcount
            if not claimed:
                return False
            self._mark_question(key, kind)
        chat, message = self.members[person].telegram_id, self.outbox.message_id(key)
        if kind == "move":
            moved = self._move(row, new_key, new_version)
            if moved is None:
                self.outbox.enqueue_text(
                    f"reminder_fact_not_moved:{key}", chat, self.locale.text("reminder_fact_not_moved"),
                    reply_to=message,
                )  # fmt: skip
                return True
            self.outbox.enqueue_text(
                f"reminder_fact_moved:{key}", chat,
                self.locale.text("reminder_fact_moved").format(when=self.reminders.when(moved)), reply_to=message,
            )  # fmt: skip
        matters.bind_fact(self.conn, reminder, new_key, new_version)
        self.events.log("reminder_fact_answered", {"reminder": reminder, "kind": kind})
        return True

    def _move(self, row: sqlite3.Row, new_key: str, new_version: int) -> datetime | None:
        """The reminder as far before the new deadline as it was before the old one; None when Core cannot keep it."""
        values = [
            self.conn.execute("SELECT field_value FROM fact WHERE key = ? AND version = ?", pair).fetchone()
            for pair in ((row["bound_key"], row["bound_version"]), (new_key, new_version))
        ]
        old, new = (None if value is None else _date(str(value[0])) for value in values)
        if old is None or new is None:
            return None
        start = new - (old - date.fromisoformat(str(row["start_date"])))
        try:
            first, _ = self.reminders.move(str(row["created_by"]), int(row["id"]), start, None)
        except ReminderRefused:  # QuietHours too: the person says when instead
            return None
        return first

    def _mark_question(self, key: str, kind: str) -> None:
        chat = self.conn.execute("SELECT chat_id FROM outbound WHERE idempotency_key = ?", (key,)).fetchone()
        if chat is not None:
            self.outbox.retire_buttons(key, int(chat[0]), self.outbox.button_of(key, f"{FACT_ACTION}{kind}:"))

    def _people(self, space: str) -> list[str]:
        """Whom a space's offers go to: everyone for the shared space, its owner for a personal one."""
        if space == "shared":
            return list(self.members)
        owner = space.removeprefix("personal:")
        return [owner] if owner in self.members else []

    # ---- helpers -----------------------------------------------------------------------------------------------------
    def _offers(self, digest: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM deadline_offer WHERE digest_id = ? ORDER BY deadline, id", (digest,)
        ).fetchall()

    def _offered(self, digest: int) -> set[str]:
        keys: set[str] = set()
        for item in self._offers(digest):
            keys.add(str(item["fact_key"]))
            keys.update(json.loads(item["also"]))
        return keys

    def _today(self) -> date:
        return self._now().date()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), UTC).astimezone(self.zone)


def _rule(repeat: str | None, occurrence: date) -> Rule | None:
    """#429: a date that comes back as a reminder's rule, on the occurrence's day (and month)."""
    if repeat == "yearly":
        return Rule("yearly", day=occurrence.day, month=occurrence.month)
    if repeat == "monthly":
        return Rule("monthly", day=occurrence.day)
    return None


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if len(value) == 10 else None
    except ValueError:
        return None

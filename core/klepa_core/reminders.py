"""Stage 4a: reminders Core keeps and sends itself (spec 6.3; design 2026-12-04-klepa-stage4a-reminders-design.md).

A reminder is a text, its recipients, a rule (`recurrence.Rule`), a local start date and time in the family's zone,
and whether its time is exact. Core sends it through the family bot's outbox without the model, also while the host
is held or stopped: one firing per occurrence (unique by the reminder, its version and the occurrence's local time),
and in the same transaction one outbox row per recipient, keyed `reminder:<firing>:<person>`. The outbox keeps what
spec 6.3 asks of a send: SENDING is written before Telegram is called, a send cut by a crash is UNKNOWN and never sent
again by itself, a send not yet left can be withdrawn. Core runs as one process under its lock, so the spec's lease
tokens, which guard against two senders, are not needed (a call recorded in the design).

After a sleep: a one-off up to a day late is sent with how late it is, later than that it is missed and logged; a
repeated reminder's missed occurrences come as one message with their count when the latest is within a day. A
flexible reminder that comes due in quiet hours waits for their end; an exact one in quiet hours is set only when the
person allowed it at night. A send whose answer never came (Ambiguous) gets one more, marked as a possible repeat,
while its reminder is still wanted; one a crash cut is never sent again by itself (spec 6.3).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from typing import Any
from zoneinfo import ZoneInfo

from . import first_time, hours, matters
from .buttons import callback_data
from .config import Member
from .db import transaction
from .events import EventLog, utc_now_iso
from .gatekeeper.outbox import Outbox
from .locale import Locale
from .matters import FIRING_OPEN
from .periods import half_gap
from .recurrence import (
    DEFAULT_TIME,
    Rule,
    in_quiet_hours,
    next_occurrence,
    occurrence_for,
    occurrences,
    place,
    quiet_end,
)
from .set_before import NO_WORDS, Unsaid

NO_ACTION = "filing_no:"  # "Not needed" under what a filing added (bills PR 2a)
ACTION = "remind:"  # a button that sets a reminder another person's turn could not set alone
DAY_SECONDS = 24 * 3600.0
BUTTON_TTL_SECONDS = 24 * 3600.0
ASK_KEY = "reminder_ask:"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
SAY_WAIT_SECONDS = 120.0  # Core's line waits this long for the model's answer to join, then goes alone
ENDED_WAIT_SECONDS = 30.0  # and this long once the run has ended (#548), as a draft's PDF does
CATCH_UP_SECONDS = 24 * 3600.0  # later than this, an occurrence has lost its sense
NIGHT_LATE_SECONDS = 3600.0  # an exact time shortly before the night that could not be sent still comes for so long
LATE_MARK_SECONDS = 5 * 60.0  # later than this, the reminder says how late it is
TICK_SECONDS = 1.0
# stage 4b, part 1 (the owner, 2026-12-04): a reminder comes again until someone marks it done
GIVES_WAY_SECONDS = 300.0  # a repeat due so soon after a message told once waits; each repeat drifts by a look or two
SAME_SOON_SECONDS = 60  # two that come soon for one day, worked out in one call: one message
# what of a changed reminder its author is told
SAID_OF = ("start_date", "at_time", "exact", "rule", "days_before", "recipients", "state", "until_done", "again_every",
           "again_times")  # fmt: skip
REPEAT_SECONDS = 3600.0
BY_KLEPA = matters.BY_KLEPA
MAX_REPEATS = 3  # the default; the person may choose another number, or none: until done (#200)
EVERY = ("hour", "day")  # how often a reminder comes again (#200: daily for what is not urgent)
DONE = "reminder_done:"
LATER = "reminder_later:"
NIGHT_UNTIL = time_of_day(5)  # a thing earlier than this is in the night after the day before (#725)
NOW_SECONDS = 10 * 60.0  # a reminder at its thing's own time says "now" this long
WORDS_SECONDS = 120.0  # a firing's words wait this long for the model, then Core's template goes (2026-12-18)
NIGHT_DRIFT_SECONDS = 5 * 60.0  # a yes to a night time holds this much later: "in a minute" counted again (#407)
NIGHT_SLOW_SECONDS = 3600.0  # and, its moment past, for "in a minute" counted from now, this long after the question
BEGUN_SECONDS = LATE_MARK_SECONDS  # #786: a new reminder's time that passed so lately is "right now"
PRESS_LATE_SECONDS = 3600.0  # and one that passed while its button waited goes at the press, up to this late
NIGHT_ANSWER_SECONDS = 24 * 3600.0  # a night question nobody answered in a day is gone: a "no" is never seen


class ReminderRefused(Exception):
    """A reminder Core cannot keep, and why, for the model to tell the person."""


class ItemOver(ReminderRefused):
    """The thing it would hang on is not open: it would never come (#828)."""


class ItemDone(ItemOver):
    """And it is not open because it is done."""


def _check_again(every: str, times: int | None) -> None:
    if every not in EVERY:
        raise ReminderRefused("again: every is hour or day")
    if times is not None and (not isinstance(times, int) or isinstance(times, bool) or times < 1):
        raise ReminderRefused("again: times is a number from 1, or none for until done")


class QuietHours(ReminderRefused):
    """An exact time in quiet hours: the model asks the person, and only their answer allows the night (spec 6.3)."""

    def __init__(self, moment: datetime) -> None:
        super().__init__("quiet hours")
        self.moment = moment


def _message_key(firing: int, n: int, person: str) -> str:
    """An occurrence's message to a recipient: the first, then each repeat."""
    return f"reminder:{firing}:{person}" + (f":{n}" if n else "")


@dataclass(frozen=True)
class Created:
    id: int
    first: datetime
    comes: bool = True  # not one of a repeat whose days left are done already: with a later end it comes


class Reminders:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        members: Mapping[str, Member],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        for_others: bool,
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
        self.for_others = for_others
        self.events = events
        self.clock = clock
        self.wake = asyncio.Event()
        outbox.before_retry = self.before_retry
        # 2026-12-18: each message of a firing is written by a turn as it fires (host/voice.py); off, the template goes
        self.words = False
        self.words_wake: Callable[[], None] = lambda: None
        # asked with the item and the due moment before a reminder goes; False: not yet (#726, `Notices`)
        self.before_firing: Callable[[int, float], bool] = lambda item, due: True
        # Core's lines about reminders, waiting for the model's answer to the same message to join it (the owner's
        # test, 2026-12-04: two messages were one too many): (chat, message) -> [(when, key, text)]
        # (when, key, the line under the model's answer, a question's button, the line if it goes alone)
        self._night_about: dict[tuple[str, int, str], str] = {}  # what a night question was about (#409)
        self._unsaid: dict[tuple[int, int], list[tuple[float, str, str, dict[str, Any] | None]]] = {}

    # ---- setting --------------------------------------------------------------------------------------------------
    def create(
        self,
        *,
        creator: str,
        recipients: Sequence[str],
        text: str,
        rule: Rule,
        start: date,
        at: time_of_day,
        exact: bool,
        night_ok: bool,
        private: bool,
        run_id: str | None,
        until_done: bool = True,
        fact: tuple[str, int] | None = None,
        again_every: str = "hour",
        again_times: int | None = MAX_REPEATS,
        first_at: datetime | None = None,
        source: str = "person",
        item: int | None = None,
        days_before: int = 0,
        replaces: Sequence[int] = (),
        asked_at: float | None = None,
        anew: bool = True,
        keeps: Sequence[int] = (),
        must_come: bool = False,
        now_of: int | None = None,
        since: float | None = None,
    ) -> Created:
        """`first_at`: a repeat's one first moment before its rule's own ("today" means today, 2026-12-11), or the only
        one of a one-off whose own time has passed: right now, or at a late press (#786). `item`:
        the reminder hangs on that item, `days_before` its occurrences (matters PR 2/4); else it gets a loose one.
        `replaces`: the reminders it takes the place of, cancelled with it or not at all; one that is gone already stays
        as it is (#612). `asked_at`: when `first_at` was worked out, if not now: it stands for the day current
        then. `anew`: a one-off `item` that is over, told once or marked done, is to do again, as after a move, with
        this reminder alone: what it had was over with it (#828), but for `keeps`. One of a thing that is not open would
        never come, so it is refused. What it gives is when the reminder really comes: on no day of a repeat that is
        done; with `must_come`, one with no day left is refused. `now_of`: the thing this "now" is about (#800, #832):
        refused when that was dropped, or done since its question was asked (`since`); with no `item` it becomes a small
        one of its own, told once and in no list."""
        _check_again(again_every, again_times)
        people = list(dict.fromkeys(recipients))
        first = self.prepare(
            creator, people, text, rule, start, at, exact, night_ok, lead=days_before, first_at=first_at
        )
        now = self._now()
        if first_at is not None and (now < first_at < first or (rule.kind == "once" and first == first_at)):
            first = first_at
        elif first_at is not None:  # a press after tonight's moment: the rule's own first (the review's M2)
            self.events.log("reminder_first_today_passed", {"first": first.isoformat()})
            first_at = None
        space = "shared" if len(people) > 1 or not private else f"personal:{creator}"
        hangs_on = item if item is not None else now_of
        if hangs_on is not None:
            space = str(self.conn.execute("SELECT space_id FROM item WHERE id = ?", (hangs_on,)).fetchone()[0])
        with transaction(self.conn):
            if now_of is not None:
                self._still_there(now_of, since)
                if item is None:
                    item, days_before = self._told_beside(now_of, creator, start)
                    until_done = False
            if item is not None:
                if anew and rule.kind == "once" and matters.open_again(self.conn, item, now.timestamp()):
                    for old in self.on_item(item):  # what had come goes too: no undo brings it back
                        if int(old["id"]) not in keeps:
                            self._cancelled(old, False)
                state = self.conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()[0]
                if state != "open":
                    raise ItemOver("the thing was dropped") if state == "cancelled" else ItemDone("the thing is over")
            made = item is None
            item = (
                item
                if item is not None
                else matters.new_item(
                    self.conn,
                    space_id=space,
                    created_by=creator,
                    text=text,
                    on_date=start,
                    rule=rule,
                    todo=until_done,
                    source=source,
                    fact=fact,
                    now=now.timestamp(),
                )
            )
            cursor = self.conn.execute(
                "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, "
                "night_ok, state, created_at, fired_until, next_due, run_id, until_done, again_every, again_times, "
                "first_at, item_id, days_before) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    space,
                    creator,
                    json.dumps(people),
                    text.strip(),
                    rule.to_json(),
                    start.isoformat(),
                    at.strftime("%H:%M"),
                    int(exact),
                    int(night_ok),
                    now.timestamp(),
                    now.timestamp() if first_at is None or asked_at is None else asked_at,
                    first.timestamp(),
                    run_id,
                    int(until_done),
                    again_every,
                    again_times,
                    None if first_at is None else first_at.timestamp(),
                    item,
                    days_before,
                ),
            )
            reminder = int(cursor.lastrowid or 0)
            if since is not None:  # its words are those of the question the press answers (#1153)
                self.conn.execute("UPDATE reminder SET text_at = ? WHERE id = ?", (since, reminder))
                if made:
                    self.conn.execute("UPDATE item SET text_at = ? WHERE id = ?", (since, item))
            comes: datetime | None = first
            if rule.kind != "once":
                comes = self.to_come(self.conn.execute("SELECT * FROM reminder WHERE id = ?", (reminder,)).fetchone())
                if comes is None and must_come:
                    raise ReminderRefused("the days left of it are done already")
            if fact is not None:
                matters.bind_fact(self.conn, reminder, fact[0], fact[1])
            gone = [
                row
                for old in replaces
                for row in self.conn.execute(
                    "SELECT * FROM reminder WHERE id = ? AND state IN ('active', 'done')", (old,)
                ).fetchall()
            ]
            for row in gone:
                self._cancelled(row, False)
                self._tell_author(row, creator, "reminder_cancelled_by", "cancelled")
            if gone and item is not None:
                self.keep_out(creator, item, gone)
        self.events.log("reminder_set", {"reminder": reminder, "recipients": len(people)})
        for row in gone:
            self.events.log("reminder_cancelled", {"reminder": int(row["id"])})
        self.wake.set()
        return Created(reminder, first if comes is None else comes, comes is not None)

    def _still_there(self, thing: int, since: float | None) -> None:
        """A "now" goes with the thing it is about: not after that was dropped, nor done since it was asked for."""
        state = self.conn.execute("SELECT state FROM item WHERE id = ?", (thing,)).fetchone()[0]
        if state == "cancelled":
            raise ItemOver("the thing was dropped")
        done = (
            since is not None
            and self.conn.execute(
                "SELECT 1 FROM item_done WHERE item_id = ? AND done_at >= ?", (thing, since)
            ).fetchone()
        )
        if state != "open" or done:
            raise ItemDone("the thing is over")

    def _told_beside(self, thing: int, creator: str, start: date) -> tuple[int, int]:
        """The small thing of its own that tells of `thing` right now (`matters.AT_ONCE`), in the same matter and as
        private, and how many days before that thing's day it comes."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (thing,)).fetchone()
        day, now = max(self.day_ahead(row) or start, start), self.clock()
        matter = self.conn.execute(
            "SELECT id FROM matter WHERE id = ? AND space_id = ?", (row["matter_id"], row["space_id"])
        ).fetchone()
        item = matters.new_item(self.conn, space_id=str(row["space_id"]), created_by=creator, text=str(row["text"]),
                                on_date=day, rule=Rule("once"), todo=False, kind="task", now=now)  # fmt: skip
        matters.update_item(
            self.conn, item, now, at_time=self._time_ahead(row, day), end_date=row["end_date"] if _once(row["rule"])
            else None, matter_id=None if matter is None else int(matter["id"]), in_summary=0,
        )  # fmt: skip
        since = row["created_at"] if row["text_at"] is None else row["text_at"]  # its words are no newer (#1153)
        self.conn.execute("UPDATE item SET text_at = ? WHERE id = ?", (since, item))
        return item, (day - start).days

    def day_ahead(self, thing: sqlite3.Row | Mapping[str, Any]) -> date | None:
        """The day of the thing that a "now" is about: today or the next one, before its end; none when all are past.
        One of several days that has begun is on today's."""
        if thing["on_date"] is None:
            return None
        day, today = date.fromisoformat(str(thing["on_date"])), self.zone_now().date()
        end = None if thing["end_date"] is None else date.fromisoformat(str(thing["end_date"]))
        if _once(thing["rule"]):
            return max(day, today) if (end or day) >= today else None
        day = occurrence_for(Rule.from_json(str(thing["rule"])), day, 0, max(day, today))
        return day if end is None or day <= end else None

    def _time_ahead(self, thing: sqlite3.Row, day: date) -> str | None:
        """When the thing is that day, for a message sent of it right now (#800): not a time today that is past, nor one
        that is only its reminder's ("remind them at 17:00 to order dinner"), which would read as a time to do it."""
        now, at = self.zone_now(), thing["at_time"]
        if at is None or day != now.date():
            return None if at is None else str(at)
        own = thing["todo"] and any(
            row["at_time"] == at and not row["days_before"] for row in self.on_item(int(thing["id"]))
        )
        return None if own or at <= now.strftime("%H:%M") else str(at)

    def _now_goes_too(self, thing: int, occurrence: str | None = None) -> None:
        """A "now" of the thing that has not gone out yet, for seconds or till the morning, goes with it (#832): one
        about a day of it, or about this day alone when that is done. There may be another thing of the same words."""
        its = self.conn.execute("SELECT * FROM item WHERE id = ?", (thing,)).fetchone()
        if its["on_date"] is None:
            return
        first = date.fromisoformat(str(its["on_date"]))
        last = date.fromisoformat(str(its["end_date"] or its["on_date"]))

        def of_it(day: date) -> bool:
            if _once(its["rule"]):
                return first <= day <= last
            if occurrence is not None:
                return day.isoformat() == occurrence
            return occurrence_for(Rule.from_json(str(its["rule"])), first, 0, day) == day

        people = {who for row in self.on_item(thing, ("active", "done", "cancelled"))
                  for who in json.loads(row["recipients"])}  # fmt: skip
        for row in self.conn.execute(
            "SELECT r.*, i.on_date AS its_day FROM item i JOIN item t ON t.id = ? "
            "JOIN reminder r ON r.item_id = i.id AND r.state = 'active' "
            "WHERE i.id <> t.id AND i.state = 'open' AND i.on_date IS NOT NULL "
            "AND i.text = t.text AND i.space_id = t.space_id "
            f"AND {matters.STILL_AT_ONCE}",
            (thing,),
        ).fetchall():
            if of_it(date.fromisoformat(str(row["its_day"]))) and people >= set(json.loads(row["recipients"])):
                self._cancelled(row, False)
                matters.set_state(self.conn, int(row["item_id"]), "cancelled", self.clock())

    def prepare(
        self,
        creator: str,
        recipients: Sequence[str],
        text: str,
        rule: Rule,
        start: date,
        at: time_of_day,
        exact: bool,
        night_ok: bool,
        *,
        lead: int = 0,
        first_at: datetime | None = None,
    ) -> datetime:
        """Every check `create` makes, and the first moment: also before a reminder waits for a button (the final
        review's I5), so what the press would refuse is refused at once. `lead`: days before each of a repeat's days
        (#265)."""
        if not recipients or any(person not in self.members for person in recipients):
            raise ReminderRefused("no such member")
        if not self.for_others and any(person != creator for person in recipients):
            raise ReminderRefused("reminders for other members are switched off")
        if not text.strip():
            raise ReminderRefused("a reminder needs its text")
        return self._first(rule, start, at, lead, first_at, exact and not night_ok)

    def _first(
        self, rule: Rule, start: date, at: time_of_day, lead: int, first_at: datetime | None, by_day: bool
    ) -> datetime:
        """The rule's next moment, or for a one-off past its own time the one it is given (`first_at`, #786), while that
        is still ahead: one that waited for its button too long has passed as well. `by_day`:
        an exact time nobody allowed at night; the first moment ahead of a repeat's rule counts too."""
        first = next_occurrence(rule, start, at, self.zone, self._now(), lead)
        if first is None and rule.kind == "once" and first_at is not None and first_at > self._now():
            first = first_at
        if first is None:
            raise ReminderRefused("that time has passed")
        for moment in (first_at, first) if by_day else ():
            if moment is not None and in_quiet_hours(moment, self.quiet, self.zone):
                raise QuietHours(moment)
        return first

    def right_now(self) -> datetime:
        """The moment of what goes out at once (#786): in seconds, and still before the quiet hours, if not in them."""
        now = self._now()
        if in_quiet_hours(now, self.quiet, self.zone):  # allowed by the person, or asked about
            return now + timedelta(seconds=first_time.FIRST_AT_ONCE_SECONDS)
        return first_time.at_once(now, self.quiet, self.zone)

    def begun(self, moment: datetime, late: float = BEGUN_SECONDS) -> bool:
        """Whether a moment passed so lately that it is still meant as now (#786)."""
        return 0 <= (self._now() - moment).total_seconds() < late

    def _close(
        self, firing: int, repeats: int, recipients: list[str], person: str, now: float, *, by_klepa: bool = False
    ) -> None:
        """Done, for every recipient: no more repeats, its buttons spent, each one's message says who did it. Klepa's
        mark keeps its maker in `done_by` (`klepa:<person>`), so only it may be undone."""
        row = self.conn.execute(
            "SELECT r.item_id, r.days_before, f.reminder_id, f.due_at, f.item_occurrence FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id WHERE f.id = ?",
            (firing,),
        ).fetchone()
        occurrence = str(row["item_occurrence"])
        thing = self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        if row["days_before"] or not hours.by_the_hour(thing):
            self.close_occurrence(int(row["item_id"]), occurrence, person, now, by_klepa=by_klepa)
            return
        # #964: its own hour and the person's before it; a later one of the day still comes
        before = {
            hour.reminder
            for hour in hours.of_person(self._hours(thing, occurrence), person)
            if hour.come and not hour.closed and hour.moment < float(row["due_at"])
        }
        self._close_hours(thing, occurrence, before | {int(row["reminder_id"])}, person, now, by_klepa=by_klepa)

    def _hours(self, thing: sqlite3.Row, occurrence: str) -> list[hours.Hour]:
        return hours.of_day(self.conn, self.zone, thing, date.fromisoformat(occurrence), self.clock())

    def several_hours(self, thing: sqlite3.Row) -> bool:
        """Whether today is done hour by hour (#964)."""
        return len(self._hours(thing, self._now().date().isoformat())) > 1

    def _close_hours(
        self,
        thing: sqlite3.Row,
        occurrence: str,
        which: set[int],
        person: str,
        now: float,
        *,
        by_klepa: bool,
        evidence: str | None = None,
    ) -> None:
        """These hours of the day done (#964), and the day itself once none of it is open. A proof is kept with the
        day only. Runs in the caller's transaction."""
        item, of_day = int(thing["id"]), self._hours(thing, occurrence)
        if any(not (hour.closed or hour.gone) and hour.reminder not in which for hour in of_day):
            self._come_no_more(item, occurrence, person, now, which)
        else:
            self.close_occurrence(item, occurrence, person, now, by_klepa=by_klepa, evidence=evidence)
        if len(which | {hour.reminder for hour in of_day}) > 1:
            hours.close(self.conn, which, occurrence, BY_KLEPA + person if by_klepa else person, now)

    def close_occurrence(
        self, item: int, occurrence: str, person: str, now: float, *, by_klepa: bool, evidence: str | None = None
    ) -> None:
        """The item's occurrence done (matters PR 2/4): every firing of every reminder of the item that stands for it
        comes no more, its buttons spent, each one's message says who did it; sends not yet left are withdrawn. Runs
        in the caller's transaction."""
        matters.close(self.conn, item, occurrence, BY_KLEPA + person if by_klepa else person, now, evidence)
        self._now_goes_too(item, occurrence)
        self._come_no_more(item, occurrence, person, now)

    def _come_no_more(
        self, item: int, occurrence: str, person: str, now: float, which: Collection[int] | None = None
    ) -> None:
        """The day's messages, or those of these reminders, are over. One whose hour was marked before keeps whose
        mark it was (#964)."""
        for row in self.conn.execute(
            "SELECT f.id, f.repeats, r.id AS reminder, r.recipients FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id WHERE r.item_id = ? AND f.item_occurrence = ? AND NOT EXISTS "
            "(SELECT 1 FROM hour_done h WHERE h.reminder_id = r.id AND h.occurrence = f.item_occurrence)",
            (item, occurrence),
        ).fetchall():
            if which is not None and int(row["reminder"]) not in which:
                continue
            firing = int(row["id"])
            self.conn.execute("UPDATE reminder_firing SET next_repeat_at = NULL WHERE id = ?", (firing,))
            self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE used_at IS NULL AND (action = ? OR action = ?)",
                (str(now), f"{DONE}{firing}", f"{LATER}{firing}"),
            )
            for recipient in json.loads(row["recipients"]):
                if recipient in self.members:
                    self._mark_message(firing, int(row["repeats"]), recipient, ("done", person))
            self._withdraw(int(row["reminder"]), firing)

    def on_item(self, item: int, states: tuple[str, ...] = ("active", "done")) -> list[sqlite3.Row]:
        """The item's reminders in those states."""
        rows: list[sqlite3.Row] = self.conn.execute(
            f"SELECT * FROM reminder WHERE item_id = ? AND state IN ({','.join('?' * len(states))}) ORDER BY id",
            (item, *states),
        ).fetchall()
        return rows

    def still_again(self, reminder: int) -> bool:
        """Its last occurrence, not marked done, is to come again."""
        return (
            self.conn.execute(
                "SELECT 1 FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
                f"WHERE r.id = ? AND f.next_repeat_at IS NOT NULL AND {FIRING_OPEN}",
                (reminder,),
            ).fetchone()
            is not None
        )

    def to_come(self, row: sqlite3.Row) -> datetime | None:
        """When an active reminder is really sent next: none past its item's end, for a day already done, or for a
        thing that is not open (as `_fire` has it)."""
        item = self.conn.execute("SELECT state FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        if row["next_due"] is None or (item is not None and item["state"] != "open"):
            return None
        rule, end = Rule.from_json(row["rule"]), item_end(self.conn, row["item_id"])
        start, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
        lead = int(row["days_before"])
        after, due = self._local(float(row["fired_until"])), self._local(float(row["next_due"]))
        first_at = None if row["first_at"] is None else self._local(float(row["first_at"]))
        # the night may hold it until the morning: its day and its end go by its own moment, not by that one
        stands = [one for one in occurrences(rule, start, at, self.zone, after, due, lead)
                  if end is None or not past_end(one, lead, end, self.zone)]  # fmt: skip
        stands += [first_at] if first_at is not None and after < first_at <= due else []
        own = max(stands, default=due)
        moment, soon = due, own == first_at
        while soon or end is None or not past_end(own, lead, end, self.zone):
            day = occurrence_for(rule, start, lead, (after if soon else own).date())
            if not self._over_for(row["id"], row["item_id"], day.isoformat()):
                return moment
            following = next_occurrence(rule, start, at, self.zone, moment, lead)
            if following is None:
                return None
            moment, own, soon = following, following, False
        return None

    def repeats_after(self, row: sqlite3.Row, moment: datetime | None) -> bool:
        """Whether an active reminder's rule has another time after this one, before its item's end."""
        rule, end, lead = Rule.from_json(row["rule"]), item_end(self.conn, row["item_id"]), int(row["days_before"])
        if moment is None or row["state"] != "active" or rule.kind == "once":
            return False
        start, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
        following = next_occurrence(rule, start, at, self.zone, moment, lead)
        return following is not None and (end is None or not past_end(following, lead, end, self.zone))

    def again_after(self, reminder: int) -> bool:
        """Whether a reminder that came and is to come again (`goes_on`) does so more than once (as `repeat_due`)."""
        row = self.conn.execute(
            "SELECT r.until_done, r.again_times, f.repeats FROM reminder_firing f JOIN reminder r "
            "ON r.id = f.reminder_id WHERE r.id = ? AND f.next_repeat_at IS NOT NULL ORDER BY f.id DESC LIMIT 1",
            (reminder,),
        ).fetchone()
        if row is None or not row["until_done"]:
            return False
        return row["again_times"] is None or int(row["repeats"]) + 1 < int(row["again_times"])

    def set_again(self, person: str, reminder: int, every: str, times: int | None) -> str:
        """How the reminder comes again, changed (#200: "the same for the bank ones"): hourly or daily, a number of
        times or until done, or never. Its latest occurrence nobody marked done takes the new way at once, even one
        whose repeats had run out. What it means now: "now" (that occurrence comes again), "stopped" (it comes no
        more), "next time" (nothing of it is open: the reminder's next time takes it). A one-off with nothing open,
        marked done or missed, is refused with why: nothing would change."""
        if every != "never":
            _check_again(every, times)
        row = self._own(person, reminder)
        now = self._now()
        with transaction(self.conn):
            if every == "never":
                self.conn.execute("UPDATE reminder SET until_done = 0 WHERE id = ?", (row["id"],))
            else:
                self.conn.execute(
                    "UPDATE reminder SET until_done = 1, again_every = ?, again_times = ? WHERE id = ?",
                    (every, times, row["id"]),
                )
            latest = self.conn.execute(
                "SELECT id, repeats, due_at, item_occurrence, state, version FROM reminder_firing "
                "WHERE reminder_id = ? "
                "ORDER BY due_at DESC, id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            marked = latest is not None and self._over_for(row["id"], row["item_id"], latest["item_occurrence"])
            open_ = (
                latest is not None and not marked and latest["state"] == "sent" and latest["version"] == row["version"]
            )
            if open_:
                sent = int(latest["repeats"])
                over = every == "never" or (times is not None and sent >= times)
                after = None if over else self._again_at(every, float(latest["due_at"]), now)
                if after is not None and row["next_due"] is not None and after >= float(row["next_due"]):
                    after = None  # its next occurrence comes first and ends it
                self.conn.execute("UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?", (after, latest["id"]))
                meaning = "now" if after is not None else "stopped" if over else "next time"
            elif row["next_due"] is not None:
                meaning = "next time"
            elif marked:
                raise ReminderRefused("it came and was marked done: nothing comes again, set it anew")
            elif latest is not None and latest["state"] == "missed":
                raise ReminderRefused("it was missed while Klepa was off: set it anew")
            else:
                raise ReminderRefused("nothing of it comes again: set it anew")
        self.events.log("reminder_again_set", {"reminder": int(row["id"]), "every": every})
        self.wake.set()
        return meaning

    def _again_at(self, every: str, due_at: float, now: datetime) -> float:
        return again_at(every, due_at, now, self.zone)

    def cancel(
        self, person: str, reminder: int, *, item_too: bool = True, dropped: bool = False, by: str | None = None
    ) -> None:
        """`item_too`: the reminder's item goes with it (a loose reminder is its item); `dropped`: an item's drop took
        it, so the drop's undo brings it back (matters PR 2/4); `by`: who did it when `person` acts in the author's
        name, so the author is told (the final review's I5, #266)."""
        row = self._own(person, reminder)
        with transaction(self.conn):
            self._cancelled(row, dropped)
            if item_too:
                matters.set_state(self.conn, int(row["item_id"]), "cancelled", self.clock())
            self._tell_author(row, by or person, "reminder_cancelled_by", "cancelled")
        self.events.log("reminder_cancelled", {"reminder": int(row["id"])})

    def take_off(self, person: str, item: int, *, keep: Collection[int]) -> None:
        """The item's reminders but these, cancelled, each author told; the item stays (#867)."""
        gone = [row for row in self.on_item(item) if int(row["id"]) not in keep]
        with transaction(self.conn):
            for row in gone:
                self._cancelled(row, False)
            matters.by_person(self.conn, item, self.clock())
            for row in _one_each(gone):
                self._tell_author(row, person, "reminder_cancelled_by", "cancelled")
        self.events.log("reminders_taken_off", {"item": item, "reminders": [int(row["id"]) for row in gone]})

    def keep_out(self, person: str, item: int, off: Sequence[sqlite3.Row]) -> list[str]:
        """#740: `person` took the reminders `off` a loose item, or gave it new words: whom they were for sees it no
        more, but for whom it reminds still or will at a press, and for `person`. Whom it is hidden from now. Runs in
        the caller's transaction."""
        still = {who for one in self.on_item(item) for who in json.loads(one["recipients"])} | {person}
        still |= {who for asked in self.waiting(item) for who in asked["recipients"]}
        people = ({who for one in off for who in json.loads(one["recipients"])} - still) & self.members.keys()
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        saw = [who for who in sorted(people) if matters.item_visible(self.conn, who, row)]
        matters.keep_out(self.conn, item, people)
        return [who for who in saw if not matters.item_visible(self.conn, who, row)]

    def forget(self, item: int, over: Sequence[int]) -> None:
        """Of a thing opened again, those that came and were over before it: no undo brings them back (#828)."""
        for row in self.on_item(item, ("done",)):
            if int(row["id"]) in over:
                self._cancelled(row, False)

    def _cancelled(self, row: sqlite3.Row, dropped: bool) -> None:
        self.conn.execute(
            "UPDATE reminder SET state = 'cancelled', next_due = NULL, version = version + 1, dropped = ? WHERE id = ?",
            (int(dropped), row["id"]),
        )
        self._withdraw(int(row["id"]))

    def restore(self, person: str, reminder: int, *, item_too: bool = True) -> datetime:
        """A cancelled reminder back, at its next moment from now (the owner, 2026-12-04: every removal can be
        undone); one whose time has passed is refused, to be set anew."""
        row = self._own(person, reminder, ("active", "done", "cancelled"))
        if row["state"] == "active" and row["next_due"] is not None:
            return self._local(float(row["next_due"]))
        if row["state"] != "cancelled":
            raise ReminderRefused("it has come already: set it anew")
        now = self._now()
        first, first_at = self._back_at(row, now)
        with transaction(self.conn):
            self._restored(row, first, first_at, now)
            if item_too:
                matters.set_state(self.conn, int(row["item_id"]), "open", now.timestamp())
            self._tell_author(row, person, "reminder_restored_by", "restored")
        self.events.log("reminder_restored", {"reminder": int(row["id"])})
        self.wake.set()
        return first

    def soon_in_lead(
        self, rule: Rule, start: date, lead: int, at: time_of_day, *, item: int | None = None,
        own: time_of_day | None = None, end: date | None = None,
    ) -> datetime | None:  # fmt: skip
        """A repeat's day already inside its lead, its reminder's moment past: once soon, not skipped (#265). None when
        the day is still further off, is past the item's last one (`end`), is done, or when soon would not be before
        the item's own time that day (`own`, #460)."""
        now = self._now()
        day = occurrence_for(rule, start, lead, now.date())
        if place(day - timedelta(days=lead), at, self.zone) > now or (end is not None and day > end):
            return None
        if item is not None and self._done(item, day.isoformat()) is not None:
            return None
        soon, night = first_time.soon(now, self.quiet, self.zone)
        soon = quiet_end(now, self.quiet, self.zone) if night else soon
        limit = None if own is None else place(day, own, self.zone)
        if limit is None or soon < limit:
            return soon
        return first_time.soon_before(limit, now, self.quiet, self.zone)

    def day_done(self, row: sqlite3.Row) -> bool:
        """Whether the day the repeating reminder is about now is done already."""
        rule, start, lead = Rule.from_json(row["rule"]), date.fromisoformat(row["start_date"]), int(row["days_before"])
        if rule.kind == "once":
            return False
        day = occurrence_for(rule, start, lead, self._now().date())
        return self._over_for(row["id"], row["item_id"], day.isoformat())

    def current_done(self, item: int, rule: Rule, start: date, lead: int) -> bool:
        """Whether the day such a repeat of the item is about now is done already."""
        if rule.kind == "once":
            return False
        day = occurrence_for(rule, start, lead, self._now().date())
        return self._done(item, day.isoformat()) is not None

    def _own_time(self, item: int) -> time_of_day | None:
        found = self.conn.execute("SELECT at_time FROM item WHERE id = ?", (item,)).fetchone()
        return None if found is None or found[0] is None else time_of_day.fromisoformat(str(found[0]))

    def _back_at(self, row: sqlite3.Row, now: datetime) -> tuple[datetime, datetime | None]:
        """A cancelled reminder's next moment from now, and whether that is a first one before its rule's (`first_at`);
        refused when its time has passed. A day whose reminder was due while it was away comes soon (#460)."""
        rule = Rule.from_json(row["rule"])
        start, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
        first = next_occurrence(rule, start, at, self.zone, now, int(row["days_before"]))
        if row["first_at"] is not None and now.timestamp() < float(row["first_at"]):  # its first today, to come
            return self._local(float(row["first_at"])), self._local(float(row["first_at"]))
        lead, item = int(row["days_before"]), int(row["item_id"])
        end = item_end(self.conn, item)
        soon = self._back_soon(row, rule, start, at, now, end)
        if soon is not None and (first is None or soon < first):
            return soon, soon
        if first is None or (end is not None and past_end(first, lead, end, self.zone)):
            raise ReminderRefused("its time has passed: set it anew")
        return first, None

    def _back_soon(
        self, row: sqlite3.Row, rule: Rule, start: date, at: time_of_day, now: datetime, end: date | None
    ) -> datetime | None:
        """The soon moment of the day whose reminder was due while it was away, if nobody was told of that day."""
        lead, item = int(row["days_before"]), int(row["item_id"])
        if lead == 0 or rule.kind == "once":
            return None
        day, seen = occurrence_for(rule, start, lead, now.date()), float(row["fired_until"])
        told = self.conn.execute(
            "SELECT 1 FROM reminder_firing WHERE reminder_id = ? AND item_occurrence = ? LIMIT 1",
            (row["id"], day.isoformat()),
        ).fetchone()
        due = place(day - timedelta(days=lead), at, self.zone).timestamp()  # or its first one, still to come then
        if row["first_at"] is not None and float(row["first_at"]) > seen:
            due = float(row["first_at"])
        if told or due <= seen:  # told, or passed over after a snapshot's restore, as it may have been told
            return None
        return self.soon_in_lead(rule, start, lead, at, item=item, own=self._own_time(item), end=end)

    def _told_with(self, row: sqlite3.Row, day: str, due: float, soon: bool) -> bool:
        """Another reminder of the item told the same people of that day, due within a minute of this one, and comes
        again the same way; one of the two came soon (two set for one time are two)."""
        again = (row["until_done"], row["again_every"], row["again_times"])
        told = self.conn.execute(
            "SELECT r.recipients FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE r.item_id = ? AND r.id != ? AND f.item_occurrence = ? AND f.state = 'sent' "
            "AND ABS(f.due_at - ?) < ? AND (? OR f.due_at = r.first_at) "
            "AND r.until_done = ? AND r.again_every = ? AND r.again_times IS ?",
            (row["item_id"], row["id"], day, due, SAME_SOON_SECONDS, soon, *again),
        ).fetchall()
        mine = set(json.loads(row["recipients"]))
        return any(mine <= set(json.loads(other["recipients"])) for other in told)

    def _restored(self, row: sqlite3.Row, first: datetime, first_at: datetime | None, now: datetime) -> None:
        # a first moment still to come stands for the day that was current when it was set, not for today's
        kept = first_at is not None and row["first_at"] is not None and first_at.timestamp() == float(row["first_at"])
        self.conn.execute(
            "UPDATE reminder SET state = 'active', version = version + 1, fired_until = ?, next_due = ?, dropped = 0, "
            "first_at = COALESCE(?, first_at) WHERE id = ?",
            (
                float(row["fired_until"]) if kept else now.timestamp(),
                first.timestamp(),
                None if first_at is None else first_at.timestamp(),
                row["id"],
            ),
        )

    # ---- the item's done and drop (matters PR 2/4) -------------------------------------------------------------------
    def done_item(
        self,
        person: str,
        item: int,
        day: date | None,
        *,
        undo: bool,
        evidence: str | None = None,
        exact: bool = False,
        which: str | None = None,
    ) -> dict[str, object]:
        """Klepa marks the item's occurrence done when a file or the person's words show it (the owner, 2026-12-14:
        "she decides, and only tells me"): for a repeat, the day `_occurrence` finds, and when that is marked, none
        ("already done", #958). `undo` opens Klepa's own mark, never a person's ✅, and
        its latest message comes again in an hour with its button, but for one told once (#1243). #964: of a thing
        with several hours a day, the person's hours that have come (`_done_hours`), or those `which` names ("HH:MM",
        "all")."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        if row is None:
            raise ReminderRefused("no such item")
        now = self.clock()
        others: Mapping[str, object] = {}
        with transaction(self.conn):
            if undo:
                occurrence, others = self._opened(item, day, now)
            else:
                done = None if day is None else self._done(item, day.isoformat())
                if day is not None and done is not None:  # a day already done (a receipt again): only its proof
                    if evidence is not None and done["evidence"] is None:
                        self.conn.execute(
                            "UPDATE item_done SET evidence = ? WHERE item_id = ? AND occurrence = ?",
                            (evidence, item, day.isoformat()),
                        )
                    return {
                        "status": "already done",
                        "text": str(row["text"]),
                        "occurrence": day.isoformat(),
                        "done_by": str(done["done_by"]),
                        "done_at": float(done["done_at"]),
                    }
                if row["state"] != "open":
                    raise ReminderRefused("nothing of it waits to be done")
                if not exact and (part := self._done_hours(row, person, day, which, evidence)):
                    return part
                # a period's own day is closed as it is (final review I3), else the rule says which day
                occurrence, others = (day.isoformat(), {}) if exact and day else self._occurrence(row, day, person)
                if others.get("status") == "already done":  # nothing is changed
                    mark = self._mark(item, occurrence)
                    assert mark is not None
                    by, when = str(mark["done_by"]), float(mark["done_at"])
                    return {
                        "text": str(row["text"]),
                        "occurrence": occurrence,
                        "done_by": by,
                        "done_at": when,
                        **others,
                    }
                self.close_occurrence(item, occurrence, person, now, by_klepa=True, evidence=evidence)
        self.events.log("item_marked", {"item": item, "occurrence": occurrence, "kind": "open" if undo else "done"})
        latest = self._latest_sent(item, occurrence)
        came = None if latest is None else self._local(float(latest["due_at"])).isoformat()
        return {"text": str(row["text"]), "occurrence": occurrence, "came": came, **others}

    def _opened(self, item: int, day: date | None, now: float) -> tuple[str, dict[str, object]]:
        """Klepa's own mark open again: her last one, or her last of that day, with every hour the same word closed
        (#964). Never what a person's press marked, nor an hour of a day that a press closed: it would stay closed."""
        marks = self.conn.execute(
            "SELECT occurrence, NULL AS reminder, NULL AS at, done_by, done_at, rowid AS n FROM item_done "
            "WHERE item_id = ?1 UNION ALL SELECT h.occurrence, r.id, r.at_time, h.done_by, h.done_at, h.rowid "
            "FROM hour_done h JOIN reminder r ON r.id = h.reminder_id WHERE r.item_id = ?1",
            (item,),
        ).fetchall()
        if day is not None:
            marks = [mark for mark in marks if mark["occurrence"] == day.isoformat()]
        if not marks:
            raise ReminderRefused("nothing of it was marked done")
        # of one moment the day's own mark, else the newer
        marks.sort(key=lambda mark: (float(mark["done_at"]), mark["reminder"] is None, int(mark["n"])))
        pressed = {m["occurrence"] for m in marks if m["reminder"] is None and not m["done_by"].startswith(BY_KLEPA)}
        own = [m for m in marks if m["done_by"].startswith(BY_KLEPA) and m["occurrence"] not in pressed]
        if not own or (day is None and own[-1] is not marks[-1]):
            hint = f". Klepa's own last mark is of {own[-1]['occurrence']}: give that date to open it" if own else ""
            raise ReminderRefused("a person marked it done; Klepa does not open that" + hint)
        parts = [m for m in own if m["reminder"] is not None and m["done_at"] == own[-1]["done_at"]]
        last = max((str(m["occurrence"]) for m in parts), default=str(own[-1]["occurrence"]))
        for one in parts:
            hours.reopen(self.conn, int(one["reminder"]), str(one["occurrence"]))
        for occurrence in sorted({last} | {str(m["occurrence"]) for m in parts}):
            matters.reopen(self.conn, item, occurrence, now)
            for message in self._latest_for_each(item, occurrence):
                self._comes_again(message, now)
        opened = sorted(str(m["at"]) for m in parts if m["occurrence"] == last)
        earlier = sorted(f"{m['occurrence']} {m['at']}" for m in parts if m["occurrence"] != last)
        what: dict[str, object] = {"hours": opened} if opened else {}
        return last, what | ({"earlier": earlier} if earlier else {})

    def _done_hours(
        self, row: sqlite3.Row, person: str, day: date | None, which: str | None, evidence: str | None
    ) -> dict[str, object] | None:
        """#964: "done" of a thing with several hours a day closes the person's that have come, with those of a day
        before that still come again (the night held them, and they came beside this morning's); when none has come and
        none is marked, the first, taken a little early. A day named, or a day ahead that a reminder before it asked
        for: all of theirs. `which`: the hour of that time, whoever it reminds, or all of theirs. The answer names
        what is still to come. None: the day is done whole."""
        if not hours.by_the_hour(row):
            return self._one_hour(which)
        occurrence, others = self._occurrence(row, day, person)
        of_day = self._hours(row, occurrence)
        if "status" in others or len(of_day) < 2:
            return self._one_hour(None if "status" in others else which)
        item, now, more = int(row["id"]), self.clock(), dict[str, object](others)
        mine = hours.of_person(of_day, person)
        ahead = occurrence > self._now().date().isoformat()  # one asked for days before, or named: whole
        before: dict[str, set[int]] = {}
        if day is None and not ahead:
            before = self._still_coming(row, occurrence, person)
        if which not in (None, "all"):
            # one's own at that time, marked or not: said again, it must not end another's of the same time
            asked = [h for h in mine if h.at == which] or [h for h in of_day if h.at == which]
            if not asked:
                raise ReminderRefused(f"no hour of it is then; its hours: {', '.join(h.at for h in of_day)}")
            before = {}
            if day is None and not any(h.come for h in asked):  # "the evening one", said in the morning
                last = self._came_lately({h.reminder for h in asked}, occurrence)
                if last is not None:
                    occurrence, more = last, {"next_open": occurrence}
                    of_day = self._hours(row, occurrence)
                    mine = hours.of_person(of_day, person)
                    asked = [h for h in of_day if h.reminder in {one.reminder for one in asked}]
        elif which == "all" or ahead:
            asked = mine
        else:
            asked = [h for h in mine if h.come]
            if not before and not any(h.come or h.closed for h in mine):
                asked = mine[:1]
        closing = {h.reminder for h in asked if not h.closed}
        if not closing and not before:
            return self._hours_before(row, occurrence, asked if which else mine, mine, of_day)
        if not closing:  # only the day before's
            occurrence, more = max(before), {"next_open": occurrence}
            closing = before.pop(occurrence)
            of_day = self._hours(row, occurrence)
            mine = hours.of_person(of_day, person)
        if which and not any(h in mine for h in asked):
            more["whose"] = self.names(sorted({who for h in asked for who in h.people}))
        named = self._times(closing)
        earlier = [f"{past} {at}" for past in sorted(before) for at in self._times(before[past])]
        for past, reminders in [*before.items(), (occurrence, closing)]:
            self._close_hours(row, past, reminders, person, now, by_klepa=True, evidence=evidence)
        if occurrence >= self._now().date().isoformat() or self._now().time() < NIGHT_UNTIL:
            more.pop("next_open", None)  # nothing was closed in place of today's, or it is still last night
        elif "next_open" in more:  # they may have meant one of that day's (the answer says how to mark it)
            following = self._hours(row, str(more["next_open"]))
            if "whose" in more:  # another's time was named: the same of that day, not one's own
                following = [h for h in following if h.reminder in closing]
            else:
                following = hours.of_person(following, person)
            more["next_hours"] = [h.at for h in following if not (h.closed or h.gone)]
        if occurrence >= self._now().date().isoformat():
            left = [h for h in of_day if not (h.closed or h.gone) and h.reminder not in closing]
            if still := [h.at for h in left if h in mine]:
                more["still"] = still
            more |= self._others(left, mine)
        if earlier:
            more["earlier"] = earlier
        self.events.log("item_marked", {"item": item, "occurrence": occurrence, "kind": "done", "hours": len(closing)})
        latest = self._latest_sent(item, occurrence)
        came = None if latest is None else self._local(float(latest["due_at"])).isoformat()
        return {"text": str(row["text"]), "occurrence": occurrence, "came": came, "hours": named, **more}

    def _others(self, of_day: Sequence[hours.Hour], mine: Sequence[hours.Hour]) -> dict[str, object]:
        """What is open of other members' that day."""
        left = [h for h in of_day if not (h.closed or h.gone) and h not in mine]
        found = [{"for": who, "time": h.at} for h in left for who in self.names(sorted(h.people))]
        return {"others": found} if found else {}

    @staticmethod
    def _one_hour(which: str | None) -> None:
        if which not in (None, "all"):
            raise ReminderRefused("it has one time a day, or is done for the whole day: leave hours out")

    def _hours_before(
        self,
        row: sqlite3.Row,
        occurrence: str,
        asked: Sequence[hours.Hour],
        mine: Sequence[hours.Hour],
        of_day: Sequence[hours.Hour],
    ) -> dict[str, object]:
        """Nothing is closed: these were marked before, when and by whom, and what comes next."""
        mark = hours.last_mark(self.conn, [h.reminder for h in asked], occurrence)
        assert mark is not None
        reminders = [
            one for one in self.on_item(int(row["id"]), ("active",)) if one["id"] in {h.reminder for h in mine}
        ]
        ahead = [moment for one in reminders if (moment := self.to_come(one)) is not None]
        return {
            "status": "already done",
            "text": str(row["text"]),
            "occurrence": occurrence,
            "hours": [h.at for h in asked],
            "done_by": str(mark["done_by"]),
            "done_at": float(mark["done_at"]),
            **({"next": f"{min(ahead):%Y-%m-%d %H:%M}"} if ahead else {}),
            **(self._others(of_day, mine) if occurrence >= self._now().date().isoformat() else {}),
        }

    def _times(self, reminders: Collection[int]) -> list[str]:
        marks = ",".join("?" * len(reminders))
        found = self.conn.execute(f"SELECT at_time FROM reminder WHERE id IN ({marks})", tuple(reminders)).fetchall()
        return sorted(str(one[0]) for one in found)

    def _still_coming(self, row: sqlite3.Row, occurrence: str, person: str) -> dict[str, set[int]]:
        """The person's hours of days before that one that nobody marked and that still come again, by day."""
        found: dict[str, set[int]] = {}
        own = self._own_reminders(row, person)
        for one in self.conn.execute(
            "SELECT f.item_occurrence, f.reminder_id FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE r.item_id = ? AND r.state != 'cancelled' AND f.item_occurrence < ? "
            f"AND f.next_repeat_at IS NOT NULL AND {FIRING_OPEN}",
            (row["id"], occurrence),
        ).fetchall():
            if int(one["reminder_id"]) in own:
                found.setdefault(str(one["item_occurrence"]), set()).add(int(one["reminder_id"]))
        return found

    def _came_lately(self, reminders: Collection[int], occurrence: str) -> str | None:
        """The day before that one these last came for, if nobody marked it, within a day or still coming again."""
        row = self.conn.execute(
            "SELECT f.item_occurrence FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            f"WHERE f.reminder_id IN ({','.join('?' * len(reminders))}) AND f.state = 'sent' AND f.item_occurrence < ? "
            f"AND (f.due_at > ? OR f.next_repeat_at IS NOT NULL) AND {FIRING_OPEN} "
            "ORDER BY f.item_occurrence DESC LIMIT 1",
            (*reminders, occurrence, self.clock() - DAY_SECONDS),
        ).fetchone()
        return None if row is None else str(row[0])

    def _own_reminders(self, thing: sqlite3.Row, person: str) -> set[int]:
        """The reminders whose asking counts for this person's "done": of a thing done by the hour their own, if it has
        any (#964); of any other all."""
        rows = self.conn.execute(
            "SELECT id, recipients, state FROM reminder WHERE item_id = ?", (thing["id"],)
        ).fetchall()
        own = {int(r["id"]) for r in rows if person in json.loads(r["recipients"])}
        reached = any(int(r["id"]) in own and r["state"] != "cancelled" for r in rows)
        return own if reached and hours.by_the_hour(thing) else {int(r["id"]) for r in rows}

    def _mark(self, item: int, occurrence: str) -> sqlite3.Row | None:
        """The day's mark, or the last of its hours' (#964)."""
        ids = [int(r[0]) for r in self.conn.execute("SELECT id FROM reminder WHERE item_id = ?", (item,))]
        return self._done(item, occurrence) or hours.last_mark(self.conn, ids, occurrence)

    def _occurrence(self, row: sqlite3.Row, day: date | None, person: str) -> tuple[str, dict[str, str]]:
        """The day of the item that is done now. With no day named: the day ahead its latest reminder was about, while
        open (#461), else the latest one that has come, else, when none was marked yet, the next within 31 days. With
        it the open day that may have been meant instead, which a receipt for it names: `next_open` when a past day is
        closed (final review I1), `older_open` when a day ahead is. #958: when that day is marked, it is the same
        "done" said again, or after another's press: `status` "already done" with the last day marked, and `next`, the
        open one after it. Closing that one would take its reminder away."""
        today = self._now().date()
        rule = Rule.from_json(row["rule"]) if row["rule"] else Rule("once")
        if rule.kind == "once" or row["on_date"] is None:
            occurrence = str(row["on_date"] or today.isoformat())
            if day is not None and day.isoformat() != occurrence:
                raise ReminderRefused("that day is not one of its days")
            if self._done(int(row["id"]), occurrence) is not None:
                raise ReminderRefused("nothing of it waits to be done")
            return occurrence, {}
        first = max(self._local(float(row["created_at"])).date(), date.fromisoformat(str(row["on_date"])))
        noon = time_of_day(12)
        days = [
            moment.date()
            for moment in occurrences(
                rule, date.fromisoformat(str(row["on_date"])), noon, self.zone,
                place(first - timedelta(days=1), noon, self.zone), place(today + timedelta(days=31), noon, self.zone),
            )
        ]  # fmt: skip
        if row["end_date"] is not None:  # a course has no day after its last
            days = [d for d in days if d <= date.fromisoformat(str(row["end_date"]))]
        open_days = [d for d in days if self._done(int(row["id"]), d.isoformat()) is None]
        if day is not None:
            if day < first:
                raise ReminderRefused("before this item began: nothing to close")  # bills R2.2
            if day not in days:
                raise ReminderRefused("that day is not one of its days")
            if day not in open_days:
                raise ReminderRefused("nothing of it waits to be done")
            return day.isoformat(), {}
        told = self.conn.execute(
            "SELECT f.item_occurrence FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE r.item_id = ? AND f.state = 'sent' ORDER BY f.due_at DESC, f.id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        ahead = None if told is None else next((d for d in open_days if d > today and d.isoformat() == told[0]), None)
        past = [d for d in days if d <= today]
        if past and past[-1] == today and today in open_days and self._still_the_day_before(row, today, person):
            past.pop()
        older = {"older_open": past[-1].isoformat()} if past and past[-1] in open_days else {}
        if ahead is not None:
            return ahead.isoformat(), older
        future = [d for d in open_days if not past or d > past[-1]]
        last = self._last_done(int(row["id"]))
        if last is not None and past:  # of two marked days the later one
            last = max(last, past[-1].isoformat())
        if older and (last is None or last <= today.isoformat() or self._came_since(int(row["id"]), past[-1], last)):
            return past[-1].isoformat(), {"next_open": future[0].isoformat()} if future else {}
        if last is not None:
            following = {"next": future[0].isoformat()} if future else {}
            return last, {"status": "already done", **following, **older}
        if not future:
            raise ReminderRefused("nothing of it waits to be done")
        return future[0].isoformat(), {}

    def _still_the_day_before(self, thing: sqlite3.Row, today: date, person: str) -> bool:
        """#958: whether a "done" now is about the day before, for nothing has asked for today's yet: that one still
        comes again, or was asked for within a day and nobody marked it; or it was marked, and it is the first half of
        the night, or that mark is nearer to now than today's hour is. Else a word said after midnight, or in the
        morning of last evening's pill, took the next one away."""
        now, day, item = self.clock(), today.isoformat(), int(thing["id"])
        own = self._own_reminders(thing, person)
        times = [str(one["at_time"]) for one in self.on_item(item, ("active",)) if int(one["id"]) in own]
        hour = time_of_day.fromisoformat(min(times)) if times else DEFAULT_TIME
        coming = place(today, hour, self.zone)
        ahead = coming.timestamp() - now
        found = self.conn.execute(
            f"SELECT f.reminder_id, f.item_occurrence AS day, f.due_at, f.next_repeat_at, {FIRING_OPEN} AS waits "
            "FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE r.item_id = ? AND f.state = 'sent' AND f.item_occurrence <= ? "
            "ORDER BY f.item_occurrence DESC, f.due_at DESC",
            (item, day),
        ).fetchall()
        asked = [one for one in found if int(one["reminder_id"]) in own]
        if any(one["day"] == day for one in asked):
            return False
        if asked and asked[0]["waits"]:
            lately = now - max(float(one["due_at"]) for one in asked) < DAY_SECONDS
            if lately or any(one["next_repeat_at"] is not None for one in asked):
                return True
        marked = self.conn.execute("SELECT MAX(done_at) FROM item_done WHERE item_id = ?", (item,)).fetchone()[0]
        part = hours.last_mark(self.conn, own)
        if part is not None:
            marked = max(float(part["done_at"]), marked or 0.0)
        if marked is None or now - marked >= DAY_SECONDS:
            return False
        if now - marked < ahead:
            return True
        moment = self._now()
        left = quiet_end(moment, self.quiet, self.zone) - moment
        half = moment - left  # as long ago as the night still lasts
        by_night, night_thing, late = (in_quiet_hours(at, self.quiet, self.zone) for at in (moment, coming, half))
        return ahead > 0 and by_night and not late and not night_thing

    def _came_since(self, item: int, day: date, marked: str) -> bool:
        """Whether this day came, or was asked for, after that one ahead of it was marked."""
        mark = self._mark(item, marked)
        asked = self._latest_sent(item, day.isoformat())
        came = place(day, time_of_day(0), self.zone).timestamp()
        return mark is not None and max(came, 0 if asked is None else float(asked["due_at"])) > float(mark["done_at"])

    def _last_done(self, item: int, *, by_klepa: bool = False) -> str | None:
        row = self.conn.execute(
            "SELECT occurrence FROM item_done WHERE item_id = ? AND (NOT ? OR substr(done_by, 1, ?) = ?) "
            "ORDER BY done_at DESC, rowid DESC LIMIT 1",
            (item, by_klepa, len(BY_KLEPA), BY_KLEPA),
        ).fetchone()
        return None if row is None else str(row[0])

    def _comes_again(self, latest: sqlite3.Row, now: float) -> None:
        """A message of an occurrence that is open again comes again in an hour. Moved since it came (#257): a repeat's
        open day still comes again, under the reminder as it is now; a one-off's old time is over, its new one comes.
        One with a newer occurrence come since is over: that one comes again, not both. So is one from before the thing
        repeated, once a next day of the thing came."""
        newer = self.conn.execute(
            "SELECT 1 FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "JOIN reminder_firing mine ON mine.id = ? JOIN reminder own ON own.id = mine.reminder_id "
            "WHERE f.state = 'sent' AND f.due_at > mine.due_at AND (r.id = own.id OR (r.item_id = own.item_id "
            "AND f.item_occurrence > mine.item_occurrence AND json_extract(own.rule, '$.kind') = 'once' "
            "AND json_extract(r.rule, '$.kind') <> 'once')) LIMIT 1",
            (latest["id"],),
        ).fetchone()
        if newer is None and (latest["fired"] == latest["version"] or not _once(latest["rule"])):
            self.conn.execute(
                "UPDATE reminder_firing SET next_repeat_at = ?, version = ? WHERE id = ?",
                (now + REPEAT_SECONDS, latest["version"], latest["id"]),
            )

    def _latest_for_each(self, item: int, occurrence: str) -> list[sqlite3.Row]:
        """The latest message of the occurrence for each person, and each of a reminder until done (#825): one that
        comes a number of times is not all that is left to come. Of one moved since nothing comes, nor of one told
        once (#1243): the thing is open again in the lists, and that is all."""
        found: list[sqlite3.Row] = []
        reached: set[str] = set()
        for row in self.conn.execute(
            "SELECT f.id, f.reminder_id, f.due_at, f.version AS fired, r.version, r.rule, r.recipients, "
            "r.until_done AND r.again_times IS NULL AS until "
            "FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            f"WHERE r.item_id = ? AND f.item_occurrence = ? AND f.state = 'sent' AND r.state != 'cancelled' "
            f"AND r.until_done AND {FIRING_OPEN} ORDER BY f.due_at DESC, f.id DESC",
            (item, occurrence),
        ).fetchall():
            people = set(json.loads(row["recipients"]))
            if row["fired"] != row["version"] and _once(row["rule"]):
                continue
            if people - reached or row["until"]:
                found.append(row)
                reached |= people
        return found

    def _latest_sent(self, item: int, occurrence: str) -> sqlite3.Row | None:
        found: sqlite3.Row | None = self.conn.execute(
            "SELECT f.id, f.reminder_id, f.due_at, f.version AS fired, r.version, r.rule FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id "
            "WHERE r.item_id = ? AND f.item_occurrence = ? AND f.state = 'sent' ORDER BY f.due_at DESC, f.id DESC "
            "LIMIT 1",
            (item, occurrence),
        ).fetchone()
        return found

    def drop_item(self, person: str, item: int, *, undo: bool, tell_bill: bool = True) -> dict[str, Any]:
        """The item and its reminders gone, its author told once (the owner, 2026-12-04: every removal can be
        undone); of a bill, which has no reminders, the others concerned are told (`_tell_bill`), unless `tell_bill`
        is off: "Not needed" marks their copies instead. The undo brings back the item and only the reminders the
        drop took; one whose time has passed is left out and named (`passed`)."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        if row is None:
            raise ReminderRefused("no such item")
        now = self._now()
        if not undo:
            if row["state"] == "cancelled":
                raise ReminderRefused("it is dropped already")
            taken = self.on_item(item)
            with transaction(self.conn):
                for reminder in taken:
                    self._cancelled(reminder, True)
                matters.set_state(self.conn, item, "cancelled", now.timestamp())
                matters.by_person(self.conn, item, now.timestamp())
                self._now_goes_too(item)
                for reminder in _one_each(taken):
                    self._tell_author(reminder, person, "reminder_cancelled_by", "cancelled")
                if tell_bill:
                    self._tell_bill(row, person, "bill_dropped_by", "dropped")
            self.events.log("item_dropped", {"item": item, "reminders": [int(r["id"]) for r in taken]})
            return {"next": None, "passed": []}
        if row["state"] != "cancelled":
            raise ReminderRefused("it is not dropped")
        taken = self.on_item(item, ("cancelled",))
        firsts, passed = [], []
        with transaction(self.conn):
            # a one-off done before the drop comes back done (#267 M3)
            done = _once(row["rule"]) and self._last_done(item) is not None
            matters.set_state(self.conn, item, "done" if done else "open", now.timestamp())
            matters.by_person(self.conn, item, now.timestamp())
            for reminder in taken:
                if not reminder["dropped"]:
                    continue
                try:
                    first, first_at = self._back_at(reminder, now)
                except ReminderRefused:
                    if self._back_waiting(reminder, now):  # it came and waited for ✅: it waits again (final review I4)
                        continue
                    passed.append(int(reminder["id"]))
                    ended = not _once(reminder["rule"])  # past its item's end: a later end brings it back (`rearm`)
                    self.conn.execute(
                        "UPDATE reminder SET dropped = 0, state = CASE WHEN ? THEN 'done' ELSE state END WHERE id = ?",
                        (ended, reminder["id"]),
                    )
                    continue
                self._restored(reminder, first, first_at, now)
                if not done:  # done, it says nothing at its time: none is promised
                    firsts.append(first)
            restored = [r for r in taken if r["dropped"] and int(r["id"]) not in passed]
            for reminder in _one_each(restored):
                self._tell_author(reminder, person, "reminder_restored_by", "restored")
            self._tell_bill(row, person, "bill_restored_by", "restored")
        self.events.log("item_restored", {"item": item, "passed": passed})
        self.wake.set()
        return {"next": min(firsts) if firsts else None, "passed": passed}

    def _back_waiting(self, row: sqlite3.Row, now: datetime) -> bool:
        """A dropped reminder that had come its last time and waited for ✅ goes back to that: done, its latest time
        open again, coming again as it would (an hour from now when its next repeat was missed meanwhile)."""
        latest = self.conn.execute(
            "SELECT id, repeats, item_occurrence, next_repeat_at FROM reminder_firing WHERE reminder_id = ? "
            "AND state = 'sent' ORDER BY due_at DESC, id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        if latest is None or self._over_for(row["id"], row["item_id"], str(latest["item_occurrence"])):
            return False
        version = int(row["version"]) + 1
        self.conn.execute(
            "UPDATE reminder SET state = 'done', version = ?, next_due = NULL, dropped = 0 WHERE id = ?",
            (version, row["id"]),
        )
        again = latest["next_repeat_at"]
        more = bool(row["until_done"]) and (
            row["again_times"] is None or int(latest["repeats"]) < int(row["again_times"])
        )
        if again is None or float(again) <= now.timestamp():
            again = now.timestamp() + REPEAT_SECONDS if more else None
        self.conn.execute(
            "UPDATE reminder_firing SET version = ?, next_repeat_at = ? WHERE id = ?", (version, again, latest["id"])
        )
        return True

    def _tell_bill(self, item: sqlite3.Row, person: str, key: str, what: str) -> None:
        """A bill dropped or brought back by words (R5.5, #602): a line to the person it reminds and to whoever was
        told of it with "Not needed", but not to the one who did it, to anybody who does not see it now (it may have
        become personal since), nor to one whose notice of it has not gone yet: that one leaves it out."""
        if not item["nudge"]:
            return
        owner = next(who for who, member in self.members.items() if member.role == "owner")
        chats = {
            int(chat)
            for (chat,) in self.conn.execute(
                "SELECT chat_id FROM button_action WHERE action = ?", (f"{NO_ACTION}{item['id']}",)
            )
        }
        payer = matters.bill_person(item, owner)
        for who, member in self.members.items():
            if who == person or not (who == payer or member.telegram_id in chats):
                continue
            if matters.item_visible(self.conn, who, item) and not self._untold(int(item["id"]), who):
                stamp = int(self.clock() * 1000)  # dropped and brought back again: told each time
                told = self.named_to(who, item, str(item["text"]))
                text = self.locale.text(key).format(who=self._name(person), text=told)
                self.outbox.enqueue_text(f"bill_{what}:{item['id']}:{who}:{stamp}", member.telegram_id, text)

    def bill_is_theirs(self, item: int, person: str) -> None:
        """What still waits to tell them that another pays the bill is true no more."""
        theirs = f"bill_taken:{item}:{person}:"
        for (key,) in self.conn.execute(
            "SELECT idempotency_key FROM outbound WHERE substr(idempotency_key, 1, ?) = ?", (len(theirs), theirs)
        ).fetchall():
            self.outbox.withdraw(str(key))

    def tell_bill_taken(self, item: int, person: str, before: str) -> None:
        """#1250: another member pays the bill from now on: a line to the one whose mornings had it, after the quiet
        hours. One that still waits for whoever has it now is true no more."""
        self.bill_is_theirs(item, person)
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        member = self.members.get(before)
        if member is None or not matters.item_visible(self.conn, before, row):
            return
        now = datetime.fromtimestamp(self.clock(), self.zone)
        text = self.locale.text("bill_taken_by").format(
            who=self._name(person), text=self.named_to(before, row, str(row["text"]))
        )
        self.outbox.enqueue_text(
            f"bill_taken:{item}:{before}:{int(self.clock() * 1000)}", member.telegram_id, text,
            not_before=quiet_end(now, self.quiet, self.zone).timestamp()
            if in_quiet_hours(now, self.quiet, self.zone) else None,
        )  # fmt: skip

    def _untold(self, item: int, person: str) -> bool:
        """A filing added the item and the person's notice of it has not gone."""
        return bool(
            self.conn.execute(
                "SELECT 1 FROM filing_effect e WHERE e.item_id = ? AND e.kind = 'added' AND NOT EXISTS ("
                "SELECT 1 FROM filing_notice n, json_each(n.effects) j WHERE n.person_id = ? AND j.value = e.id "
                f"AND NOT {matters.IN_VAIN})",
                (item, person),
            ).fetchone()
        )

    def tell_authors(self, before: sqlite3.Row, person: str, touched: Sequence[sqlite3.Row], *, called: str) -> None:
        """Someone else changed an item's reminders: each author of those is told once, whatever the number (#266):
        when the next one comes, that they changed, or that theirs are gone. At once, so it is true when it is sent.
        `before` and `touched`: the item and its reminders as they were. Nothing of an item the author did not see; of
        one they no longer see, only that their reminder is gone, by its old name. `called`: the thing's name in the
        line, the old one when a document may have given the new (#793)."""
        item = int(before["id"])
        after = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        for author in dict.fromkeys(str(row["created_by"]) for row in touched):
            member = self.members.get(author)
            if member is None or author == person or not matters.item_visible(self.conn, author, before):
                continue
            theirs = [
                (row, self.conn.execute("SELECT * FROM reminder WHERE id = ?", (row["id"],)).fetchone())
                for row in touched
                if row["created_by"] == author
            ]
            if not any(old[name] != new[name] for old, new in theirs for name in SAID_OF):
                continue
            gone = [old for old, new in theirs if new["state"] == "cancelled"]
            seen = matters.item_visible(self.conn, author, after)
            if not (seen or gone):
                continue
            still = [
                float(row["next_due"])
                for row in self.on_item(item, ("active",))
                if row["next_due"] is not None and author in (row["created_by"], *json.loads(row["recipients"]))
            ]
            who = self._name(person)
            name = self.named_to(author, before if called == before["text"] else after, called)
            if seen and still:
                text = self.locale.text("reminder_changed_by").format(
                    who=who, text=name, when=self.when(self._local(min(still)))
                )
            elif gone:
                text = self.locale.text("reminder_cancelled_by").format(
                    who=who, text=self._told(gone[0], author) or self.locale.text("plan_no_words")
                )
            else:
                text = self.locale.text("reminder_changed_now").format(who=who, text=name)
            self.outbox.enqueue_text(
                f"reminder_changed:{item}:{author}:{secrets.token_hex(4)}", member.telegram_id, text
            )

    def _tell_author(self, row: sqlite3.Row, person: str, key: str, what: str) -> None:
        """Someone else cancelled or brought back the author's reminder: Core tells the author (the owner,
        2026-12-04), unless they do not see its item (made another's own since)."""
        author = self.members.get(str(row["created_by"]))
        if author is None or author.person_id == person:
            return
        item = self.conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        if item is not None and not matters.item_visible(self.conn, author.person_id, item):
            return
        told = self._told(row, author.person_id) or self.locale.text("plan_no_words")
        text = self.locale.text(key).format(who=self._name(person), text=told)
        self.outbox.enqueue_text(f"reminder_{what}:{row['id']}:{row['version'] + 1}", author.telegram_id, text)

    def move(
        self,
        person: str,
        reminder: int,
        start: date,
        at: time_of_day | None,
        exact: bool | None = None,
        night_ok: bool = False,
        first_at: datetime | None = None,
        rule: Rule | None = None,
    ) -> tuple[datetime, int]:
        """The reminder on a new date (and time, kept when none is given): a weekly, monthly or yearly rule takes the
        new date as its anchor (the final review's I3); `rule` is a new repeat, taken as it is (#597). A first-today
        moment ahead of the rule's first comes first (#217). The new moment, and the reminder's new version."""
        row = self._own(person, reminder)
        rule, when, precise = self.planned(person, reminder, start, at, exact, rule)
        now = self._now()
        lead = int(row["days_before"])
        first = self._first(rule, start, when, lead, first_at, precise and not (night_ok or row["night_ok"]))
        if first_at is not None and not (now < first_at < first or (rule.kind == "once" and first == first_at)):
            self.events.log("reminder_first_today_passed", {"reminder": int(row["id"])})
            first_at = None
        if first_at is not None:
            first = first_at
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE reminder SET start_date = ?, at_time = ?, rule = ?, exact = ?, version = version + 1, "
                "fired_until = ?, next_due = ?, state = 'active', night_ok = MAX(night_ok, ?), first_at = ? "
                "WHERE id = ?",
                (
                    start.isoformat(),
                    when.strftime("%H:%M"),
                    rule.to_json(),
                    int(precise),
                    now.timestamp(),
                    first.timestamp(),
                    int(night_ok),
                    None if first_at is None else first_at.timestamp(),
                    row["id"],
                ),
            )
            thing = self.conn.execute("SELECT rule FROM item WHERE id = ?", (row["item_id"],)).fetchone()
            matters.follow_move(self.conn, int(row["id"]))
            matters.set_state(self.conn, int(row["item_id"]), "open", now.timestamp())
            lead = self.conn.execute("SELECT days_before FROM reminder WHERE id = ?", (row["id"],)).fetchone()[0]
            # the moved time is a new thing to do, even on a day already marked done (the final review's I1)
            occurrence = occurrence_for(rule, start, int(lead), first.astimezone(self.zone).date())
            matters.reopen(self.conn, int(row["item_id"]), occurrence.isoformat())
            hours.reopen(self.conn, int(row["id"]), occurrence.isoformat())
            if thing["rule"] is None or _once(thing["rule"]):  # nor is a one-off done on the day it was moved from
                matters.not_done(self.conn, int(row["item_id"]))
            self._withdraw(int(row["id"]))
        self.events.log("reminder_moved", {"reminder": int(row["id"])})
        self.wake.set()
        return first, int(row["version"]) + 1

    def leave_behind(self, reminder: int, day: date) -> None:
        """#824: its thing moved to `day`, and one for right now does not follow. One still to go out goes, about the
        thing as it is now, and so does one whose words are still being written, in the template's. One that went comes
        no more by itself; its buttons work as before."""
        row = self.conn.execute("SELECT * FROM reminder WHERE id = ?", (reminder,)).fetchone()
        if row["state"] == "active":
            lead = (day - date.fromisoformat(str(row["start_date"]))).days
            self.conn.execute("UPDATE reminder SET days_before = ? WHERE id = ?", (max(lead, 0), reminder))
            return
        self.conn.execute("UPDATE reminder_firing SET next_repeat_at = NULL WHERE reminder_id = ?", (reminder,))
        for words in self.conn.execute(
            "SELECT w.id, w.firing_id, w.person_id, w.facts FROM reminder_words w "
            "JOIN reminder_firing f ON f.id = w.firing_id WHERE f.reminder_id = ? AND w.state IN ('queued', 'running')",
            (reminder,),
        ).fetchall():
            facts, firing = json.loads(words["facts"]), int(words["firing_id"])
            text = self._text(row, str(words["person_id"]), facts["late_minutes"] * 60, facts["missed"],
                              self._thing(row, firing))  # fmt: skip
            self.conn.execute("UPDATE reminder_words SET fallback = ? WHERE id = ?", (text, words["id"]))
            self.fall_back(int(words["id"]))

    def reanchor(self, reminder: int, start: date, rule: Rule | None) -> None:
        """A repeat's later days changed and not the one it stands on (#469: from the 28th to the 31st, in February):
        its rule (None: as it is) and first day, and its next time by them. What came or was done stays; a time already
        due comes."""
        row = self.conn.execute("SELECT * FROM reminder WHERE id = ?", (reminder,)).fetchone()
        old, now = Rule.from_json(row["rule"]), self._now()
        rule = old if rule is None else rule
        stood, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
        lead, due, fired = int(row["days_before"]), row["next_due"], float(row["fired_until"])
        came = next_occurrence(old, stood, at, self.zone, self._local(fired), lead)
        if came is not None and came <= now:  # due, or held by the quiet hours: it still comes, from its own day
            start = stood if rule.kind != "months" else start
            fired = came.timestamp() - 1  # the new rule's days before it were never due: none was missed
        elif due is not None and float(due) != row["first_at"]:
            following = next_occurrence(rule, start, at, self.zone, now, lead)
            due = due if following is None else following.timestamp()
        self.conn.execute(
            "UPDATE reminder SET start_date = ?, rule = ?, next_due = ?, fired_until = ? WHERE id = ?",
            (start.isoformat(), rule.to_json(), due, fired, reminder),
        )
        self.wake.set()

    def planned(
        self, person: str, reminder: int, start: date, at: time_of_day | None, exact: bool | None,
        new: Rule | None = None,
    ) -> tuple[Rule, time_of_day, bool]:  # fmt: skip
        """What a move would make of the person's reminder: its rule anchored on the new date (or `new`, as it is), its
        time and whether that is exact (kept when none is given)."""
        row = self._own(person, reminder)
        rule = Rule.from_json(row["rule"]) if new is None else new
        day = start + timedelta(days=int(row["days_before"]))  # a repeat's day, its lead ahead (#265)
        if new is not None or start == date.fromisoformat(row["start_date"]):  # a new repeat, or a new time alone
            pass
        elif rule.kind == "weekly":
            if len(rule.weekdays) > 1:
                raise ReminderRefused("it comes on several days of the week: name its new days in repeat")
            rule = Rule("weekly", rule.every, (day.weekday(),))
        elif rule.kind == "monthly":
            rule = Rule("monthly", day=day.day)
        elif rule.kind == "yearly":
            rule = Rule("yearly", day=day.day, month=day.month)
        when = time_of_day.fromisoformat(row["at_time"]) if at is None else at
        return rule, when, bool(row["exact"]) if exact is None else exact

    # ---- Core's own words to the person -----------------------------------------------------------------------------
    def when(self, moment: datetime) -> str:
        return moment.astimezone(self.zone).strftime("%d.%m %H:%M")

    def who(self, creator: str, recipients: Sequence[str]) -> str:
        people = list(dict.fromkeys(recipients))
        if people == [creator]:
            return self.locale.text("reminder_for_you")
        if len(people) > 1 and set(people) == set(self.members):
            return self.locale.text("reminder_for_both")
        return ", ".join(self._name(person) for person in people)

    def moment(self, first: datetime) -> dict[str, object]:
        """A reminder's moment as the model says it in its own words (the owner's re-check, 2026-12-04)."""
        local = first.astimezone(self.zone)
        today = self._now().astimezone(self.zone).date()
        return {
            "date": local.date().isoformat(),
            "weekday": WEEKDAYS[local.weekday()],
            "time": local.strftime("%H:%M"),
            "days_from_today": (local.date() - today).days,
        }

    def names(self, recipients: Sequence[str]) -> list[str]:
        return [self._name(person) for person in dict.fromkeys(recipients)]

    def night_question(
        self, person: str, chat_id: int, moment: datetime, message_id: int | None, about: str | None = None
    ) -> None:
        """The model was told to ask the person about a time in their quiet hours, in the turn for this message. Every
        moment asked is kept, since one question may be about several (#571), and in the database, so a restart
        between the question and the yes forgets nothing (#576); one asked again keeps only the newer question, and
        moments already past are dropped once no answer can use them. `about`: the thing's text, for a slow yes; kept
        in memory only, so after a restart that is asked again."""
        if message_id is None:
            return
        now = datetime.fromtimestamp(self.clock(), moment.tzinfo)
        drift = timedelta(seconds=NIGHT_DRIFT_SECONDS)  # an answer may still use it a few minutes on
        self.conn.execute(
            "DELETE FROM night_question WHERE person_id = ? AND chat_id = ? AND asked_at < ?",
            (person, chat_id, self.clock() - NIGHT_ANSWER_SECONDS),
        )
        for when, (_, asked_at) in self._night_asked(person, chat_id).items():
            slow = self.clock() <= asked_at + NIGHT_SLOW_SECONDS  # a slow yes may still answer it (#409)
            if datetime.fromisoformat(when) + drift < now and not slow:
                self.night_use(person, chat_id, when)
        self.conn.execute(
            "INSERT INTO night_question(person_id, chat_id, moment, message_id, asked_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(person_id, chat_id, moment) DO UPDATE SET message_id = excluded.message_id, "
            "asked_at = excluded.asked_at",
            (person, chat_id, moment.isoformat(), message_id, self.clock()),
        )
        self._night_about[(person, chat_id, moment.isoformat())] = matters.gist(about or "")

    def _night_asked(self, person: str, chat_id: int) -> dict[str, tuple[int, float]]:
        """The moments asked about: the message each question was for, and when it was asked."""
        rows = self.conn.execute(
            "SELECT moment, message_id, asked_at FROM night_question WHERE person_id = ? AND chat_id = ? "
            "AND asked_at >= ?",
            (person, chat_id, self.clock() - NIGHT_ANSWER_SECONDS),
        ).fetchall()
        return {str(row["moment"]): (int(row["message_id"]), float(row["asked_at"])) for row in rows}

    def night_match(
        self, person: str, chat_id: int, moment: datetime, message_id: int | None, about: str | None = None
    ) -> str | None:
        """The asked moment the person's own later message answers for this moment: the latest asked up to a few
        minutes before it, so the same one when it was asked (the model counts "in a minute" again in each turn). An
        answer that came after that moment, within the hour of the question, covers one as near to now (#409), for the
        same thing only and in the person's first message since: a "no" is never seen.
        Nothing is used up here: `night_use` does that once the whole call stands."""
        if message_id is None:
            return None
        now = self.clock()

        def near(when: str, question: int, asked_at: float) -> bool:
            asked = datetime.fromisoformat(when)
            if 0 <= (moment - asked).total_seconds() <= NIGHT_DRIFT_SECONDS:
                return True
            passed = asked.timestamp() <= now <= asked_at + NIGHT_SLOW_SECONDS
            if not passed or not 0 <= moment.timestamp() - now <= NIGHT_DRIFT_SECONDS:
                return False
            same = matters.gist(about or "") == self._night_about.get((person, chat_id, when)) != ""
            return same and self._next_message(chat_id, question, message_id)

        fits = [
            when
            for when, (question, asked_at) in self._night_asked(person, chat_id).items()
            if question < message_id and near(when, question, asked_at)
        ]
        return max(fits, key=datetime.fromisoformat, default=None)  # the same moment, when asked

    def night_answered(self, person: str, chat_id: int, message_id: int | None) -> bool:
        """Whether a night question of an earlier message is still to be used by this one's answer."""
        asked = self._night_asked(person, chat_id).values()
        return message_id is not None and any(question < message_id for question, _ in asked)

    def _next_message(self, chat_id: int, question: int, message_id: int) -> bool:
        """Whether this message is the person's first since the one a question was asked for."""
        return not self.conn.execute(
            "SELECT 1 FROM host_message WHERE chat_id = ? AND message_id > ? AND message_id < ? "
            "AND kind NOT IN ('probe', 'model_probe', 'reading') LIMIT 1",
            (chat_id, question, message_id),
        ).fetchone()

    def night_just_asked(self, person: str, chat_id: int, message_id: int | None, about: str) -> list[int]:
        """The messages whose night question about this thing (or, after a restart, about one unknown) this one answers,
        being the first since: with a yes, or another time."""
        if message_id is None:
            return []
        return [
            question
            for when, (question, _) in self._night_asked(person, chat_id).items()
            if question < message_id
            and self._night_about.get((person, chat_id, when), "") in ("", matters.gist(about))
            and self._next_message(chat_id, question, message_id)
        ]

    def night_message(self, person: str, chat_id: int, when: str) -> int | None:
        """The person's message that an asked moment was about."""
        asked = self._night_asked(person, chat_id).get(when)
        return None if asked is None else asked[0]

    def night_use(self, person: str, chat_id: int, when: str) -> None:
        """An answered night allows its moment once."""
        self.conn.execute(
            "DELETE FROM night_question WHERE person_id = ? AND chat_id = ? AND moment = ?", (person, chat_id, when)
        )
        self._night_about.pop((person, chat_id, when), None)

    def tell(
        self,
        key: str,
        chat_id: int,
        text: str,
        reply_to: int | None,
        markup: dict[str, Any] | None = None,
    ) -> None:
        """Core's line, or its question with a button, goes under the person's message once the model's answer to it is
        sent (`say_now`), or after a while if none comes."""
        if reply_to is None:
            self._alone(key, chat_id, text, None, markup)
            return
        self._unsaid.setdefault((chat_id, reply_to), []).append((self.clock(), key, text, markup))

    def _alone(self, key: str, chat_id: int, text: str, reply_to: int | None, markup: dict[str, Any] | None) -> None:
        with transaction(self.conn):
            self.outbox.enqueue_text(key, chat_id, text, reply_to=reply_to, reply_markup=markup)
            if markup is not None:
                self._button(key, chat_id)

    def _button(self, key: str, chat_id: int) -> None:
        """The question's button, once its message is queued: the press finds the message by its key."""
        action_id = key.removeprefix(ASK_KEY)
        self.conn.execute(
            "INSERT OR IGNORE INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
            (action_id, ACTION + action_id, chat_id, key, self.clock() + BUTTON_TTL_SECONDS),
        )

    def say_now(self, chat_id: int, reply_to: int, sent_message_id: int | None) -> None:
        """OpenClaw sent the model's answer to this message (#541): Core's lines and question for it go at once, under
        the person's message."""
        items = self._unsaid.get((chat_id, reply_to), [])
        while items:  # each leaves the list once it is queued: a failed send leaves the rest to say_unsaid
            item = items[0]
            self._alone(item[1], chat_id, item[2], reply_to, item[3])
            items.pop(0)
        self._unsaid.pop((chat_id, reply_to), None)

    def run_ended(self, chat_id: int, reply_to: int) -> None:
        """The run for this message ended well (#548): with nothing to send, or its answer is still on its way. So
        what waits for the answer goes soon, not after two minutes."""
        soon = self.clock() - SAY_WAIT_SECONDS + ENDED_WAIT_SECONDS
        waiting = self._unsaid.get((chat_id, reply_to), [])
        waiting[:] = [(min(line[0], soon), *line[1:]) for line in waiting]

    def say_unsaid(self, older_than: float = SAY_WAIT_SECONDS) -> int:
        """Core's lines no answer took within `older_than` seconds go alone."""
        said = 0
        for (chat_id, reply_to), items in list(self._unsaid.items()):
            due = [item for item in items if self.clock() - item[0] >= older_than]
            for item in due:
                self._alone(item[1], chat_id, item[2], reply_to, item[3])
                items.remove(item)
                said += 1
            if not items:
                del self._unsaid[(chat_id, reply_to)]
        return said

    def ask(self, person: str, chat_id: int, reply_to: int | None, payload: dict[str, object]) -> None:
        """A reminder for another person after the session was given a record waits for the creator's own press
        (spec 6.3): what a document said cannot set it alone."""
        action_id = secrets.token_hex(16)
        key = ASK_KEY + action_id
        first = datetime.fromisoformat(str(payload["first"]))
        values = {
            "text": payload["text"],
            "who": self.who(person, [str(item) for item in payload["recipients"]]),  # type: ignore[attr-defined]
            "when": self.when(first),
        }
        text = self.locale.text("reminder_ask").format(**values)
        button = self.locale.text("reminder_button")
        markup = {"inline_keyboard": [[{"text": button, "callback_data": callback_data(action_id)}]]}
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO pending_reminder(action_id, run_id, person_id, chat_id, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (action_id, payload.get("run_id"), person, chat_id, json.dumps(payload), self.clock()),
            )
        self.tell(key, chat_id, text, reply_to, markup)

    def waiting(self, item: int) -> list[dict[str, Any]]:
        """The item's reminders that wait for a person's button, as asked, while a press can still set them."""
        return [asked for _, asked in self._asked(item)]

    def _asked(self, item: int, person: str | None = None) -> list[tuple[str, dict[str, Any]]]:
        """Who asked, and what: a question whose button is live, or one still to be said. One a restart lost before it
        was said has neither, and waits for nothing."""
        unsaid = {line[1] for said in self._unsaid.values() for line in said}
        found = []
        for row in self.conn.execute(
            "SELECT p.action_id, p.person_id, p.payload, b.id AS button, b.used_at, b.expires_at "
            "FROM pending_reminder p LEFT JOIN button_action b ON b.id = p.action_id "
            "WHERE json_extract(p.payload, '$.item') = ? AND (? IS NULL OR p.person_id = ?) "
            "ORDER BY p.created_at, p.rowid",
            (item, person, person),
        ):
            if row["button"] is None:
                live = ASK_KEY + str(row["action_id"]) in unsaid
            else:
                live = row["used_at"] is None and float(row["expires_at"]) > self.clock()
            if live:
                found.append((str(row["person_id"]), json.loads(row["payload"])))
        return found

    def forget_asked(self, person: str | None, item: int) -> list[tuple[str, dict[str, Any]]]:
        """What still waits for the person's button on this item (anyone's, with none named) is off: its press sets
        nothing, its button greys on its message, and a question not yet said or sent never goes (the review of #612,
        #614). Those a press could still have set, with who asked. One beside the item, for right now, is no reminder of
        the set: it stays (#832)."""
        live = [one for one in self._asked(item, person) if not one[1].get("beside")]
        asked = {
            ASK_KEY + str(row["action_id"]): int(row["chat_id"])
            for row in self.conn.execute(
                "SELECT action_id, chat_id FROM pending_reminder WHERE json_extract(payload, '$.item') = ? "
                "AND (? IS NULL OR person_id = ?) AND json_extract(payload, '$.beside') IS NOT 1",
                (item, person, person),
            )
        }
        for said in self._unsaid.values():
            said[:] = [line for line in said if line[1] not in asked]
        for key, chat_id in asked.items():
            action_id = key.removeprefix(ASK_KEY)
            with transaction(self.conn):
                self.conn.execute("DELETE FROM pending_reminder WHERE action_id = ?", (action_id,))
                self.conn.execute(
                    "UPDATE button_action SET used_at = ? WHERE id = ? AND used_at IS NULL", (utc_now_iso(), action_id)
                )
            if not self.outbox.withdraw(key):
                self.outbox.retire_buttons(key, chat_id)
        return live

    def rename_asked(self, item: int, text: str) -> None:
        """The item's new name goes into what waits for a button too."""
        self.conn.execute(
            "UPDATE pending_reminder SET payload = json_set(payload, '$.text', ?) "
            "WHERE json_extract(payload, '$.item') = ?",
            (text, item),
        )

    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """The creator's own press sets the reminder that waited; anyone else's does nothing."""
        action_id = str(button["action"])[len(ACTION) :]
        pending = self.conn.execute("SELECT * FROM pending_reminder WHERE action_id = ?", (action_id,)).fetchone()
        if pending is None or person is None or pending["person_id"] != person:
            return False
        payload = json.loads(pending["payload"])
        first_at, asked_at, ended = self._at_press(payload, float(pending["created_at"]))
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE id = ? AND used_at IS NULL", (utc_now_iso(), button["id"])
            ).rowcount
            if not claimed:
                return False
            self.conn.execute("DELETE FROM pending_reminder WHERE action_id = ?", (action_id,))
        try:
            if ended:
                raise ReminderRefused("no day of it is left before its end")
            created = self.create(
                creator=person,
                recipients=payload["recipients"],
                text=payload["text"],
                rule=Rule.from_json(payload["rule"]),
                start=date.fromisoformat(payload["start"]),
                at=time_of_day.fromisoformat(payload["at"]),
                exact=payload["exact"],
                night_ok=payload["night_ok"],
                private=payload["private"],
                run_id=payload.get("run_id"),
                until_done=bool(payload.get("until_done", True)),
                fact=None if payload.get("fact") is None else (str(payload["fact"][0]), int(payload["fact"][1])),
                again_every=str(payload.get("again_every", "hour")),
                again_times=payload.get("again_times", MAX_REPEATS),
                first_at=first_at,
                item=None if payload.get("beside") else payload.get("item"),
                now_of=payload.get("item") if payload.get("now") else None,
                since=float(pending["created_at"]),
                days_before=int(payload.get("days_before", 0)),
                replaces=payload.get("replaces") or (),
                asked_at=asked_at,
                must_come=True,
            )
        except ReminderRefused as exc:  # told, never silent (the final review's I5)
            self.events.log("reminder_refused_at_press", {"reason": str(exc)})
            over = "reminder_not_set_done" if isinstance(exc, ItemDone) else "reminder_not_set_dropped"
            why = self.locale.text(over if isinstance(exc, ItemOver) else "reminder_not_set")
            self.outbox.enqueue_text(f"reminder_not_set:{action_id}", int(pending["chat_id"]), why)
            return True
        if payload.get("item") is not None and not payload.get("beside"):
            matters.by_person(self.conn, int(payload["item"]), self.clock())
        message_id = self.outbox.message_id(str(button["outbound_key"]))
        text = self.locale.text("reminder_set").format(
            when=self.when(created.first), who=self.who(person, payload["recipients"])
        )
        if message_id is not None:
            markup = self.outbox.retired_markup(str(button["outbound_key"]), str(button["id"]))
            self.outbox.enqueue_edit(
                f"edit:{button['outbound_key']}", int(pending["chat_id"]), message_id, text, reply_markup=markup
            )
        else:
            self.outbox.enqueue_text(f"reminder_set:{created.id}", int(pending["chat_id"]), text)
        return True

    def _at_press(self, payload: dict[str, Any], asked: float) -> tuple[datetime | None, float, bool]:
        """What waited for the button, by now: its first moment ahead of the rule's, if any, when that was worked
        out, and whether no day is left before its item's end. A repeat whose moment the question named has passed
        meanwhile comes soon for that day, as one set now would (#209, #460). A time that passed less than an hour ago
        comes at the press (#786), or, in quiet hours nobody allowed, when they end:
        set for then, so never late."""
        first_at = None if not payload.get("first_at") else datetime.fromisoformat(payload["first_at"])
        rule, lead, item = Rule.from_json(payload["rule"]), int(payload.get("days_before", 0)), payload.get("item")
        named = datetime.fromisoformat(str(payload["first"]))
        goes = None
        if self.begun(named, PRESS_LATE_SECONDS):
            night = in_quiet_hours(self._now(), self.quiet, self.zone) and not payload["night_ok"]
            goes = quiet_end(self._now(), self.quiet, self.zone) if night else self.right_now()
        if rule.kind == "once":  # it stands for the day it was asked for
            return (first_at, asked, False) if goes is None else (goes, named.timestamp(), False)
        start, at, now = date.fromisoformat(payload["start"]), time_of_day.fromisoformat(payload["at"]), self._now()
        end = item_end(self.conn, item)
        following = next_occurrence(rule, start, at, self.zone, now, lead)
        if named <= now:
            asked = now.timestamp()
            own = None if item is None else self._own_time(int(item))
            if lead == 0 and own == at and payload.get("until_done", True):  # to do at that time, and late: still today
                own = None
            first_at = self.soon_in_lead(rule, start, lead, at, item=item, own=own, end=end)
            near = following is not None and (following.date() - now.date()).days <= 1
            if goes is not None and first_at is not None:  # that day is neither done nor past its end
                first_at = goes
            elif lead == 0 and (near or in_quiet_hours(now, self.quiet, self.zone)):
                first_at = None  # tomorrow's is near enough, and nothing new at night (as `_today` has it)
            elif lead == 0 and first_at is not None and first_time.soon(now, self.quiet, self.zone)[1]:
                first_at = first_time.at_once(now, self.quiet, self.zone)  # the last minute before the night
        over = following is None or (end is not None and past_end(following, lead, end, self.zone))
        return first_at, asked, over and first_at is None

    # ---- firing ---------------------------------------------------------------------------------------------------
    def fire_due(self) -> int:
        """Send what is due; how many firings were sent."""
        now = self._now()
        sent = 0
        rows = self.conn.execute(
            "SELECT * FROM reminder WHERE state = 'active' AND next_due IS NOT NULL AND next_due <= ? "
            "ORDER BY next_due, json_array_length(recipients) DESC, id",  # one for both covers one person's
            (now.timestamp(),),
        ).fetchall()
        for row in rows:
            if self.before_firing(int(row["item_id"]), float(row["next_due"])):
                sent += self._fire(row, now)
        return sent

    def _fire(self, row: sqlite3.Row, now: datetime) -> int:
        rule = Rule.from_json(row["rule"])
        start, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
        after = self._local(float(row["fired_until"]))  # what fired at that moment is not due again (the review's M1)
        lead = int(row["days_before"])
        due = [moment for moment in occurrences(rule, start, at, self.zone, after, now, lead) if moment <= now]
        following = next_occurrence(rule, start, at, self.zone, now, lead)
        end = item_end(self.conn, row["item_id"])  # the owner, 2026-12-21: "about three days", not for life
        if end is not None:
            due = [moment for moment in due if not past_end(moment, lead, end, self.zone)]
            if following is not None and past_end(following, lead, end, self.zone):
                following = None
        if row["first_at"] is not None:  # a repeat's first moment today, before its rule's own (2026-12-11)
            first_at = self._local(float(row["first_at"]))
            if after < first_at <= now:
                due = sorted([*due, first_at])
            elif first_at > now and (following is None or first_at < following):
                following = first_at
        if not due:
            with transaction(self.conn):  # the reminder and its item together (#259)
                self._advance(int(row["id"]), now, following)
            return 0
        latest = due[-1]
        # the times before the stored next one were never promised: a rule may have come to name days it skipped when
        # that was stored (#616). A next time after the latest is only the quiet hours' wait
        promised = float(row["next_due"])
        missed = sum(1 for moment in due[:-1] if promised > latest.timestamp() or moment.timestamp() >= promised)
        # a soon firing stands for the day that was current when it was set, even when the night pushed it past that
        # day (#265's final review M1); until it comes, fired_until is the moment it was set
        soon = row["first_at"] is not None and latest == self._local(float(row["first_at"]))
        firing_day = (after if soon else latest).astimezone(self.zone).date()
        occurrence = occurrence_for(rule, start, lead, firing_day).isoformat()
        item = self.conn.execute("SELECT state FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        whole = (item is not None and item["state"] != "open") or self._done(
            int(row["item_id"]), occurrence
        ) is not None
        if whole or self._over_for(row["id"], row["item_id"], occurrence):
            with transaction(self.conn):  # done early or dropped: nothing of it is left to say (matters PR 2/4)
                # its time came all the same: the older occurrences come no more (§5.9.3; the final review's I2); of
                # one hour marked early its own alone, for the day's open ones wait for their "done" (#964)
                self._end_repeats(int(row["id"]), 0, *((int(row["item_id"]), occurrence) if whole else ()))
                self._advance(int(row["id"]), now, following)
            self.events.log("reminder_skipped_done", {"reminder": int(row["id"]), "occurrence": occurrence})
            return 0
        if self._told_with(row, occurrence, latest.timestamp(), soon):
            with transaction(self.conn):  # one that came soon beside another of that day: one message, not two
                self._advance(int(row["id"]), now, following)
                self._end_repeats(int(row["id"]), 0)  # its own earlier ones, as if it had come
            self.events.log("reminder_skipped_same", {"reminder": int(row["id"]), "occurrence": occurrence})
            return 0
        late = (now - latest).total_seconds()
        if late <= CATCH_UP_SECONDS and not row["exact"] and in_quiet_hours(now, self.quiet, self.zone):
            # flexible, and quiet now: it waits until the quiet hours end
            self.conn.execute(
                "UPDATE reminder SET next_due = ? WHERE id = ?",
                (quiet_end(now, self.quiet, self.zone).timestamp(), row["id"]),
            )
            return 0
        state = "sent" if late <= CATCH_UP_SECONDS else "missed"
        with transaction(self.conn):
            firing = self.conn.execute(
                "INSERT OR IGNORE INTO reminder_firing(reminder_id, version, occurrence, due_at, missed, state, "
                "created_at, item_occurrence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["version"],
                    latest.isoformat(),
                    latest.timestamp(),
                    missed,
                    state,
                    now.timestamp(),
                    occurrence,
                ),
            )
            fired = firing.rowcount == 1
            if fired and state == "sent":
                fired_id = int(firing.lastrowid or 0)
                self._end_repeats(int(row["id"]), fired_id, int(row["item_id"]), occurrence)
                asks = self.conn.execute(
                    f"SELECT {matters.ASKS} FROM reminder r JOIN item i ON i.id = r.item_id WHERE r.id = ?",
                    (row["id"],),
                ).fetchone()[0]
                for person in json.loads(row["recipients"]):
                    if person in self.members:
                        self._deliver(row, fired_id, 0, person, late, missed, asks)
                if row["until_done"]:
                    self.conn.execute(
                        "UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?",
                        (self._again_at(row["again_every"], latest.timestamp(), now), fired_id),
                    )
            self._advance(int(row["id"]), now, following)
        if fired and state == "missed":
            self.events.log("reminder_missed", {"reminder": int(row["id"]), "late_hours": int(late // 3600)})
        return int(fired and state == "sent")

    # ---- until done (stage 4b, part 1) ------------------------------------------------------------------------------
    def repeat_due(self) -> int:
        """Occurrences nobody marked done come again, hourly or daily at their own time, as many times as the reminder
        says or until done (#200), never in quiet hours; how many came again."""
        now = self._now()
        rows = self.conn.execute(
            "SELECT f.id AS firing, f.repeats, f.version AS fired, f.due_at AS fired_due, r.* FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id "
            f"WHERE f.next_repeat_at IS NOT NULL AND f.next_repeat_at <= ? AND {FIRING_OPEN}",
            (now.timestamp(),),
        ).fetchall()
        repeated = 0
        heard = {int(row["firing"]): self._heard_later(row) for row in rows}  # before any of them comes its last time
        for row in rows:
            firing = int(row["firing"])
            stale = row["state"] == "cancelled" or row["fired"] != row["version"]
            if stale or (row["next_due"] is not None and float(row["next_due"]) <= now.timestamp()):
                # cancelled or moved since, or its next occurrence is due: this one is over
                self.conn.execute("UPDATE reminder_firing SET next_repeat_at = NULL WHERE id = ?", (firing,))
                continue
            if in_quiet_hours(now, self.quiet, self.zone):
                self.conn.execute(
                    "UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?",
                    (quiet_end(now, self.quiet, self.zone).timestamp(), firing),
                )
                continue
            people = [person for person in json.loads(row["recipients"]) if person not in heard[firing]]
            with transaction(self.conn):
                for person in heard[firing] & self.members.keys():  # what was sent only after the later one came
                    self._mark_message(firing, int(row["repeats"]), person, None)
            if not people:  # each hears of it from a later one: this one waits, and counts no time
                following = self._again_at(row["again_every"], float(row["fired_due"]), now)
                self.conn.execute("UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?", (following, firing))
                continue
            n = int(row["repeats"]) + 1
            times = row["again_times"]
            # never again (until_done 0): a repeat the person put off with ⏰ comes once, and that is all
            more = bool(row["until_done"]) and (times is None or n < int(times))
            with transaction(self.conn):
                for person in people:
                    if person in self.members:
                        before = _message_key(firing, n - 1, person)
                        for key in (before, f"{before}:again"):  # not gone yet (#999): this one comes in its place
                            self.outbox.withdraw(key)
                        self._mark_message(firing, n - 1, person, None)
                        self._deliver(row, firing, n, person, 0, 0, True, later=more, people=people)
                after = self._again_at(row["again_every"], float(row["fired_due"]), now) if more else None
                self.conn.execute(
                    "UPDATE reminder_firing SET repeats = ?, next_repeat_at = ? WHERE id = ?", (n, after, firing)
                )
            repeated += 1
        return repeated

    def _heard_later(self, row: sqlite3.Row) -> set[str]:
        """Whom a later reminder of the same occurrence still reminds again (#825): they hear of it once, from that one,
        and from this one again when that has come its last time. One that came and was moved to a later time of
        the same day is waited for: nobody is told in between."""
        firing = int(row["firing"])
        after = {person for later in self._still_told(firing) if int(later["id"]) > firing
                 for person in json.loads(later["recipients"])}  # fmt: skip
        for moved in self.conn.execute(
            "SELECT DISTINCT r.*, mine.item_occurrence AS occurrence FROM reminder_firing mine "
            "JOIN reminder own ON own.id = mine.reminder_id "
            "JOIN reminder r ON r.item_id = own.item_id AND r.id <> own.id "
            "JOIN reminder_firing f ON f.reminder_id = r.id AND f.id > mine.id AND f.version <> r.version "
            "AND f.item_occurrence = mine.item_occurrence "
            "WHERE mine.id = ? AND r.state = 'active' AND r.next_due IS NOT NULL",
            (firing,),
        ).fetchall():
            day = occurrence_for(
                Rule.from_json(moved["rule"]),
                date.fromisoformat(moved["start_date"]),
                int(moved["days_before"]),
                self._local(float(moved["next_due"])).date(),
            )
            if day.isoformat() == moved["occurrence"]:
                after |= set(json.loads(moved["recipients"]))
        return after & set(json.loads(row["recipients"]))

    def _still_told(self, firing: int) -> list[sqlite3.Row]:
        """The messages of the firing's occurrence that come again, of any reminder of the thing."""
        return self.conn.execute(
            "SELECT f.id, r.recipients FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "JOIN reminder_firing mine ON mine.id = ? JOIN reminder own ON own.id = mine.reminder_id "
            "WHERE r.item_id = own.item_id AND f.item_occurrence = mine.item_occurrence "
            f"AND f.next_repeat_at IS NOT NULL AND r.state != 'cancelled' AND f.version = r.version AND {FIRING_OPEN}",
            (firing,),
        ).fetchall()

    def goes_on(self, reminder: int) -> tuple[datetime, list[str]] | None:
        """When a reminder that came is to come again next, and to whom: not to those another one tells of it (#825),
        nor to those another of the thing comes to first."""
        row = self.conn.execute(
            "SELECT f.id AS firing, f.next_repeat_at, r.recipients, r.item_id FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id WHERE r.id = ? AND f.next_repeat_at IS NOT NULL "
            f"AND f.version = r.version AND {FIRING_OPEN} ORDER BY f.id DESC LIMIT 1",
            (reminder,),
        ).fetchone()
        if row is None:
            return None
        moment = self._local(float(row["next_repeat_at"]))
        if in_quiet_hours(moment, self.quiet, self.zone):
            moment = quiet_end(moment, self.quiet, self.zone)
        others = self._heard_later(row)
        for first in self.conn.execute(
            "SELECT recipients FROM reminder WHERE item_id = ? AND id <> ? AND state = 'active' AND next_due <= ?",
            (row["item_id"], reminder, moment.timestamp()),
        ).fetchall():
            others |= set(json.loads(first["recipients"]))
        people = [person for person in json.loads(row["recipients"]) if person not in others]
        return (moment, people) if people else None

    def marked(self, button: sqlite3.Row, person: str | None) -> bool:
        """✅ or ⏰ under a reminder, pressed by one of its recipients in their own chat."""
        action = str(button["action"])
        kind = DONE if action.startswith(DONE) else LATER
        firing = int(action[len(kind) :])
        row = self.conn.execute(
            f"SELECT f.id, f.repeats, r.recipients, {FIRING_OPEN} AS waits FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id WHERE f.id = ?",
            (firing,),
        ).fetchone()
        if row is None or person is None or person not in json.loads(row["recipients"]) or not row["waits"]:
            return False
        now = self.clock()
        with transaction(self.conn):
            spent = self.conn.execute(
                "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                (str(now), button["outbound_key"]),
            ).rowcount
            if not spent:
                return False
            if kind == DONE:
                self._close(firing, int(row["repeats"]), json.loads(row["recipients"]), person, now)
            else:
                told = [int(one["id"]) for one in self._still_told(firing) if person in json.loads(one["recipients"])]
                later = max(told, default=firing)  # the one they hear of it from (#825)
                self.conn.execute(
                    "UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?", (now + REPEAT_SECONDS, later)
                )
                self._mark_message(firing, int(row["repeats"]), person, ("later", person))
        self.events.log("reminder_marked", {"firing": firing, "kind": kind.rstrip(":")})
        return True

    # ---- in the model's words (2026-12-18) ---------------------------------------------------------------------------
    def _deliver(
        self,
        row: sqlite3.Row,
        firing: int,
        n: int,
        person: str,
        late: float,
        missed: int,
        buttons: bool,
        *,
        later: bool = True,
        people: Sequence[str] | None = None,
    ) -> None:
        """One recipient's message of a firing: the template now, or, with words on, a row a turn writes it for.
        `people`: who gets it this time, when not everybody it is for."""
        thing = self._thing(row, firing)
        template = self._text(row, person, late, missed, thing)
        if not self.words:
            self._send(firing, n, person, template, buttons, later=later)
            return
        recipients = [str(other) for other in (people if people is not None else json.loads(row["recipients"]))]
        facts = {
            "to": self._name(person),
            "text": self._told(row, person),
            "set_by": None if row["created_by"] == person else self._name(str(row["created_by"])),
            "also_to": [self._name(other) for other in recipients if other != person and other in self.members],
            "repeats": Rule.from_json(row["rule"]).kind,
            "repeat": n,
            "late_minutes": int(late // 60) if late >= LATE_MARK_SECONDS else 0,
            "missed": missed,
            "thing": thing,
            "due": self._local(self._due_of(firing)).date().isoformat(),
        }
        self.conn.execute(
            "INSERT OR IGNORE INTO reminder_words(firing_id, repeat_n, person_id, buttons, later, fallback, facts, "
            "due_at, created_at, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued')",
            (firing, n, person, int(bool(buttons)), int(later), template, json.dumps(facts, ensure_ascii=False),
             self.clock(), self.clock()),
        )  # fmt: skip
        self.words_wake()

    def _words_row(self, words: int) -> sqlite3.Row:
        row: sqlite3.Row | None = self.conn.execute(
            f"SELECT w.*, f.version AS fired, f.repeats, r.version, r.state AS reminder_state, {FIRING_OPEN} AS waits, "
            # a firing made after the message supersedes it; an older occurrence asked for again does not (N1)
            "EXISTS (SELECT 1 FROM reminder_firing g WHERE g.reminder_id = f.reminder_id AND g.id > f.id "
            "AND g.created_at >= w.created_at) AS newer "
            "FROM reminder_words w JOIN reminder_firing f ON f.id = w.firing_id "
            "JOIN reminder r ON r.id = f.reminder_id WHERE w.id = ?",
            (words,),
        ).fetchone()
        if row is None:
            raise ReminderRefused("no such reminder message")
        return row

    def words_current(self, words: int) -> bool:
        """Whether a message still has a sense: its firing not done, cancelled, moved or followed by a newer one (a
        later occurrence or repeat), and its person still a member."""
        row = self._words_row(words)
        return self._current(row)

    def _current(self, row: sqlite3.Row) -> bool:
        return bool(
            row["waits"]
            and row["reminder_state"] != "cancelled"
            and row["fired"] == row["version"]
            and not row["newer"]
            and int(row["repeat_n"]) == int(row["repeats"])
            and str(row["person_id"]) in self.members
        )

    def _words_end(self, words: int, text: str | None, state: str) -> bool:
        """The words or the template, sent once; a message without a sense any more: nothing (dropped)."""
        row = self._words_row(words)
        if row["state"] not in ("queued", "running"):
            return False
        current = self._current(row)
        with transaction(self.conn):
            ended = self.conn.execute(
                "UPDATE reminder_words SET state = ?, ended_at = ? WHERE id = ? AND state IN ('queued', 'running')",
                (state if current else "dropped", self.clock(), words),
            ).rowcount
            if ended and current:
                person = str(row["person_id"])
                self._send(int(row["firing_id"]), int(row["repeat_n"]), person, text or str(row["fallback"]),
                           bool(row["buttons"]), later=bool(row["later"]))  # fmt: skip
        self.events.log("reminder_words", {"state": state if current else "dropped"})
        return bool(ended and current)

    def say(self, words: int, text: str) -> None:
        """A turn's words for one recipient's message: sent at once with the buttons, the only time."""
        row = self._words_row(words)
        if row["state"] not in ("queued", "running"):
            raise ReminderRefused("this reminder message went already")
        if not self._words_end(words, text, "said"):
            raise ReminderRefused("the reminder is done or cancelled: nothing to say")

    def fall_back(self, words: int) -> bool:
        """The template instead of the words: no turn, a turn that failed, or none in time."""
        return self._words_end(words, None, "fallback")

    def fall_back_due(self) -> int:
        """The template for each message whose words did not come in time; how many went."""
        rows = self.conn.execute(
            "SELECT id FROM reminder_words WHERE state IN ('queued', 'running') AND due_at <= ?",
            (self.clock() - WORDS_SECONDS,),
        ).fetchall()
        went = 0
        for row in rows:  # one that fails holds no other (review of #439)
            try:
                went += self.fall_back(int(row[0]))
            except Exception as exc:
                self.events.log("reminder_words_failed", {"error": type(exc).__name__})
        return went

    def words_text(self, words: int) -> str | None:
        """A words turn's message: what to say, as facts; None when the row is not one."""
        row = self.conn.execute("SELECT facts FROM reminder_words WHERE id = ?", (words,)).fetchone()
        if row is None:
            return None
        facts = json.loads(row[0])
        lines = [f"Write the reminder message to {facts['to']}.", f"Reminder: {facts['text'] or NO_WORDS}"]
        now = self.zone_now()  # as the turn reads it: midnight may have passed since the firing
        if facts.get("thing"):
            lines.append(f"When it is: {_said_when(facts['thing'], now)}")
        elif facts.get("due"):  # the day its own words count from, also when it comes again or late
            lines.append(f"First due: {_said_when({'day': facts['due'], 'last': None, 'time': None}, now)}")
        if facts["set_by"]:
            lines.append(f"Set by: {facts['set_by']}")
        else:
            lines.append(f"Set by: {facts['to']} themself")
        if facts["also_to"]:
            lines.append("Also sent to: " + ", ".join(facts["also_to"]))
        lines.append(f"Repeats: {facts['repeats']}")
        if facts["repeat"]:
            lines.append(f"Not marked done yet: this is reminder number {facts['repeat'] + 1} of this time")
        if facts["late_minutes"]:
            lines.append(f"Late by {facts['late_minutes']} minutes (Klepa was off)")
        if facts["missed"]:
            lines.append(f"Missed while Klepa was off: {facts['missed']}")
        lines.append(f"Now: {_day_words(now.date(), now)}, {now:%H:%M}")
        return "\n".join(lines)

    def _send(self, firing: int, n: int, person: str, text: str, buttons: bool, *, later: bool = True) -> None:
        """One recipient's message of an occurrence, the nth repeat, with its buttons in the same transaction."""
        key = _message_key(firing, n, person)
        markup = None
        actions: list[tuple[str, str]] = []
        if buttons:
            actions = [(secrets.token_hex(16), f"{DONE}{firing}")]
            if later:
                actions.append((secrets.token_hex(16), f"{LATER}{firing}"))
            labels = [self.locale.text("reminder_done_button"), self.locale.text("reminder_later_button")]
            markup = {
                "inline_keyboard": [
                    [{"text": labels[i], "callback_data": callback_data(data)} for i, (data, _) in enumerate(actions)]
                ]
            }
        if not self.outbox.enqueue_text(key, self.members[person].telegram_id, text, reply_markup=markup):
            return
        for data, action in actions:
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (data, action, self.members[person].telegram_id, key, self.clock() + BUTTON_TTL_SECONDS),
            )

    def _mark_message(self, firing: int, n: int, person: str, pressed: tuple[str, str] | None) -> None:
        """The recipient's latest message of the occurrence keeps its buttons in sight, disabled: ✅ marked with who
        did it, ⏰ marked when pressed, none when a repeat took its place. Done while the nth is still being worded or
        sent, it never goes: the one before it is marked (#440)."""
        key = _message_key(firing, n, person)
        while (
            n > 0 and self.outbox.message_id(key) is None
        ):  # nor had they each of them, reminded by a later one (#825)
            n -= 1
            key = _message_key(firing, n, person)
        if self.outbox.message_id(key) is None:
            return
        if (
            pressed is None
            and not self.conn.execute(
                "SELECT 1 FROM button_action WHERE outbound_key = ? AND used_at IS NULL", (key,)
            ).fetchone()
        ):
            return  # pressed already: its mark stays
        self.conn.execute(
            "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL", (str(self.clock()), key)
        )
        if pressed is None:
            self.outbox.retire_buttons(key, self.members[person].telegram_id)
            return
        kind, who = pressed
        self.outbox.retire_buttons(
            key,
            self.members[person].telegram_id,
            self.outbox.button_of(key, DONE if kind == "done" else LATER),
            self._name(who) if kind == "done" and who != person else None,
            anew=kind == "done",
        )

    def _end_repeats(self, reminder: int, newer: int, item: int | None = None, occurrence: str | None = None) -> None:
        """A new occurrence came: the earlier ones of the reminder come no more, their buttons disabled; so do the
        item's other reminders' times for this same occurrence (§5.9 call 5: the later reminder takes over), but only of
        those for nobody else: whom the new one does not reach is still reminded by the earlier one (#825). One until
        done is over with no other: it waits (`_heard_later`), and goes on when the other came its last time or was
        taken off. One told once takes nothing over (#866: "once more at 18:30"): a repeat due with it gives way to it
        this once, uncounted (#871).
        One that came before the thing repeated has no next time of its own to end it: the thing's next day does.
        The reminder's own last one is over too when it would not have come again (told once, or its repeats have run
        out): its "In an hour", pressed now, would send yesterday's day beside today's (#1243).
        With no new one (`newer` 0) the occurrence is done, for everybody."""
        reached, buttons = None, False
        new = self.conn.execute(
            "SELECT recipients, until_done, rule FROM reminder WHERE id = ?", (reminder,)
        ).fetchone()
        repeats = not _once(new["rule"])
        if newer:
            reached = set(json.loads(new["recipients"]))
            buttons = bool(new["until_done"])
        for row in self.conn.execute(
            "SELECT f.id, f.repeats, f.reminder_id, f.item_occurrence, f.due_at, f.next_repeat_at, r.recipients, "
            "r.again_times, r.again_every "
            "FROM reminder_firing f "
            "JOIN reminder r ON r.id = f.reminder_id "
            f"WHERE f.id <> ? AND {FIRING_OPEN} AND ((f.next_repeat_at IS NOT NULL "
            "AND (f.reminder_id = ? OR (r.item_id = ? AND (f.item_occurrence = ? "
            "OR (? AND f.item_occurrence < ? AND json_extract(r.rule, '$.kind') = 'once'))))) "
            "OR (f.id = (SELECT MAX(id) FROM reminder_firing WHERE reminder_id = ? AND id <> ? AND state = 'sent') "
            "AND EXISTS (SELECT 1 FROM button_action b WHERE b.action IN (? || f.id, ? || f.id) "
            "AND b.used_at IS NULL)))",
            (newer, reminder, item, occurrence, repeats, occurrence, reminder, newer, DONE, LATER),
        ).fetchall():
            people = json.loads(row["recipients"])
            covered = reached is not None and reached.issuperset(people) and row["again_times"] is not None
            past = item is not None and row["item_occurrence"] != occurrence
            if reached is not None and not buttons and not past and int(row["reminder_id"]) != reminder:
                now = self._now()
                if reached.issuperset(people) and row["next_repeat_at"] <= now.timestamp() + GIVES_WAY_SECONDS:
                    after = self._again_at(row["again_every"], float(row["due_at"]), now)
                    self.conn.execute("UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?", (after, row["id"]))
                continue
            over = reached is None or int(row["reminder_id"]) == reminder or covered or past
            if over:
                self.conn.execute("UPDATE reminder_firing SET next_repeat_at = NULL WHERE id = ?", (row["id"],))
            for person in people:
                if person in self.members and (over or (buttons and reached is not None and person in reached)):
                    self._mark_message(int(row["id"]), int(row["repeats"]), person, None)

    def rearm(self, item: int) -> list[tuple[int, datetime]]:
        """A repeating item's reminders that ended at its end come again when its end moved later (#586): each one
        that did, with its next moment."""
        end = item_end(self.conn, item)
        if end is None:
            return []
        now = self._now()
        back: list[tuple[int, datetime]] = []
        for row in self.conn.execute("SELECT * FROM reminder WHERE item_id = ? AND state = 'done'", (item,)).fetchall():
            rule = Rule.from_json(row["rule"])
            if rule.kind == "once":
                continue
            start, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
            lead = int(row["days_before"])
            following = next_occurrence(rule, start, at, self.zone, now, lead)
            if following is None or past_end(following, lead, end, self.zone):
                continue
            self.conn.execute(
                "UPDATE reminder SET state = 'active', next_due = ?, fired_until = MAX(fired_until, ?) WHERE id = ?",
                (following.timestamp(), now.timestamp(), row["id"]),
            )
            self.events.log("reminder_rearmed", {"reminder": int(row["id"])})
            back.append((int(row["id"]), following))
        return back

    def _advance(self, reminder: int, now: datetime, following: datetime | None) -> None:
        stamp = None if following is None else following.timestamp()
        self.conn.execute(
            "UPDATE reminder SET fired_until = ?, next_due = ?, state = CASE WHEN ? IS NULL THEN 'done' ELSE state END "
            "WHERE id = ?",
            (now.timestamp(), stamp, stamp, reminder),
        )
        if following is None:
            matters.came_last(self.conn, reminder, now)

    def retry_unknown(self) -> int:
        """A reminder whose send may or may not have left (UNKNOWN) is sent once more, saying it may be a repeat."""
        rows = [
            row
            for row in self.conn.execute(
                # in normal work only: Telegram's answer never came (Ambiguous); a send a crash cut is never sent
                # again by itself (spec 6.3; the final review's I2)
                "SELECT o.idempotency_key, o.chat_id, o.payload FROM outbound o WHERE o.state = 'UNKNOWN' "
                "AND o.last_error = 'Ambiguous' AND o.idempotency_key LIKE 'reminder:%' "
                "AND o.idempotency_key NOT LIKE '%:again' "
                "AND NOT EXISTS (SELECT 1 FROM outbound r WHERE r.idempotency_key = o.idempotency_key || ':again')"
            ).fetchall()
            if self._still_wanted(str(row["idempotency_key"]))
        ]
        for row in rows:
            text = json.loads(row["payload"])["text"] + "\n" + self.locale.text("reminder_duplicate")
            self.outbox.enqueue_text(f"{row['idempotency_key']}:again", int(row["chat_id"]), text)
        return len(rows)

    def before_retry(self, key: str, since: float) -> float | str | None:
        """Whether a reminder that could not be sent `since` then goes now (#999, `Outbox.before_retry`): never when
        nobody waits for it any more (`_wanted`); nor after a day, as an occurrence that late (the owner's list of
        undelivered messages names it). At night it waits for the morning, unless the person allowed the night, or its
        time was exact and is not an hour ago."""
        if not key.startswith("reminder:"):
            return None
        row = self._wanted(key)
        if row is None:
            return "withdrawn"
        late, now = self.clock() - since, self._now()
        if late > CATCH_UP_SECONDS:
            self.events.log("reminder_undelivered", None)
            return "late"
        if not in_quiet_hours(now, self.quiet, self.zone) or row["night_ok"]:
            return None
        return (
            None if row["exact"] and late <= NIGHT_LATE_SECONDS else quiet_end(now, self.quiet, self.zone).timestamp()
        )

    def _wanted(self, key: str) -> sqlite3.Row | None:
        """The firing and the reminder of a message that is still to come: nobody marked it done, moved or cancelled
        the reminder, and neither the message's next repeat nor the next occurrence came or is due this moment."""
        parts = key.split(":")
        n = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT f.due_at, r.exact, r.night_ok FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE f.id = ? AND f.repeats <= ? AND (f.next_repeat_at IS NULL OR f.next_repeat_at > ?) "
            f"AND f.version = r.version AND r.state IN ('active', 'done') "
            f"AND {FIRING_OPEN} AND NOT EXISTS (SELECT 1 FROM reminder_firing n "
            "WHERE n.reminder_id = f.reminder_id AND n.id > f.id AND n.state = 'sent')",
            (int(parts[1]) if parts[1].isdigit() else -1, n, self.clock()),
        ).fetchone()
        return row

    def _still_wanted(self, key: str) -> bool:
        """Its occurrence still makes sense too (the final review's I1)."""
        row = self._wanted(key)
        return row is not None and self.clock() - float(row["due_at"]) <= CATCH_UP_SECONDS

    def step(self) -> None:
        """One pass: what is due, what comes again, what went unknown, what waits to be said, and the template for a
        message whose words did not come in time, whatever the voice's loop does (review of #439)."""
        self.fire_due()
        self.repeat_due()
        self.retry_unknown()
        self.say_unsaid()
        if self.words:
            self.fall_back_due()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.step()
            self.wake.clear()
            stopped = asyncio.ensure_future(stop.wait())
            woken = asyncio.ensure_future(self.wake.wait())
            await asyncio.wait({stopped, woken}, timeout=TICK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            for task in (stopped, woken):
                task.cancel()

    # ---- helpers --------------------------------------------------------------------------------------------------
    def _told(self, row: sqlite3.Row, person: str) -> str:
        """Its words for this person, without what was forgotten or is kept from them since (#1153)."""
        return Unsaid(self.conn, person, self.clock()).reminder(row)

    def named_to(self, person: str, item: sqlite3.Row, called: str) -> str:
        """The same of a plan's words, for a line about it."""
        told = Unsaid(self.conn, person, self.clock()).item({**dict(item), "text": called})
        return told or self.locale.text("plan_no_words")

    def says_more(self, person: str, line: str, at: float) -> bool:
        """Whether a line written of a document at that time says what this person is not told any more (#1153)."""
        return Unsaid(self.conn, person, self.clock()).left(line, at, paper=True) != line

    def _thing(self, row: sqlite3.Row, firing: int) -> dict[str, str | None] | None:
        """When the thing of a firing is, which is often not when its reminder comes (#725): its day, the last day of a
        span, and its own time. None when that is not known; a day that cannot be read holds no reminder back."""
        try:
            thing = self._day_of(row, firing)
            if thing is not None:
                _said_when(thing, self.zone_now())  # it reads
            return thing
        except Exception as exc:
            self.events.log("reminder_day_unread", {"error": type(exc).__name__})
            return None

    def _due_of(self, firing: int) -> float:
        return float(self.conn.execute("SELECT due_at FROM reminder_firing WHERE id = ?", (firing,)).fetchone()[0])

    @staticmethod
    def thing_now(item: sqlite3.Row) -> dict[str, Any]:
        return {name: item[name] for name in ("on_date", "end_date", "at_time", "rule")}

    def thing_before(self, reminder: int) -> dict[str, Any] | None:
        """#793: the thing as it was for a reminder that stands while its replacement waits for a press: what it says
        of the thing's day is no more than it said before. None once the reminder moved."""
        found = self.conn.execute(
            "SELECT o.value FROM pending_reminder p, json_each(p.payload, '$.was') o JOIN reminder r ON r.id = o.key "
            "WHERE r.id = ? AND json_extract(o.value, '$.start') = r.start_date "
            "AND json_extract(o.value, '$.at') = r.at_time ORDER BY p.created_at LIMIT 1",
            (reminder,),
        ).fetchone()
        return None if found is None else dict(json.loads(found[0]))

    def _day_of(self, row: sqlite3.Row, firing: int) -> dict[str, str | None] | None:
        """A one-off is on its item's day as it stands now: a document may have moved it, and the reminder's own day and
        lead stay where they were. A repeat is on the occurrence's; a bill on the due day a document gave that one."""
        found = self.conn.execute(
            "SELECT i.on_date, i.end_date, i.at_time, i.rule, i.source, f.item_occurrence, p.due_on, t.field_value "
            "FROM reminder_firing f JOIN item i ON i.id = ? "
            "LEFT JOIN due_period p ON p.item_id = i.id AND p.cycle = f.item_occurrence AND p.state != 'dropped' "
            "LEFT JOIN fact t ON t.key = i.fact_key AND t.version = i.fact_version WHERE f.id = ?",
            (row["item_id"], firing),
        ).fetchone()
        if found is None:
            return None
        found = dict(found) | (self.thing_before(int(row["id"])) or {})
        if found["on_date"] is None:
            return None
        own_day = not row["days_before"] and found["at_time"] in (None, row["at_time"])
        if found["source"] == "import" and own_day:
            return None  # an old Klepa's reminder, not given a day since: its item's is only the day it comes
        rule = Rule("once") if found["rule"] is None else Rule.from_json(found["rule"])
        day, last = date.fromisoformat(found["on_date"]), None
        if rule.kind != "once":
            anchor, day = day, date.fromisoformat(found["item_occurrence"])
            due = day if found["due_on"] is None else date.fromisoformat(found["due_on"])
            # a document may move a bill far ahead; one far before its row is an extra bill in a later month's free row
            if (day - due).days <= half_gap(rule, anchor, day, self.zone):
                day = due
        elif found["source"] == "workflow" and own_day and found["field_value"] != found["on_date"]:
            return None  # its deadline was past, and its item is on the day it comes
        elif found["end_date"] is not None and date.fromisoformat(found["end_date"]) > day:
            last = str(found["end_date"])
        clock = None if found["at_time"] is None else f"{time_of_day.fromisoformat(found['at_time']):%H:%M}"
        return {"day": day.isoformat(), "last": last, "time": clock}

    def _when_line(self, row: sqlite3.Row, thing: dict[str, str | None]) -> str | None:
        """Core's own line of when the thing is, by its date, which stays true whenever it is read; none when that is
        plain: it is today and has no time, or the reminder comes at that time."""
        now, day, clock = self.zone_now(), str(thing["day"]), thing["time"]
        plain = clock is None or (clock == row["at_time"] and f"{now:%H:%M}" >= clock)
        if day == now.date().isoformat() and thing["last"] is None and plain:
            return None
        ends = [date.fromisoformat(end) for end in (day, thing["last"]) if end is not None]
        dates = [f"{end:%d.%m}" if end.year == now.year else f"{end:%d.%m.%Y}" for end in ends]
        dates[0] += "" if clock is None else f" {clock}"
        return self.locale.text("reminder_when").format(when=" - ".join(dates))

    def _text(
        self, row: sqlite3.Row, person: str, late: float, missed: int, thing: dict[str, str | None] | None
    ) -> str:
        told = self._told(row, person)
        lines = [self.locale.text("reminder_fire").format(text=told) if told else self.locale.text("reminder_no_words")]
        when = None if thing is None else self._when_line(row, thing)
        if when is not None:
            lines.append(when)
        if row["created_by"] != person:
            lines.append(self.locale.text("reminder_from").format(name=self._name(str(row["created_by"]))))
        if late >= LATE_MARK_SECONDS:
            hours, minutes = divmod(int(late // 60), 60)
            lines.append(self.locale.text("reminder_late").format(late=f"{hours}:{minutes:02d}"))
        if missed:
            lines.append(self.locale.text("reminder_missed").format(count=missed))
        return "\n".join(lines)

    def _visible(self, person: str, states: tuple[str, ...] = ("active",)) -> list[sqlite3.Row]:
        rows: list[sqlite3.Row] = self.conn.execute(
            f"SELECT * FROM reminder WHERE state IN ({','.join('?' * len(states))}) ORDER BY next_due", states
        ).fetchall()
        return [row for row in rows if row["created_by"] == person or person in json.loads(row["recipients"])]

    def _own(self, person: str, reminder: int, states: tuple[str, ...] = ("active", "done")) -> sqlite3.Row:
        """The person's reminder, also one that fired its last time: its send may not have left yet."""
        for row in self._visible(person, states):
            if int(row["id"]) == reminder:
                found: sqlite3.Row = row
                return found
        raise ReminderRefused("no such reminder")

    def _done(self, item: int, occurrence: object) -> sqlite3.Row | None:
        return None if occurrence is None else matters.done_row(self.conn, item, str(occurrence))

    def _over_for(self, reminder: int, item: int, occurrence: str) -> bool:
        """Whether that day is done for this reminder: the whole day, or its own hour of it (#964)."""
        return (
            self._done(int(item), occurrence) is not None
            or hours.last_mark(self.conn, [int(reminder)], occurrence) is not None
        )

    def still_to_send(self, reminder: int) -> bool:
        """It came, and its message is not out yet: a turn still writes the words, or the send waits."""
        words = self.conn.execute(
            "SELECT 1 FROM reminder_words w JOIN reminder_firing f ON f.id = w.firing_id "
            "WHERE f.reminder_id = ? AND w.state IN ('queued', 'running')",
            (reminder,),
        ).fetchone()
        return words is not None or bool(self._unsent(reminder))

    def _withdraw(self, reminder: int, firing: int | None = None) -> None:
        """The reminder's messages, or those of one occurrence."""
        for key in self._unsent(reminder):
            if firing is None or key.split(":")[1] == str(firing):
                self.outbox.withdraw(key)

    def _unsent(self, reminder: int) -> list[str]:
        """Its sends not yet left: one pass over what waits, never a scan per firing (the final review's M4)."""
        firings = {
            str(row[0])
            for row in self.conn.execute("SELECT id FROM reminder_firing WHERE reminder_id = ?", (reminder,))
        }
        waiting = self.conn.execute(
            "SELECT idempotency_key FROM outbound WHERE state IN ('PENDING', 'RETRY_WAIT') "
            "AND idempotency_key LIKE 'reminder:%'"
        ).fetchall()
        return [str(row[0]) for row in waiting if str(row[0]).split(":")[1] in firings]

    def _name(self, person: str) -> str:
        member = self.members.get(person)
        return member.name if member is not None else person

    def zone_now(self) -> datetime:
        """Now, in the family's zone."""
        return self._now()

    def _now(self) -> datetime:
        return self._local(self.clock())

    def _local(self, stamp: float) -> datetime:
        return datetime.fromtimestamp(stamp, UTC).astimezone(self.zone)


def _once(rule: object) -> bool:
    return rule is None or Rule.from_json(str(rule)).kind == "once"


def set_at_once(reminder: sqlite3.Row) -> bool:
    """Whether it was set to go out at once, however its minute was written; a repeat may begin so."""
    soon = first_time.FIRST_AT_ONCE_SECONDS
    return reminder["first_at"] is not None and float(reminder["first_at"]) - float(reminder["created_at"]) <= soon


def for_right_now(reminder: sqlite3.Row) -> bool:
    """A reminder of that moment only (#786, #824)."""
    return set_at_once(reminder) and _once(reminder["rule"])


def again_at(every: str, due_at: float, now: datetime, zone: ZoneInfo) -> float:
    """When an occurrence due at due_at comes again: an hour from now, or at the occurrence's own local time on a later
    day (never later each day, and across a clock change) at least half a day ahead, so a late first send is not
    followed by a repeat minutes later and a repeat put off by an hour does not skip a day."""
    if every == "hour":
        return now.timestamp() + REPEAT_SECONDS
    moment = datetime.fromtimestamp(due_at, UTC).astimezone(zone) + timedelta(days=1)
    while moment - now < timedelta(hours=12):
        moment += timedelta(days=1)
    return moment.astimezone(UTC).timestamp()


def _day_words(day: date, now: datetime) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day.day} {day:%B}" + ("" if day.year == now.year else f" {day.year}")


def _said_when(thing: dict[str, str | None], now: datetime) -> str:
    """When a thing is, for the turn that words its reminder: counted from now, with the date, and a time in the night
    with the evening it follows, so nobody takes the wrong night (#725)."""
    day = date.fromisoformat(str(thing["day"]))
    ahead = (day - now.date()).days
    near = {0: "today", 1: "tomorrow", -1: "yesterday"}
    text = near.get(ahead) or (f"in {ahead} days" if ahead > 0 else f"{-ahead} days ago")
    text += f", {_day_words(day, now)}"
    if thing["last"] is not None:
        text = f"from {text}, to {_day_words(date.fromisoformat(thing['last']), now)}"
    if thing["time"] is None:
        return text
    clock = time_of_day.fromisoformat(thing["time"])
    text += f", {'starting ' if thing['last'] is not None else ''}at {clock:%H:%M}"
    if clock < NIGHT_UNTIL:
        text += f", in the night after {_day_words(day - timedelta(days=1), now)}"
    zone = now.tzinfo
    assert isinstance(zone, ZoneInfo)
    since = now.timestamp() - place(day, clock, zone).timestamp()
    if ahead == 0 and since >= 0:
        text += " (now)" if since < NOW_SECONDS else " (already past)"
    return text


def _one_each(reminders: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    """The first reminder of each author."""
    return list({str(row["created_by"]): row for row in reversed(reminders)}.values())


def item_end(conn: sqlite3.Connection, item: object) -> date | None:
    """The last day of a repeating item's occurrences (`plan`'s until on a repeat), or None: no end."""
    if item is None:
        return None
    row = conn.execute("SELECT end_date, rule FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["end_date"] is None or row["rule"] is None:
        return None
    if Rule.from_json(row["rule"]).kind == "once":
        return None  # a one-off's end is its span's end: its one reminder is never past it
    return date.fromisoformat(str(row["end_date"]))


def past_end(moment: datetime, lead: int, end: date, zone: ZoneInfo) -> bool:
    """A reminder's moment stands for the occurrence `lead` days after it; past the item's last day it is not one."""
    return moment.astimezone(zone).date() + timedelta(days=lead) > end


def skip_through(conn: sqlite3.Connection, zone: ZoneInfo, now: float, events: EventLog) -> int:
    """After a restore (stage 4c part 4B): every active reminder due by `now` moves on to its next occurrence without
    being sent, since it may have gone out before the restore. How many were passed over."""
    moment = datetime.fromtimestamp(now, UTC).astimezone(zone)
    rows = conn.execute(
        "SELECT * FROM reminder WHERE state = 'active' AND next_due IS NOT NULL AND next_due <= ?", (now,)
    ).fetchall()
    for row in rows:
        rule = Rule.from_json(row["rule"])
        start, at = date.fromisoformat(row["start_date"]), time_of_day.fromisoformat(row["at_time"])
        following = next_occurrence(rule, start, at, zone, moment, int(row["days_before"]))
        end = item_end(conn, row["item_id"])
        if following is not None and end is not None and past_end(following, int(row["days_before"]), end, zone):
            following = None
        stamp = None if following is None else following.timestamp()
        conn.execute(
            "UPDATE reminder SET fired_until = ?, next_due = ?, state = CASE WHEN ? IS NULL THEN 'done' ELSE state END "
            "WHERE id = ?",
            (now, stamp, stamp, row["id"]),
        )
        if following is None:
            matters.came_last(conn, int(row["id"]), moment)
        events.log("reminder_skipped_by_restore", {"reminder": int(row["id"])})
    return len(rows)


def restart_repeats(conn: sqlite3.Connection, zone: ZoneInfo, now: float) -> int:
    """After a restore, and after `skip_through`: no occurrence comes again as the snapshot had it (it may have come
    since), but what comes until someone marks it done would stop for good (#204: a bill every day until paid). Such
    a one, open and still coming when the snapshot was taken, comes again at its next time, unless its reminder's own
    next time is first or was passed over just now with another after it: a later occurrence ends an older one
    (`repeat_due`). One counted (three times, hourly) stays stopped. How many were set again."""
    moment = datetime.fromtimestamp(now, UTC).astimezone(zone)
    rows = conn.execute(
        "SELECT f.id, f.due_at, r.again_every, r.next_due FROM reminder_firing f JOIN reminder r "
        "ON r.id = f.reminder_id JOIN item i ON i.id = r.item_id "
        "WHERE f.next_repeat_at IS NOT NULL AND f.version = r.version AND r.state != 'cancelled' "
        f"AND i.state = 'open' AND r.until_done = 1 AND r.again_times IS NULL "
        f"AND (r.fired_until < ? OR r.next_due IS NULL) AND {FIRING_OPEN}",
        (now,),
    ).fetchall()
    conn.execute("UPDATE reminder_firing SET next_repeat_at = NULL")
    again = 0
    for row in rows:
        after = again_at(str(row["again_every"]), float(row["due_at"]), moment, zone)
        if row["next_due"] is None or after < float(row["next_due"]):
            conn.execute("UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?", (after, row["id"]))
            again += 1
    return again

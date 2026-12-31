"""The background reader (stage 2c-2, spec 4.6 rev): photos and scanned pages read by the model, one at a time.

A reading is a message of its space's reader peer in that peer's own chat, which the gateway answers with a turn of
its own: Core's reader instruction, `view_page` and `save_text` only, for the record's owner (tools.py decides what
such a turn may do). The reading ends with its turn, never with its first saved part, so a long page saved in parts is
kept whole. Then Core resets the peer's session before the peer gets another reading: a reading never carries an
earlier one (proven live: test_core_can_reset_a_session_and_the_next_turn_carries_nothing_earlier). A peer whose
reset failed gets nothing until one succeeds, also after a restart.

People go first: nothing is issued while a person's turn is live, while the host is not RUNNING with a fresh heartbeat,
or while the provider has just said it is busy. Photos and first pages go before deeper pages, so a long scan never
holds back a later photo. An album item waits until its album is quiet: a late private caption may still move it, and
its reading must be its final space's. Attempts count when they reached the model and saved nothing; a busy provider
or a refused key backs a reading off without using one up; one the gateway never starts counts apart, and after too
many the reading is held and the owner told. A reading no reader serves waits for the next start, which may bring one.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .. import filing
from ..alerts import Alerts
from ..daynotes import DayNotes
from ..db import transaction
from ..events import EventLog
from ..forgetting import Forgetting
from ..knowledge import Knowledge
from ..nudges import NUDGE_TURN_SECONDS, Nudges
from ..papers import SENT
from ..processing.jobs import BEING_READ, being_read
from ..rounds import steps as rounds
from ..rounds.steps import Steps
from ..week import WEEK_TURN_SECONDS, Week
from ..whatsnew import WAIT_SECONDS as NEWS_WAIT
from ..whatsnew import WhatsNew
from . import arrange, extraction
from .jobs import JOB_SECONDS  # a job's end is reported, so its time only catches a lost end (#427)
from .ledger import LOOKBACK_SECONDS
from .queue import HostQueue
from .turns import JOB_PREFIX

READ_SECONDS = 180.0  # a reading's turn, counted only while the host runs
COUNTED_ATTEMPTS = 3  # turns that reached the model and saved nothing
UNCOUNTED_ATTEMPTS = 5  # turns the gateway never started
LAUNCH_ALERT_AFTER = 3  # launches in a row the gateway refused, before the owner hears of it
BACKOFF_SECONDS = (60.0, 300.0, 1800.0)  # after the provider said it is busy
PARKED_SECONDS = 86_400.0  # a refused unit waits until every other one had its try (`_park`), a day at the most
# #419: after a background turn met a busy provider, no background turn for this long, longer each time in a row: a
# usage limit lasts hours, and each unit trying it in turn spent a call every few minutes all the while
BUSY_PAUSE_SECONDS = (60.0, 600.0, 1800.0, 3600.0)
ARCHIVE_WINDOW_SECONDS = 3600.0  # #419: the archive's turns are counted over the last hour
RESET_ALERT_AFTER = 5  # failed resets of one peer before the owner is told
PERSON_PAUSE_SECONDS = 60.0  # after a person's turn met a busy provider
TICK_SECONDS = 1.0
BACKFILL_SECONDS = 5.0  # how often the reader looks for what to read
BUSY = ("rate_limit", "provider", "timeout")
BLOCKED = "blocked"  # Core or the plugin refused the job's turn
NOT_COUNTED = (*BUSY, "auth")  # the model was never reached: a back-off, no attempt (#94 M1)
READABLE = ("stored", "processing", "processed", "failed")  # a record in another state is never read (#94 M3)
NO_READER = "no_reader"  # a reading cancelled because no reader peer serves its space (#94 M8)


# People first: a file whose answer is still to come. Not one told lost, nor one of more than a day ago, which nothing
# answers and nobody is told of any more (host/ledger.py): it would hold up everybody's facts for ever
FILES_WAIT = (
    "SELECT 1 FROM host_message m WHERE m.kind = 'attachment' AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
    "AND m.missed_at IS NULL AND (m.created_at > ? OR EXISTS (SELECT 1 FROM host_update u "
    "WHERE u.host_message_id = m.id AND u.issued_at > ?))"
)


class Gate(Protocol):
    def may_release(self) -> bool: ...


Reset = Callable[[int], Awaitable[bool]]
# start a unit's job by its message id: False when the gateway did not take it, None when it was not asked
Launch = Callable[[int], Awaitable[bool | None]]


@dataclass
class _Current:
    reading_id: int  # the unit's id in its table: a reading's, or an extraction's (stage 3b)
    message_id: int
    peer: int
    running_seconds: float = 0.0
    reply: tuple[bool, str | None] | None = None
    # "reading", "extraction", "week", "arrange" (#412), "filing" (bills PR 2a), "nudge" (2b), "forget" (#627), "news"
    # (#1148), "day" (#1031), or a small step of the rounds (#638), which settles itself: "pick", "when"
    kind: str = "reading"

    @property
    def table(self) -> str:
        return {
            "extraction": "extraction",
            "week": "week_summary",
            "nudge": "bill_nudge",
            "news": "news_unit",
            "arrange": "import_group",
            "filing": "filing",
            "forget": "note_look",
            "day": "day_note",
        }.get(self.kind, "reading")

    @property
    def key(self) -> str:
        """The unit's id column: a filing is keyed by its extraction."""
        return "extraction_id" if self.kind == "filing" else "id"


ONE_CHANCE = {"week": WEEK_TURN_SECONDS, "nudge": NUDGE_TURN_SECONDS, "news": NEWS_WAIT}  # then Core's own words go


class Reader:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        gate: Gate,
        reset: Reset,
        launch: Launch,
        events: EventLog,
        *,
        alerts: Alerts | None = None,
        album_quiet: float = 60.0,
        archive_per_hour: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.gate = gate
        self.limited: Callable[[], bool] = lambda: False  # the account's usage limit is used up: nothing starts (#1164)
        self.reset = reset
        self.launch = launch  # each unit is a job of the gateway's agent RPC (1b-4)
        self.events = events
        self.alerts = alerts
        self.album_quiet = album_quiet
        self.archive_per_hour = archive_per_hour  # #419: None, no limit
        self.clock = clock
        self._busy_streak = 0  # background turns in a row that met a usage limit (#419)
        self._busy_until = 0.0  # no background turn before this: the account's usage limit (#419)
        self.current: _Current | None = None
        self.paused_until = 0.0
        # units refused in this row: table, key, id -> its tries that count, this one too once another job ran
        self._parked: dict[tuple[str, str, int], int] = {}
        self._launch_failures = 0  # in a row: the gateway refusing every job is no unit's fault (1b-4 review I2)
        self._reset_after = 0.0  # a failed reset's back-off: not kept over a restart, which tries at once
        self._next_backfill = 0.0
        self._backoffs: dict[tuple[str, int], int] = {}  # a unit's back-offs in a row; a restart starts them anew
        self.wake = asyncio.Event()
        self.knowledge: Knowledge | None = None  # stage 3b: a done extraction retires its record's older facts
        self.week: Week | None = None  # stage 4b part 3: the Monday summary, written before anything else is read
        self.nudges: Nudges | None = None  # bills PR 2b: the morning's bill nudge, right after the week
        self.news: WhatsNew | None = None  # #1148: what is new after an upgrade; its message waits for it
        self.forgetting: Forgetting | None = None  # #627: a forgotten thing's lines in the members' notes
        self.days: DayNotes | None = None  # #1031: a member's own sentences of a day
        self.steps: Steps | None = None  # #638: the rounds' small steps; None while they are switched off
        self.failing: Callable[[int], str | None] = lambda message: None  # the adapter's: a job between two attempts
        self.quiet: Callable[[], bool] = lambda: False  # bills PR 2a: silent filings wait out quiet hours

    # ---- the queue ---------------------------------------------------------------------------------------------------
    def queue_reading(self, evidence_id: str, page: int) -> None:
        row = self.conn.execute("SELECT space_id FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
        if row is None:
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO reading(evidence_id, page, space_id, state, queued_at) "
            "VALUES (?, ?, ?, 'queued', ?)",
            (evidence_id, page, row["space_id"], self.clock()),
        )
        self.wake.set()

    def backfill(self) -> int:
        """What to read, from what Core stored: a photo whose job drew its picture and has no text yet, and each
        scanned page of a PDF; also what came while no reader ran. Returns how many readings it queued."""
        readable = f"({', '.join(repr(state) for state in READABLE)})"
        kept = (  # a batch its sender cancelled is never read (the final review's I5)
            "AND NOT EXISTS (SELECT 1 FROM host_message_item i JOIN host_message m ON m.id = i.host_message_id "
            "WHERE i.evidence_id = e.id AND m.cancelled_at IS NOT NULL) "
        )
        rows = self.conn.execute(
            "SELECT j.evidence_id, 1 AS page, e.space_id FROM job j JOIN evidence e ON e.id = j.evidence_id "
            f"WHERE j.kind = 'image' AND j.state = 'done' AND e.state IN {readable} "
            "AND NOT EXISTS (SELECT 1 FROM evidence_text t WHERE t.evidence_id = j.evidence_id AND t.page = 1) "
            "AND NOT EXISTS (SELECT 1 FROM reading r WHERE r.evidence_id = j.evidence_id AND r.page = 1) "
            f"{kept}"
            "UNION ALL "
            "SELECT s.evidence_id, s.page, e.space_id FROM scan_page s JOIN evidence e ON e.id = s.evidence_id "
            f"WHERE e.state IN {readable} "
            "AND NOT EXISTS (SELECT 1 FROM reading r WHERE r.evidence_id = s.evidence_id AND r.page = s.page) "
            f"{kept}"
        ).fetchall()
        now = self.clock()
        self.conn.executemany(
            "INSERT OR IGNORE INTO reading(evidence_id, page, space_id, state, queued_at) "
            "VALUES (?, ?, ?, 'queued', ?)",
            [(row["evidence_id"], int(row["page"]), row["space_id"], now) for row in rows],
        )
        return len(rows)

    def recover(self) -> None:
        """At start: a reading a stopped Core left running is queued again, its message retired; a failed one gets
        another round, and so does one no reader served (this start may bring its space a reader, #94 M8). One parked
        waits no longer than any other back-off."""
        latest = self.clock() + BACKOFF_SECONDS[-1]
        for table in ("reading", "extraction", "import_group", "filing"):
            self.conn.execute(f"UPDATE {table} SET not_before = ? WHERE not_before > ?", (latest, latest))
        for row in self.conn.execute("SELECT host_message_id FROM reading WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(
            "UPDATE reading SET state = 'queued', host_message_id = NULL, attempts = 0, uncounted = 0, not_before = 0 "
            "WHERE state IN ('running', 'failed')"
        )
        self.conn.execute(
            "UPDATE reading SET state = 'queued', error = NULL, ended_at = NULL "
            "WHERE state = 'cancelled' AND error = ?",
            (NO_READER,),
        )
        for row in self.conn.execute("SELECT host_message_id FROM extraction WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(
            "UPDATE extraction SET state = 'queued', host_message_id = NULL, attempts = 0, uncounted = 0, "
            "not_before = 0, error = NULL, ended_at = NULL "
            "WHERE state = 'running' OR (state = 'cancelled' AND error = ?)",  # a failed one waits for a new text
            (NO_READER,),
        )
        for row in self.conn.execute("SELECT host_message_id FROM import_group WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(  # #412: an imported group a stop cut off, or no reader served, is looked at again
            "UPDATE import_group SET state = 'queued', host_message_id = NULL, attempts = 0, uncounted = 0, "
            "not_before = 0, error = NULL, ended_at = NULL "
            "WHERE state = 'running' OR (state = 'cancelled' AND error = ?)",
            (NO_READER,),
        )
        for row in self.conn.execute("SELECT host_message_id FROM filing WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(  # bills PR 2a: a filing a stop cut off, or no reader served, is filed again
            "UPDATE filing SET state = 'queued', host_message_id = NULL, attempts = 0, uncounted = 0, "
            "not_before = 0, error = NULL, started_at = NULL, ended_at = NULL "
            "WHERE state = 'running' OR (state = 'cancelled' AND error = ?)",
            (NO_READER,),
        )
        for row in self.conn.execute("SELECT host_message_id FROM week_summary WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(  # a week has one chance: Core's template goes instead
            "UPDATE week_summary SET state = 'failed', host_message_id = NULL, ended_at = ?, error = 'restart' "
            "WHERE state = 'running'",
            (self.clock(),),
        )
        for row in self.conn.execute("SELECT host_message_id FROM bill_nudge WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(  # bills PR 2b: so has a nudge
            "UPDATE bill_nudge SET state = 'failed', host_message_id = NULL, ended_at = ?, error = 'restart' "
            "WHERE state = 'running'",
            (self.clock(),),
        )
        for row in self.conn.execute("SELECT host_message_id FROM news_unit WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        self.conn.execute(  # #1148: and so have the news
            "UPDATE news_unit SET state = 'failed', host_message_id = NULL, ended_at = ?, error = 'restart' "
            "WHERE state = 'running'",
            (self.clock(),),
        )

        for row in self.conn.execute("SELECT host_message_id FROM note_look WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        if self.forgetting is not None:  # #627: a look begins anew from its first part
            self.forgetting.recover()
        for row in self.conn.execute("SELECT host_message_id FROM day_note WHERE state = 'running'").fetchall():
            if row["host_message_id"] is not None:
                self.queue.retire(int(row["host_message_id"]))
        if self.days is not None:  # #1031: so does a day
            self.days.recover()
        for message in [] if self.steps is None else self.steps.recover():  # #638
            self.queue.retire(message)

    # ---- what the adapter reports ------------------------------------------------------------------------------------
    def is_reading(self, host_message_id: int | None) -> bool:
        return self.current is not None and host_message_id == self.current.message_id

    def current_kind(self, peer: int | None, host_message_id: int | None = None) -> str | None:
        """What the peer's running background turn is: "reading", "extraction", "week", "arrange", "filing", "nudge",
        "news", "forget", "day", "pick", "when", or None; None too for a job of an earlier unit, by its message, when
        that is known (#338)."""
        if self.current is None or peer != self.current.peer:
            return None
        if host_message_id is not None and host_message_id != self.current.message_id:
            return None
        return self.current.kind

    def on_reply(self, host_message_id: int, ok: bool, kind: str | None) -> None:
        """The reading's turn replied: it reached the model, and is over."""
        if self.current is not None and host_message_id == self.current.message_id:
            self.current.reply = (ok, kind)
            if kind != BLOCKED:
                self._launch_failures = 0
                self._unpark(at_once=False)
            if ok:
                self._busy_streak = 0  # the model answered: the next usage limit starts the pauses over (#419)
            self.wake.set()

    def on_person_error(self, kind: str | None) -> None:
        """A person's turn met a busy provider: readings wait, so they do not take the person's next turn's room."""
        if kind in BUSY:
            self.paused_until = max(self.paused_until, self.clock() + PERSON_PAUSE_SECONDS)

    def tick_running(self, seconds: float) -> None:
        """The reading's clock runs only while the host runs (a gateway restart or HOLD is no reading's fault)."""
        if self.current is not None and self.gate.may_release():
            self.current.running_seconds += seconds

    # ---- one step ----------------------------------------------------------------------------------------------------
    async def step(self) -> None:
        if self.clock() >= self._next_backfill:
            self.backfill()
            extraction.backfill(self.conn, self.clock)
            self._next_backfill = self.clock() + BACKFILL_SECONDS
        if self.current is not None:
            self._settle()
        if self.current is not None:
            return
        if not await self._resets():
            return
        if self.steps is not None and self._may_issue():  # it lets others go on, so it is asked once more after it
            spaces = self.queue.peers.reader_peers().values()
            await self.steps.ready({space.removeprefix("personal:") for space in spaces})
        if self._may_issue():
            self._issue()
            if self.current is None and self._parked:  # each was tried, and refused: once more, from the first
                self._unpark(at_once=True)
                self._issue()
        current = self.current
        if current is not None:
            launched = await self.launch(current.message_id)
            # one taken may still be refused at its start: the refusals in a row end with a job that ran (`on_reply`);
            # a job that ran though its call failed is settled by what it did
            if not launched and not self._job_ran(current):
                if launched is False:  # the gateway's refusal, not Core's own reason
                    self._launch_failed()
                self._not_started(current)

    def _job_ran(self, current: _Current) -> bool:
        """The gateway ran the unit's job though its launch failed (no answer came in time): its reply came, its tools
        ended the unit (1b-4 review I1), or its prompt was built, and its end is still to come (#338)."""
        if current.reply is not None:
            return True
        run = self.conn.execute(
            "SELECT 1 FROM host_run WHERE run_id = ? AND prompt_built_at IS NOT NULL",
            (f"{JOB_PREFIX}{current.message_id}",),
        ).fetchone()
        if run is not None:
            return True
        if current.kind in rounds.KINDS:
            return self.steps is None or not self.steps.running(current.message_id)
        row = self.conn.execute(
            f"SELECT state FROM {current.table} WHERE {current.key} = ?", (current.reading_id,)
        ).fetchone()
        return row is None or row["state"] != "running"

    def _launch_failed(self) -> None:
        """Every unit waits after a refused job, longer each time in a row; the owner hears of it once."""
        self._launch_failures += 1
        wait = BACKOFF_SECONDS[min(self._launch_failures, len(BACKOFF_SECONDS)) - 1]
        self.paused_until = max(self.paused_until, self.clock() + wait)
        if self._launch_failures == LAUNCH_ALERT_AFTER and self.alerts is not None:
            self.alerts.raise_("jobs_not_starting")

    def _not_started(self, current: _Current) -> None:
        """The gateway did not take the unit's job, or its start was refused. A turn that never started, counted apart
        and backed off; a week and a nudge have their one chance (Core's template goes). While every job is refused,
        none of it counts against a unit: a long outage must not cost a document its facts (#338)."""
        if current.kind in ONE_CHANCE:
            self._end(current, "failed")
            return
        if current.kind in rounds.KINDS:
            self._step_over(current, "not started")
            return
        row = self.conn.execute(
            f"SELECT uncounted FROM {current.table} WHERE {current.key} = ?", (current.reading_id,)
        ).fetchone()
        uncounted = (0 if row is None else int(row[0])) + (0 if self._launch_failures > 1 else 1)
        if uncounted >= UNCOUNTED_ATTEMPTS:
            self._end(current, "failed", uncounted=uncounted)
            if current.kind == "reading" and self.alerts is not None:
                self.alerts.raise_("reading_stuck")
            return
        backoff = BACKOFF_SECONDS[min(max(uncounted, 1), len(BACKOFF_SECONDS)) - 1]
        if self._launch_failures > 0:  # refused, not only unasked: every other unit is tried before it
            self._parked[(current.table, current.key, current.reading_id)] = uncounted + int(self._launch_failures > 1)
            backoff = PARKED_SECONDS
        self._end(current, "queued", uncounted=uncounted, not_before=self.clock() + backoff)

    def _unpark(self, *, at_once: bool) -> None:
        """The refused units may be tried again: at once when no other waits, else after their own back-off, as a
        job ran: it was they that were refused, and that try counts. So one refused, or several, are found out and hold
        nobody up."""
        now = self.clock()
        for (table, key, unit), uncounted in self._parked.items():
            backoff = 0.0 if at_once else BACKOFF_SECONDS[min(max(uncounted, 1), len(BACKOFF_SECONDS)) - 1]
            self.conn.execute(
                f"UPDATE {table} SET not_before = ?, uncounted = CASE WHEN ? THEN uncounted ELSE ? END "
                f"WHERE {key} = ? AND state = 'queued'",
                (now + backoff, at_once, uncounted, unit),
            )
        self._parked.clear()

    def _settle(self) -> None:
        current = self.current
        assert current is not None
        if current.kind in rounds.KINDS:
            self._settle_step(current)
            return
        limit = READ_SECONDS if current.kind == "reading" else JOB_SECONDS
        if current.reply is None and current.running_seconds >= limit:
            failed = self.failing(current.message_id)
            saving = current.kind == "reading" and self._saved(current.reading_id)  # an attempt that works, only long
            if failed is not None and not saving:  # out of time while OpenClaw asks a busy provider again: its end
                current.reply = (False, failed)
        reading = self.conn.execute(
            f"SELECT * FROM {current.table} WHERE {current.key} = ?", (current.reading_id,)
        ).fetchone()
        if reading is None or reading["state"] != "running":
            self._close(current)
            return
        if current.reply == (False, BLOCKED) and not (current.kind == "reading" and self._saved(current.reading_id)):
            # Core or the plugin refused its start: as one the gateway did not take
            self._launch_failed()
            self._not_started(current)
            return
        if current.kind in ONE_CHANCE:  # one chance: written (closed above), or failed, and the template goes
            limit = ONE_CHANCE[current.kind]
            if current.reply is not None or current.running_seconds >= limit:
                self._end(current, "failed")
            return
        if current.kind in ("extraction", "arrange", "filing"):  # each ends with its turn's reply
            self._settle_extraction(current, reading)
            return
        if current.kind in ("forget", "day"):
            self._settle_named(current, reading)
            return
        if current.reply is not None:
            ok, kind = current.reply
            if self._saved(current.reading_id):
                self._end(current, "done")
            elif not ok and kind in NOT_COUNTED:
                self._back_off(current)
            else:
                attempts = int(reading["attempts"]) + 1
                self._end(current, "failed" if attempts >= COUNTED_ATTEMPTS else "queued", attempts=attempts)
        elif current.running_seconds >= READ_SECONDS:
            if self._saved(current.reading_id):  # still saving past its time: an attempt; its text is kept at the end
                attempts = int(reading["attempts"]) + 1
                self._end(current, "done" if attempts >= COUNTED_ATTEMPTS else "queued", attempts=attempts)
                return
            uncounted = int(reading["uncounted"]) + 1
            if uncounted >= UNCOUNTED_ATTEMPTS:
                self._end(current, "failed", uncounted=uncounted)
                if self.alerts is not None:
                    self.alerts.raise_("reading_stuck")
            else:
                self._end(current, "queued", uncounted=uncounted)

    def _settle_extraction(self, current: _Current, row: sqlite3.Row) -> None:
        """An extraction ends with its turn's reply: done whatever it remembered (a record may hold nothing worth
        keeping); a busy provider backs it off without an attempt; past its time, it counts apart. The
        job's end is always reported, so only that ends it: tools quiet for minutes is a model thinking, and a
        turn with no end by its time is tried again, never done (#427), since done retires what it did not re-find."""
        if current.reply is not None:
            ok, kind = current.reply
            if ok:
                self._end(current, "done")
            elif kind in NOT_COUNTED:
                self._back_off(current)
            else:
                attempts = int(row["attempts"]) + 1
                self._end(current, "failed" if attempts >= COUNTED_ATTEMPTS else "queued", attempts=attempts)
        elif current.running_seconds >= JOB_SECONDS:
            uncounted = int(row["uncounted"]) + 1
            self._end(current, "failed" if uncounted >= UNCOUNTED_ATTEMPTS else "queued", uncounted=uncounted)

    def _settle_named(self, current: _Current, row: sqlite3.Row) -> None:
        """A look (#627) is done once its turn named the lines, or said that there are none, however the turn ended; one
        that ended without a word on it is a try. It is over with the turn: a second call may add lines. So is a day
        (#1031), whose turn names sentences."""
        unit = self.forgetting if current.kind == "forget" else self.days
        named = unit is not None and unit.named(current.reading_id)
        if named and (current.reply is not None or current.running_seconds >= JOB_SECONDS):
            self._end(current, "done")
        elif current.reply is not None and current.reply[0]:
            attempts = int(row["attempts"]) + 1
            self._end(current, "failed" if attempts >= COUNTED_ATTEMPTS else "queued", attempts=attempts)
        else:
            self._settle_extraction(current, row)

    def _settle_step(self, current: _Current) -> None:
        """#638: a small step is over with its turn's reply, or with its time; the step says what comes of it."""
        assert self.steps is not None
        if not self.steps.running(current.message_id):
            self._close(current)
            return
        if current.reply == (False, BLOCKED):
            self._launch_failed()
            self._step_over(current, "not started")
            return
        if current.reply is None:
            if current.running_seconds < self.steps.seconds[current.kind]:
                return
            current.reply = (False, self.failing(current.message_id))
        ok, kind = current.reply
        busy = not ok and kind in NOT_COUNTED
        if busy:
            self._account_busy(kind)
        self._step_over(current, "ok" if ok else "busy" if busy else "failed")

    def _step_over(self, current: _Current, how: str) -> None:
        assert self.steps is not None
        self.steps.of_kind[current.kind].over(current.reading_id, how)
        self._close(current)

    def _back_off(self, current: _Current) -> None:
        key = (current.kind, current.reading_id)
        backoffs = self._backoffs.get(key, 0) + 1
        self._backoffs[key] = backoffs
        backoff = BACKOFF_SECONDS[min(backoffs, len(BACKOFF_SECONDS)) - 1]
        self._end(current, "queued", not_before=self.clock() + backoff)
        self._account_busy(None if current.reply is None else current.reply[1])

    def _account_busy(self, kind: str | None) -> None:
        if kind != "rate_limit":
            return  # a timeout or an error of the provider is this unit's trouble: the others go on (review of #430)
        self._busy_streak += 1  # #419: a usage limit is the account's, for every unit, not for this one
        pause = BUSY_PAUSE_SECONDS[min(self._busy_streak, len(BUSY_PAUSE_SECONDS)) - 1]
        self._busy_until = self.clock() + pause
        self.events.log("background_paused", {"seconds": pause, "in_a_row": self._busy_streak})

    def on_person_ok(self) -> None:
        """A person's turn was answered: the provider answers again, so the background need not wait out its pause
        (review of #430)."""
        self._busy_streak = 0
        self._busy_until = 0.0

    def _archive_room(self) -> bool:
        """#419: whether the archive may take another turn this hour. The old Klepa's records count: their readings,
        the groups of their photos, and the extractions of its files and notes. What people sent is read, and its facts
        found, whatever the pace."""
        if not self.archive_per_hour:
            return True
        since = self.clock() - ARCHIVE_WINDOW_SECONDS
        row = self.conn.execute(
            "SELECT (SELECT COUNT(*) FROM extraction x JOIN evidence e ON e.id = x.evidence_id "
            f"WHERE e.channel NOT IN {SENT} AND x.started_at > ?) "
            "+ (SELECT COUNT(*) FROM import_group WHERE started_at > ?) "
            "+ (SELECT COUNT(*) FROM reading r JOIN evidence e ON e.id = r.evidence_id "
            "WHERE e.channel = 'vault' AND r.started_at > ?) "
            "+ (SELECT COUNT(*) FROM filing WHERE fresh = 0 AND started_at > ?)",  # the catch-up's (final review I3)
            (since, since, since, since),
        ).fetchone()
        return int(row[0]) < self.archive_per_hour

    def _saved(self, reading_id: int) -> bool:
        """The current attempt saved a part: text an earlier attempt left never ends this one (#94 M2)."""
        row = self.conn.execute(
            "SELECT 1 FROM evidence_text t JOIN reading r ON r.id = t.saved_by_reading "
            "WHERE r.id = ? AND t.created_at >= r.started_at LIMIT 1",
            (reading_id,),
        )
        return row.fetchone() is not None

    def _end(
        self,
        current: _Current,
        state: str,
        *,
        attempts: int | None = None,
        uncounted: int | None = None,
        not_before: float = 0.0,
    ) -> None:
        if state == "done":
            self._busy_streak = 0  # the provider answers again
        with transaction(self.conn):
            if current.kind == "extraction" and state == "done" and self.knowledge is not None:
                row = self.conn.execute(
                    "SELECT evidence_id FROM extraction WHERE id = ?", (current.reading_id,)
                ).fetchone()
                keep = {
                    str(key[0])
                    for key in self.conn.execute(
                        "SELECT fact_key FROM extraction_fact WHERE extraction_id = ?", (current.reading_id,)
                    )
                }
                if row is not None:
                    self.knowledge.retire_extracted(str(row["evidence_id"]), keep, current.reading_id)
            if current.kind == "extraction" and state == "done":  # bills PR 2a: a record with a date is filed
                filing.queue_for(self.conn, current.reading_id, self.clock())
            self.conn.execute(
                f"UPDATE {current.table} SET state = ?, attempts = COALESCE(?, attempts), "
                "uncounted = COALESCE(?, uncounted), not_before = ?, ended_at = ?, "
                f"host_message_id = CASE WHEN ? = 'done' THEN host_message_id END WHERE {current.key} = ?",
                (state, attempts, uncounted, not_before, self.clock(), state, current.reading_id),
            )
        outcome = "done" if state == "done" else "failed" if state == "failed" else "retried"
        self.events.log(f"{current.kind}_{outcome}", {})
        if state != "queued" or not_before == 0.0:
            self._backoffs.pop((current.kind, current.reading_id), None)
        self._close(current)
        if current.kind == "forget" and self.forgetting is not None:
            self.forgetting.ended(current.reading_id)
        if current.kind == "day" and self.days is not None:
            self.days.ended(current.reading_id)

    def _close(self, current: _Current) -> None:
        self.queue.retire(current.message_id)
        self.current = None

    async def _resets(self) -> bool:
        """Every peer marked for a reset is reset before anything else is issued; False while one fails. A reset is
        asked only of a running gateway, and one that failed waits its back-off (the final review's I3)."""
        if not self.gate.may_release() or self.clock() < self._reset_after:
            return False
        marked = self.conn.execute("SELECT peer_id, failures FROM reader_peer WHERE needs_reset = 1").fetchall()
        for row in marked:
            peer = int(row["peer_id"])
            if await self.reset(peer):
                self.conn.execute("UPDATE reader_peer SET needs_reset = 0, failures = 0 WHERE peer_id = ?", (peer,))
                continue
            failures = int(row["failures"]) + 1
            self.conn.execute("UPDATE reader_peer SET failures = ? WHERE peer_id = ?", (failures, peer))
            self._reset_after = self.clock() + BACKOFF_SECONDS[min(failures, len(BACKOFF_SECONDS)) - 1]
            if failures >= RESET_ALERT_AFTER and self.alerts is not None:
                self.alerts.raise_("reader_reset_failed")
            return False
        return True

    def _may_issue(self) -> bool:
        if not self.gate.may_release() or self.limited():
            return False
        if self.clock() < max(self.paused_until, self._busy_until):
            return False
        live = self.conn.execute(  # a person's turn: registered or about to be
            "SELECT 1 FROM host_run WHERE expires_at > ? AND ended_at IS NULL "
            "AND sender_id IN (SELECT telegram_id FROM member) LIMIT 1",
            (self.clock(),),
        ).fetchone()
        return live is None

    def _next(self) -> sqlite3.Row | None:
        rows = self.conn.execute(
            "SELECT r.*, e.space_id AS now_space, e.chat_id, e.media_group_id, e.authenticated_subject, e.channel "
            "FROM reading r JOIN evidence e ON e.id = r.evidence_id "
            f"WHERE r.state = 'queued' AND r.not_before <= ? AND e.state IN ({', '.join('?' * len(READABLE))}) "
            "AND (? OR e.channel != 'vault') "  # #419: the old Klepa's records at the archive's pace
            "ORDER BY r.page > 1, r.page, e.received_at DESC, r.id",  # newest first: what a person asks about next
            (self.clock(), *READABLE, self._archive_room()),
        ).fetchall()
        self.conn.execute(  # a record deleted or set aside since its reading was queued: never issued (#94 M3)
            "UPDATE reading SET state = 'cancelled', ended_at = ? WHERE state = 'queued' AND EXISTS (SELECT 1 FROM "
            f"evidence e WHERE e.id = reading.evidence_id AND e.state NOT IN ({', '.join('?' * len(READABLE))}))",
            (self.clock(), *READABLE),
        )
        for row in rows:
            if not self._album_open(int(row["chat_id"]), row["media_group_id"]):
                found: sqlite3.Row = row
                return found
        return None

    def _album_open(self, chat_id: int, media_group_id: str | None) -> bool:
        if not media_group_id:
            return False
        row = self.conn.execute(
            "SELECT MAX(received_at) FROM evidence WHERE chat_id = ? AND media_group_id = ?", (chat_id, media_group_id)
        ).fetchone()
        last = None if row[0] is None else datetime.fromisoformat(row[0]).timestamp()
        return last is not None and self.clock() - last < self.album_quiet

    def _issue(self) -> None:
        if self._issue_week() or self._issue_nudge() or self._issue_news():
            return
        if self._issue_filing(fresh_only=True):  # bills PR 2a: what a person just sent is filed before the rest
            return
        row = self._next()
        if row is None or row["channel"] == "vault":
            if self._issue_forget():  # #627: a person asked for it, and what was just sent is read
                return
            # a person's document has its facts found before the old Klepa's photos are read (review of #430)
            if self._issue_extraction(people_only=True):
                return
            if self._issue_day():  # #1031: what the person's own records say is known by then
                return
            if self._issue_step():  # #638
                return
        if row is None:
            if not self._issue_extraction():  # stage 3b: the archive's facts only when no reading waits
                self._issue_silent()
            return
        space = str(row["now_space"])  # the record's space now, not when it was queued (review 5's M2)
        peers = self.queue.peers.reader_peers()
        peer = next((p for p, s in peers.items() if s == space), None)
        if peer is None:  # a space no reader serves (a member removed since): nothing reads it
            self.conn.execute(
                "UPDATE reading SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                (self.clock(), NO_READER, row["id"]),
            )
            return
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                (peer,),
            )
            self.conn.execute(
                "UPDATE reading SET state = 'running', space_id = ?, started_at = ? WHERE id = ?",
                (space, self.clock(), row["id"]),
            )
        message = self.queue.add_reading(int(row["id"]), peer)
        self.current = _Current(int(row["id"]), message, peer)
        self.events.log("reading_issued", {"page": int(row["page"])})

    def _issue_extraction(self, *, people_only: bool = False) -> bool:
        """The next extraction, True when one was issued. `people_only`: a person's own record, ahead of the old
        Klepa's and whatever the archive's pace (review of #430)."""
        busy = self.conn.execute(  # people first: their files are read and their batches given before the archive
            f"{BEING_READ} UNION ALL "
            "SELECT 1 FROM reading r JOIN evidence e ON e.id = r.evidence_id "
            "WHERE r.state IN ('queued', 'running') AND e.channel != 'vault' "
            "AND NOT (r.state = 'queued' AND r.not_before > ?) UNION ALL "  # but not for one that is parked
            f"{FILES_WAIT} LIMIT 1",
            (
                being_read(self.queue.readable()),
                self.clock() + BACKOFF_SECONDS[-1],
                *(self.clock() - LOOKBACK_SECONDS,) * 2,
            ),
        ).fetchone()
        if busy is not None:
            return False
        if people_only:
            row = extraction.next_ready(self.conn, self.clock(), album_quiet=self.album_quiet, people_only=True)
            return row is not None and self._start_extraction(row)
        if not self._archive_room():  # #419: the rest of the archive waits for the next hour's room
            return False
        if self._issue_arrange():  # #412: the old Klepa's photos of one document, before their facts
            return True
        row = extraction.next_ready(self.conn, self.clock(), album_quiet=self.album_quiet)
        if row is None:
            return False
        return self._start_extraction(row)

    def _start_extraction(self, row: sqlite3.Row) -> bool:
        space = str(row["now_space"])
        peer = next((p for p, s in self.queue.peers.reader_peers().items() if s == space), None)
        if peer is None:
            self.conn.execute(
                "UPDATE extraction SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                (self.clock(), NO_READER, row["id"]),
            )
            return False
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                (peer,),
            )
            self.conn.execute(
                "UPDATE extraction SET state = 'running', space_id = ?, started_at = ? WHERE id = ?",
                (space, self.clock(), row["id"]),
            )
        message = self.queue.add_extraction(int(row["id"]), peer)
        self.current = _Current(int(row["id"]), message, peer, kind="extraction")
        self.events.log("extraction_issued", {})
        return True

    def _issue_silent(self) -> None:
        """A silent filing (the catch-up's, the archive's): only when nothing else waits, outside quiet hours. A parked
        unit waits for this one instead (`_not_started`)."""
        waits = "state = 'running' OR (state = 'queued' AND not_before <= ?)"
        waiting = self.conn.execute(
            f"{BEING_READ} UNION ALL "
            f"SELECT 1 FROM reading WHERE {waits} UNION ALL "
            f"SELECT 1 FROM extraction WHERE {waits} UNION ALL "
            f"SELECT 1 FROM import_group WHERE {waits} UNION ALL "
            f"{FILES_WAIT} LIMIT 1",
            (
                being_read(self.queue.readable()),
                *(self.clock() + BACKOFF_SECONDS[-1],) * 3,
                *(self.clock() - LOOKBACK_SECONDS,) * 2,
            ),
        ).fetchone()
        if waiting is None and not self.quiet() and self._archive_room():
            self._issue_filing(fresh_only=False)

    def _issue_filing(self, *, fresh_only: bool) -> bool:
        """The next queued filing (bills PR 2a), on its record's space's reader, as an extraction: True when one was
        issued. `fresh_only`: what a person sent in the last day, ahead of everything but the week."""
        rows = self.conn.execute(
            "SELECT f.extraction_id, f.fresh, e.space_id, e.state FROM filing f "
            "JOIN evidence e ON e.id = f.evidence_id "
            "WHERE f.state = 'queued' AND f.not_before <= ? AND (f.fresh = 1 OR NOT ?) "
            "ORDER BY f.queued_at, f.extraction_id",
            (self.clock(), fresh_only),
        ).fetchall()
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        for row in rows:
            unit, peer = int(row["extraction_id"]), peers.get(str(row["space_id"]))
            gone = row["state"] not in READABLE  # removed or set aside since it was queued (#602)
            if peer is None or gone:
                self.conn.execute(
                    "UPDATE filing SET state = 'cancelled', ended_at = ?, error = ? WHERE extraction_id = ?",
                    (self.clock(), "record gone" if gone else NO_READER, unit),
                )
                continue
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                    "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                    (peer,),
                )
                self.conn.execute(
                    "UPDATE filing SET state = 'running', started_at = ? WHERE extraction_id = ?", (self.clock(), unit)
                )
            message = self.queue.add_filing(unit, peer)
            self.current = _Current(unit, message, peer, kind="filing")
            self.events.log("filing_issued", {"fresh": bool(row["fresh"])})
            return True
        return False

    def _issue_arrange(self) -> bool:
        """An imported group whose photos are read (#412), on its space's reader: True when one was issued."""
        row = arrange.next_ready(self.conn, self.clock())
        if row is None or not arrange.settle_space(self.conn, int(row["id"]), self.clock()):
            return False
        space = str(self.conn.execute("SELECT space_id FROM import_group WHERE id = ?", (row["id"],)).fetchone()[0])
        peer = next((p for p, s in self.queue.peers.reader_peers().items() if s == space), None)
        if peer is None:
            self.conn.execute(
                "UPDATE import_group SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                (self.clock(), NO_READER, row["id"]),
            )
            return False
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                (peer,),
            )
            self.conn.execute(
                "UPDATE import_group SET state = 'running', started_at = ? WHERE id = ?", (self.clock(), row["id"])
            )
        message = self.queue.add_arrange(int(row["id"]), peer)
        self.current = _Current(int(row["id"]), message, peer, kind="arrange")
        self.events.log("arrange_issued", {"photos": len(arrange.records(self.conn, int(row["id"])))})
        return True

    def _issue_week(self) -> bool:
        """A queued Monday summary, before anything else: on the person's own reader, who may see all its items.
        True when one was issued."""
        if self.week is None:
            return False
        rows = self.conn.execute("SELECT id, person_id FROM week_summary WHERE state = 'queued' ORDER BY id")
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        for row in rows.fetchall():
            summary, peer = int(row["id"]), peers.get(f"personal:{row['person_id']}")
            if peer is None or self.week.old(summary):  # no reader for the person, or no weights: the template goes
                self.conn.execute(
                    "UPDATE week_summary SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                    (self.clock(), NO_READER if peer is None else "no weights", summary),
                )
                continue
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                    "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                    (peer,),
                )
                self.conn.execute(
                    "UPDATE week_summary SET state = 'running', started_at = ? WHERE id = ?", (self.clock(), summary)
                )
            message = self.queue.add_week(summary, peer)
            self.current = _Current(summary, message, peer, kind="week")
            self.events.log("week_issued", {})
            return True
        return False

    def _issue_nudge(self) -> bool:
        """A queued bill nudge (bills PR 2b), once the person's week summary of the day is out of the way, on their own
        reader. True when one was issued."""
        if self.nudges is None:
            return False
        rows = self.conn.execute(
            "SELECT id, person_id FROM bill_nudge n WHERE state = 'queued' AND NOT EXISTS "
            "(SELECT 1 FROM week_summary w WHERE w.person_id = n.person_id AND w.state IN ('queued', 'running')) "
            "ORDER BY id"
        )
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        for row in rows.fetchall():
            nudge, peer = int(row["id"]), peers.get(f"personal:{row['person_id']}")
            if peer is None:  # no reader for the person: the template goes
                self.conn.execute(
                    "UPDATE bill_nudge SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                    (self.clock(), NO_READER, nudge),
                )
                continue
            with transaction(self.conn):
                self.conn.execute(
                    "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                    "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                    (peer,),
                )
                self.conn.execute(
                    "UPDATE bill_nudge SET state = 'running', started_at = ? WHERE id = ?", (self.clock(), nudge)
                )
            message = self.queue.add_nudge(nudge, peer)
            self.current = _Current(nudge, message, peer, kind="nudge")
            self.events.log("nudge_issued", {})
            return True
        return False

    def _issue_news(self) -> bool:
        """What is new after an upgrade (#1148), on the owner's reader. True when it was issued."""
        if self.news is None:
            return False
        self.conn.execute(  # its message went without it: no turn is spent on it
            "UPDATE news_unit SET state = 'failed', error = 'late', ended_at = ? "
            "WHERE state = 'queued' AND queued_at <= ?",
            (self.clock(), self.clock() - NEWS_WAIT),
        )
        row = self.conn.execute("SELECT id FROM news_unit WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return False
        unit, space = int(row["id"]), f"personal:{self.news.owner}"
        peer = next((p for p, s in self.queue.peers.reader_peers().items() if s == space), None)
        if peer is None:
            self.conn.execute(
                "UPDATE news_unit SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                (self.clock(), NO_READER, unit),
            )
            return False
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                (peer,),
            )
            self.conn.execute(
                "UPDATE news_unit SET state = 'running', started_at = ? WHERE id = ?", (self.clock(), unit)
            )
        message = self.queue.add_news(unit, peer)
        self.current = _Current(unit, message, peer, kind="news")
        self.events.log("news_issued", {})
        return True

    def _issue_forget(self) -> bool:
        """The next look through a member's notes for forgotten things (#627), on the shared reader: the asker need not
        be the one whose notes they are. True when one was issued."""
        peer = next((p for p, s in self.queue.peers.reader_peers().items() if s == "shared"), None)
        if self.forgetting is None or peer is None:
            return False
        look = self.forgetting.next_look()
        if look is None:
            return False
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                (peer,),
            )
            self.conn.execute(
                "UPDATE note_look SET state = 'running', started_at = ? WHERE id = ?", (self.clock(), look)
            )
        message = self.queue.add_forget(look, peer)
        self.current = _Current(look, message, peer, kind="forget")
        self.events.log("forget_issued", {})
        return True

    def _issue_day(self) -> bool:
        """The next day of a member whose own sentences may become a note (#1031), on their own reader. True when one
        was issued."""
        found = None if self.days is None else self.days.next()
        if found is None:
            return False
        day, person = found
        space = f"personal:{person}"
        peer = next((p for p, s in self.queue.peers.reader_peers().items() if s == space), None)
        if peer is None:  # a member removed since
            self.conn.execute("UPDATE day_note SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                              (self.clock(), NO_READER, day))  # fmt: skip
            return False
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
                "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
                (peer,),
            )
            self.conn.execute("UPDATE day_note SET state = 'running', started_at = ? WHERE id = ?", (self.clock(), day))
        message = self.queue.add_day(day, peer)
        self.current = _Current(day, message, peer, kind="day")
        self.events.log("day_issued", {})
        return True

    def _issue_step(self) -> bool:
        """The rounds' next small step (#638), on its person's own reader. True when one was issued."""
        steps = self.steps
        peers = {space.removeprefix("personal:"): peer for peer, space in self.queue.peers.reader_peers().items()}
        found = None if steps is None else steps.next(peers.keys())
        if steps is None or found is None:
            return False
        kind, unit, person = found
        step, peer = steps.of_kind[kind], peers[person]
        self.conn.execute(
            "INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1) "
            "ON CONFLICT(peer_id) DO UPDATE SET needs_reset = 1",
            (peer,),
        )
        message = self.queue.add_step(peer, lambda message: step.started(unit, message))
        self.current = _Current(unit, message, peer, kind=kind)
        self.events.log(f"{kind}_issued", {})
        return True

    # ---- the loop ----------------------------------------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        self.recover()
        while not stop.is_set():
            await self.step()
            self.tick_running(TICK_SECONDS)
            self.wake.clear()
            stopped = asyncio.ensure_future(stop.wait())
            woken = asyncio.ensure_future(self.wake.wait())
            await asyncio.wait({stopped, woken}, timeout=TICK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            for task in (stopped, woken):
                task.cancel()

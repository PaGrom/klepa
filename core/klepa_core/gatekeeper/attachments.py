"""While a file is read (spec 6.1 items 4-6): Core's interim answer, its edit when the reading ends, and cancel.

A batch whose reading takes over two seconds gets Core's "listening…" (recordings) or "reading…", in the
installation's language, as a reply to its first file, with a Cancel button. The two seconds count from when the
batch closed and its reading began: the window that gathers a batch is not reading (spec 6.1 item 4 and the batch's
definition), so the person sees it some four seconds after sending one file. When the reading ends, Core edits that
message: the button goes and the text says how it went (the owner's choice of 2026-10-18). A cancel, by the button or
by a message of only a cancel word, ends the batch's jobs at once, past the chat's queue: the batch never reaches the
host, and the person hears that the file is kept. While several batches of a chat are read, the word gets a question
with a button for each.

With a reader (stage 2c-2, the owner's choice of 2026-12-01) the same message also follows the batch's background
readings, its photos and scanned pages, for large or complex files only: it counts them as they are read, at most once
every 15 s, and says at the end how many were read.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from ..buttons import (
    BILL_ACTION,
    FIND_ACTION,
    MAIL_ACTION,
    ROUNDS_ACTION,
    SERVER_ACTION,
    WATCH_ACTION,
    callback_data,
    used_lately,
)
from ..db import transaction
from ..events import EventLog, utc_now_iso
from ..fact_moves import ACTION as BACK_ACTION
from ..fact_moves import FactMoves
from ..forgetting import FORGET_ACTION, Forgetting
from ..host.answers import ANSWER, QuickAnswers
from ..host.queue import PART_STRIDE, HostQueue
from ..journal import message_of, thread_of
from ..locale import Locale, available_locales, load_locale
from ..notices import PAY_ACTION, Notices
from ..nudges import NUDGE_ACTION, Nudges
from ..processing.jobs import Jobs
from ..reminders import ACTION as REMIND_ACTION
from ..reminders import DONE as REMINDER_DONE
from ..reminders import LATER as REMINDER_LATER
from ..reminders import NO_ACTION, Reminders
from ..workflow_buttons import ACTION as WORKFLOW_ACTION
from ..workflow_buttons import WorkflowButtons
from .intake import Classified
from .outbox import Outbox

INTERIM_AFTER_SECONDS = 2.0  # a reading that ends sooner gets no interim answer (spec 6.1 item 4)
BUTTON_TTL_SECONDS = 24 * 3600.0  # a reading ends within its readers' limits, far within a day
TICK_SECONDS = 0.5
LABEL_CHARS = 40
PROGRESS_AT_ONCE = 2  # more units than this left at the hand-off: the mark shows at once
PROGRESS_EVERY_SECONDS = 15.0  # the count is edited at most this often
# The mark shows at the hand-off or not at all: a batch handed off longer ago gets none (the reader's backfill of old
# ones, or readings a restart queued again, #99)
PROGRESS_WINDOW_SECONDS = 60.0
STOPPED = "stopped"  # reading.error of a reading Cancel stopped after the hand-off: the mark says so even after a crash
UNQUEUED_GRACE_SECONDS = 60.0  # a unit the reader has not queued this long after the hand-off counts as not read
# A batch's background readings: each scanned page of its PDFs, and each photo (an image's one page); two parameters,
# the batch's host_message id twice.
_UNITS = (
    "SELECT s.evidence_id, s.page, 0 AS photo FROM host_message_item i "
    "JOIN scan_page s ON s.evidence_id = i.evidence_id WHERE i.host_message_id = ? "
    "UNION SELECT j.evidence_id, 1, 1 FROM host_message_item i JOIN job j ON j.evidence_id = i.evidence_id "
    "WHERE i.host_message_id = ? AND j.kind = 'image' "
    "AND NOT EXISTS (SELECT 1 FROM scan_page s WHERE s.evidence_id = j.evidence_id)"
)
_RECORDINGS = frozenset({"voice", "audio", "video"})  # records whose reading is listening
_GONE = ("deadline:", "fact_change:")  # the buttons of the digest's offers and of a changed deadline's question
_CANCEL = "cancel:"
HELD_WORDS_AMONG = 50  # the chat's last messages, among which a cancel word may wait for a file


@dataclass(frozen=True)
class Units:
    """A batch's background readings: each scanned page of its PDFs and each of its photos."""

    total: int = 0
    done: int = 0
    failed: int = 0  # failed, cancelled, or never queued
    pending: int = 0
    stopped: int = 0  # of the failed, those Cancel stopped after the hand-off
    photos: bool = False  # every unit is a photo


class Attachments:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        outbox: Outbox,
        locale: Locale,
        events: EventLog,
        *,
        jobs: Jobs | None = None,
        stop_reading: Callable[[Collection[int]], None] | None = None,
        clock: Callable[[], float] = time.time,
        interim_after: float = INTERIM_AFTER_SECONDS,
        background: bool = False,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.outbox = outbox
        self.locale = locale
        self.events = events
        self.jobs = jobs  # None: nothing is read here, and nothing is waited for
        self.stop_reading = stop_reading  # the worker's: kills the reader of a cancelled job
        self.clock = clock
        self.interim_after = interim_after
        self.background = background  # a reader reads photos and scanned pages after the hand-off
        self._progress: dict[int, tuple[int, float]] = {}  # batch -> the count last shown, and when
        # The family may write in any of the languages Klepa speaks: a cancel word of each of them counts.
        self.words = frozenset().union(*(load_locale(code).cancel_words for code in available_locales()))
        self.wake = asyncio.Event()
        self.reminders: Reminders | None = None  # stage 4a: the creator's button for a reminder that waited
        self.fact_moves: FactMoves | None = None  # bills PR 2a: "Put back" under a moved deadline's message
        self.notices: Notices | None = None  # bills PR 2a: "Not needed" under a filing's message, and Yes/No
        self.nudges: Nudges | None = None  # bills PR 2b: a ✅ per bill under the morning's bills
        self.forgetting: Forgetting | None = None  # #627: more lines of a forgotten thing than go by themselves
        self.workflow_buttons: WorkflowButtons | None = None  # stage 5: approval cards, offers and rollbacks
        self.server_pressed: Callable[[sqlite3.Row, str | None], bool] | None = None  # #880: a mailbox's server
        self.whose_pressed: Callable[[sqlite3.Row, str | None], bool] | None = None  # #986: a paper out of a mail
        self.find_pressed: Callable[[sqlite3.Row, str | None], bool] | None = None  # #638: under what she wrote first
        self.rounds_pressed: Callable[[sqlite3.Row, str | None], bool] | None = None  # and whether she may
        self.watch_pressed: Callable[[sqlite3.Row, str | None], bool] | None = None  # #1125: a watched page's
        self.answers: QuickAnswers | None = None  # quick answers under the model's question (the owner, 2026-12-04)
        # the channel's: a file sent in the chat and topic before this message has no batch yet (host/intake.py)
        self.coming: Callable[[int, int, int | None], bool] = lambda chat, message, thread: False

    # ---- what is being read -----------------------------------------------------------------------------------------
    def pending(self, chat_id: int) -> list[sqlite3.Row]:
        """A chat's batches whose reading has not ended: neither given to the host nor cancelled."""
        rows = self.conn.execute(
            "SELECT m.* FROM host_message m LEFT JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.kind='attachment' AND m.chat_id=? AND u.update_id IS NULL AND m.answered_at IS NULL "
            "AND m.missed_at IS NULL ORDER BY m.id",
            (chat_id,),
        ).fetchall()
        return [row for row in rows if not self.queue.looked_at(row)]

    def _records(self, host_message_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT e.id, e.kind, e.original_name, j.state FROM host_message_item i JOIN evidence e ON e.id = "
            "i.evidence_id LEFT JOIN job j ON j.evidence_id = e.id WHERE i.host_message_id=? ORDER BY i.position",
            (host_message_id,),
        ).fetchall()

    def _listening(self, host_message_id: int) -> bool:
        return all(record["kind"] in _RECORDINGS for record in self._records(host_message_id))

    # ---- cancel -----------------------------------------------------------------------------------------------------
    def cancel(self, host_message_id: int, *, word: tuple[int, int] | None = None) -> bool:
        """End a batch's reading: its jobs are cancelled and it never reaches the host. False when it reached the host
        already or was cancelled before. `word`: the chat and message of the cancel word that asked for it, kept with
        the cancel and Core's answer to it, so a word replayed after a crash is known as Core's."""
        with transaction(self.conn):
            running = self._cancel_in(host_message_id, word)
        if running is None:
            return False
        self._cancelled(running)
        return True

    def _cancel_in(self, host_message_id: int, word: tuple[int, int] | None = None) -> list[int] | None:
        """`cancel` in the caller's transaction (stage 2b-2's deferred minor: the batch's cancel and its jobs' cancel
        go together, or neither does): the jobs that were running, or None when nothing was cancelled."""
        now = self.clock()
        cancelled = self.conn.execute(
            "UPDATE host_message SET cancelled_at=?, answered_at=COALESCE(answered_at, ?) WHERE id=? "
            "AND kind='attachment' AND cancelled_at IS NULL "
            "AND id NOT IN (SELECT host_message_id FROM host_update)",
            (now, now, host_message_id),
        ).rowcount
        if cancelled != 1:
            return None
        if word is not None:
            chat_id, message_id = word
            self._keep_word(chat_id, message_id)
            row = self.conn.execute("SELECT * FROM host_message WHERE id=?", (host_message_id,)).fetchone()
            if row["interim_key"] is None:  # no interim answer to edit: Core answers the word itself, naming the file
                text = self.locale.text("cancelled_named").format(what=self._label(row))
                self.outbox.enqueue_text(f"cancelled:{chat_id}:{message_id}", chat_id, text, reply_to=message_id)
        records = self._own(host_message_id)
        self._cancel_readings(records, now)  # nor is any of it read in the background (the final review's I5)
        running = self.jobs.cancel_rows(records) if self.jobs is not None else []
        self.events.log("attachment_cancelled", {"host_message_id": host_message_id, "files": len(records)})
        return running

    def _own(self, host_message_id: int) -> list[str]:
        """The batch's records no other batch still waits for (#62): one person's cancel stops only their own wait.
        A batch waits while it is not cancelled and either not answered or its background reading still shows."""
        return [
            str(record["id"])
            for record in self._records(host_message_id)
            if self.conn.execute(
                "SELECT 1 FROM host_message_item i JOIN host_message m ON m.id = i.host_message_id "
                "WHERE i.evidence_id = ? AND m.id <> ? AND m.cancelled_at IS NULL "
                "AND (m.answered_at IS NULL OR m.interim_state = 'shown') LIMIT 1",
                (record["id"], host_message_id),
            ).fetchone()
            is None
        ]

    def _cancelled(self, running: list[int]) -> None:
        """After the cancel's transaction: the worker stops the readers, and the queue and the ticks look again."""
        if running and self.stop_reading is not None:
            self.stop_reading(running)
        self.wake.set()

    def _cancel_readings(self, records: Collection[str], now: float, *, error: str | None = None) -> int:
        """The records' background readings end: a running reading's turn is refused its tools, and the reader
        retires its message. Returns how many were still to read."""
        cancelled = 0
        for record in records:
            cancelled += self.conn.execute(
                "UPDATE reading SET state = 'cancelled', host_message_id = NULL, ended_at = ?, error = ? "
                "WHERE evidence_id = ? AND state IN ('queued', 'running')",
                (now, error, record),
            ).rowcount
        return cancelled

    def stop_reading_of(self, host_message_id: int) -> bool:
        """Cancel pressed after the batch reached the model (2026-12-01): the rest of its background reading stops;
        the model's answer and what was read stay, and the mark says how far it got. False when the batch is not
        with the host, its mark is not showing, or nothing was left to read."""
        row = self.conn.execute(
            "SELECT m.* FROM host_message m JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.id=? AND m.interim_state='shown' AND m.cancelled_at IS NULL",
            (host_message_id,),
        ).fetchone()
        if row is None:
            return False
        records = self._own(host_message_id)  # what another batch waits for goes on being read (#62)
        if not records:
            return False
        now = self.clock()
        marks = ",".join("?" * len(records))
        with transaction(self.conn):
            stopped = self._cancel_readings(records, now, error=STOPPED)  # kept: a crash before the edit
            # a unit the reader's backfill has not queued yet is cancelled before it is (the final review's I4)
            stopped += self.conn.execute(
                "INSERT OR IGNORE INTO reading(evidence_id, page, space_id, state, queued_at, ended_at, error) "
                f"SELECT u.evidence_id, u.page, e.space_id, 'cancelled', ?, ?, ? FROM ({_UNITS}) u "
                "JOIN evidence e ON e.id = u.evidence_id "
                f"WHERE u.evidence_id IN ({marks}) AND NOT EXISTS (SELECT 1 FROM reading r "
                "WHERE r.evidence_id = u.evidence_id AND r.page = u.page) AND NOT EXISTS (SELECT 1 "
                "FROM evidence_text t WHERE t.evidence_id = u.evidence_id AND t.page = u.page)",
                (now, now, STOPPED, host_message_id, host_message_id, *records),
            ).rowcount
        if not stopped:
            return False
        self._edit(row, "progress_stopped" if self._units(row).total > 1 else "interim_cancelled")
        self.events.log("reading_stopped", {"host_message_id": host_message_id, "readings": stopped})
        self.wake.set()
        return True

    def cancel_word(self, chat_id: int, message_id: int, text: str, thread: int | None = None) -> bool:
        """A message of only a cancel word while the chat's files are read is Core's: True when it took it, also when
        it took it before a crash and comes again."""
        if not self.is_cancel_word(text):
            return False
        if self._word_kept(chat_id, message_id):
            return True
        if self.coming(chat_id, message_id, thread):
            return False  # it may mean a file whose batch is not made yet: it waits for it (`cancel_held`)
        pending = self.pending(chat_id)
        if not pending:
            return False  # nothing is read: the word is the person's to the model
        if len(pending) > 1:
            self._ask(chat_id, message_id, pending)
            return True
        return self.cancel(int(pending[0]["id"]), word=(chat_id, message_id))

    def is_cancel_word(self, text: str) -> bool:
        # OpenClaw writes the formatting into the text: bold comes as **...**
        return text.strip().strip(".!?…*_~|`").strip().casefold() in self.words

    def cancel_held(self) -> None:
        """A cancel word sent right after a file came before Core had made the file's batch, so it found nothing being
        read and waits as a text for the file's turn (#342, #562). Once the batch is there and still read, the word does
        what it says."""
        chats = self.conn.execute(  # by the index of the batches not answered yet
            "SELECT DISTINCT m.chat_id FROM host_message m WHERE m.kind = 'attachment' AND m.answered_at IS NULL"
        ).fetchall()
        for (chat,) in chats:
            for row in self._held_words(int(chat)) if self.pending(int(chat)) else ():
                message_id = int(row["message_id"])
                if self.coming(int(chat), message_id, thread_of(self._sent(row))):
                    continue
                before = [
                    batch
                    for batch in self.pending(int(chat))  # anew: the word before this one may have ended one
                    if batch["sender_id"] == row["sender_id"] and self._last_part(batch) < message_id
                ]
                if len(before) > 1:
                    self._ask(int(chat), message_id, before)
                elif before:
                    self.cancel(int(before[0]["id"]), word=(int(chat), message_id))

    def _last_part(self, batch: sqlite3.Row) -> int:
        """The Telegram message of the batch's last file: one batch may take files sent before a word and after it, and
        the word does not mean those after, so it leaves such a batch alone."""
        keys = self.conn.execute(  # telegram:<chat>:<message id>, the sending this batch holds, not another of it
            "SELECT arrival_key FROM host_message_item WHERE host_message_id = ? AND arrival_key IS NOT NULL",
            (batch["id"],),
        ).fetchall()
        return max(int(part) % PART_STRIDE for part in (batch["message_id"], *(key.split(":")[-1] for (key,) in keys)))

    def _held_words(self, chat_id: int) -> list[sqlite3.Row]:
        """Of the chat's last messages, the person's own cancel words that wait for a file's turn."""
        rows = self.conn.execute(
            "SELECT m.* FROM (SELECT * FROM host_message WHERE chat_id = ? ORDER BY id DESC LIMIT ?) m "
            "WHERE m.kind = 'text' AND m.spooled_at IS NOT NULL AND m.forwarded = 0 AND m.answered_at IS NULL "
            "AND m.missed_at IS NULL AND m.cancelled_at IS NULL AND m.joined_to IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) "
            "AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id) ORDER BY m.id",
            (chat_id, HELD_WORDS_AMONG),
        ).fetchall()
        return [row for row in rows if self.is_cancel_word(str(self._sent(row).get("text") or ""))]

    def _sent(self, row: sqlite3.Row) -> dict[str, Any]:
        update = row["source_update_id"]
        return message_of(self.queue.journal.get(update) if isinstance(update, int) else None)

    def _keep_word(self, chat_id: int, message_id: int) -> None:
        """A cancel word Core took, as a message the host is never given; in the caller's transaction. One that was held
        as a text is that word now."""
        now = self.clock()
        self.conn.execute(
            "INSERT OR IGNORE INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, "
            "created_at, answered_at) VALUES (NULL, 'word', ?, ?, ?, ?, ?, ?)",
            (chat_id, message_id, chat_id, int(now), now, now),
        )
        self.conn.execute(
            "UPDATE host_message SET kind = 'word', answered_at = ? WHERE chat_id = ? AND message_id = ? "
            "AND kind = 'text' AND answered_at IS NULL",
            (now, chat_id, message_id),
        )

    def _word_kept(self, chat_id: int, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM host_message WHERE chat_id=? AND message_id=? AND kind='word'", (chat_id, message_id)
        ).fetchone()
        return row is not None

    def _label(self, row: sqlite3.Row) -> str:
        records = self._records(int(row["id"]))
        first = records[0]
        if first["kind"] in _RECORDINGS:
            name = first["original_name"] if first["kind"] == "audio" else None
            what = "🎧 " + (name or self.locale.text("label_video" if first["kind"] == "video" else "label_voice"))
        else:
            name = None if first["kind"] == "photo" else first["original_name"]
            what = "📄 " + (name or self.locale.text("label_photo" if first["kind"] == "photo" else "label_file"))
        if len(what) > LABEL_CHARS:
            what = what[: LABEL_CHARS - 1] + "…"
        return what + (f" (+{len(records) - 1})" if len(records) > 1 else "")

    def _ask(self, chat_id: int, message_id: int, pending: list[sqlite3.Row]) -> None:
        """Which of the batches being read? A button for each, and one for all."""
        key = f"cancel_which:{chat_id}:{message_id}"
        ids = [str(row["id"]) for row in pending]
        buttons = [(secrets.token_hex(16), _CANCEL + str(row["id"]), self._label(row)) for row in pending]
        buttons.append((secrets.token_hex(16), _CANCEL + ",".join(ids), self.locale.text("cancel_all")))
        markup = {
            "inline_keyboard": [
                [{"text": label, "callback_data": callback_data(action_id)}] for action_id, _, label in buttons
            ]
        }
        with transaction(self.conn):
            self._send_with_buttons(key, chat_id, self.locale.text("cancel_which"), message_id, markup, buttons)
            self._keep_word(chat_id, message_id)

    def _send_with_buttons(
        self,
        key: str,
        chat_id: int,
        text: str,
        reply_to: int,
        markup: dict[str, Any],
        buttons: list[tuple[str, str, str]],
    ) -> bool:
        """The message and its buttons, in the caller's transaction."""
        if not self.outbox.enqueue_text(key, chat_id, text, reply_to=reply_to, reply_markup=markup):
            return False
        for action_id, action, _ in buttons:
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (action_id, action, chat_id, key, self.clock() + BUTTON_TTL_SECONDS),
            )
        return True

    def is_answer(self, c: Classified) -> bool:
        """The press is of a quick answer: the person's message with the button's text."""
        row = self.conn.execute("SELECT action FROM button_action WHERE id=?", (c.data,)).fetchone()
        return row is not None and str(row["action"]).startswith(ANSWER)

    async def press(self, c: Classified, update_id: int | None = None) -> None:
        """A press of one of Core's buttons in the family bot: one use, its own chat and message, before it expires
        (scenario 45). A cancel button cancels at once; any other press, a draft's sheet's from before 2026-10-27
        too, says the button no longer works."""
        row = self.conn.execute("SELECT * FROM button_action WHERE id=?", (c.data,)).fetchone()
        answer: str | None = self.locale.text("button_expired")
        if row is not None and str(row["action"]).startswith(NO_ACTION) and row["used_at"] is not None:
            answer = self.locale.text("filed_already")  # R5.5: a press after the first says it is gone already
        if row is not None and str(row["action"]).startswith(NUDGE_ACTION) and row["used_at"] is not None:
            answer = self.locale.text("nudge_already")  # bills PR 2b: paid already
        if (
            row is not None
            and row["used_at"] is None
            and float(row["expires_at"]) > self.clock()
            and row["chat_id"] == c.chat_id
            and self._on_its_message(str(row["outbound_key"]), c.message_id)
        ):
            action = str(row["action"])
            if action.startswith(_CANCEL) and self._cancel_pressed(row, c):
                answer = None
            elif (
                action.startswith(REMIND_ACTION)
                and self.reminders is not None
                and self.reminders.pressed(row, c.person_id)
            ):
                answer = None  # stage 4a: the creator set the reminder their turn could not set alone
            elif (
                action.startswith((REMINDER_DONE, REMINDER_LATER))
                and self.reminders is not None
                and self.reminders.marked(row, c.person_id)
            ):
                answer = None  # stage 4b: a recipient marked the reminder done, or put it off an hour
            elif (
                action.startswith(BACK_ACTION)
                and self.fact_moves is not None
                and self.fact_moves.back_pressed(row, c.person_id)
            ):
                answer = None  # bills PR 2a: a moved deadline put back where it was
            elif (
                action.startswith(NO_ACTION) and self.notices is not None and self.notices.no_pressed(row, c.person_id)
            ):
                answer = None  # bills PR 2a: a filed item dropped, the first answer wins
            elif (
                action.startswith(PAY_ACTION)
                and self.notices is not None
                and self.notices.pay_pressed(row, c.person_id)
            ):
                answer = None  # bills PR 2a: a payment placed, or left open
            elif action.startswith(NUDGE_ACTION) and self.nudges is not None and self.nudges.pressed(row, c.person_id):
                answer = None  # bills PR 2b: a bill's periods paid
            elif (
                action.startswith(FORGET_ACTION)
                and self.forgetting is not None
                and self.forgetting.pressed(row, c.person_id)
            ):
                answer = None  # #627: many lines of a forgotten thing go from the person's notes
            elif (
                action.startswith(SERVER_ACTION)
                and self.server_pressed is not None
                and self.server_pressed(row, c.person_id)
            ):
                answer = None  # #880: a mailbox's server confirmed, or not
            elif (
                action.startswith((MAIL_ACTION, BILL_ACTION))
                and self.whose_pressed is not None
                and self.whose_pressed(row, c.person_id)
            ):
                answer = None  # #986: whose a paper out of their mail is
            elif (
                action.startswith(FIND_ACTION) and self.find_pressed is not None and self.find_pressed(row, c.person_id)
            ):
                answer = None  # #638: of use to them or not, and what not to write about
            elif (
                action.startswith(ROUNDS_ACTION)
                and self.rounds_pressed is not None
                and self.rounds_pressed(row, c.person_id)
            ):
                answer = None  # #638: she may write first, or not now
            elif (
                action.startswith(WATCH_ACTION)
                and self.watch_pressed is not None
                and self.watch_pressed(row, c.person_id)
            ):
                answer = None  # #1125: the pages are watched on after a restore, or not
            elif action.startswith(_GONE):  # bills PR 2a: the digest's offers and the fact-change question are gone
                self._gone(row)
            elif (
                action.startswith(WORKFLOW_ACTION)
                and self.workflow_buttons is not None
                and self.workflow_buttons.pressed(row, c.person_id)
            ):
                answer = None  # stage 5: a workflow switched on, rejected, rolled back or run
            elif (
                action.startswith(ANSWER)
                and self.answers is not None
                and update_id is not None
                and self.answers.pressed(row, c, update_id)
            ):
                answer = None  # a quick answer: the person's message with its text
        if answer is not None:  # OpenClaw answered the press's callback already (#319)
            self._tell_in_chat(row, c, answer)

    def _tell_in_chat(self, row: sqlite3.Row | None, c: Classified, answer: str) -> None:
        """#319: a press that is no good, told as a short reply to its message, once per message. An expired button's
        message loses its buttons; a used one's stay greyed with their tick, and an unknown one's message may not be
        Core's."""
        if c.chat_id is None or c.message_id is None:
            return
        if row is not None and used_lately(row["used_at"], self.clock()):
            return  # #377: the second of two quick taps; the first did what the button does
        if (
            row is not None
            and row["used_at"] is None
            and float(row["expires_at"]) <= self.clock()
            and row["chat_id"] == c.chat_id
            and self._on_its_message(str(row["outbound_key"]), c.message_id)
        ):
            self.outbox.enqueue_unbutton(f"unbutton:{c.chat_id}:{c.message_id}", c.chat_id, c.message_id)
        self.outbox.enqueue_text(
            f"expired:{c.chat_id}:{c.message_id}", c.chat_id, answer, reply_to=c.message_id, thread=c.thread_id
        )

    def _gone(self, row: sqlite3.Row) -> None:
        """A button of a kind Core no longer has: spent, and its message's buttons retired; the person is told it no
        longer works."""
        key = str(row["outbound_key"])
        self.conn.execute("UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL",
                          (str(self.clock()), key))  # fmt: skip
        self.outbox.retire_buttons(key, int(row["chat_id"]))

    def _cancel_pressed(self, row: sqlite3.Row, c: Classified) -> bool:
        """A cancel button: it and the others on its message are spent, and its batches cancelled, in one transaction
        (stage 2b-2's deferred minor: a crash leaves the button and the batches as they were)."""
        targets = [int(part) for part in str(row["action"])[len(_CANCEL) :].split(",") if part.isdigit()]
        with transaction(self.conn):
            claimed = self.conn.execute(
                "UPDATE button_action SET used_at=? WHERE outbound_key=? AND used_at IS NULL",
                (utc_now_iso(), row["outbound_key"]),
            ).rowcount
            if not claimed:
                return False
            cancels = {target: self._cancel_in(target) for target in targets}
        for running in cancels.values():
            if running is not None:
                self._cancelled(running)
        # every one of them, not the first only; one already with the model stops its background reading
        results = [cancels[target] is not None or self.stop_reading_of(target) for target in targets]
        done = any(results)
        if done and str(row["outbound_key"]).startswith("cancel_which:"):
            assert c.chat_id is not None
            assert c.message_id is not None
            self.outbox.enqueue_edit(
                f"edit:{row['outbound_key']}", c.chat_id, c.message_id, self.locale.text("interim_cancelled")
            )
        return done

    def _on_its_message(self, key: str, message_id: int | None) -> bool:
        """The press came on the message that carries the button: Telegram's id for it, or, for a send whose outcome
        is unknown, any message of the chat (the button's 128-bit id is on that message alone)."""
        known = self.outbox.message_id(key)
        return known == message_id if known is not None else self.outbox.state(key) == "UNKNOWN"

    # ---- the interim answer -----------------------------------------------------------------------------------------
    def tick(self) -> None:
        """Interim answers that are due, and edits of those whose reading ended; before them, what a held cancel word
        ends."""
        self.cancel_held()
        due = self.conn.execute(
            "SELECT m.* FROM host_message m LEFT JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.kind='attachment' AND m.interim_key IS NULL AND m.answered_at IS NULL "
            "AND m.missed_at IS NULL AND u.update_id IS NULL "
            "AND m.created_at <= ? ORDER BY m.id",
            (self.clock() - self.interim_after,),  # from when the batch closed and its reading began
        ).fetchall()
        for row in due:
            if not self.queue.looked_at(row):  # one that ended sooner gets no interim answer
                self._show(row)
        if self.background:
            self._show_reading()
        shown = self.conn.execute("SELECT * FROM host_message WHERE interim_state='shown'").fetchall()
        for row in shown:
            final = self._final(row)
            if final is not None:
                self._edit(row, final)
            elif self.background:
                self._count(row)

    def _show_reading(self) -> None:
        """A handed-off batch with much left to read in the background. One with a photo or two pages left shows
        nothing, even while it waits behind another file's reading: the model saw them itself (the owner's re-check
        of 2026-12-01)."""
        now = self.clock()
        rows = self.conn.execute(
            # update_id is max(previous + 1, unix time): every batch issued within the window has one at least its
            # start, so the primary key bounds the read (review 1's M10, the final review's I3); CROSS JOIN keeps
            # SQLite from scanning host_message first
            "SELECT m.* FROM host_update u CROSS JOIN host_message m ON m.id = u.host_message_id "
            "WHERE u.update_id >= ? AND u.issued_at >= ? AND m.kind='attachment' AND m.interim_key IS NULL "
            "AND m.cancelled_at IS NULL ORDER BY m.id",
            (int(now - PROGRESS_WINDOW_SECONDS), now - PROGRESS_WINDOW_SECONDS),
        ).fetchall()
        for row in rows:
            units = self._units(row)
            if units.pending > PROGRESS_AT_ONCE:
                self._show(row, units)

    def _units(self, row: sqlite3.Row) -> Units:
        """The batch's background readings as they stand: a unit without a reading is still to be queued before the
        hand-off and for a minute after it, then counts as read when it has a text and as not read otherwise (a
        thin text layer the reader takes as well never counts as read first, so the count never goes back)."""
        issued = self.conn.execute("SELECT issued_at FROM host_update WHERE host_message_id=?", (row["id"],)).fetchone()
        grace_over = issued is not None and self.clock() - float(issued[0]) >= UNQUEUED_GRACE_SECONDS
        rows = self.conn.execute(
            "SELECT u.evidence_id, u.page, u.photo, r.state, r.error, EXISTS (SELECT 1 FROM evidence_text t "
            f"WHERE t.evidence_id = u.evidence_id AND t.page = u.page) AS has_text FROM ({_UNITS}) u "
            "LEFT JOIN reading r ON r.evidence_id = u.evidence_id AND r.page = u.page",
            (row["id"], row["id"]),
        ).fetchall()
        done = failed = pending = stopped = 0
        for unit in rows:
            state = unit["state"]
            if state == "done" or (state is None and grace_over and unit["has_text"]):
                done += 1
            elif state in ("failed", "cancelled") or (state is None and grace_over):
                failed += 1
                stopped += state == "cancelled" and unit["error"] == STOPPED
            else:
                pending += 1
        photos = bool(rows) and all(unit["photo"] for unit in rows)
        return Units(len(rows), done, failed, pending, stopped=stopped, photos=photos)

    def _others_ended(self, host_message_id: int) -> str | None:
        """The batch's files that are no background reading (a recording, a digital PDF): how they ended, as the
        interim answer of 2b-2 says it, or None when each was read (the final review's I1)."""
        states = [
            r["state"]
            for r in self.conn.execute(
                "SELECT j.state FROM host_message_item i LEFT JOIN job j ON j.evidence_id = i.evidence_id "
                "WHERE i.host_message_id = ? AND COALESCE(j.kind, '') != 'image' "
                "AND NOT EXISTS (SELECT 1 FROM scan_page s WHERE s.evidence_id = i.evidence_id)",
                (host_message_id,),
            )
        ]
        if any(state in (None, "failed", "cancelled") for state in states):
            return "interim_unread"
        if any(state in ("queued", "running") for state in states):
            return "interim_later"
        return None

    def _withdraw_progress(self, host_message_id: int) -> None:
        """A progress edit still waiting to go never lands after a newer edit of the mark (the final review's I2)."""
        for (key,) in self.conn.execute(
            "SELECT idempotency_key FROM outbound WHERE idempotency_key LIKE ? AND state IN ('PENDING', 'RETRY_WAIT')",
            (f"interim_progress:{host_message_id}:%",),
        ).fetchall():
            self.outbox.withdraw(str(key))

    def _count(self, row: sqlite3.Row) -> None:
        """The mark's count, edited when more was read, at most every 15 s; its Cancel button stays."""
        key = str(row["interim_key"])
        message_id = self.outbox.message_id(key)
        if message_id is None:
            return  # not sent yet: Telegram's id for it comes in a moment
        if self._edit_refused(int(row["id"])):
            return  # the person deleted the mark: Telegram refuses every edit of it (#99)
        units = self._units(row)
        now = self.clock()
        last = self._progress.get(int(row["id"]))
        if last is None:
            if units.done == 0:
                return
        elif units.done == last[0] or now - last[1] < PROGRESS_EVERY_SECONDS:
            return
        sent = self.conn.execute("SELECT payload FROM outbound WHERE idempotency_key=?", (key,)).fetchone()
        markup = None if sent is None else json.loads(sent[0]).get("reply_markup")
        text = self._reading_text(units)
        self._withdraw_progress(int(row["id"]))
        self.outbox.enqueue_edit(
            f"interim_progress:{row['id']}:{units.done}", int(row["chat_id"]), message_id, text, reply_markup=markup
        )
        self._progress[int(row["id"])] = (units.done, now)

    def _edit_refused(self, host_message_id: int) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM outbound WHERE idempotency_key LIKE ? AND state = 'FAILED' AND last_error = '400' "
                "LIMIT 1",
                (f"interim_progress:{host_message_id}:%",),
            ).fetchone()
            is not None
        )

    def _reading_text(self, units: Units) -> str:
        return self.locale.progress("reading", total=units.total, done=units.done, photos=units.photos)

    def _show(self, row: sqlite3.Row, units: Units | None = None) -> None:
        key = f"interim:{row['id']}"
        action_id = secrets.token_hex(16)  # 128 bits
        text = self.locale.text("interim_listening" if self._listening(int(row["id"])) else "interim_reading")
        if units is not None and units.total > 1:
            text = self._reading_text(units)
            self._progress[int(row["id"])] = (units.done, self.clock())
        markup = {
            "inline_keyboard": [
                [{"text": self.locale.text("cancel_button"), "callback_data": callback_data(action_id)}]
            ]
        }
        button = [(action_id, _CANCEL + str(row["id"]), "")]
        with transaction(self.conn):
            self._send_with_buttons(key, int(row["chat_id"]), text, int(row["message_id"]), markup, button)
            self.conn.execute(
                "UPDATE host_message SET interim_key=?, interim_state='shown' WHERE id=?", (key, row["id"])
            )

    def _final(self, row: sqlite3.Row) -> str | None:
        """What the interim answer says once the reading ended; None while it goes on."""
        if row["cancelled_at"] is not None:
            return "interim_cancelled"
        if not self.queue.looked_at(row):
            return None
        if self.background:
            units = self._units(row)
            if units.pending:
                return None  # read in the background still
            other = self._others_ended(int(row["id"])) if units.total else None
            if other is not None:
                return other
            if units.stopped:  # Cancel after the hand-off, its edit cut short by a crash (#99)
                return "progress_stopped" if units.total > 1 else "interim_cancelled"
            if units.total > 1:
                return "progress_partly" if units.failed else "progress_read"
            if units.failed:
                return "interim_unread"
        states = [record["state"] for record in self._records(int(row["id"]))]
        if any(state in (None, "failed", "cancelled") for state in states):  # None: a kind no reader reads
            return "interim_unread"
        if any(state in ("queued", "running") for state in states):  # ready, yet waiting for what the owner installs
            return "interim_later"
        return "interim_listened" if self._listening(int(row["id"])) else "interim_read"

    def _edit(self, row: sqlite3.Row, final: str) -> None:
        key = str(row["interim_key"])
        if self.outbox.state(key) == "SENDING":
            return  # on its way: Telegram's id for it comes in a moment
        message_id = self.outbox.message_id(key)
        chat_id = int(row["chat_id"])
        with transaction(self.conn):
            self._withdraw_progress(int(row["id"]))
            if message_id is not None:
                self.outbox.enqueue_edit(f"interim_edit:{row['id']}", chat_id, message_id, self._final_text(row, final))
            else:
                self.outbox.withdraw(key)  # one that never left never will; one whose outcome is unknown stays so
                if final == "interim_cancelled":  # nothing Core can edit says the cancel was taken: a reply does
                    self.outbox.enqueue_text(
                        f"cancelled:{row['id']}", chat_id, self.locale.text(final), reply_to=int(row["message_id"])
                    )
            self.conn.execute(
                "UPDATE host_message SET interim_state=? WHERE id=?",
                (final.removeprefix("interim_").removeprefix("progress_"), row["id"]),
            )
            self._progress.pop(int(row["id"]), None)
            self.conn.execute(
                "UPDATE button_action SET used_at=? WHERE outbound_key=? AND used_at IS NULL", (utc_now_iso(), key)
            )

    def _final_text(self, row: sqlite3.Row, final: str) -> str:
        if not final.startswith("progress_"):
            return self.locale.text(final)
        units = self._units(row)
        return self.locale.progress(
            final.removeprefix("progress_"),
            total=units.total,
            done=units.done,
            failed=units.failed,
            photos=units.photos,
        )

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.wake.clear()
            self.tick()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), TICK_SECONDS)

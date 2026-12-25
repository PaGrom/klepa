"""Channel mode (v3 phase 1b-2): the message ledger's misses.

Every member's text OpenClaw read is a ledger row (a host_message, host/intake.py), and a run that answers it closes
it (TurnRegistry.close). A row still open ten minutes on, with no run of it alive, is a miss: Core tells the person,
under their message and in its tab, that it got no answer, once. The owner hears of it from the silence alert
(silence.py), which counts these rows too. Time with the gateway down does not count, nor time the Mac sleeps: the ten
minutes run on the monotonic clock while the gateway runs, and on the wall clock as well. They begin anew with each
gateway; one that keeps crashing would so put the miss off for ever, and twenty minutes of running in all, since the
row's turn died, end it (#762). Recovery (host/replay.py) answers what can still be answered before it is a miss; a
replayed row has ten minutes more.

A miss whose run died with the gateway may sit in a session OpenClaw gave up resuming (it tombstones it after three
failed tries, and then sends only reminders the adapter cancels). Core resets that session, and tells the person their
conversation starts afresh (spec 7, "tombstoned sessions").

An answer whose send failed, while nobody knows whether Telegram has it, or that lost a part, is not given again (#922,
#698). The person gets one line under their message instead (`Ledger.unsure`), which makes no sound and, in the quiet
hours, waits for the morning unless they wrote minutes ago; and none at all when they need none.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from datetime import time as clock_time
from zoneinfo import ZoneInfo

from ..aio import sleep_or_stop
from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..journal import InboundJournal, message_of, thread_of
from ..locale import Locale
from ..recurrence import in_quiet_hours
from ..topics import kept_thread
from .agents import Agents
from .queue import PART_STRIDE

MISS_SECONDS = 600.0
MISS_MOST_SECONDS = 1200.0  # of the gateway running, in all, since its turn died: no more waiting for OpenClaw
TICK_SECONDS = 30.0
AWAKE_SECONDS = 600.0  # who wrote so lately is awake, in the quiet hours too
# a row from before (v2's, at the switchover) is never told: a v2 turn may end with no words, and it was long ago
LOOKBACK_SECONDS = 24 * 3600.0
RESET = "reset_session:"  # host_setting: a session to reset, by its key, until the gateway did
# when a row's ten minutes start: a text's arrival; a batch of files' issue, Core's start of its turn (1b-5)
SINCE = (
    "CASE WHEN m.kind = 'attachment' THEN COALESCE((SELECT MIN(u.issued_at) FROM host_update u "
    "WHERE u.host_message_id = m.id), m.created_at) ELSE m.created_at END"
)


def after_pause(conn: sqlite3.Connection, since: float, now: float) -> None:
    """#345: the time of the owner's pause is not the person's. A turn with no answer that was within its ten minutes
    when the pause began is started once more after Resume, unless its run still lives (the file loop and the replay see
    to that): a batch has what was left of its ten minutes, a text ten from Resume. A text with no run is not touched
    here: OpenClaw may still hold it."""
    took_no_answer = (
        "answered_at IS NULL AND missed_at IS NULL AND cancelled_at IS NULL AND joined_to IS NULL "
        "AND replayed_at IS NULL"
    )
    conn.execute(
        f"UPDATE host_update SET issued_at = issued_at + ? WHERE issued_at > ? AND host_message_id IN "
        f"(SELECT id FROM host_message WHERE kind = 'attachment' AND {took_no_answer})",
        (now - since, since - MISS_SECONDS),
    )
    conn.execute(
        f"UPDATE host_message SET spooled_at = ? WHERE kind = 'text' AND {took_no_answer} "
        "AND MAX(created_at, COALESCE(spooled_at, 0)) > ? "
        "AND EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = host_message.id)",
        (now, since - MISS_SECONDS),
    )


class Ledger:
    def __init__(
        self,
        conn: sqlite3.Connection,
        journal: InboundJournal,
        outbox: Outbox,
        locale: Locale,
        events: EventLog,
        running: Callable[[], bool],
        *,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        miss_after: float = MISS_SECONDS,
        boot: Callable[[], str | None] = lambda: None,
        reset: Callable[[str], Awaitable[bool]] | None = None,
        waits: Callable[[sqlite3.Row], bool] = lambda row: False,
        owes: Callable[..., bool] = lambda row, late=False: False,
        gone: Callable[[sqlite3.Row], bool] = lambda row: False,
        agents: Agents | None = None,
        ran: Callable[[], float] = lambda: 0.0,
        mend: Callable[[], None] = lambda: None,
        quiet: tuple[clock_time, clock_time],
        zone: ZoneInfo,
    ) -> None:
        self.conn = conn
        self.quiet, self.zone = quiet, zone
        self.mend = mend  # what OpenClaw refused for want of a notes folder is answered after all (host/workspaces.py)
        self.ran = ran  # how long the gateway ran since this Core started (Replay.running_time)
        self._open_from: dict[int, float] = {}  # row id -> what it said when the row last had no turn to wait for
        self.agents = agents or Agents()  # #494: a died run's session is on the member's own agent
        self.journal = journal
        self.outbox = outbox
        self.locale = locale
        self.events = events
        self.running = running
        self.clock = clock
        self.mono = mono
        self.miss_after = miss_after
        self.tick_seconds = TICK_SECONDS
        self._first_seen: dict[int, float] = {}  # row id -> monotonic time this Core first saw it open
        self.boot = boot  # the adapter's boot now: a run of another boot died with its gateway
        self.reset = reset  # the gateway's sessions.reset of one session
        self.owes = owes  # an answer to the row is still to come, from the replay or behind its chat's live turn
        self.gone = gone  # Core ran it twice and the gateway died under both: told at once (Replay.gone)
        self.waits = waits  # a text held for its sender's file (#342): its ten minutes start once it goes on

    def sweep(self) -> int:
        """Tell the misses not told yet; how many were told now."""
        if not self.running():
            self._first_seen.clear()
            return 0
        now, mono, boot = self.clock(), self.mono(), self.boot()
        rows = self.conn.execute(  # a batch of files counts from Core's start of its turn, never while it is read
            f"SELECT m.id, m.kind, m.chat_id, m.sender_id, m.message_id, m.source_update_id, m.created_at, m.date, "
            f"{SINCE} AS since, m.replayed_at, EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id "
            "AND r.expires_at > ? AND r.ended_at IS NULL AND (? IS NULL OR r.boot_id = ?)) AS live "
            "FROM host_message m WHERE (m.kind = 'text' OR (m.kind = 'attachment' AND EXISTS (SELECT 1 FROM "
            "host_update u WHERE u.host_message_id = m.id))) AND m.answered_at IS NULL AND m.missed_at IS NULL "
            f"AND m.cancelled_at IS NULL AND m.joined_to IS NULL AND {SINCE} > ? "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1)",
            (now, boot, boot, now - LOOKBACK_SECONDS),
        ).fetchall()
        open_ids = {int(row["id"]) for row in rows}
        self._first_seen = {key: at for key, at in self._first_seen.items() if key in open_ids}
        self._open_from = {key: at for key, at in self._open_from.items() if key in open_ids}
        ran = self.ran()
        missed = 0
        for row in rows:
            if self.waits(row):
                self._first_seen.pop(int(row["id"]), None)
                self._open_from.pop(int(row["id"]), None)
                continue
            seen = self._first_seen.setdefault(int(row["id"]), mono)
            if row["live"] or self.owes(row, late=True):  # it waits for its turn, not for a gateway that lives
                self._open_from.pop(int(row["id"]), None)
            late = ran - self._open_from.setdefault(int(row["id"]), ran) >= MISS_MOST_SECONDS
            if not row["live"] and self.gone(row):
                self._miss(row, now)
                missed += 1
                continue
            if (mono - seen < self.miss_after and not late) or now - float(row["since"]) < self.miss_after:
                continue
            if row["replayed_at"] is not None and now - float(row["replayed_at"]) < self.miss_after:
                continue  # a replay has its own ten minutes
            if row["live"] or self.owes(row, late=late):  # a replay that keeps failing must not put it off
                continue
            self._miss(row, now)
            missed += 1
        return missed

    def _miss(self, row: sqlite3.Row, now: float) -> None:
        thread = thread_of(message_of(self.journal.get(int(row["source_update_id"]))))
        chat, message_id = int(row["chat_id"]), int(row["message_id"])
        died = self._died(int(row["id"]))
        with transaction(self.conn):  # marked and told together: a stop in between would leave the person untold
            self.conn.execute("UPDATE host_message SET missed_at = ? WHERE id = ?", (now, row["id"]))
            if died:  # its session may be tombstoned: start it afresh before the person writes again
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, '1') ON CONFLICT(key) DO NOTHING",
                    (RESET + self.agents.person_key(chat, kept_thread(self.journal.conn, chat, thread)),),
                )
            self.outbox.enqueue_text(
                f"lost:{chat}:{message_id}",
                chat,
                self.locale.text("conversation_reset" if died else "message_lost"),  # it replies: no word of it kept
                reply_to=message_id,
                thread=thread,
            )
        self.events.log("message_lost", {"chat_id": chat})
        self._first_seen.pop(int(row["id"]), None)

    def unsure(self) -> int:
        """Tell the persons whose answer may not have reached them whole (`TurnRegistry.leave`); how many were told now.
        Each failure waits for one look at least: OpenClaw may tell that the answer arrived after all. Nobody is told
        who wrote again since, or got a later answer: they read the chat, and ask for what they miss. The runs keep
        what this needs, so a stop of Core loses nothing; the line's key keeps it to one for a message. At night
        only who wrote minutes ago is told, for they are awake and wait; the others in the morning."""
        now = self.clock()
        if not self.running():
            return 0
        night = in_quiet_hours(datetime.fromtimestamp(now, self.zone), self.quiet, self.zone)
        rows = self.conn.execute(
            "SELECT m.chat_id, m.message_id, m.source_update_id FROM host_run r "
            "JOIN host_message m ON m.id = r.host_message_id WHERE r.send_failed_at > ? AND r.send_failed_at <= ? "
            "AND (r.reply_sent_at IS NULL OR r.reply_sent_at <= r.send_failed_at) "
            "AND m.kind IN ('text', 'attachment') AND m.answered_at IS NOT NULL AND m.missed_at IS NULL "
            # a later run has the message (this one's was opened again), another answer arrived, or the chat went on
            "AND NOT EXISTS (SELECT 1 FROM host_run o WHERE o.run_id != r.run_id AND ("
            "(o.host_message_id = m.id AND (o.registered_at > r.registered_at OR o.reply_sent_at IS NOT NULL)) "
            "OR (o.chat_id = m.chat_id AND o.reply_sent_at > r.send_failed_at))) "
            "AND NOT EXISTS (SELECT 1 FROM host_message n WHERE n.chat_id = m.chat_id AND n.id != m.id "
            "AND n.kind IN ('text', 'attachment') AND n.created_at > r.send_failed_at) AND m.date > ? ORDER BY m.id",
            (now - LOOKBACK_SECONDS, now - self.tick_seconds, now - AWAKE_SECONDS if night else 0),
        ).fetchall()
        told = 0
        for row in rows:
            chat, message_id = int(row["chat_id"]), int(row["message_id"]) % PART_STRIDE
            told += self.outbox.enqueue_text(
                f"unsure:{chat}:{message_id}",
                chat,
                self.locale.text("answer_unsure"),
                reply_to=message_id,
                thread=thread_of(message_of(self.journal.get(int(row["source_update_id"])))),
                silent=True,
            )
        if told:
            self.events.log("answer_unsure_told", {"messages": told})
        return told

    def _died(self, row_id: int) -> bool:
        """A run of the row died with its gateway: it never ended, and its boot is not the gateway's now."""
        boot = self.boot()
        if boot is None or self.reset is None:
            return False
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND ended_at IS NULL AND boot_id != ?", (row_id, boot)
        ).fetchone()
        return found is not None

    def _talking(self, key: str) -> bool:
        """A run of the session's chat is live."""
        parts = key.split(":")  # agent:<agent>:telegram:direct:<chat>..., as Agents.person_key makes it
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE chat_id = ? AND ended_at IS NULL AND expires_at > ? AND boot_id = ?",
            (int(parts[4]), self.clock(), self.boot()),
        ).fetchone()
        return found is not None

    async def reset_sessions(self) -> None:
        """Reset the sessions of misses whose run died; one the gateway did not reset is tried at the next tick, after
        a restart of Core too: the person was told that the conversation starts afresh (#298)."""
        if self.reset is None or not self.running():
            return
        marks = self.conn.execute(
            "SELECT key FROM host_setting WHERE substr(key, 1, ?) = ? ORDER BY key", (len(RESET), RESET)
        ).fetchall()
        for (mark,) in marks:
            key = str(mark).removeprefix(RESET)
            if self._talking(key):
                continue  # never under a turn of theirs
            if await self.reset(key):
                self.conn.execute("DELETE FROM host_setting WHERE key = ?", (mark,))
                self.events.log("session_reset", None)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.running():
                self.mend()  # first: nobody is told lost what can be answered
            self.sweep()
            self.unsure()
            await self.reset_sessions()
            await sleep_or_stop(stop, self.tick_seconds)

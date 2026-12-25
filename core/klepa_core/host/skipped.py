"""What waited longer than a day is not answered, whatever made it wait. This is the one place of that rule: when the
owner presses Resume (#323, the owner, 2026-12-22), when the gateway is back by itself after the Mac was off or asleep
for days (#714), and before anybody starts what waited (`Replay.skip_too_old`). To a person they are one thing.

Nobody wants an answer to last week's question, and a person who got none must not wait for it. So Resume marks those
messages as told, in the transaction that ends a pause, and gives each person concerned one line for all of them, in
Klepa's own tab. It names nothing of what they wrote. What was written in the last day is answered as ever. By the
message's age alone, not a pause's: the gateway may have been away before the owner pressed Pause, or without it.

The line waits in the outbox until the quiet hours are over, so no restart loses it. When the person also gets an answer
before that, to a message of the last day or to one they write in the night, it goes first: at once.

By itself (`sweep`) it goes before anything Core would answer, at each look of the replay and of the file loop, for a
Mac's sleep is no start of anything. Whatever is open for over a day has no other way to an answer or a word: the
replay and the ledger look a day back. A turn cut by the gateway's death has the time OpenClaw gets to deliver what it
left. Messages from before the first such look are passed over: nobody is to hear now of what was given up weeks ago.

Files are kept, read and filed as any other: only their turn, and with it the answer, is left out. One still being read
has its turn when it is, with the words that belong to it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, time
from time import monotonic
from zoneinfo import ZoneInfo

from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..journal import InboundJournal, message_of, thread_of
from ..locale import Locale
from ..recurrence import in_quiet_hours, quiet_end
from ..topics import kept_thread
from .agents import Agents
from .ledger import LOOKBACK_SECONDS, RESET

OLD_SECONDS = 24 * 3600.0
KEY = "skipped:"
SINCE_KEY = "skipped_since"  # host_setting: when Core first looked by itself here
_OPEN = (
    "FROM host_message m WHERE m.kind IN ('text', 'attachment') AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
    "AND m.missed_at IS NULL AND m.joined_to IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1)"
)
# At Resume, of those: one that waits for its replay or had a run in vain, whenever that was; one of the ledger's day
# before the pause began; or a file whose turn is still to come. An old text with none of these is from before channel
# mode, and was given up long ago
_AT_RESUME = (
    " AND (m.spooled_at IS NOT NULL OR m.created_at > ? "
    "OR EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) "
    "OR (m.kind = 'attachment' AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id)))"
)
RUN_SECONDS = 600.0  # a turn cut by the Mac's sleep goes on after it, if it does, within this of the Mac's own time


class Skipped:
    def __init__(
        self,
        conn: sqlite3.Connection,
        journal: InboundJournal,
        outbox: Outbox,
        locale: Locale,
        events: EventLog,
        quiet: tuple[time, time],
        zone: ZoneInfo,
        agents: Agents | None = None,
        read: Callable[[sqlite3.Row], bool] = lambda row: True,
        boot: Callable[[], str | None] = lambda: None,
        goes_with_files: Callable[[sqlite3.Row], bool] = lambda row: False,
    ) -> None:
        self.conn = conn
        self.journal = journal
        self.outbox = outbox  # the family bot's
        self.locale = locale
        self.events = events
        self.quiet = quiet
        self.zone = zone
        self.agents = agents or Agents()
        self.boot = boot  # the gateway's now: a run of another died with it, and answers nothing
        self.mono: Callable[[], float] = monotonic
        self._cut: dict[int, float] = {}  # an old message whose turn never ended, by when (monotonic) it was first seen
        self.settled: Callable[[], bool] = lambda: True  # what a dead gateway left went out by now (Replay.window_over)
        self.goes_with_files = goes_with_files  # a file's turn still to come takes the text
        self.read = read  # a batch's files are read (HostQueue.read_ended): one that is not has its turn when they are

    def sweep(self, now: float) -> int:
        """The gateway runs, and nobody pressed anything (#714): how many messages are skipped."""
        first = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (SINCE_KEY,)).fetchone()
        if first is None:
            self.conn.execute("INSERT INTO host_setting(key, value) VALUES (?, ?)", (SINCE_KEY, str(now)))
            return 0
        came = (float(first[0]),)
        old = f"SELECT 1 {_OPEN} AND m.created_at > ? AND m.date <= ? LIMIT 1"
        if self.conn.execute(old, (*came, now - OLD_SECONDS)).fetchone() is None:
            self._cut.clear()
            return 0
        with transaction(self.conn):
            return self._skip(now, " AND m.created_at > ?", came, by_itself=True)

    def at_resume(self, since: float, now: float) -> int:
        """In Resume's transaction, before anything that waited gets new time; how many messages are skipped. `since`:
        when the pause began, or now without one."""
        return self._skip(now, _AT_RESUME, (since - LOOKBACK_SECONDS,))

    def _skip(self, now: float, which: str, params: tuple[float, ...], *, by_itself: bool = False) -> int:
        boot = self.boot()
        rows = self.conn.execute(
            "SELECT m.*, m.date > ? AS fresh, EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id "
            "AND r.ended_at IS NULL AND r.expires_at > ? AND (? IS NULL OR r.boot_id = ?)) AS live, "
            "EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL) AS cut, "
            "EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL "
            "AND r.boot_id = ?) AS here, "
            "EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) AS ran "
            f"{_OPEN}{which} ORDER BY m.id",
            (now - OLD_SECONDS, now, boot, boot, boot, *params),
        ).fetchall()
        old: list[sqlite3.Row] = []
        answered: set[int] = set()  # the chats that get an answer now: their line goes before it, at any hour
        for row in sorted(rows, key=lambda row: row["kind"] != "attachment"):  # files first: their words go as they do
            if self._answered_still(row, now, by_itself):
                answered.add(int(row["chat_id"]))
                continue
            if by_itself and row["cut"] and self._may_end(row):
                continue
            old.append(row)
            self._reset_if_cut(row)
            self.conn.execute(
                "UPDATE host_message SET missed_at = ? WHERE (id = ? OR joined_to = ?) AND answered_at IS NULL",
                (now, row["id"], row["id"]),
            )
        self._tell({int(row["chat_id"]) for row in old}, answered, now)
        if old:
            people = len({int(row["chat_id"]) for row in old})
            self.events.log("messages_skipped", {"messages": len(old), "people": people})
        return len(old)

    def _answered_still(self, row: sqlite3.Row, now: float, by_itself: bool) -> bool:
        """The message is of the last day, a turn answers it right now, or one is to come: of a file still being read,
        with the words that belong to it. A file read only lately has its turn too, for nobody pressed Resume between
        its reading and its turn; and so has a text OpenClaw was just given, for one written a day ago may reach it only
        now."""
        with_files = row["kind"] == "text" and self.goes_with_files(row)  # asked of each: it remembers a comment again
        if row["fresh"] or row["live"] or with_files:
            return True
        if row["kind"] == "attachment":
            return not self.read(row) or (by_itself and self._read_lately(row, now))
        given = row["spooled_at"] is None and not row["ran"] and float(row["created_at"]) > now - OLD_SECONDS
        return by_itself and given

    def _read_lately(self, row: sqlite3.Row, now: float) -> bool:
        found = self.conn.execute(
            "SELECT 1 FROM host_message_item i JOIN job j ON j.evidence_id = i.evidence_id "
            "WHERE i.host_message_id = ? AND j.ended_at > ? LIMIT 1",
            (row["id"], now - OLD_SECONDS),
        ).fetchone()
        return found is not None

    def _may_end(self, row: sqlite3.Row) -> bool:
        """Its turn never ended, and its answer may still come: of a gateway that died, while OpenClaw delivers what
        that left; of the present one, which slept with the Mac, for some minutes of the Mac's own time."""
        if not row["here"]:
            return not self.settled()
        return self.mono() - self._cut.setdefault(int(row["id"]), self.mono()) < RUN_SECONDS

    def _tell(self, people: set[int], answered: set[int], now: float) -> None:
        moment = datetime.fromtimestamp(now, self.zone)
        night = quiet_end(moment, self.quiet, self.zone) if in_quiet_hours(moment, self.quiet, self.zone) else None
        for chat in sorted(people):
            if self._told_lately(chat, now):
                continue
            self.outbox.enqueue_text(  # in no tab by name: the last message's may be gone, and this is their only word
                f"{KEY}{chat}:{int(now)}",
                chat,
                self.locale.text("skipped"),
                not_before=None if night is None or chat in answered else night.timestamp(),
            )

    def _told_lately(self, chat_id: int, now: float) -> bool:
        """A line of the last day stands for these too: the owner may press Resume again and again."""
        prefix = f"{KEY}{chat_id}:"
        return any(
            int(str(key).removeprefix(prefix)) > now - OLD_SECONDS
            for (key,) in self.conn.execute(
                "SELECT idempotency_key FROM outbound WHERE chat_id = ? AND substr(idempotency_key, 1, ?) = ?",
                (chat_id, len(prefix), prefix),
            )
        )

    def wrote(self, chat_id: int) -> None:
        """The person writes before the quiet hours are over: their line goes now, before the answer."""
        held = self.conn.execute(
            "SELECT idempotency_key FROM outbound WHERE chat_id = ? AND state = 'PENDING' "
            "AND next_attempt_at IS NOT NULL AND attempts = 0 AND substr(idempotency_key, 1, ?) = ?",
            (chat_id, len(KEY), KEY),
        ).fetchall()
        for (key,) in held:
            self.outbox.release(str(key))

    def _reset_if_cut(self, row: sqlite3.Row) -> None:
        """A turn that died with its gateway may have left a session OpenClaw gave up: it starts afresh, as after a
        message told lost (host/ledger.py). Not when the person was answered since."""
        cut = self.conn.execute(
            "SELECT 1 FROM host_run r WHERE r.host_message_id = ? AND r.ended_at IS NULL AND NOT EXISTS (SELECT 1 "
            "FROM host_run a WHERE a.chat_id = r.chat_id AND a.succeeded = 1 AND a.registered_at > r.registered_at)",
            (row["id"],),
        ).fetchone()
        if cut is None or row["source_update_id"] is None:
            return
        chat, thread = int(row["chat_id"]), thread_of(message_of(self.journal.get(int(row["source_update_id"]))))
        self.conn.execute(
            "INSERT INTO host_setting(key, value) VALUES (?, '1') ON CONFLICT(key) DO NOTHING",
            (RESET + self.agents.person_key(chat, kept_thread(self.journal.conn, chat, thread)),),
        )

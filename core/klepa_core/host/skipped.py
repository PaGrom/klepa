"""What waited longer than a day when the owner presses Resume is not answered (#323, the owner, 2026-12-22).

Nobody wants an answer to last week's question, and a person who got none must not wait for it. So Resume marks those
messages as told, in the transaction that ends a pause, and gives each person concerned one line for all of them, in
Klepa's own tab. It names nothing of what they wrote. What was written in the last day is answered as ever. By the
message's age alone, not a pause's: the gateway may have been away before the owner pressed Pause, or without it.

The line waits in the outbox until the quiet hours are over, so no restart loses it. When the person also gets an answer
before that, to a message of the last day or to one they write in the night, it goes first: at once.

Files are kept, read and filed as any other: only their turn, and with it the answer, is left out. One still being read
has its turn when it is, with the words that belong to it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, time
from zoneinfo import ZoneInfo

from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..journal import InboundJournal, message_of, thread_of
from ..locale import Locale
from ..recurrence import in_quiet_hours, quiet_end
from .agents import Agents
from .ledger import LOOKBACK_SECONDS, RESET

OLD_SECONDS = 24 * 3600.0
KEY = "skipped:"
# A person's message still open: one that waits for its replay or had a run in vain, whenever that was; one of the
# ledger's day before the pause began; or a file whose turn is still to come. An old text with none of these is from
# before channel mode, and was given up long ago
_OPEN = (
    "FROM host_message m WHERE m.kind IN ('text', 'attachment') AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
    "AND m.missed_at IS NULL AND m.joined_to IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1) "
    "AND (m.spooled_at IS NOT NULL OR m.created_at > ? "
    "OR EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) "
    "OR (m.kind = 'attachment' AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id)))"
)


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
        self.goes_with_files = goes_with_files  # a file's turn still to come takes the text
        self.read = read  # a batch's files are read (HostQueue.read_ended): one that is not has its turn when they are

    def at_resume(self, since: float, now: float) -> int:
        """In Resume's transaction, before anything that waited gets new time; how many messages are skipped. `since`:
        when the pause began, or now without one."""
        boot = self.boot()
        rows = self.conn.execute(
            "SELECT m.*, m.date > ? AS fresh, EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id "
            "AND r.ended_at IS NULL AND r.expires_at > ? AND (? IS NULL OR r.boot_id = ?)) AS live "
            f"{_OPEN} ORDER BY m.id",
            (now - OLD_SECONDS, now, boot, boot, since - LOOKBACK_SECONDS),
        ).fetchall()
        left: set[int] = set()
        old: list[sqlite3.Row] = []
        for row in sorted(rows, key=lambda row: row["kind"] != "attachment"):  # files first: their words go as they do
            # an old one a turn answers right now is left to it, and a file still being read has its turn when it is
            waits = not self.read(row) if row["kind"] == "attachment" else self.goes_with_files(row)
            if row["fresh"] or row["live"] or waits:
                left.add(int(row["id"]))
                continue
            old.append(row)
            self._reset_if_cut(row)
            self.conn.execute(
                "UPDATE host_message SET missed_at = ? WHERE (id = ? OR joined_to = ?) AND answered_at IS NULL",
                (now, row["id"], row["id"]),
            )
        answered = {int(row["chat_id"]) for row in rows if int(row["id"]) in left}
        moment = datetime.fromtimestamp(now, self.zone)
        night = quiet_end(moment, self.quiet, self.zone) if in_quiet_hours(moment, self.quiet, self.zone) else None
        people = {int(row["chat_id"]) for row in old}
        for chat in sorted(people):
            if self._told_lately(chat, now):
                continue
            self.outbox.enqueue_text(  # in no tab by name: the last message's may be gone, and this is their only word
                f"{KEY}{chat}:{int(now)}",
                chat,
                self.locale.text("skipped"),
                not_before=None if night is None or chat in answered else night.timestamp(),
            )
        if old:
            self.events.log("messages_skipped", {"messages": len(old), "people": len(people)})
        return len(old)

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
        thread = thread_of(message_of(self.journal.get(int(row["source_update_id"]))))
        self.conn.execute(
            "INSERT INTO host_setting(key, value) VALUES (?, '1') ON CONFLICT(key) DO NOTHING",
            (RESET + self.agents.person_key(int(row["chat_id"]), thread),),
        )

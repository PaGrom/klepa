"""Turns of the host (spec 4.5): a turn starts only when it answers a message the host was given.

A registration pairs a runId with one issued message. The host may start a turn again under the same runId (a
continuation, or recovery after a restart); that is allowed only while the paired message still has no answer.
The report that before_prompt_build ran is kept per run, and a turn without it is refused.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from ..db import transaction
from ..topics import CHAT, topic_purpose
from .agents import MAIN, Agents
from .queue import FRAGMENT_CHARS, HostQueue

TURN_TTL_SECONDS = 600.0  # a registration is short-lived (spec 4.5)
JOB_PREFIX = "job-"  # channel mode: Core's background jobs through the agent RPC (1b-4)
REPLAY_PREFIX = "replay-"  # Core's own replay of a person's message (host/replay.py): its run id and idempotency key
KEEP_RUNS_SECONDS = 7 * 24 * 3600


def say_key(host_message_id: int) -> str:
    """The gateway's session of one reminder message's turn (2026-12-18): apart from the reader's jobs, whose sessions
    the reader deletes before each unit while this one may still run, and deleted after it by the voice."""
    return f"agent:main:klepa-say:{host_message_id}"


def job_key(host_message_id: int) -> str:
    """The gateway's session of one background job: its own, deleted after it (spec §11)."""
    return f"agent:main:klepa-job:{host_message_id}"


class Prompt(NamedTuple):
    """What before_agent_run reports of its prompt, the text of the turn's message: its SHA-256 and its length in
    UTF-16 code units."""

    sha256: str
    units: int


@dataclass(frozen=True)
class Turn:
    registered: bool
    reason: str  # "registered" or "repeated", else why the turn was refused
    host_message_id: int | None = None
    probe: bool = False  # the hook probe: blocked on purpose
    model_probe: bool = False  # the model probe: goes to the model


def session_of(session_key: object, peer: int | None) -> bool:
    """agent:<agent>:telegram:direct:<peer> (spike report, point 14), where the peer is the sender's stand-in."""
    parts = session_key.split(":") if isinstance(session_key, str) else []
    return (
        peer is not None
        and len(parts) == 5
        and parts[0] == "agent"
        and parts[2:4] == ["telegram", "direct"]
        and parts[4] == str(peer)
    )


def channel_session_of(session_key: object, sender: int | None, agent: str = MAIN) -> bool:
    """Channel mode (v3): OpenClaw's session of the sender's own private chat on the sender's agent (#494),
    agent:<agent>:telegram:direct:<id>, or of one of its topics, agent:<agent>:telegram:direct:<id>:thread:<id>:<topic>
    (the phase-1b live capture). Once a member has an agent of their own, main's session of their chat is not theirs."""
    parts = session_key.split(":") if isinstance(session_key, str) else []
    if sender is None or parts[:4] != ["agent", agent, "telegram", "direct"] or parts[4:5] != [str(sender)]:
        return False
    if len(parts) == 5:
        return True
    return len(parts) == 8 and parts[5] == "thread" and parts[6] == str(sender) and parts[7].isdigit()


def _thread_of(session_key: object) -> int | None:
    parts = session_key.split(":") if isinstance(session_key, str) else []
    return int(parts[7]) if len(parts) == 8 and parts[7].isdigit() else None


class TurnRegistry:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        *,
        clock: Callable[[], float] = time.time,
        channel: bool = False,
        topics: sqlite3.Connection | None = None,
        agents: Agents | None = None,
    ) -> None:
        self.conn = conn
        self.agents = agents or Agents()  # #494: each member's own OpenClaw agent
        self.queue = queue
        self.clock = clock
        self.topics = topics  # the database of Klepa's topics (beside the inbound journal, not core.db)
        self.channel = channel  # v3: hook ids are real Telegram ids, and the session is OpenClaw's own
        conn.execute(
            "DELETE FROM host_run WHERE COALESCE(registered_at, prompt_built_at, 0) < ?",
            (clock() - KEEP_RUNS_SECONDS,),
        )
        conn.execute("DELETE FROM host_tool_call WHERE run_id NOT IN (SELECT run_id FROM host_run)")  # 2a's minor
        conn.execute("DELETE FROM host_tool_effect WHERE done_at < ?", (clock() - KEEP_RUNS_SECONDS,))

    def prompt_built(
        self, run_id: str, boot_id: str, chat_id: int | None, sender_id: int | None, *, resumed: bool = False
    ) -> None:
        if resumed and self.channel:
            # OpenClaw names a resumed run by its message's id, which each chat counts on its own: an old run of that
            # id, of another chat or over, gives it up (1b-2b)
            self.conn.execute(
                "DELETE FROM host_run WHERE run_id = ? AND (chat_id IS NOT ? OR ended_at IS NOT NULL)",
                (run_id, chat_id),
            )
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET boot_id=excluded.boot_id, prompt_built_at=excluded.prompt_built_at",
            (run_id, boot_id, chat_id, sender_id, self.clock()),
        )

    def start(
        self,
        run_id: str,
        boot_id: str,
        chat_id: int | None,
        sender_id: int | None,
        session_key: object,
        prompt: Prompt | None = None,
        *,
        resumed: bool = False,
    ) -> Turn:
        job = False
        if sender_id is None or chat_id is None:  # the agent RPC's hooks name no sender, and in a topic no chat either
            person = self.replay_person(run_id, chat_id, sender_id)
            if person is None and sender_id is None and chat_id is None:  # or Core's background job (1b-4)
                person = self.job_person(run_id, session_key)
                job = person is not None
            if person is not None:
                chat_id, sender_id = person
        if sender_id is None:
            return Turn(False, "no_sender")
        if chat_id != sender_id:
            return Turn(False, "not_private")
        if job:  # job_person matched the run to its own job session
            own = True
        elif self.channel:
            own = channel_session_of(session_key, sender_id, self.agents.of(sender_id))
        else:
            own = session_of(session_key, self.queue.peers.host_id(sender_id))
        if not own:
            return Turn(False, "session")
        if self.channel and self._service_topic(session_key, chat_id):
            return Turn(False, "topic")  # the System tab has no turn, whatever before_dispatch did (spec, the gate)
        now = self.clock()
        with transaction(self.conn):
            run = self.conn.execute("SELECT * FROM host_run WHERE run_id=?", (run_id,)).fetchone()
            if run is None or run["prompt_built_at"] is None:
                return Turn(False, "no_prompt_build")
            if run["chat_id"] != chat_id or run["sender_id"] != sender_id:
                return Turn(False, "run_mismatch")
            if run["host_message_id"] is not None:
                message = self.conn.execute(
                    "SELECT kind, answered_at, missed_at FROM host_message WHERE id=?", (run["host_message_id"],)
                ).fetchone()
                if message is None or message["answered_at"] is not None or message["missed_at"] is not None:
                    return Turn(False, "answered")  # told lost: the person sends it again (#313)
                self.conn.execute(  # a run admitted again is live again (a replay whose RPC call timed out)
                    "UPDATE host_run SET boot_id=?, expires_at=?, ended_at=NULL, succeeded=NULL WHERE run_id=?",
                    (boot_id, now + TURN_TTL_SECONDS, run_id),
                )
                kind = message["kind"]
                return Turn(True, "repeated", int(run["host_message_id"]), kind == "probe", kind == "model_probe")
            # A message is busy only with a live turn of this boot: a boot is a gateway process, and a turn of a process
            # that died is gone, so the new process's run of it (spec 4.5, scenario 32) takes the message.
            busy = {
                int(row[0])
                for row in self.conn.execute(
                    "SELECT host_message_id FROM host_run WHERE host_message_id IS NOT NULL AND expires_at > ? "
                    "AND boot_id = ?",
                    (now, boot_id),
                )
            }
            waiting = self.queue.unanswered(chat_id, sender_id, exclude=busy)
            if resumed and self.channel:
                waiting = self._resumable(waiting, run_id, boot_id)
                if not waiting:
                    return Turn(False, "resume_unmatched")
            if not waiting:
                return Turn(False, "no_issued_message")
            taken = 0 if resumed and self.channel else self._taken(waiting, prompt)
            if taken is None:
                return Turn(False, "prompt_unmatched")
            message = waiting[taken]
            self.conn.execute(
                "UPDATE host_run SET boot_id=?, host_message_id=?, registered_at=?, expires_at=? WHERE run_id=?",
                (boot_id, message["id"], now, now + TURN_TTL_SECONDS, run_id),
            )
            kind = message["kind"]
            return Turn(True, "registered", int(message["id"]), kind == "probe", kind == "model_probe")

    def _resumable(self, waiting: list[sqlite3.Row], run_id: str, boot_id: str) -> list[sqlite3.Row]:
        """The row OpenClaw's resume of a cut turn answers (1b-2b): the one of the message whose id the run has, else
        the one row of the session whose run died with an older gateway (OpenClaw gives some resumes a new id)."""
        texts = [row for row in waiting if row["kind"] == "text"]
        mine = [row for row in texts if str(row["message_id"]) == run_id]
        if mine:
            return mine
        died = [
            row
            for row in texts
            if self.conn.execute(
                "SELECT 1 FROM host_run WHERE host_message_id = ? AND ended_at IS NULL AND boot_id != ?",
                (row["id"], boot_id),
            ).fetchone()
        ]
        return died if len(died) == 1 else []

    def _taken(self, waiting: list[sqlite3.Row], prompt: Prompt | None) -> int | None:
        """Which waiting message a turn answers: the first whose text its prompt is; else the last of a long text's
        fragments it joins (the gateway's own rule: a text of 4000 characters or more and the message of the next id);
        else, as a turn whose prompt Core cannot tell, the oldest. Only messages whose digests Core has count, from the
        oldest on: one served before Core restarted runs before the later ones (the review's I1)."""
        if self.channel:
            return self._channel_taken(waiting, prompt)
        if prompt is None:
            return 0
        known: list[tuple[sqlite3.Row, list[tuple[str, int]]]] = []
        for row in waiting:
            digests = self.queue.digests.get(int(row["id"]))
            if digests is None:
                break
            known.append((row, digests))
        for index, (_, digests) in enumerate(known):
            if any(sha == prompt.sha256 for sha, _ in digests):
                return index
        for first, (row, digests) in enumerate(known):
            for units in {units for _, units in digests if units >= FRAGMENT_CHARS}:
                previous = row
                for index in range(first + 1, len(known)):
                    following, more = known[index]
                    if int(following["message_id"]) != int(previous["message_id"]) + 1 or len(more) != 1:
                        break
                    units += more[0][1]
                    if units == prompt.units:
                        return index
                    previous = following
        return 0

    def _channel_taken(self, waiting: list[sqlite3.Row], prompt: Prompt | None) -> int | None:
        """Channel mode: nothing serves an open row again, so a run takes the row whose text its prompt is, wherever it
        stands. Never an older row only because Core forgot its digest in a restart (the final review of 1b-2, C1):
        the digest comes back from the journal. Else the newest, which a prompt OpenClaw joined from several texts
        most likely answers; but not a prompt no longer than one of the texts, which is another message's (one whose
        dispatch Core missed), and never a spooled row, which is its own message's or the replay's (1b-2b review)."""
        longest = 0
        for index, row in enumerate(waiting):
            digests = self.queue.channel_digests(row)
            if prompt is not None and any(sha == prompt.sha256 for sha, _ in digests):
                return index
            longest = max([longest, *(units for _, units in digests)])
        if prompt is not None and prompt.units <= longest:
            return None
        loose = [index for index, row in enumerate(waiting) if row["spooled_at"] is None]
        return loose[-1] if loose else None

    def mark_forwarded(self, run_id: str) -> None:
        """Channel mode: the run was told its message is forwarded. The row then holds no words of the person's own,
        for later runs too, whether or not this run called a tool (the final review of 1b-2, I2)."""
        self.conn.execute(
            "UPDATE host_message SET forwarded = 1 WHERE id = (SELECT host_message_id FROM host_run WHERE run_id = ?)",
            (run_id,),
        )

    def replay_person(self, run_id: str, chat_id: int | None, sender_id: int | None = None) -> tuple[int, int] | None:
        """The chat and person a replay Core registered is for (1b-2b): the agent RPC's runs carry no sender of their
        own, and in a topic no chat (the test Klepa, 2026-12-15). A chat or sender the hooks do name must be the
        replay's; a chat that is no member's id is not seen here (the adapter reads it as none). The session the run is
        on is checked against the person as for any turn."""
        if not self.channel or not run_id.startswith(REPLAY_PREFIX):
            return None
        row = self.conn.execute(  # a person's message: never a background unit's (1b-4)
            "SELECT r.chat_id, r.sender_id FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE r.run_id = ? AND m.kind NOT IN ('probe', 'model_probe', 'reading')",
            (run_id,),
        ).fetchone()
        if row is None or row[0] is None or row[1] is None:
            return None
        if chat_id not in (None, int(row[0])) or sender_id not in (None, int(row[1])):
            return None
        return int(row[0]), int(row[1])

    def job_person(self, run_id: str, session_key: object) -> tuple[int, int] | None:
        """Channel mode (1b-4): the reader peer a background job Core registered is for, as (chat, sender). The agent
        RPC's hooks name neither, so only Core's own registration of a `job-` run on a background unit counts, and only
        on that unit's own session."""
        if not self.channel or not run_id.startswith(JOB_PREFIX):
            return None
        row = self.conn.execute(
            "SELECT r.chat_id, r.sender_id, r.host_message_id FROM host_run r "
            "JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? AND m.kind = 'reading'",
            (run_id,),
        ).fetchone()
        keys = (job_key(int(row[2])), self.say_key(int(row[2]))) if row is not None else ()
        if row is None or row[0] is None or row[1] is None or session_key not in keys:
            return None
        return int(row[0]), int(row[1])

    def say_key(self, host_message_id: int) -> str:
        """The session of a reminder message's words, on its recipient's agent (#494)."""
        row = self.conn.execute(
            "SELECT person_id FROM reminder_words WHERE host_message_id = ?", (host_message_id,)
        ).fetchone()
        return self.agents.say_key(host_message_id, str(row[0]) if row is not None else None)

    def preregister(self, run_id: str, boot_id: str, host_message_id: int) -> None:
        """Channel mode: Core's replay of a row, registered before the agent RPC starts it, so nothing else claims the
        row meanwhile and the run is admitted on the person's session without a sender (1b-2b)."""
        now = self.clock()
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, registered_at, expires_at) "
            "SELECT ?, ?, chat_id, sender_id, id, ?, ? FROM host_message WHERE id = ?",
            (run_id, boot_id, now, now + TURN_TTL_SECONDS, host_message_id),
        )

    def ended(self, run_id: str) -> None:
        """Channel mode: the run is over, whatever it did; a blocked one is no longer live for its row (1b-2b)."""
        self.conn.execute(
            "UPDATE host_run SET ended_at = COALESCE(ended_at, ?), succeeded = COALESCE(succeeded, 0) WHERE run_id = ?",
            (self.clock(), run_id),
        )

    def reply_sent(self, run_id: str) -> None:
        """Channel mode (1b-7a, F3): Telegram took the run's reply; the first send is the one that counts."""
        self.conn.execute(
            "UPDATE host_run SET reply_sent_at = ? WHERE run_id = ? AND reply_sent_at IS NULL", (self.clock(), run_id)
        )

    def asked(self, run_id: str) -> tuple[int, int] | None:
        """The chat and Telegram id of the person's message a run answers (1b-8: its quick answers are offered for
        it)."""
        row = self.conn.execute(
            "SELECT m.chat_id, m.message_id FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE r.run_id = ?",
            (run_id,),
        ).fetchone()
        return None if row is None or row[0] is None or row[1] is None else (int(row[0]), int(row[1]))

    def telegram_message(self, host_message_id: int | None) -> int | None:
        """The Telegram id of the message a run answers: its reply quotes it (1b-7a, F2)."""
        if host_message_id is None:
            return None
        row = self.conn.execute("SELECT message_id FROM host_message WHERE id = ?", (host_message_id,)).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None

    def reopen(self, run_id: str) -> int | None:
        """Channel mode: OpenClaw failed to send the run's reply, so the rows its end closed have no answer (1b-2b).
        The run keeps it, so its reply or end coming later (resent, or read first) closes nothing. The id of the
        reopened message, or None when the run closed none."""
        self.conn.execute(
            "UPDATE host_run SET send_failed_at = COALESCE(send_failed_at, ?), ended_at = COALESCE(ended_at, ?), "
            "succeeded = 0 WHERE run_id = ?",
            (self.clock(), self.clock(), run_id),
        )
        row = self.conn.execute(
            "SELECT m.id FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? "
            "AND m.kind IN ('text', 'attachment') AND m.answered_at IS NOT NULL AND m.missed_at IS NULL",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        message = int(row[0])
        self.conn.execute(
            "UPDATE host_message SET answered_at = NULL WHERE id = ? OR joined_to = ?", (message, message)
        )
        return message

    def replied(self, run_id: str, ok: bool) -> tuple[str, int] | None:
        """A turn that reached the model replied, with the model's answer or with its error: the kind and the id of the
        message it answers, or None for a run Core never saw."""
        self.conn.execute(  # a reply whose send already failed is no success (1b-2b re-review)
            "UPDATE host_run SET ended_at=?, succeeded = CASE WHEN send_failed_at IS NULL THEN ? ELSE 0 END, "
            "reached_model_at = COALESCE(reached_model_at, ?) WHERE run_id=?",
            (self.clock(), int(ok), self.clock(), run_id),
        )
        row = self.conn.execute(
            "SELECT m.kind, m.id FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id=?",
            (run_id,),
        ).fetchone()
        return None if row is None else (str(row["kind"]), int(row["id"]))

    def answered(self, run_id: str) -> bool:
        """The message the run claimed is answered already."""
        row = self.conn.execute(
            "SELECT m.answered_at FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ?",
            (run_id,),
        ).fetchone()
        return row is not None and row[0] is not None

    def close(self, run_id: str, ok: bool = True) -> int | None:
        """Channel mode (v3): OpenClaw sent the run's answer to Telegram itself, or the run ended with none to send. Its
        message and the parts joined to it are answered and the run is over; the id of its message, or None for a run
        that claimed none. A probe's or a reading's message is the supervisor's and the reader's to settle."""
        now = self.clock()
        self.conn.execute(
            "UPDATE host_run SET ended_at = COALESCE(ended_at, ?), succeeded = COALESCE(succeeded, ?) WHERE run_id = ?",
            (now, int(ok), run_id),
        )
        row = self.conn.execute(
            "SELECT m.id FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? "
            "AND m.kind NOT IN ('probe', 'model_probe', 'reading') AND r.send_failed_at IS NULL",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        message = int(row[0])
        self.conn.execute(
            "UPDATE host_message SET answered_at = ? WHERE (id = ? OR joined_to = ?) AND answered_at IS NULL",
            (now, message, message),
        )
        return message

    def reply_target(self, chat_id: int) -> tuple[int, int] | None:
        """The person's message the newest live turn in a chat answers, as (its host_message id, its message id): an
        answer the host sends without a target replies to it (the owner's check of 2026-12-01: the gateway's queued
        turns reply to nothing). None for a probe's or a reading's turn, or without one."""
        active = self.active_message(chat_id)
        if active is None:
            return None
        row = self.conn.execute(
            "SELECT message_id FROM host_message WHERE id=? AND kind NOT IN ('probe', 'model_probe', 'reading')",
            (active,),
        ).fetchone()
        return None if row is None else (active, int(row[0]))

    def active_message(self, chat_id: int) -> int | None:
        """The issued message of the newest live turn in a chat: the host's writing there answers it."""
        row = self.conn.execute(
            "SELECT host_message_id FROM host_run WHERE chat_id=? AND host_message_id IS NOT NULL AND expires_at > ? "
            "ORDER BY registered_at DESC LIMIT 1",
            (chat_id, self.clock()),
        ).fetchone()
        return None if row is None else int(row[0])

    def _service_topic(self, session_key: object, chat_id: int) -> bool:
        """The session is a topic Klepa made for something but the conversation. A thread Klepa does not know may be
        a plain reply's: OpenClaw makes a thread session of any message_thread_id in a private chat."""
        thread = _thread_of(session_key)
        if thread is not None and self.topics is None:
            return True  # Klepa's topics unknown here: no turn on a thread at all (fail closed)
        purpose = None if thread is None or self.topics is None else topic_purpose(self.topics, chat_id, thread)
        return purpose is not None and purpose != CHAT

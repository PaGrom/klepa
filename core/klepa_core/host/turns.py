"""Turns of the host (spec 4.5): a turn starts only when it answers a message the host was given.

A registration pairs a runId with one issued message. The host may start a turn again under the same runId (a
continuation, or recovery after a restart); that is allowed only while the paired message still has no answer.
The report that before_prompt_build ran is kept per run, and a turn without it is refused.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import NamedTuple

from ..db import transaction
from ..topics import CHAT, topic_purpose
from .agents import MAIN, ROUNDS_AGENT, Agents
from .queue import PART_STRIDE, HostQueue

KEEP_REFUSED = 100
TURN_TTL_SECONDS = 600.0  # a registration is short-lived (spec 4.5)
JOB_PREFIX = "job-"  # Core's background jobs through the agent RPC (1b-4)
REPORT_SECONDS = 600.0  # the plugin sends a run's reply and end again for this long; past it Core never hears of them
REPLAY_PREFIX = "replay-"  # Core's own replay of a person's message (host/replay.py): its run id and idempotency key
AGAIN = "-again"  # the run id of such a turn's second start: the gateway may keep the first one's key
IN_NEW_TAB = "-tab" + AGAIN  # and of the one more it gets when a tab that is gone cost it one of the two (#719)
KEEP_RUNS_SECONDS = 7 * 24 * 3600
NEXT_ATTEMPT_SECONDS = 120.0  # OpenClaw's next attempt of a run that said nothing comes at once: well within this


def say_key(host_message_id: int) -> str:
    """The gateway's session of one reminder message's turn (2026-12-18): apart from the reader's jobs, whose sessions
    the reader deletes before each unit while this one may still run, and deleted after it by the voice."""
    return f"agent:main:klepa-say:{host_message_id}"


def link_key(host_message_id: int) -> str:
    """The gateway's session of one run that reads a page (#737): never on a person's own agent, whose notes it would
    see."""
    return f"agent:main:klepa-link:{host_message_id}"


def job_key(host_message_id: int) -> str:
    """The gateway's session of one background job: its own, deleted after it (spec §11)."""
    return f"agent:main:klepa-job:{host_message_id}"


def rounds_key(host_message_id: int) -> str:
    """The same of a small step of the rounds (#638), on their own agent."""
    return f"agent:{ROUNDS_AGENT}:klepa-job:{host_message_id}"


def clean_key(host_message_id: int) -> str:
    """The same of the run that writes a look's questions (#638), in a lane of its own."""
    return f"agent:{ROUNDS_AGENT}:klepa-clean:{host_message_id}"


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


def channel_session_of(session_key: object, sender: int | None, agent: str = MAIN) -> bool:
    """OpenClaw's session of the sender's own private chat on the sender's agent (#494),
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
        topics: sqlite3.Connection | None = None,
        agents: Agents | None = None,
    ) -> None:
        self.conn = conn
        self.agents = agents or Agents()  # #494: each member's own OpenClaw agent
        self.queue = queue
        self.clock = clock
        self.topics = topics  # the database of Klepa's topics (beside the inbound journal, not core.db)
        # runs that closed their message by their end alone, with no reply yet, and when: those of a Core that stopped
        # between two attempts of one too
        self._quiet: dict[str, float] = {
            str(row[0]): float(row[1])
            for row in conn.execute(
                "SELECT r.run_id, r.ended_at FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
                "WHERE r.succeeded = 1 AND r.reply_sent_at IS NULL AND r.ended_at > ? AND m.answered_at IS NOT NULL",
                (clock() - NEXT_ATTEMPT_SECONDS,),
            )
        }
        self.is_link: Callable[[int], bool] | None = None  # is a background message a page's reader's (#737)?
        self.is_round: Callable[[int], bool] | None = None  # or a step of the rounds (#638)?
        self.is_clean: Callable[[int], bool] | None = None  # or the run that writes a look's questions?
        self._send_refused: dict[str, None] = {}  # runs whose answer Telegram refused (#797)
        self._tab_cost: dict[int, None] = {}  # messages that lost an answer of Core's own run to a tab that is gone
        self._given_up: set[str] = set()  # runs Core ended itself, and no hook has reported the end of (#346)
        self.prune()

    def tabs(self) -> list[dict[str, str]]:
        """Klepa's tab of each chat, as OpenClaw names the topic, and the session of the chat it belongs to (#718)."""
        if self.topics is None:
            return []
        try:
            rows = self.topics.execute(
                "SELECT chat_id, thread_id FROM topic WHERE purpose = ? ORDER BY chat_id", (CHAT,)
            )
            return [
                {"topic": f"{chat}:topic:{thread}", "session": self.agents.person_key(int(chat))}
                for chat, thread in rows
            ]
        except sqlite3.OperationalError:  # no tab was ever made
            return []

    def prune(self) -> None:
        """Runs, their calls and what their writes answered go after a week: an answer may name what a person keeps. At
        Core's start, and every hour of a Core that runs for weeks (#299, host/replay.py)."""
        before = self.clock() - KEEP_RUNS_SECONDS
        with transaction(self.conn):
            self.conn.execute("DELETE FROM host_run WHERE COALESCE(registered_at, prompt_built_at, 0) < ?", (before,))
            self.conn.execute("DELETE FROM host_tool_call WHERE run_id NOT IN (SELECT run_id FROM host_run)")
            self.conn.execute("DELETE FROM host_tool_effect WHERE done_at < ?", (before,))
        late = self.clock() - NEXT_ATTEMPT_SECONDS
        self._quiet = {run_id: at for run_id, at in self._quiet.items() if at > late}

    def prompt_built(self, run_id: str, boot_id: str, chat_id: int | None, sender_id: int | None) -> None:
        """OpenClaw builds a prompt for each attempt of a run: `prompt_built_at` is the attempt's, and with it the key
        of the writes a message makes once (tools.ONCE_PER_MESSAGE, #301)."""
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET boot_id=excluded.boot_id, prompt_built_at="
            "MAX(excluded.prompt_built_at, COALESCE(host_run.prompt_built_at, 0) + 0.001)",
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
        answers: int | None = None,
    ) -> Turn:
        """`answers`: the Telegram message the plugin saw this prompt come from."""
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
        # job_person matched a job's run to its own session
        if not job and not channel_session_of(session_key, sender_id, self.agents.of(sender_id)):
            return Turn(False, "session")
        if self._service_topic(session_key, chat_id):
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
                goes_on = run_id in self._quiet  # its last attempt ended well with nothing said, and here is another
                if message is None or message["missed_at"] is not None:
                    return Turn(False, "answered")  # told lost: the person sends it again (#313)
                if message["answered_at"] is not None and not goes_on:
                    return Turn(False, "answered")
                if goes_on:
                    self._goes_on(run_id, int(run["host_message_id"]))
                self.conn.execute(  # a run admitted again is live again (a replay whose RPC call timed out)
                    "UPDATE host_run SET boot_id=?, expires_at=?, ended_at=NULL, succeeded=NULL WHERE run_id=?",
                    (boot_id, now + TURN_TTL_SECONDS, run_id),
                )
                return Turn(True, "repeated", int(run["host_message_id"]))
            waiting = self.queue.unanswered(chat_id, sender_id, exclude=self._busy(boot_id, now))
            if not waiting:
                return Turn(False, "no_issued_message")
            taken = self._taken(waiting, prompt, answers)
            if taken is None:
                return Turn(False, "prompt_unmatched")
            message = waiting[taken]
            self.conn.execute(
                "UPDATE host_run SET boot_id=?, host_message_id=?, registered_at=?, expires_at=? WHERE run_id=?",
                (boot_id, message["id"], now, now + TURN_TTL_SECONDS, run_id),
            )
            return Turn(True, "registered", int(message["id"]))

    def _busy(self, boot_id: str, now: float) -> set[int]:
        """A message is busy only with a live turn of this boot: a boot is a gateway process, and a turn of a process
        that died is gone, so the new process's run of it (spec 4.5, scenario 32) takes the message."""
        rows = self.conn.execute(
            "SELECT host_message_id FROM host_run WHERE host_message_id IS NOT NULL AND expires_at > ? AND boot_id = ?",
            (now, boot_id),
        )
        return {int(row[0]) for row in rows}

    def _goes_on(self, run_id: str, message: int) -> None:
        """The run's last attempt closed the message with nothing said, and another came: it is open again."""
        del self._quiet[run_id]
        self.conn.execute(
            "UPDATE host_message SET answered_at = NULL WHERE id = ? OR joined_to = ?", (message, message)
        )

    def missed(
        self,
        run_id: str,
        boot_id: str,
        chat_id: int | None,
        sender_id: int | None,
        session_key: object,
        *,
        answers: int | None,
    ) -> bool:
        """#1262: the plugin refused the run, for Core did not answer at its start. It is an ended run of its message,
        so the replay answers that. `answers`: the Telegram message, as the plugin knows it; never a guess, for OpenClaw
        may still hold any other. A run Core registered has its own. False: no message of it waits for an answer."""
        now = self.clock()
        with transaction(self.conn):
            run = self.conn.execute("SELECT host_message_id FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
            message = None if run is None or run[0] is None else int(run[0])
            if message is not None:
                if run_id in self._quiet:
                    self._goes_on(run_id, message)
                elif self.answered(run_id):
                    return False
            else:
                if answers is None or chat_id is None or chat_id != sender_id:
                    return False
                if not channel_session_of(session_key, sender_id, self.agents.of(sender_id)):
                    return False
                if self._service_topic(session_key, chat_id):
                    return False
                waiting = self.queue.unanswered(chat_id, sender_id, exclude=self._busy(boot_id, now))
                message = next((int(row["id"]) for row in waiting if row["message_id"] == answers), None)
                if message is None:
                    return False
            self.conn.execute(
                "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, registered_at, expires_at, "
                "ended_at, succeeded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0) ON CONFLICT(run_id) DO UPDATE SET "
                "host_message_id = excluded.host_message_id, "
                "registered_at = COALESCE(host_run.registered_at, excluded.registered_at), "
                "expires_at = excluded.expires_at, ended_at = excluded.ended_at, succeeded = 0",
                (run_id, boot_id, chat_id, sender_id, message, now, now, now),
            )
        return True

    def _taken(self, waiting: list[sqlite3.Row], prompt: Prompt | None, answers: int | None) -> int | None:
        """Which waiting message a turn answers. The one the plugin knows the prompt by: OpenClaw's prompt is not always
        the message's text (a forward has a header before it), and two messages may have one text. When that one does
        not wait, only a row of the very text: OpenClaw may never have run the one the plugin means, which was told
        lost since, and the person sent it again. Else, nothing serves an open row again, so a run takes the row whose
        text its prompt is, wherever it stands. Never an older row only because Core forgot its digest in a restart
        (the final review of 1b-2, C1): the digest comes back from the journal. Else the newest, which a prompt
        OpenClaw joined from several texts most likely answers; but not a prompt no longer than one of the texts,
        which is another message's (one whose dispatch Core missed), and never a spooled row, which is its own
        message's or the replay's (1b-2b review)."""
        if answers is not None:
            named = next((index for index, row in enumerate(waiting) if row["message_id"] == answers), None)
            if named is not None:
                return named
        longest = 0
        for index, row in enumerate(waiting):
            digests = self.queue.channel_digests(row)
            if prompt is not None and any(sha == prompt.sha256 for sha, _ in digests):
                return index
            longest = max([longest, *(units for _, units in digests)])
        if answers is not None or (prompt is not None and prompt.units <= longest):
            return None
        loose = [index for index, row in enumerate(waiting) if row["spooled_at"] is None]
        return loose[-1] if loose else None

    def mark_forwarded(self, run_id: str) -> None:
        """The run was told its message is forwarded. The row then holds no words of the person's own,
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
        if not run_id.startswith(REPLAY_PREFIX):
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
        """The reader peer (1b-4) a background job Core registered is for, as (chat, sender). The agent
        RPC's hooks name neither, so only Core's own registration of a `job-` run on a background unit counts, and only
        on that unit's own session."""
        if not run_id.startswith(JOB_PREFIX):
            return None
        row = self.conn.execute(
            "SELECT r.chat_id, r.sender_id, r.host_message_id FROM host_run r "
            "JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? AND m.kind = 'reading'",
            (run_id,),
        ).fetchone()
        if row is None or row[0] is None or row[1] is None:
            return None
        message = int(row[2])
        words = self.conn.execute("SELECT 1 FROM reminder_words WHERE host_message_id = ?", (message,)).fetchone()
        own = self.job_session(message) if words is None else self.say_key(message)
        if self.is_link is not None and self.is_link(message):
            own = link_key(message)
        if self.is_clean is not None and self.is_clean(message):
            own = clean_key(message)
        if session_key != own:  # its own kind's (#440)
            return None
        return int(row[0]), int(row[1])

    def job_session(self, host_message_id: int) -> str:
        """The session of one of the reader's units: on main, but for the rounds' small steps (#638)."""
        its = self.is_round is not None and self.is_round(host_message_id)
        return rounds_key(host_message_id) if its else job_key(host_message_id)

    def say_key(self, host_message_id: int) -> str:
        """The session of a reminder message's words, on its recipient's agent (#494)."""
        row = self.conn.execute(
            "SELECT person_id FROM reminder_words WHERE host_message_id = ?", (host_message_id,)
        ).fetchone()
        return self.agents.say_key(host_message_id, str(row[0]) if row is not None else None)

    def preregister(self, run_id: str, boot_id: str, host_message_id: int) -> None:
        """Core's replay of a row, registered before the agent RPC starts it, so nothing else claims the
        row meanwhile and the run is admitted on the person's session without a sender (1b-2b)."""
        now = self.clock()
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, registered_at, expires_at) "
            "SELECT ?, ?, chat_id, sender_id, id, ?, ? FROM host_message WHERE id = ? "
            "ON CONFLICT(run_id) DO UPDATE SET boot_id = excluded.boot_id, expires_at = excluded.expires_at, "
            "ended_at = NULL, succeeded = NULL",  # asked for again, its first call failed
            (run_id, boot_id, now, now + TURN_TTL_SECONDS, host_message_id),
        )

    def latest(self, row_id: int) -> str:
        """The id of the latest run Core made for the message, or of its first when it made none."""
        first = f"{REPLAY_PREFIX}{row_id}"
        ids = (first + IN_NEW_TAB, first + AGAIN)
        made = {row[0] for row in self.conn.execute("SELECT run_id FROM host_run WHERE run_id IN (?, ?)", ids)}
        return next((run_id for run_id in ids if run_id in made), first)

    def following(self, row_id: int) -> str:
        """The id of the run Core makes now that the latest one brought no answer: the second, or the one after it. The
        second is followed only when a tab that is gone cost one of the two (`_answer_lost`), also by a Core started
        since; never is there another beside these."""
        first, latest = f"{REPLAY_PREFIX}{row_id}", self.latest(row_id)
        if latest == first + IN_NEW_TAB or (latest == first + AGAIN and self.send_failed(latest)):
            return first + IN_NEW_TAB
        return first + AGAIN

    def tab_cost(self, run_id: str) -> None:
        """#719: Telegram refused the answer of a run Core made itself, for its tab is gone. That is no fault of the
        answer, and does not count against the message's two tries: it gets one more, once. What had arrived of it went
        with the tab. The first run's is kept in memory: after a restart of Core under the second, the two are all."""
        message = self.message_of(run_id) if run_id.startswith(REPLAY_PREFIX) else None
        if message is not None:
            self.conn.execute("UPDATE host_run SET reply_sent_at = NULL WHERE run_id = ?", (run_id,))
            self._tab_cost[message] = None
            while len(self._tab_cost) > KEEP_REFUSED:
                del self._tab_cost[next(iter(self._tab_cost))]

    def failed(self, run_id: str) -> bool:
        """The run ended without an answer: it was blocked, or failed."""
        row = self.conn.execute("SELECT ended_at, succeeded FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        return row is not None and row["ended_at"] is not None and row["succeeded"] == 0

    def ended(self, run_id: str) -> None:
        """The run is over, whatever it did; a blocked one is no longer live for its row (1b-2b)."""
        self._given_up.discard(run_id)
        self.conn.execute(
            "UPDATE host_run SET ended_at = COALESCE(ended_at, ?), succeeded = COALESCE(succeeded, 0) WHERE run_id = ?",
            (self.clock(), run_id),
        )

    def give_up(self, run_id: str) -> None:
        """Core ends a run whose start's call failed, unless the run's own end was reported. The gateway may have taken
        the start all the same."""
        row = self.conn.execute("SELECT ended_at FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        self.ended(run_id)
        if row is not None and row[0] is None:
            self._given_up.add(run_id)

    def revive(self, run_id: str) -> bool:
        """The run Core gave up came after all: it is live again, unless it was heard to end (#346)."""
        given_up = run_id in self._given_up
        self._given_up.discard(run_id)
        if given_up:
            self.conn.execute("UPDATE host_run SET ended_at = NULL, succeeded = NULL WHERE run_id = ?", (run_id,))
        return given_up

    def reply_sent(self, run_id: str) -> None:
        """Channel mode (1b-7a, F3): Telegram took the run's reply; the first send is the one that counts, or the first
        after one that failed: that one came after all (`Ledger.unsure`)."""
        self.conn.execute(
            "UPDATE host_run SET reply_sent_at = ? WHERE run_id = ? "
            "AND (reply_sent_at IS NULL OR reply_sent_at <= send_failed_at)",
            (self.clock(), run_id),
        )

    def reply_arrived(self, run_id: str) -> bool:
        """Whether OpenClaw said so already: its two reports of an answer may come in either order."""
        row = self.conn.execute("SELECT reply_sent_at FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        return row is not None and row["reply_sent_at"] is not None

    def asked(self, run_id: str) -> tuple[int, int] | None:
        """The chat and Telegram id of the person's message a run answers (1b-8: its quick answers are offered for
        it)."""
        row = self.conn.execute(
            "SELECT m.chat_id, m.message_id FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE r.run_id = ?",
            (run_id,),
        ).fetchone()
        return None if row is None or row[0] is None or row[1] is None else (int(row[0]), int(row[1]))

    def send_failed(self, run_id: str) -> bool:
        """OpenClaw could not send the run's answer: its message is the replay's."""
        row = self.conn.execute("SELECT send_failed_at FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        return row is not None and row[0] is not None

    def telegram_message(self, host_message_id: int | None) -> int | None:
        """The Telegram id of the message a run answers: its reply quotes it (1b-7a, F2)."""
        if host_message_id is None:
            return None
        row = self.conn.execute("SELECT message_id FROM host_message WHERE id = ?", (host_message_id,)).fetchone()
        # a later file of an album is known by an id of Core's own (queue.PART_STRIDE), which no reply may name (#344)
        return int(row[0]) % PART_STRIDE if row is not None and row[0] is not None else None

    def send_refused(self, run_id: str) -> None:
        """#797: Telegram refused a message of the run's answer. Which run's send that ended, and whether the answer was
        one message, the plugin says (`reopen`)."""
        self._send_refused[run_id] = None
        while len(self._send_refused) > KEEP_REFUSED:
            del self._send_refused[next(iter(self._send_refused))]

    def arrived_after_all(self, run_id: str) -> None:
        """A part of the answer of Core's own run arrived behind one that did not: the message has its answer, unless
        its next run was asked for already."""
        message = self.message_of(run_id)
        if message is None or self.latest(message) != run_id:
            return
        self.conn.execute(
            "UPDATE host_message SET answered_at = ? WHERE id = (SELECT host_message_id FROM host_run WHERE run_id = ? "
            "AND send_failed_at IS NOT NULL) AND missed_at IS NULL",
            (self.clock(), run_id),
        )

    def nothing_arrived(self, run_id: str, boot_id: str, *, refused: bool, one_message: bool) -> bool:
        """A send of the run's answer failed: whether the person certainly has nothing of it, so that another answer is
        no second one. `refused`, `one_message`: as `reopen` has them. Words of failure are no answer either, arrived or
        not. And so is one its gateway died under: what that gateway left is sent, or not, by the one after it, and the
        replay waits for that (host/replay.py)."""
        row = self.conn.execute(
            "SELECT boot_id, reply_sent_at, succeeded FROM host_run WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None or row["reply_sent_at"] is not None:
            return False  # a part of it arrived
        if row["succeeded"] == 0 and not self.send_failed(run_id):  # `leave` marks a run so too
            return True
        return refused or (one_message and run_id in self._send_refused) or row["boot_id"] != boot_id

    def boot_of(self, run_id: str) -> str | None:
        """The gateway a run is of."""
        row = self.conn.execute("SELECT boot_id FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else str(row[0])

    def closed_for_nothing(self, run_id: str) -> bool:
        """The run ended well, and so closed its message, with no answer told to have left; and no later run answers
        it, nor did the answer of an earlier one arrive after all (#922)."""
        row = self.conn.execute(
            "SELECT 1 FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? "
            "AND r.succeeded = 1 AND r.reply_sent_at IS NULL AND r.send_failed_at IS NULL "
            "AND m.answered_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM host_run o WHERE o.host_message_id = m.id "
            "AND (o.registered_at > r.registered_at OR o.reply_sent_at IS NOT NULL))",
            (run_id,),
        ).fetchone()
        return row is not None

    def leave(self, run_id: str, at: float | None = None) -> bool:
        """The person may have the answer whose send failed, or a part of it (#922, #698): their message counts as
        answered, for a second answer beside the first is worse than a word (`Ledger.unsure`). `at`: when it failed, if
        not now. False: told before, no message of a person's, or one that a later run answers."""
        self._given_up.discard(run_id)
        self._send_refused.pop(run_id, None)
        if self.send_failed(run_id):
            return False
        now = self.clock()
        with transaction(self.conn):
            self.conn.execute(
                # a part told to have arrived since is not the whole of it: `Ledger.unsure` goes by which was later
                "UPDATE host_run SET send_failed_at = MAX(?, COALESCE(reply_sent_at, 0)), "
                "ended_at = COALESCE(ended_at, ?), succeeded = 0 WHERE run_id = ?",
                (now if at is None else at, now, run_id),
            )
            row = self.conn.execute(
                "SELECT m.id FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? "
                "AND m.kind IN ('text', 'attachment') AND m.missed_at IS NULL AND NOT EXISTS (SELECT 1 FROM host_run o "
                "WHERE o.host_message_id = m.id AND o.registered_at > r.registered_at)",
                (run_id,),
            ).fetchone()
            if row is None:
                return False
            self.conn.execute(
                "UPDATE host_message SET answered_at = ? WHERE (id = ? OR joined_to = ?) AND answered_at IS NULL",
                (now, row["id"], row["id"]),
            )
        self._quiet.pop(run_id, None)
        return True

    def reopen(self, run_id: str, *, refused: bool = False, one_message: bool = False) -> int | None:
        """Channel mode: OpenClaw failed to send the run's reply, so the rows its end closed have no answer (1b-2b).
        The run keeps it, so its reply or end coming later (resent, or read first) closes nothing; and it opens its
        message once: told again, or of another part, it may be open no more because its replay answered it. The id of
        the reopened message, or None when the run closed none. `refused`: it is known that nobody got the answer, and
        nobody will; `one_message`: so it is when Telegram refused it (`send_refused`), for it had no other part."""
        self._given_up.discard(run_id)
        if self.send_failed(run_id):
            return None
        self.conn.execute(
            "UPDATE host_run SET send_failed_at = COALESCE(send_failed_at, ?), ended_at = COALESCE(ended_at, ?), "
            "succeeded = 0 WHERE run_id = ?",
            (self.clock(), self.clock(), run_id),
        )
        if run_id.startswith(REPLAY_PREFIX):
            self._answer_lost(run_id, refused or (one_message and run_id in self._send_refused))
        self._send_refused.pop(run_id, None)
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

    def refused(self, run_id: str) -> None:
        """The provider took the request of this run and refused it, and nobody has read so: its message is open again
        for Core's own turn."""
        # what the model was told of the message is known (`Replay._model_saw`)
        self.conn.execute(
            "UPDATE host_run SET reached_model_at = COALESCE(reached_model_at, ?) WHERE run_id = ?",
            (self.clock(), run_id),
        )
        self.reopen(run_id)
        self.once_more(run_id)

    def once_more(self, run_id: str) -> None:
        """Core's own run of a message brought no answer through no fault of the message's: its second one follows
        (`Replay`, `FileTurns`)."""
        if run_id.startswith(REPLAY_PREFIX):
            self.conn.execute(
                "UPDATE host_message SET replayed_at = NULL "
                "WHERE id = (SELECT host_message_id FROM host_run WHERE run_id = ?)",
                (run_id,),
            )

    def tab_gone(self, run_id: str) -> bool:
        """#719: the tab the answer of a run Core made itself went to is gone, so nobody has it: its message is open
        again, also when the plugin told of the failed send first and it was left as it was (`leave`)."""
        self.tab_cost(run_id)
        if not self.send_failed(run_id):
            return self.reopen(run_id, refused=True) is not None
        row = self.conn.execute(
            "SELECT m.id FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? "
            "AND m.answered_at IS NOT NULL AND m.missed_at IS NULL AND NOT EXISTS (SELECT 1 FROM host_run o "
            "WHERE o.host_message_id = m.id AND o.registered_at > r.registered_at)",
            (run_id,),
        ).fetchone()
        if row is None:
            return False
        self._answer_lost(run_id, True)
        self.conn.execute(
            "UPDATE host_message SET answered_at = NULL WHERE id = ? OR joined_to = ?", (row["id"], row["id"])
        )
        return True

    def _answer_lost(self, run_id: str, refused: bool) -> None:
        """#797: the answer of a run Core made itself did not leave. A text's first one is due once more (`Replay.due`;
        the file loop starts a batch again by itself), and so is the second when a deleted tab cost one of them.
        After the last nothing more comes, and `replayed_at` 0 has the person told at once (`Replay.gone`). Only when it
        is known that they got nothing: a second answer to one that did arrive is worse than the ledger's ten
        minutes."""
        nothing_left = "SELECT host_message_id FROM host_run WHERE run_id = ? AND reply_sent_at IS NULL"
        if not refused:  # the ten minutes, also when the calls for it had failed (`Replay._replay`)
            self.conn.execute(
                "UPDATE host_message SET replayed_at = ? WHERE id = "
                "(SELECT host_message_id FROM host_run WHERE run_id = ?) AND replayed_at = 0",
                (self.clock(), run_id),
            )
        elif run_id.endswith(AGAIN):
            last = run_id.endswith(IN_NEW_TAB) or self.message_of(run_id) not in self._tab_cost
            self.conn.execute(
                f"UPDATE host_message SET replayed_at = ? WHERE id = ({nothing_left})", (0 if last else None, run_id)
            )
        else:
            self.conn.execute(
                f"UPDATE host_message SET replayed_at = NULL WHERE id = ({nothing_left}) AND kind = 'text'", (run_id,)
            )

    def replied(self, run_id: str, ok: bool) -> tuple[str, int] | None:
        """A turn that reached the model replied, with the model's answer or with its error: the kind and the id of the
        message it answers, or None for a run Core never saw."""
        self._given_up.discard(run_id)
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

    def message_of(self, run_id: str) -> int | None:
        """The message a run is registered on."""
        row = self.conn.execute("SELECT host_message_id FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def blocked(self, run_id: str) -> tuple[str, int] | None:
        """A run refused at its start is over, and never reached the model: its message's kind and id, as `replied`."""
        self.ended(run_id)
        row = self.conn.execute(
            "SELECT m.kind, m.id FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id=?",
            (run_id,),
        ).fetchone()
        return None if row is None else (str(row["kind"]), int(row["id"]))

    def settled(self, chat_id: int, message_id: int) -> bool:
        """The person's message has its answer, or they were told it was lost."""
        row = self.conn.execute(
            "SELECT 1 FROM host_message WHERE chat_id = ? AND message_id = ? "
            "AND (answered_at IS NOT NULL OR missed_at IS NOT NULL)",
            (chat_id, message_id),
        ).fetchone()
        return row is not None

    def waits(self, chat_id: int, message_ids: Collection[int]) -> bool:
        """One of these messages of the person's is a row still open: a run or the replay brings its answer."""
        marks = ",".join("?" * len(message_ids))
        row = self.conn.execute(
            f"SELECT 1 FROM host_message WHERE chat_id = ? AND message_id IN ({marks}) AND answered_at IS NULL "
            "AND missed_at IS NULL AND cancelled_at IS NULL LIMIT 1",
            (chat_id, *message_ids),
        ).fetchone()
        return row is not None

    def waits_for_answer(self, run_id: str) -> bool:
        """The run is of a person's message that still wants an answer."""
        row = self.conn.execute(
            "SELECT 1 FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ? "
            "AND m.kind IN ('text', 'attachment') AND m.missed_at IS NULL AND m.cancelled_at IS NULL",
            (run_id,),
        ).fetchone()
        return row is not None

    def answered(self, run_id: str) -> bool:
        """The message the run claimed is answered already."""
        row = self.conn.execute(
            "SELECT m.answered_at FROM host_run r JOIN host_message m ON m.id = r.host_message_id WHERE r.run_id = ?",
            (run_id,),
        ).fetchone()
        return row is not None and row[0] is not None

    def close(self, run_id: str, ok: bool = True, *, quiet: bool = False) -> int | None:
        """Channel mode (v3): OpenClaw sent the run's answer to Telegram itself, or the run ended with none to send. Its
        message and the parts joined to it are answered and the run is over; the id of its message, or None for a run
        that claimed none. A probe's or a reading's message is the supervisor's and the reader's to settle. `quiet`: by
        its end alone: OpenClaw may still make another attempt of it (an empty answer, one cut short), which opens the
        message again (`start`)."""
        self._given_up.discard(run_id)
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
        closed = self.conn.execute(
            "UPDATE host_message SET answered_at = ? WHERE (id = ? OR joined_to = ?) AND answered_at IS NULL",
            (now, message, message),
        ).rowcount
        if quiet and closed:
            self._quiet[run_id] = now
        elif not quiet:
            self._quiet.pop(run_id, None)
        return message

    def _service_topic(self, session_key: object, chat_id: int) -> bool:
        """The session is a topic Klepa made for something but the conversation. A thread Klepa does not know may be
        a plain reply's: OpenClaw makes a thread session of any message_thread_id in a private chat."""
        thread = _thread_of(session_key)
        if thread is not None and self.topics is None:
            return True  # Klepa's topics unknown here: no turn on a thread at all (fail closed)
        purpose = None if thread is None or self.topics is None else topic_purpose(self.topics, chat_id, thread)
        return purpose is not None and purpose != CHAT

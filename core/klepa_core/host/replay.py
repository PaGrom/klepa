"""Channel mode (v3 phase 1b-2b): Core answers a person's message that no run of OpenClaw's can answer any more.

Three ways a member's text is left without a run that can answer it (spec 7):

- Core was down when OpenClaw read it. The adapter kept it in Core's spool folder, one file per message; it pushes
  the files after each call that goes through, and Core reads the folder itself every few seconds. Either way the
  message goes through the channel intake like any other, so one message is one row however often it comes.
- Its run ended without an answer the person got: the gate held it, or OpenClaw failed to send the reply (the
  adapter's turn_sent reopens the row).
- Its run died with the gateway. OpenClaw resumes such a turn itself after a restart, in a run Core refuses
  (AdapterServer._turn_start), and delivers what the dead gateway had left to send, so Core waits
  RESUME_WINDOW_SECONDS after the new gateway is ready before it steps in.

Such a row is replayed, while the gateway runs with its channel open: Core registers the run first, so nothing
else claims the row meanwhile, then asks the gateway's agent RPC to run the journaled text on the person's own
session, with delivery on. A call that failed is made again a few times, under the same key, which the gateway runs
once. A replay whose gateway died under it is made once more after the same wait; when that one died too, the person is
told soon (`Replay.gone`), for a message that takes the gateway down with it must not do so for ever. A row with no
run that was never spooled is not replayed: OpenClaw may still hold it behind the same person's
long turn, and two runs of it would show a refusal. The ledger tells the person when a row had no answer for ten
minutes of the gateway running and nothing here still brings one (host/ledger.py, `Replay.owes`); until it did, the
row is the replay's, however long the gateway was away. A message brought back late says when it was written.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, tzinfo
from pathlib import Path
from typing import Any

from ..aio import sleep_or_stop
from ..events import EventLog
from ..journal import InboundJournal, is_press, message_of, thread_of
from ..telegram.client import Ambiguous, NotSent, TelegramError
from ..topics import CHAT, Topics, kept_thread, topic_purpose
from . import gatewaycall
from .adapter import as_id
from .agents import Agents
from .answers import answer_text
from .intake import ChannelIntake, thread_of_session
from .ledger import LOOKBACK_SECONDS
from .queue import PART_STRIDE, late
from .turns import AGAIN, JOB_PREFIX, REPLAY_PREFIX, TurnRegistry

log = logging.getLogger(__name__)

TICK_SECONDS = 5.0
RESUME_WINDOW_SECONDS = 120.0  # OpenClaw delivers what a dead gateway left within this after it is ready (spec 7)
SPOOL_GRACE_SECONDS = 15.0  # a spooled message's own run may still be on its way
HOLD_AFTER_TRIES = 3  # a spool entry the intake refuses is tried this often (every 5 s)
HOLD_AFTER_SECONDS = 60.0  # and for this long, before it is put aside (#307): a blip must not lose a message
TEMPORARY_SECONDS = 60.0  # a temporary copy this old is no write under way: its gateway died before the rename (#311)
TEMPORARY_KEEP_SECONDS = 86_400.0  # and one of another day is no message to answer now
HELD_SECONDS = 30 * 86_400.0  # an entry put aside holds a person's words: a month to look at it, then it goes (#447)
ENDED_GRACE_SECONDS = 5.0  # a failed send is reported a little after the run's end
# a replay whose call failed is asked for again after these: a gateway back in a few minutes still gets it, and each is
# well within the five minutes the gateway remembers a key for
RETRY_SECONDS = (30.0, 120.0, 240.0)
REPLAY_TRIES = 1 + len(RETRY_SECONDS)
SETTLE_SECONDS = 60.0  # a run ended this lately: what starts it again (here, or the file turns) looks at it in a moment
REPORT_SECONDS = 600.0  # the plugin sends a run's reply and end again for this long; past it Core never hears of them
PRUNE_SECONDS = 3600.0
# a kept text whose turn may start and does not holds up what its person writes after it for so long at the most (#818)
BEHIND_SECONDS = 120.0

_TEMPORARY = re.compile(r"\.(-?\d+-\d+)\.[0-9a-f]+\.tmp")  # the plugin's name for an entry while it writes it

Rpc = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def session_key(chat_id: int, thread: int | None, agents: Agents | None = None) -> str:
    """The person's own session in OpenClaw: their private chat, or a topic of it, on their agent (#494)."""
    return (agents or Agents()).person_key(chat_id, thread)


def _spool_order(path: Path) -> tuple[int, int]:
    """<chat>-<message id>.json by its numbers, so message 9 comes before message 10; a bad name last."""
    chat, _, message = path.stem.rpartition("-")
    try:
        return int(chat), int(message)
    except ValueError:
        return sys.maxsize, sys.maxsize


def _whole(path: Path) -> bool:
    """Whether the file holds a whole entry; an OSError says nothing of that, and goes up."""
    try:
        return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except ValueError:
        return False


# OpenClaw takes an agent message that starts so as its own command, and resets the session (#756). Core answers every
# text that starts with / itself, but a file's turn starts with the file's caption. The byte order mark: JavaScript
# counts it as white space, Python does not
_COMMAND = re.compile(r"[\s\ufeff]*/(new|reset)([\s\ufeff]|$)", re.IGNORECASE)
CAPTION = "[the caption the person wrote with the file]\n"


def turn_params(row: sqlite3.Row, thread: int | None, agents: Agents, text: str, run_id: str) -> dict[str, Any]:
    """The agent RPC's call for a turn of a person's message that Core starts itself. The gateway takes the chat an
    answer goes to from the session's last message, and refuses the call when a forget left none, so Core names it."""
    chat = int(row["chat_id"])
    params = {
        "message": CAPTION + text if _COMMAND.match(text) else text,
        "sessionKey": session_key(chat, thread, agents),
        "deliver": True,
        "channel": "telegram",
        "to": str(chat),
        "idempotencyKey": run_id,  # a retry after a lost answer runs it once
    }
    return params if thread is None else params | {"threadId": str(thread)}


class Replay:
    def __init__(
        self,
        conn: sqlite3.Connection,
        intake: ChannelIntake,
        turns: TurnRegistry,
        journal: InboundJournal,
        rpc: Rpc,
        events: EventLog,
        ready: Callable[[], bool],
        boot: Callable[[], str | None],
        *,
        spool_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        zone: tzinfo = UTC,
    ) -> None:
        self.conn = conn
        self.intake = intake
        self.turns = turns
        self.journal = journal
        self.rpc = rpc
        self.events = events
        self.ready = ready  # the gateway runs, and its channel is open
        self.boot = boot  # the adapter's boot now: the gateway process
        self.spool_dir = spool_dir
        self.clock = clock
        self.mono = mono
        self.zone = zone  # the family's: a message brought back late says when it was written
        self.sweep_old: Callable[[float], object] | None = None  # what is too old for an answer goes first (Skipped)
        self.topics: Topics | None = None  # Klepa's tabs: the answer to a message of a deleted one goes to today's
        self._ready_since: tuple[str, float] | None = None  # (boot, monotonic time) the gateway was first seen ready
        # an entry Core cannot take, put aside: its person was promised an answer, so they and the owner are told
        # (#307, #371); (chat, message id) from the entry's name, None for a name not of the plugin's; its topic
        self.held: Callable[[int | None, int | None, int | None], None] | None = None
        # #815: the chat's conversation, which the provider refused, begins anew now. The queue holds the chat then too
        self.repairing: Callable[[object], bool] = lambda chat: False
        self._untidy: set[str] = set()  # names of the spool folder's files that could not be read or moved
        self._failing: dict[str, tuple[int, float]] = {}  # entry name: (failed tries, monotonic time of the first)
        # row id: the calls made for its replay that failed, and when (monotonic) the next is due
        self._again: dict[int, tuple[int, float]] = {}
        # #818: row id: since when, by the running time, later texts wait for it and it could have its turn; and those
        # that wait for it no more
        self._waited_for: dict[int, float] = {}
        self._overdue: set[int] = set()
        self._broken: dict[int, tuple[int, float]] = {}  # row id: (replays Core itself failed at, time of the first)
        self._asking: set[int] = set()  # rows whose call the gateway has not answered yet
        self._started = clock()
        self._ran, self._looked, self._was_ready = 0.0, mono(), False  # running_time's
        self._pruned = mono()
        # a replay Core was stopped in the middle of asking for, if no hook of its run was heard: asked for again. The
        # gateway may have run it meanwhile, but without Core the plugin let nothing reach the model
        for (row_id,) in conn.execute(
            "SELECT m.id FROM host_message m JOIN host_run r ON r.run_id = COALESCE((SELECT a.run_id FROM host_run a "
            "WHERE a.run_id = ? || m.id || ?), ? || m.id) WHERE m.kind = 'text' "
            "AND m.answered_at IS NULL AND m.missed_at IS NULL AND m.replayed_at > ? AND r.prompt_built_at IS NULL "
            "AND r.ended_at IS NULL",
            (REPLAY_PREFIX, AGAIN, REPLAY_PREFIX, clock() - LOOKBACK_SECONDS),
        ).fetchall():
            self._again[int(row_id)] = (1, mono() + RETRY_SECONDS[0])

    def running_time(self) -> float:
        """Seconds the gateway ran with its channel open since this Core started: a clock that stands still while the
        Mac sleeps or the gateway is away."""
        now = self.mono()
        if self._was_ready:
            self._ran += now - self._looked
        self._looked, self._was_ready = now, self.ready() and self.boot() is not None
        return self._ran

    async def take(self, facts: dict[str, Any]) -> bool:
        """A spooled message: through the intake, as OpenClaw would have dispatched it. Its row is marked spooled,
        unless a run already claimed it. True: Core has it, and the entry may go."""
        await self.intake.dispatch(facts | {"spooled": True})
        chat, message_id = as_id(facts.get("chat_id")), as_id(facts.get("message_id"))
        if chat is None or message_id is None:
            return True  # nothing to answer: the intake took what it could
        self.conn.execute(
            "UPDATE host_message SET spooled_at = COALESCE(spooled_at, ?) WHERE chat_id = ? AND message_id = ? "
            "AND kind = 'text' AND answered_at IS NULL AND missed_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = host_message.id)",
            (self.clock(), chat, message_id),
        )
        return True

    async def drain(self) -> int:
        """Read the spool folder: each whole entry goes through take() and is deleted. How many were taken."""
        if self.spool_dir is None or not self.spool_dir.is_dir():
            return 0
        self._tidy(self.spool_dir)
        taken, listed = 0, set()
        for path in sorted(self.spool_dir.glob("*.json"), key=_spool_order):  # in the order the messages came
            if path.name.startswith("."):
                continue  # still being written
            listed.add(path.name)
            try:
                facts = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue  # the plugin's push took it meanwhile: Core has it
            except (OSError, ValueError):
                facts = None
            if not isinstance(facts, dict):
                self._hold(path, "unreadable", None)  # it reads no better later
                continue
            try:
                took = await self.take(facts)
            except Exception as exc:  # one entry holds no other (#307); tried again, a blip loses nothing
                if self._failed(path.name):
                    self._hold(path, type(exc).__name__, facts)
                continue
            self._failing.pop(path.name, None)
            if took:
                taken += 1
            path.unlink(missing_ok=True)
        for name in set(self._failing) - listed:
            del self._failing[name]  # the plugin's push took it
        return taken

    def _tidy(self, folder: Path) -> None:
        """What the folder holds beside its entries: a temporary copy a gateway's death left, taken as the entry when it
        is whole and of the last day; and what was put aside a month ago. A copy cut short is removed: its gateway died
        inside the dispatch, so OpenClaw still has the message and dispatches it again."""
        now, removed, cut = self.clock(), 0, 0
        for path in list(folder.iterdir()):
            try:
                age = now - path.lstat().st_mtime
                if path.suffix == ".held" and age > HELD_SECONDS:
                    path.unlink()
                    removed += 1
                elif (found := _TEMPORARY.fullmatch(path.name)) is not None and age > TEMPORARY_SECONDS:
                    entry = folder / f"{found[1]}.json"
                    if not entry.exists() and age <= TEMPORARY_KEEP_SECONDS and _whole(path):
                        path.rename(entry)
                    else:
                        cut += not entry.exists()
                        path.unlink()
            except FileNotFoundError:
                continue  # the plugin renamed it meanwhile
            except OSError as exc:  # looked at again at the next reading, in 5 s
                if path.name not in self._untidy:
                    self._untidy.add(path.name)
                    log.warning("tidying the spool failed: %s", type(exc).__name__)
        if cut:
            self.events.log("spool_copy_removed", {"copies": cut})
        if removed:
            self.events.log("spool_held_removed", {"entries": removed})

    def _failed(self, name: str) -> bool:
        """One more failed try of an entry: True once it failed often and long enough to be put aside."""
        tries, first = self._failing.get(name, (0, self.mono()))
        self._failing[name] = (tries + 1, first)
        return tries + 1 >= HOLD_AFTER_TRIES and self.mono() - first >= HOLD_AFTER_SECONDS

    def _hold(self, path: Path, error: str, facts: dict[str, Any] | None) -> None:
        """Put an entry aside as <name>.held, kept for a look and never read again, and tell its person and the
        owner (#371); one the plugin took meanwhile is Core's, and nobody is told."""
        self._failing.pop(path.name, None)
        held = path.with_suffix(".held")
        try:
            path.rename(held)
            with contextlib.suppress(OSError):
                os.utime(held, (self.clock(), self.clock()))  # its month counts from now
        except FileNotFoundError:
            return
        except OSError:
            log.exception("putting a spool entry aside failed: it is removed")
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        self.events.log("spool_held", {"error": error})
        chat, message_id = _spool_order(path)
        named = message_id != sys.maxsize
        if self.held is not None:
            try:
                try:
                    thread = self._topic(facts, chat) if named and facts is not None else None
                except sqlite3.Error:
                    thread = None  # the root conversation: the note still goes
                self.held(chat if named else None, message_id if named else None, thread)
            except Exception:  # the telling must not stop the drain either
                log.exception("telling a held spool entry failed")

    def _topic(self, facts: dict[str, Any], chat: int) -> int | None:
        """The entry's topic, only if Klepa made it, as the intake reads it: another thread id (a plain reply's)
        is no topic (#330), and a note sent into it would fail, leaving the person unasked."""
        thread = as_id(facts.get("thread_id"))
        if thread is None:
            thread = thread_of_session(facts.get("session_key"), chat)
        if thread is None or topic_purpose(self.journal.conn, chat, thread) is None:
            return None
        return thread

    def due(self, only: int | None = None, *, soon: bool = False, resumed: bool = False) -> list[sqlite3.Row]:
        """The rows to replay now (or the one row, if it still is): none while the gateway is not ready. Not by their
        age: a row is the replay's until the ledger told it lost, and the ledger counts only the gateway's running time.
        A gateway away for longer than ten minutes, or a Mac asleep, costs nobody their answer (#323). `soon`: also
        what only waits out a grace, or with `resumed` OpenClaw's own resume."""
        self.running_time()
        boot = self.boot()
        if not self.ready() or boot is None:
            self._ready_since = None
            return []
        if self._ready_since is None or self._ready_since[0] != boot:
            self._ready_since = (boot, self.mono())
        window_over = resumed or self.window_over()
        ended, spooled = (0.0, 0.0) if soon else (ENDED_GRACE_SECONDS, SPOOL_GRACE_SECONDS)
        now = self.clock()
        rows: list[sqlite3.Row] = self.conn.execute(
            "SELECT m.* FROM host_message m WHERE m.kind = 'text' AND m.answered_at IS NULL AND m.missed_at IS NULL "
            "AND m.cancelled_at IS NULL AND m.joined_to IS NULL AND (m.replayed_at IS NULL "
            # a replay whose gateway died under it, once: what that gateway had left to send went out by now, if any
            "OR (? AND EXISTS (SELECT 1 FROM host_run r WHERE r.run_id = ? || m.id AND r.ended_at IS NULL "
            "AND r.boot_id != ? AND r.registered_at > ?) "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.run_id = ? || m.id || ?))) "
            # the ledger's rows: of the last day (or got back in it), with no run that ended well
            "AND MAX(m.created_at, COALESCE(m.spooled_at, 0)) > ? "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1) "
            # no live run of this gateway holds it
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL "
            "AND r.expires_at > ? AND r.boot_id = ?) AND ("
            # a run of it ended without an answer the person got: blocked, or its reply never sent
            "EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at <= ?) "
            # it came back from the spool, and no run of it came; nor is one queued behind a run of that chat, live or
            # just ended (#313)
            "OR (m.spooled_at <= ? AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id) "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.chat_id = m.chat_id AND r.boot_id = ? "
            "AND r.expires_at > ? AND (r.ended_at IS NULL OR r.ended_at > ?))) "
            # its run died with the gateway, and OpenClaw did not resume it in time. Not one of long before this Core
            # started: it may have answered while Core was away, longer than the plugin repeats what it has to tell
            "OR (? AND EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL "
            "AND r.boot_id != ? AND r.registered_at > ?))) AND (? IS NULL OR m.id = ?) ORDER BY m.id",
            (
                int(window_over),
                REPLAY_PREFIX,
                boot,
                self._started - REPORT_SECONDS,
                REPLAY_PREFIX,
                AGAIN,
                now - LOOKBACK_SECONDS,
                now,
                boot,
                now - ended,
                now - spooled,
                boot,
                now,
                now - spooled,
                int(window_over),
                boot,
                self._started - REPORT_SECONDS,
                only,
                only,
            ),
        ).fetchall()
        # #342: a text whose sender's file is still read goes with the file's turn
        return [row for row in rows if not self.intake.waits_for_files(row)]

    def skip_too_old(self) -> None:
        """Before anything that waited is started, here or by whoever ends a hold: what is older than a day gets no
        answer, and its person the one line. The rule is `Skipped.sweep`."""
        self.due()  # it notes since when the gateway is ready
        if self.sweep_old is not None and self.ready() and self.boot() is not None:
            self.sweep_old(self.clock())

    def window_over(self) -> bool:
        """OpenClaw had its time to resume and to deliver what a dead gateway left."""
        since = self._ready_since
        return since is not None and since[0] == self.boot() and self.mono() - since[1] >= RESUME_WINDOW_SECONDS

    def gone(self, row: sqlite3.Row) -> bool:
        """Core's second turn of the row, a text's or a file's, died with its gateway too, or its answer did not leave
        either (#797, `TurnRegistry.reopen`), and nothing brings an answer any more: its person is told now, not after
        the ledger's ten minutes."""
        if row["replayed_at"] == 0 and self.turns.send_failed(f"{REPLAY_PREFIX}{int(row['id'])}{AGAIN}"):
            return True
        if not self.window_over() or int(row["id"]) in self._again:
            return False
        return self._died(f"{REPLAY_PREFIX}{int(row['id'])}{AGAIN}")

    def _died(self, run_id: str) -> bool:
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE run_id = ? AND ended_at IS NULL AND boot_id != ?", (run_id, self.boot())
        ).fetchone()
        return found is not None

    def _run_of(self, row_id: int) -> str:
        """The run id of the row's latest replay."""
        first = f"{REPLAY_PREFIX}{row_id}"
        found = self.conn.execute("SELECT 1 FROM host_run WHERE run_id = ?", (first + AGAIN,)).fetchone()
        return first if found is None else first + AGAIN

    def owes(self, row: sqlite3.Row, late: bool = False) -> bool:
        """Whether an answer to the row is still to come, so that nobody is told it was lost: its replay is due or asked
        for again, its first turn ended a moment ago, or its chat's live turn is before it. Or it is a batch of files
        whose first turn died with its gateway: the file loop starts it once more. Or its chat is held, however long.
        `late`: the wait for what OpenClaw may still bring counts no more, for gateway after gateway crashed before it
        was over (#762)."""
        if self.intake.queue.held(int(row["chat_id"])):
            return True
        if int(row["id"]) in self._again or self.due(int(row["id"]), soon=True, resumed=not late):
            return True
        waited = late or self.window_over()
        if not waited and self._dead_run(row):
            return True  # the new gateway's channel is not open yet, or OpenClaw may still send what the dead one left
        boot = self.boot()
        if row["kind"] == "attachment" and row["replayed_at"] is None and self._files_again(row):
            return not late or self.window_over()
        return (
            self.conn.execute(
                "SELECT 1 FROM host_run WHERE (chat_id = ? AND boot_id = ? AND ended_at IS NULL AND expires_at > ?) "
                "OR (host_message_id = ? AND ended_at > ? AND ?)",
                (
                    row["chat_id"],
                    boot,
                    self.clock(),
                    row["id"],
                    self.clock() - SETTLE_SECONDS,
                    row["replayed_at"] is None,
                ),
            ).fetchone()
            is not None
        )

    def _dead_run(self, row: sqlite3.Row) -> bool:
        """A run of the row died with its gateway, and may still be answered (`due`)."""
        boot = self.boot()
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND ended_at IS NULL AND (? IS NULL OR boot_id != ?) "
            "AND registered_at > ?",
            (row["id"], boot, boot, self._started - REPORT_SECONDS),
        ).fetchone()
        return found is not None

    def _files_again(self, row: sqlite3.Row) -> bool:
        """The file loop starts the batch once more, for its turn died: as FileTurns._unanswered takes it, whose limit
        of a day counts here too, or a text would wait for a batch nobody takes."""
        now = self.clock()
        found = self.conn.execute(
            "SELECT 1 FROM host_update u WHERE u.host_message_id = ? AND u.issued_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = u.host_message_id "
            "AND (r.succeeded = 1 OR (r.ended_at IS NULL AND r.expires_at > ? AND r.boot_id = ?)))",
            (row["id"], now - LOOKBACK_SECONDS, now, self.boot()),
        ).fetchone()
        return found is not None and self._dead_run(row)

    def _retries(self) -> list[sqlite3.Row]:
        """The replays to ask for again now, whose run did not come after all."""
        if not self.ready() or self.boot() is None:
            return []
        rows = []
        for row_id, (_, at) in list(self._again.items()):
            if at > self.mono():
                continue
            row = self.conn.execute(
                "SELECT * FROM host_message WHERE id = ? AND answered_at IS NULL AND missed_at IS NULL "
                "AND cancelled_at IS NULL",
                (row_id,),
            ).fetchone()
            if row is None or self._came(self._run_of(row_id)):
                del self._again[row_id]
            elif not self._held(row_id):
                rows.append(row)
        return rows

    def _held(self, row_id: int) -> bool:
        """Another live run has the row: OpenClaw resumed its cut turn."""
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND run_id != ? AND ended_at IS NULL AND expires_at > ? "
            "AND boot_id = ?",
            (row_id, self._run_of(row_id), self.clock(), self.boot()),
        ).fetchone()
        return found is not None

    async def tick(self) -> None:
        if self.mono() - self._pruned >= PRUNE_SECONDS:
            self._pruned = self.mono()
            self.turns.prune()
            self._forget_closed()
        await self.drain()
        held: set[int] = set()  # chats passed over in this tick: a hold that ends meanwhile lets no later message pass
        await self.intake.look_again()
        self.skip_too_old()
        for row in self._retries():
            if self._waits(row, held):
                continue
            if not await self._try(row):
                return  # the gateway does not take calls now: the rest waits for the next tick, in its order
        rows = {int(row["id"]): row for row in [*self.due(), *self._own()]}
        for _, row in sorted(rows.items()):
            if self._waits(row, held) or self.before(row):
                continue  # an earlier message of the conversation goes first
            if row["replayed_at"] is not None and self._behind_files(row):
                continue
            # an earlier replay's RPC was awaited: a run may have taken it (#313)
            still = self.due(int(row["id"])) or self._own(int(row["id"]))
            if still and not await self._try(still[0]):
                return

    async def _try(self, row: sqlite3.Row) -> bool:
        """`_replay`. A row Core itself fails at holds up no other: it is tried again, and after a minute it is left to
        the ledger, whose ten minutes are no longer put off."""
        row_id = int(row["id"])
        try:
            took = await self._replay(row)
        except Exception as exc:
            tries, first = self._broken.get(row_id, (0, self.mono()))
            self._broken[row_id] = (tries + 1, first)
            log.warning("a replay could not be made: %s", type(exc).__name__)  # its text may carry a person's data
            if tries + 1 >= HOLD_AFTER_TRIES and self.mono() - first >= HOLD_AFTER_SECONDS:
                del self._broken[row_id]
                self._again.pop(row_id, None)
                self.conn.execute("UPDATE host_message SET replayed_at = 0 WHERE id = ?", (row_id,))
                self.events.log("replay_failed", gatewaycall.failure(exc))
            return True
        self._broken.pop(row_id, None)
        return took

    def _waits(self, row: sqlite3.Row, held: set[int]) -> bool:
        """The row's talk begins anew now (#627, #815), or did when an earlier row was looked at: a later tick's."""
        chat = int(row["chat_id"])
        if self.intake.queue.held(chat):
            held.add(chat)
        return chat in held

    def _kept(self, chat: int) -> list[sqlite3.Row]:
        """The chat's texts that wait for a turn of Core's, in order: kept back (#627, #818), or open again after a run
        that brought no answer (#815). One from before the rule of `skip_too_old` that nobody answered for a day is
        nobody's any more, as in due()."""
        return self.conn.execute(
            "SELECT * FROM host_message m WHERE kind = 'text' AND chat_id = ? "
            "AND MAX(created_at, COALESCE(spooled_at, 0)) > ? AND answered_at IS NULL AND missed_at IS NULL "
            "AND cancelled_at IS NULL AND joined_to IS NULL AND replayed_at IS NULL "
            "AND (spooled_at IS NOT NULL OR EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id)) "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id "
            "AND (r.ended_at IS NULL OR r.succeeded = 1)) ORDER BY id",
            (chat, self.clock() - LOOKBACK_SECONDS),
        ).fetchall()

    def _own(self, only: int | None = None) -> list[sqlite3.Row]:
        """The kept texts Core took from OpenClaw itself, so that no run of OpenClaw's can come (`ChannelIntake.own`):
        they need no wait for one, and the gateway runs each behind the turn before it. Not one with a file sent before
        it, whose turn the file loop starts first."""
        if not self.ready() or self.boot() is None:
            return []
        ids = self.intake.own if only is None else self.intake.own & {only}
        chats = {self._chat_of(row_id) for row_id in ids} - {None}
        rows = [row for chat in chats for row in self._kept(chat) if int(row["id"]) in ids]  # type: ignore[arg-type]
        return [row for row in rows if not self.intake.waits_for_files(row) and not self._behind_a_file(row)
                and not self._just_ended(row)]  # fmt: skip

    def _just_ended(self, row: sqlite3.Row) -> bool:
        """A run of the row ended a moment ago: its answer, or its failed send, may still be reported."""
        found = self.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND ended_at > ?",
            (row["id"], self.clock() - ENDED_GRACE_SECONDS),
        ).fetchone()
        return found is not None

    def _talk(self, row: sqlite3.Row) -> str:
        """The conversation the row is of: a topic is one of its own, Klepa's tab is the chat's."""
        chat, message = int(row["chat_id"]), message_of(self.journal.get(int(row["source_update_id"])) or {})
        return session_key(chat, kept_thread(self.journal.conn, chat, thread_of(message)), self.turns.agents)

    def tab_gone(self, chat: int, thread: int | None) -> bool:
        """Telegram says that the topic is gone: whether it was Klepa's own tab, which is forgotten now (#719)."""
        if self.topics is None or thread is None or not self.topics.own_tab(chat, thread):
            return False
        if self.topics.purpose_of(chat, thread) is not None:
            self.topics.forget(chat, thread)
        return True

    def tab_gone_under(self, run_id: str) -> bool:
        """`tab_gone`, of the topic of the message OpenClaw's own run answered."""
        row = self.conn.execute(
            "SELECT m.chat_id, m.source_update_id FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
            "WHERE r.run_id = ? AND m.source_update_id IS NOT NULL",
            (run_id,),
        ).fetchone()
        if row is None:
            return False
        return self.tab_gone(int(row[0]), thread_of(message_of(self.journal.get(int(row[1])) or {})))

    async def place(self, chat: int, thread: int | None) -> int | None:
        """The topic an answer goes to now: the message's own, or Klepa's tab of today, made if need be, when that one
        was deleted. None, the chat itself, when Telegram makes none."""
        if self.topics is None or kept_thread(self.journal.conn, chat, thread) == thread:
            return thread
        try:
            return await self.topics.thread(chat, CHAT)
        except (TelegramError, NotSent, Ambiguous):
            return None

    def before(self, row: sqlite3.Row) -> bool:
        """#818: an older text of the conversation still waits for its turn, so this one goes behind it. Not behind one
        that waits for a file: the file loop starts those. And behind none for ever (`_blocks`)."""
        chat, row_id = int(row["chat_id"]), int(row["id"])
        asked = [
            again
            for old in {*self._again, *self._asking}
            if old < row_id
            for again in self.conn.execute(
                "SELECT * FROM host_message WHERE id = ? AND chat_id = ? AND answered_at IS NULL "
                "AND missed_at IS NULL AND cancelled_at IS NULL",
                (old, chat),
            )
        ]
        older = [*(old for old in self._kept(chat) if int(old["id"]) < row_id), *asked]
        if not older:
            return False
        talk = self._talk(row)
        return any(
            self._talk(old) == talk and not self.intake.waits_for_files(old) and self._blocks(old) for old in older
        )

    def _blocks(self, old: sqlite3.Row) -> bool:
        """A kept text holds up the later ones for BEHIND_SECONDS in which it could have had its turn: not while its
        chat is held or a person's turn runs in it, and only while the gateway runs. After that it holds up none."""
        old_id, chat = int(old["id"]), int(old["chat_id"])
        if old_id in self._overdue:
            return False
        live = self.conn.execute(
            "SELECT 1 FROM host_run WHERE chat_id = ? AND boot_id = ? AND ended_at IS NULL AND expires_at > ? "
            "AND substr(run_id, 1, ?) != ? AND host_message_id IS NOT ?",  # its own: a call that failed leaves one
            (chat, self.boot(), self.clock(), len(JOB_PREFIX), JOB_PREFIX, old_id),
        ).fetchone()
        ran = self.running_time()
        if live is not None or self.intake.holding() or self.intake.queue.held(chat):
            self._waited_for.pop(old_id, None)
            return True
        if ran - self._waited_for.setdefault(old_id, ran) < BEHIND_SECONDS:
            return True
        del self._waited_for[old_id]
        self._overdue.add(old_id)
        self.events.log("kept_text_passed", None)
        return False

    def _forget_closed(self) -> None:
        """What is kept in memory of rows that are over goes."""
        rows = self.conn.execute(
            "SELECT id FROM host_message WHERE kind = 'text' AND answered_at IS NULL AND missed_at IS NULL "
            "AND cancelled_at IS NULL AND joined_to IS NULL"
        )
        still = {int(row[0]) for row in rows}
        self.intake.own &= still
        self._overdue &= still
        self._waited_for = {row_id: at for row_id, at in self._waited_for.items() if row_id in still}
        self._broken = {row_id: tried for row_id, tried in self._broken.items() if row_id in still}

    async def release(self, chat: int) -> bool:
        """#627: that chat's hold ends. The first of its messages that waited is run now, before the chat may go on, so
        that nothing written later passes it. True when one was: the next may go. False when the rest is for the ticks:
        none is left, the gateway does not take it, or a file sent before it goes first, and takes it along; or the chat
        waits for a refused conversation too, whose reset would end the run (#815). What waited for longer than a day
        gets no answer here either."""
        self.skip_too_old()
        if self.repairing(chat):
            return False
        waited = self._kept(chat)
        first = next((row for row in waited if not self.intake.waits_for_files(row)), None)
        if first is None or not self.ready() or self.boot() is None or self._just_ended(first):
            return False
        if self._behind_a_file(first):  # their grace counts from now: else a tick of the replay's may be before its
            again = [(self.clock(), row["id"]) for row in waited if row["spooled_at"] is not None]
            self.conn.executemany("UPDATE host_message SET spooled_at = ? WHERE id = ?", again)
            return False
        if any(self._chat_of(row_id) == chat for row_id in self._again):
            return False
        try:
            return await self._replay(first)
        except Exception:  # the reset before it stands
            log.exception("the replay of a message that waited failed")
            return False

    def _behind_a_file(self, row: sqlite3.Row) -> bool:
        """A batch of files sent before the text has no turn yet, however long the text waited for it already. A press
        goes behind none (#385)."""
        if is_press(self.journal.get(int(row["source_update_id"]))):
            return False
        found = self.conn.execute(
            "SELECT 1 FROM host_message m WHERE kind = 'attachment' AND chat_id = ? AND message_id % ? < ? "
            "AND answered_at IS NULL AND missed_at IS NULL AND cancelled_at IS NULL AND joined_to IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id) LIMIT 1",
            (row["chat_id"], PART_STRIDE, row["message_id"]),
        ).fetchone()
        return found is not None

    def _behind_files(self, row: sqlite3.Row) -> bool:
        """Files sent before the text, whose turn died with the same gateway: theirs is started again first."""
        batches = self.conn.execute(
            "SELECT * FROM host_message WHERE kind = 'attachment' AND chat_id = ? AND message_id % ? < ? "
            "AND answered_at IS NULL AND missed_at IS NULL AND cancelled_at IS NULL AND joined_to IS NULL "
            "AND replayed_at IS NULL",
            (row["chat_id"], PART_STRIDE, row["message_id"]),
        ).fetchall()
        return any(self._files_again(batch) for batch in batches)

    def _chat_of(self, row_id: int) -> int | None:
        row = self.conn.execute("SELECT chat_id FROM host_message WHERE id = ?", (row_id,)).fetchone()
        return None if row is None else int(row[0])

    async def press(self, update_id: int) -> bool:
        """1b-8 (#350): a quick answer pressed is the person's word, and no run of OpenClaw's ever brings it, so it is
        replayed at once, without #313's wait for one behind a run of that chat. False when the gateway did not take it:
        the ticks do then."""
        if not self.ready() or self.boot() is None:
            return False  # the ticks take it once the gateway runs
        row = self.conn.execute(
            "SELECT * FROM host_message WHERE source_update_id = ? AND kind = 'text' AND replayed_at IS NULL "
            "AND answered_at IS NULL AND missed_at IS NULL AND cancelled_at IS NULL AND joined_to IS NULL",
            (update_id,),
        ).fetchone()
        if row is None:
            return True
        self.intake.own.add(int(row["id"]))
        if self._waits(row, set()) or self.before(row):
            return False  # its turn comes behind what waits already (#818)
        try:
            return await self._replay(row)
        except Exception:  # it runs in the background: told here, and the ledger tells the row lost in its time
            log.exception("the replay of a press failed")
            return False

    async def _replay(self, row: sqlite3.Row) -> bool:
        """Ask the gateway to run the row. False when the call failed."""
        boot = self.boot()
        update = self.journal.get(int(row["source_update_id"])) or {}
        press, message = update.get("callback_query"), message_of(update)
        unsure = False
        if isinstance(press, dict):  # 1b-8 (#350): a quick answer pressed, the person's word with the button's text
            text = answer_text(self.conn, press)
        else:
            # what Telegram's own message says is known: Core read it at the dispatch (`core_turn` alone in a journal of
            # before #581), or polled it itself in a restore's hold, where a sender has a first name. What the plugin's
            # hooks told, of a message spooled while Core was away, names no forward
            raw = any(message.get(key) is True for key in ("as_sent", "core_turn"))
            raw = raw or "first_name" in (message.get("from") or {})
            # forwarded or not is lost: never the person's own words, and the model is told (#581)
            unsure = not raw and not self._model_saw(int(row["id"]))
            text = message.get("text")
            if raw or unsure or row["forwarded"]:
                text = self.intake.queue.served_text(row, unsure=unsure)
        row_id = int(row["id"])
        if boot is None:
            return True
        run_id = self._run_of(row_id)
        tries, _ = self._again.pop(row_id, (0, 0.0))
        self.intake.own.discard(row_id)
        # its gateway died under it (`due`), its answer did not leave (#797), or its conversation began anew: it was
        # refused, or cut (host/repair.py)
        if tries == 0 and (self._died(run_id) or self.turns.failed(run_id)):
            run_id = f"{REPLAY_PREFIX}{row_id}{AGAIN}"
        if tries == 0:  # before the call: a stop in the middle, or a call that times out, leaves the ledger waiting
            self.conn.execute("UPDATE host_message SET replayed_at = ? WHERE id = ?", (self.clock(), row_id))
        if not isinstance(text, str) or not text:
            return True  # nothing Core can say again: the ledger tells it lost
        text = late(text, int(row["date"]), self.clock(), self.zone)
        if unsure:
            self.conn.execute("UPDATE host_message SET forwarded = 1 WHERE id = ?", (row_id,))
        self.turns.preregister(run_id, boot, row_id)
        thread = await self.place(int(row["chat_id"]), thread_of(message))
        params = turn_params(row, thread, self.turns.agents, text, run_id)
        self._asking.add(row_id)  # neither kept nor asked for again now: a text that comes meanwhile waits too (#818)
        try:
            await self.rpc(params)
        except Exception as exc:  # the gateway refused or did not answer: asked again while the row is open (#309)
            log.warning("a replay failed: %s", type(exc).__name__)  # its text may carry a person's data
            self.events.log("replay_failed", gatewaycall.failure(exc))
            if self._came(run_id):  # the gateway took the call all the same: this is the row's replay
                return False
            if tries + 1 < REPLAY_TRIES:  # its run stays registered: it may still come
                self._again[row_id] = (tries + 1, self.mono() + RETRY_SECONDS[tries])
            else:  # the ledger's ten minutes are no longer put off (#309)
                self.turns.ended(run_id)
                self.conn.execute("UPDATE host_message SET replayed_at = 0 WHERE id = ?", (row_id,))
            return False
        finally:
            self._asking.discard(row_id)
        self.events.log("message_replayed", {"chat_id": int(row["chat_id"])})
        return True

    def _came(self, run_id: str) -> bool:
        run = self.conn.execute("SELECT prompt_built_at FROM host_run WHERE run_id = ?", (run_id,)).fetchone()
        return run is not None and run["prompt_built_at"] is not None

    def _model_saw(self, row_id: int) -> bool:
        """Whether Core heard from the model of OpenClaw's own run of the row (its reply, or a tool call), which carries
        the plugin's forwarded mark. A blocked run, one never run, or one that died before saying anything leaves its
        framing unknown (1b-2b review I5, #313), and so does a replay, whose text is Core's own."""
        return (
            self.conn.execute(
                "SELECT 1 FROM host_run WHERE host_message_id = ? AND reached_model_at IS NOT NULL "
                "AND substr(run_id, 1, ?) != ?",
                (row_id, len(REPLAY_PREFIX), REPLAY_PREFIX),
            ).fetchone()
            is not None
        )

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # one bad tick must not end Core's other loops
                log.exception("the replay tick failed")
            await sleep_or_stop(stop, TICK_SECONDS)

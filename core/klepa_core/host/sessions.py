"""Core begins people's conversations in the gateway anew itself (#93, #766).

A reset draws a line in the session: nothing said before reaches the model again, and the text stays in the gateway's
store, as the owner wants it (2026-12-22). A delete is no way to begin anew. The next turn would carry the last
messages from the Telegram plugin's cache, which only a session's reset time cuts off. And a reset of a session that is
not there creates it in the name of who asked. OpenClaw takes such a session for the gateway owner's: on every change
between a person's turn and one Core starts it stops trusting the names of Core's tools (#766). So a session is reset
where it is, one that is not there is left alone, and only the nightly forget deletes one a gateway call created, for
the person's next message to create it as theirs.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from datetime import time as time_of_day
from pathlib import Path
from typing import Any, Literal, NamedTuple
from zoneinfo import ZoneInfo

from ..aio import sleep_or_stop
from ..events import EventLog
from ..processing.jobs import BEING_READ, KINDS, being_read
from . import runtime as rt
from .gatewaycall import GatewayCallError
from .ledger import LOOKBACK_SECONDS
from .reference import HostLayout

log = logging.getLogger(__name__)

RESET_SECONDS = 30.0  # for the look at one session and its reset together
CALL_SECONDS = 30.0  # for each call where nobody holds a clock on the whole: a chat may have many topics

# before the next try of a delete the gateway cannot do yet, for a job whose turn has just ended; and no pause is begun
# after this long in all. Never for a person's session: a delete ends its running turn, and one may have begun meanwhile
DELETE_AGAIN_SECONDS = (0.5, 1.0, 2.0, 4.0)
DELETE_WITHIN_SECONDS = 10.0

# a gateway method's call with its limit in seconds, made from a worker thread (host/gatewaycall.py)
Call = Callable[[str, dict[str, object], float], dict[str, Any]]

PRUNE_AT = time_of_day(4, 15)  # local: after the snapshot (03:30), while the family sleeps
PRUNE_UNTIL = time_of_day(6, 0)  # a catch-up run later than this (the Mac slept) forgets nobody: the next night does
# a person's session lives at most a week in the gateway (proposed to the owner, who agreed, 2026-12-02)
KEEP_SECONDS = 7 * 86_400.0
RESTORE_MARK = "restore_forget_sessions"  # set by a restore: people's sessions hold turns from after the snapshot
SLACK_SECONDS = 12 * 3_600.0  # last week's forget ended a little after 04:15, or the clock moved an hour (DST)


class Begun(NamedTuple):
    """How a conversation began anew, and the sessions that were reset: not the deleted ones."""

    how: Literal["reset", "deleted", "missing", "failed"]
    keys: tuple[str, ...] = ()


def reset(call: Call, layout: HostLayout, key: str) -> bool:
    """Begin one session of Core's own gateway anew, whoever created it; its transcript stays. False when there is no
    such session: nothing was reset then. False too when the call failed or took longer than RESET_SECONDS: the gateway
    may have done it all the same, or still do it, and it ends the session's running turn first."""
    until = time.monotonic() + RESET_SECONDS
    try:
        rows = [row for row in listed(call, RESET_SECONDS) if row.get("key") == key]
        return bool(rows) and all(_reset(call, row, until - time.monotonic()) for row in rows)
    except (rt.HostRuntimeError, OSError) as exc:
        log.warning("a session was not reset: %s", _why(exc))
        return False


def begin_anew(
    call: Call,
    layout: HostLayout,
    base: str,
    *,
    topics: bool = True,
    remake: Collection[str] = (),
    others: bool = True,
) -> Begun:
    """Begin a person's conversation anew: the chat's session (`base`) and, with `topics`, each of its topics'
    (`<base>:thread:...`). "missing": there is none, and none is made. Of `remake` a session a gateway call created
    is deleted, and the person's next message creates it as theirs; the turn of that message may carry the last few
    messages from the Telegram plugin's cache. Without `others` only such sessions are touched."""
    deleted, keys = False, []
    try:
        for row in listed(call):
            key = str(row.get("key", ""))
            if key != base and not (topics and key.startswith(base + ":")):
                continue
            if key in remake and gateway_made(row):
                if not _delete(call, layout, key, session=row.get("sessionId")):
                    return Begun("failed")
                deleted = True
            elif not others:
                continue
            elif not _reset(call, row, CALL_SECONDS):
                return Begun("failed")
            else:
                keys.append(key)
        if deleted:
            _sweep(layout)
    except (rt.HostRuntimeError, OSError) as exc:
        log.warning("a conversation did not begin anew: %s", _why(exc))
        return Begun("failed")
    return Begun("deleted" if deleted else "reset" if keys else "missing", tuple(keys))


def _why(exc: Exception) -> str:
    """The code of what the gateway refused, or the error's kind: its text names the person's chat."""
    return exc.code if isinstance(exc, GatewayCallError) else type(exc).__name__


def gateway_made(row: Mapping[str, Any]) -> bool:
    """A listed session belongs to the gateway's owner: a call created it, not a person's message. OpenClaw gives such
    a creator, or such an owner, a profile. One without a creator belongs to nobody, and nothing changes for it."""
    owner, creator = _record(row.get("owner")).get("actor"), _record(row.get("createdActor"))
    if isinstance(owner, dict) and owner.get("type") == "human":
        return True
    return _record(creator.get("identity")).get("type") == "profile"


def _record(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _reset(call: Call, row: Mapping[str, Any], timeout: float) -> bool:
    """`expectedSessionId`: the gateway refuses when the session is gone meanwhile, where it would create one."""
    params: dict[str, object] = {"key": row.get("key"), "reason": "reset"}
    if isinstance(row.get("sessionId"), str):
        params["expectedSessionId"] = row["sessionId"]
    if timeout <= 0:
        return False
    answer = call("sessions.reset", params, timeout)
    return answer.get("ok", True) is not False


# Core deletes from several threads (a forget, the jobs' sessions, a reminder's words). The gateway renames a transcript
# to its archive and then opens that: a sweep in between would remove it, and the delete would fail (#555)
_ONE_AT_A_TIME = threading.Lock()


def _delete(
    call: Call,
    layout: HostLayout,
    key: str,
    *,
    session: object = None,
    again: Sequence[float] = (),
    purge: bool = False,
) -> bool:
    """Delete one session with its transcript and unlink the archive the gateway names, inside its state folder.
    `session`: its id, so that one made anew meanwhile stays. Core asks as soon as a turn has ended, and the gateway,
    which still puts its run away, answers "still active; try again in a moment" (#803): `again`, the pauses before it
    is asked again. Other deletes may go in a pause. `purge`: OpenClaw keeps no copy of it either."""
    expected = {"expectedSessionId": session} if isinstance(session, str) else {}
    params: dict[str, object] = {"key": key, "purge" if purge else "deleteTranscript": True, **expected}
    begun = time.monotonic()
    for pause in (*again, None):
        try:
            with _ONE_AT_A_TIME:
                return _delete_now(call, layout, params)
        except GatewayCallError as exc:
            late = pause is None or time.monotonic() - begun + pause > DELETE_WITHIN_SECONDS
            if exc.code != "UNAVAILABLE" or late:
                raise
            assert pause is not None
            time.sleep(pause)
    raise AssertionError("the last try returns or raises")


def _delete_now(call: Call, layout: HostLayout, params: dict[str, object]) -> bool:
    deleted = call("sessions.delete", params, CALL_SECONDS)
    if deleted.get("ok", True) is False:
        return False
    state = (layout.host_dir / "state").resolve()
    archived = deleted.get("archived")
    for name in archived if isinstance(archived, list) else []:
        path = Path(str(name)).resolve()
        if path.is_relative_to(state) and ".deleted." in path.name:  # the gateway's own archive, nothing else
            path.unlink(missing_ok=True)
    return True


def _sweep(layout: HostLayout) -> None:
    """A delete cut short after the gateway's own (a timeout, a crash) left an archive no later delete names: Core is
    the only one that deletes sessions in its gateway, so every .deleted. archive is swept."""
    state = (layout.host_dir / "state").resolve()
    with _ONE_AT_A_TIME:
        for path in (layout.host_dir / "state" / "agents").glob("*/sessions/*.deleted.*"):
            if path.resolve().is_relative_to(state) and not path.is_symlink():
                path.unlink(missing_ok=True)


def chat_keys(listed: Iterable[str], base: str) -> list[str]:
    """The sessions of one chat among those the gateway lists: its own and each topic's."""
    return [key for key in listed if key == base or key.startswith(base + ":")]


def delete_one(call: Call, layout: HostLayout, key: str, *, again: Sequence[float] = ()) -> bool:
    """Delete one finished turn's session with its transcript (a reminder message's, 2026-12-18): True once gone."""
    try:
        if not _delete(call, layout, key, again=again):
            return False
        _sweep(layout)
    except (rt.HostRuntimeError, OSError):
        return False
    return True


# turns.job_key and rounds_key: Core's background jobs in channel mode (1b-4), the rounds' small steps (#638) too
JOB_SESSIONS = ("agent:main:klepa-job:", "agent:rounds:klepa-job:")


def delete_jobs(call: Call, layout: HostLayout) -> bool:
    """Channel mode (1b-4): delete every background job's session with its transcript, so no job carries an earlier
    one's pages. No reset after it, which would make the session again (proven live). True once none is left."""
    return _delete_listed(call, layout, lambda key: key.startswith(JOB_SESSIONS), again=DELETE_AGAIN_SECONDS)


LINK_SESSIONS = "agent:main:klepa-link:"  # turns.link_key: the runs that read a page (#737)
CLEAN_SESSIONS = "agent:rounds:klepa-clean:"  # turns.clean_key: those that write a look's questions (#638)


def delete_links(
    call: Call, layout: HostLayout, takes: Callable[[str], bool] = lambda key: True, *, of: str = LINK_SESSIONS
) -> tuple[list[int], bool]:
    """Delete the sessions of runs that read a page, or of another lane (`of`): the messages they were for, and whether
    all of them are gone. For good: of every other deleted session OpenClaw keeps a compressed copy (#702), which is
    wanted of what the family said, and not of a stranger's page."""
    gone: list[int] = []
    try:
        rows = listed(call)
    except (rt.HostRuntimeError, OSError):
        return gone, False
    complete = True
    for row in rows:
        key, session = str(row.get("key", "")), row.get("sessionId")
        if not key.startswith(of) or not takes(key):
            continue
        try:  # the gateway purges none without its id
            deleted = isinstance(session, str) and _delete(
                call, layout, key, session=session, again=DELETE_AGAIN_SECONDS, purge=True
            )
        except (rt.HostRuntimeError, OSError):
            deleted = False
        complete = complete and deleted
        if deleted and (message := key.removeprefix(of)).isdecimal():
            gone.append(int(message))
    return gone, complete


PROBE_SESSIONS = (":klepa-probe:", ":klepa-modelprobe:")  # supervisor.Supervisor._issue_probe: the start gate's


def delete_probes(call: Call, layout: HostLayout, running: Collection[str]) -> bool:
    """Every session a start gate's probe left, but for those of `running` ones. True once none is left."""
    return _delete_listed(call, layout, lambda key: key not in running and any(name in key for name in PROBE_SESSIONS))


# people's chats before their own agents (#494), and reminder words that ran on main just before the upgrade
PERSON_SESSIONS_ON_MAIN = ("agent:main:telegram:direct:", "agent:main:klepa-say:")
LIST_PAGE = 100  # sessions.list gives the newest 100 by default; Core pages through every one
LIST_PAGES_MAX = 1000
PRUNED_MARK = "main_sessions_pruned"


def prune_person_sessions(call: Call, layout: HostLayout) -> bool:
    """#494: once members have agents of their own, the sessions of their chats left on main are nobody's turn any
    more (Core refuses them); they go with their transcripts, after the pre-upgrade copy. True once none is left."""
    return _delete_listed(call, layout, lambda key: key.startswith(PERSON_SESSIONS_ON_MAIN))


def listed(call: Call, timeout: float = CALL_SECONDS) -> list[dict[str, Any]]:
    """Every session the gateway lists, each agent's (the RPC's combined view), page by page."""
    until, rows = time.monotonic() + timeout, []
    for page in range(LIST_PAGES_MAX):
        params: dict[str, object] = {"limit": LIST_PAGE, "offset": page * LIST_PAGE}
        answer = call("sessions.list", params, max(0.1, until - time.monotonic()))
        found = answer.get("sessions")
        if not isinstance(found, list):  # "there is none" would count as done
            raise rt.HostRuntimeError("sessions.list gave no list")
        fresh = [item for item in found if isinstance(item, dict)]
        rows += fresh
        if answer.get("hasMore") is not True or not fresh:
            break
    return rows


def listed_keys(call: Call) -> list[str]:
    return [str(row.get("key", "")) for row in listed(call)]


def gateway_made_keys(call: Call) -> set[str]:
    """The sessions a gateway call created. None of them known when the gateway does not say."""
    try:
        return {str(row.get("key", "")) for row in listed(call) if gateway_made(row)}
    except (rt.HostRuntimeError, OSError):
        return set()


def _delete_listed(
    call: Call, layout: HostLayout, takes: Callable[[str], bool], *, again: Sequence[float] = ()
) -> bool:
    try:
        keys = [key for key in listed_keys(call) if takes(key)]
        for key in keys:
            if not _delete(call, layout, key, again=again):
                return False
        _sweep(layout)
    except (rt.HostRuntimeError, OSError):
        return False
    return True


# a chat's key, its sessions to delete, whether the rest is due, and a last look: None when that says no
NightlyRemake = Callable[[str, Collection[str], bool, Callable[[], bool]], Awaitable[bool | None]]


class SessionPruner:
    """People's sessions, forgotten in the gateway once a week at night: the model forgets the last few turns, and
    everything stays findable through Core. `members`: each person's Telegram id and session key. `made`: the
    sessions a gateway call created (#766). A person's among them is due at once, and `remake` takes it, with the chat's
    others when the week is over, once nothing of theirs waits: a message Core started itself in the empty place would
    create it as the gateway's again. It asks that once more when its turn has come (#778). `readable`: the kinds of
    file Core reads now. `keeps`: something was forgotten for that person, so nothing of theirs is deleted:
    the reset after the forget would go with the session, and earlier messages could come back (#627)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        members: Mapping[str, tuple[int, str]],
        forget: Callable[[str], Awaitable[bool]],
        timezone: str,
        events: EventLog,
        *,
        ready: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        made: Callable[[], Awaitable[set[str]]] | None = None,
        remake: NightlyRemake | None = None,
        readable: Callable[[], Collection[str]] = lambda: KINDS,
        keeps: Callable[[str], bool] = lambda person: False,
    ) -> None:
        self.made, self.remake, self.keeps, self.readable = made, remake, keeps, readable
        self.tz = ZoneInfo(timezone)
        self.events = events
        self.ready = ready
        self.conn = conn
        self.members = members
        self.forget = forget
        self.clock = clock

    async def run(self, day: str) -> None:
        if not PRUNE_AT <= datetime.fromtimestamp(self.clock(), self.tz).time() < PRUNE_UNTIL:
            return  # a catch-up in the daytime: a person may be mid-conversation (the final review's I2)
        if not self.ready():
            return  # the gateway is not running: the next night
        began = self.clock()
        made = await self.made() if self.made is not None and self.remake is not None else set()
        for person, (telegram_id, key) in self.members.items():
            name = f"session_forgotten:{person}"
            row = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (name,)).fetchone()
            due = row is None or self.clock() - float(row[0]) >= KEEP_SECONDS - SLACK_SECONDS
            theirs = [] if self.keeps(person) else chat_keys(made, key)
            if self._live(telegram_id):
                continue  # the person is talking: the next night
            if theirs and self.remake is not None and self._quiet(telegram_id):
                still = functools.partial(self._unused, telegram_id, began)
                done = await self.remake(key, theirs, due, still)
                if done is None:  # somebody just used it: the next night, its week too
                    self.events.log("session_remake_waits", {"person": person})
                    continue
            elif due:
                done = await self.forget(key)
            else:
                if theirs:
                    self.events.log("session_remake_waits", {"person": person})
                continue
            if not done:
                self.events.log("session_forget_failed", {"person": person})
            elif due:
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (name, repr(self.clock())),
                )

    def _quiet(self, telegram_id: int) -> bool:
        """No message of the chat waits for an answer, and no file is being read. One older than a day is told lost by
        now, and one joined to a file is answered with it."""
        found = self.conn.execute(
            "SELECT 1 FROM host_message WHERE chat_id = ? AND created_at > ? AND answered_at IS NULL "
            "AND cancelled_at IS NULL AND missed_at IS NULL AND joined_to IS NULL "
            f"UNION ALL {BEING_READ} LIMIT 1",
            (telegram_id, self.clock() - LOOKBACK_SECONDS, being_read(self.readable())),
        ).fetchone()
        return found is None

    def _unused(self, telegram_id: int, since: float) -> bool:
        """Still quiet, and no message came since the job began, answered or not."""
        came = self.conn.execute(
            "SELECT 1 FROM host_message WHERE chat_id = ? AND MAX(created_at, COALESCE(spooled_at, 0)) >= ? LIMIT 1",
            (telegram_id, since),
        ).fetchone()
        return came is None and self._quiet(telegram_id)

    def _live(self, telegram_id: int) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM host_run WHERE sender_id = ? AND ended_at IS NULL AND expires_at > ? LIMIT 1",
                (telegram_id, self.clock()),
            ).fetchone()
            is not None
        )


class RestoreForget:
    """After a restore, people's sessions still hold the turns that came after the snapshot, facts hidden since
    among them. Every one is forgotten once the gateway runs, before any person's message is served (the queue's
    `held`), at any hour: nobody is mid-conversation, since nothing was served yet.

    The channel waits for it (`before_channel`): OpenClaw drops for good a message whose talk begins anew before the
    plugin is asked about it (#1264). After TRIES_BEFORE_CHANNEL failed tries it opens all the same, or nobody could
    reach Klepa; the messages wait in Core, and only the talks still owed are tried again. A `retry` passes between a
    failed try and the opening, for the gateway may still carry out a call that failed, and another before the next.
    A gateway that was away closed the channel, so when it is back all this begins again."""

    TRIES_BEFORE_CHANNEL = 2

    def __init__(
        self,
        conn: sqlite3.Connection,
        members: Mapping[str, tuple[int, str]],
        forget: Callable[[str], Awaitable[bool]],
        events: EventLog,
        *,
        ready: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        retry: float = 30.0,
    ) -> None:
        self.conn = conn
        self.members = members
        self.forget = forget
        self.events = events
        self.ready = ready
        self.clock = clock
        self.retry = retry
        self._tries = 0
        self._channel_may_open = False
        self._begun: set[str] = set()  # by this Core; `held` keeps every turn from them until all have begun

    def pending(self) -> bool:
        return self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (RESTORE_MARK,)).fetchone() is not None

    def before_channel(self) -> bool:
        return not self._channel_may_open and self.pending()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set() and self.pending():
            if not self.ready():
                self._tries, self._channel_may_open = 0, False
                await sleep_or_stop(stop, min(self.retry, 1.0))
                continue
            if self._tries >= self.TRIES_BEFORE_CHANNEL and not self._channel_may_open:
                self._channel_may_open = True
                await self._pause(stop)  # what waited at Telegram comes in now
                continue
            self._tries += 1
            if await self._try():
                self.conn.execute("DELETE FROM host_setting WHERE key = ?", (RESTORE_MARK,))
                self.events.log("restore_sessions_forgotten", {"people": len(self.members)})
                return
            await self._pause(stop)

    async def _pause(self, stop: asyncio.Event) -> None:
        """`retry` seconds, or until the gateway goes away."""
        left = self.retry
        while left > 0 and self.ready() and not stop.is_set():
            await sleep_or_stop(stop, min(left, 1.0))
            left -= 1.0

    async def _try(self) -> bool:
        """Every talk still owed, once; whether all have begun anew."""
        failed = False
        for person, (_, key) in self.members.items():
            if person in self._begun:
                continue
            try:
                begun = await self.forget(key)
            except Exception as exc:  # one person's must not keep the others from theirs
                log.warning("a session was not forgotten after a restore: %s", type(exc).__name__)
                begun = False
            if begun:
                self._begun.add(person)
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"session_forgotten:{person}", repr(self.clock())),
                )
            else:
                failed = True
                self.events.log("session_forget_failed", {"person": person, "after": "restore"})
        return not failed


class MainPrune:
    """#494: people's sessions left on main are deleted once, as soon as the gateway runs; a failure is tried again.
    Marked in host_setting, so a later start does nothing."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        prune: Callable[[], Awaitable[bool]],
        events: EventLog,
        *,
        ready: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        retry: float = 30.0,
    ) -> None:
        self.conn = conn
        self.prune = prune
        self.events = events
        self.ready = ready
        self.clock = clock
        self.retry = retry

    def done(self) -> bool:
        return self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (PRUNED_MARK,)).fetchone() is not None

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set() and not self.done():
            if not self.ready():
                await sleep_or_stop(stop, min(self.retry, 1.0))
                continue
            if await self.prune():
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                    (PRUNED_MARK, repr(self.clock())),
                )
                self.events.log(PRUNED_MARK)
                return
            self.events.log("main_sessions_prune_failed")
            await sleep_or_stop(stop, self.retry)

"""Core forgets the gateway's sessions itself (#93).

In OpenClaw 2026.12.16 a reset only puts a boundary into a session: the old rows stay in the gateway's store, every
picture the model saw among them, until the store reaches its 10 GB budget. A delete with the transcript removes
them, but keeps the transcript as a compressed archive whose path the answer names; and with no reset after it, the
next turn would carry earlier messages from the Telegram plugin's message cache (proven live). So a forget is all
three: delete with the transcript, unlink the archive, reset. The archive is a copy: the transcript stays packed in the
store itself until OpenClaw expires it, a minute later (session.maintenance.resetArchiveRetention, #702).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from datetime import time as time_of_day
from pathlib import Path
from zoneinfo import ZoneInfo

from ..aio import sleep_or_stop
from ..events import EventLog
from . import runtime as rt
from .reference import HostLayout
from .runtime import Runner, Runtime

PRUNE_AT = time_of_day(4, 15)  # local: after the snapshot (03:30), while the family sleeps
PRUNE_UNTIL = time_of_day(6, 0)  # a catch-up run later than this (the Mac slept) forgets nobody: the next night does
KEEP_SECONDS = 7 * 86_400.0  # a person's session lives at most a week in the gateway (the owner, 2026-12-02)
RESTORE_MARK = "restore_forget_sessions"  # set by a restore: people's sessions hold turns from after the snapshot
SLACK_SECONDS = 12 * 3_600.0  # last week's forget ended a little after 04:15, or the clock moved an hour (DST)


def reset(runtime: Runtime, layout: HostLayout, key: str, *, run: Runner = rt._run) -> bool:
    """Start one session of Core's own gateway afresh, keeping its transcript: OpenClaw gave up resuming its cut turn
    (a tombstone, 1b-2b). True once the gateway reset it."""
    try:
        answer = rt.openclaw_json(
            runtime,
            layout,
            "gateway",
            "call",
            "sessions.reset",
            "--params",
            json.dumps({"key": key, "reason": "reset"}),
            run=run,
            timeout=30,
        )
    except (rt.HostRuntimeError, OSError):
        return False
    return answer.get("ok", True) is not False


def _delete(runtime: Runtime, layout: HostLayout, key: str, run: Runner) -> bool:
    """Delete one session with its transcript and unlink the archive the gateway names, inside its state folder."""
    deleted = rt.openclaw_json(
        runtime,
        layout,
        "gateway",
        "call",
        "sessions.delete",
        "--params",
        json.dumps({"key": key, "deleteTranscript": True}),
        run=run,
    )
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
    for path in (layout.host_dir / "state" / "agents").glob("*/sessions/*.deleted.*"):
        if path.resolve().is_relative_to(state) and not path.is_symlink():
            path.unlink(missing_ok=True)


def forget(runtime: Runtime, layout: HostLayout, key: str, *, run: Runner = rt._run) -> bool:
    """Forget one session of Core's own gateway: True once it was deleted with its transcript, its archive removed,
    and it was reset. A missing session is reset all the same; anything that fails fails the forget, to be tried
    again."""
    try:
        if not _delete(runtime, layout, key, run):
            return False
        reset = rt.openclaw_json(
            runtime,
            layout,
            "gateway",
            "call",
            "sessions.reset",
            "--params",
            json.dumps({"key": key, "reason": "reset"}),
            run=run,
        )
        if reset.get("ok", True) is False:
            return False
        _sweep(layout)
    except (rt.HostRuntimeError, OSError):
        return False
    return True


def forget_chat(runtime: Runtime, layout: HostLayout, base: str, *, run: Runner = rt._run) -> bool:
    """Channel mode (1b-7a): forget a person's chat in the gateway: its own session (`base`) and the session of each of
    its topics (`<base>:thread:...`), as OpenClaw keys them by the chat's id. With none listed the chat's own is
    reset all the same. True once every one was forgotten."""
    try:
        listed = listed_keys(runtime, layout, run=run)
    except (rt.HostRuntimeError, OSError):
        return False
    keys = [key for key in listed if key == base or key.startswith(base + ":")]
    return all(forget(runtime, layout, key, run=run) for key in (keys or [base]))


def delete_one(runtime: Runtime, layout: HostLayout, key: str, *, run: Runner = rt._run) -> bool:
    """Delete one finished turn's session with its transcript (a reminder message's, 2026-12-18): True once gone."""
    try:
        if not _delete(runtime, layout, key, run):
            return False
        _sweep(layout)
    except (rt.HostRuntimeError, OSError):
        return False
    return True


JOB_SESSIONS = "agent:main:klepa-job:"  # turns.job_key: Core's background jobs in channel mode (1b-4)


def delete_jobs(runtime: Runtime, layout: HostLayout, *, run: Runner = rt._run) -> bool:
    """Channel mode (1b-4): delete every background job's session with its transcript, so no job carries an earlier
    one's pages. No reset after it, which would make the session again (proven live). True once none is left."""
    return _delete_listed(runtime, layout, JOB_SESSIONS, run)


# people's chats before their own agents (#494), and reminder words that ran on main just before the upgrade
PERSON_SESSIONS_ON_MAIN = ("agent:main:telegram:direct:", "agent:main:klepa-say:")
LIST_PAGE = 100  # sessions.list gives the newest 100 by default; Core pages through every one
LIST_PAGES_MAX = 1000
PRUNED_MARK = "main_sessions_pruned"


def prune_person_sessions(runtime: Runtime, layout: HostLayout, *, run: Runner = rt._run) -> bool:
    """#494: once members have agents of their own, the sessions of their chats left on main are nobody's turn any
    more (Core refuses them); they go with their transcripts, after the pre-upgrade copy. True once none is left."""
    return _delete_listed(runtime, layout, PERSON_SESSIONS_ON_MAIN, run)


def listed_keys(runtime: Runtime, layout: HostLayout, *, run: Runner = rt._run) -> list[str]:
    """Every session the gateway lists, each agent's (the RPC's combined view), page by page."""
    keys: list[str] = []
    for page in range(LIST_PAGES_MAX):
        params = json.dumps({"limit": LIST_PAGE, "offset": page * LIST_PAGE})
        listed = rt.openclaw_json(runtime, layout, "gateway", "call", "sessions.list", "--params", params, run=run)
        found = listed.get("sessions")
        rows = [item for item in (found if isinstance(found, list) else []) if isinstance(item, dict)]
        keys += [str(item.get("key", "")) for item in rows]
        if listed.get("hasMore") is not True or not rows:
            break
    return keys


def _delete_listed(runtime: Runtime, layout: HostLayout, prefix: str | tuple[str, ...], run: Runner) -> bool:
    try:
        keys = [key for key in listed_keys(runtime, layout, run=run) if key.startswith(prefix)]
        for key in keys:
            if not _delete(runtime, layout, key, run):
                return False
        _sweep(layout)
    except (rt.HostRuntimeError, OSError):
        return False
    return True


# Copies of the gateway's state from before a runtime upgrade, conversations among them. OpenClaw's Doctor leaves them
# under the gateway's folder when it migrates (`runtime.migrate_state`), and Core its own beside its databases'
# (`upgrade.copy_aside`), of which only the gateway's part goes here.
OLD_COPIES = (
    "state.update-captures/doctor-*",
    "state/agents/*/agent/*.pre-startup-migration-*.bak",
    "state/state/*.pre-startup-migration-*.bak",
)
OLD_ASIDES = "before-upgrade-*/host-state"
ASIDE_STAMP = "%Y%m%dT%H%M%SZ"  # the end of an aside's name, in UTC (`upgrade.copy_aside`)


def _made_at(path: Path) -> float:
    """When a copy was made. Core's own says it in its folder's name: the copy itself carries the times of the state
    it copies, on macOS its birth too. OpenClaw's folder removed in part looks changed today, so its birth counts,
    where it is known."""
    if path.match(OLD_ASIDES):
        try:
            made = datetime.strptime(path.parent.name.rsplit("-", 1)[-1], ASIDE_STAMP)
        except ValueError:
            return path.parent.stat().st_ctime
        return made.replace(tzinfo=UTC).timestamp()
    found = path.stat()
    changed = max(found.st_mtime, found.st_ctime)
    return min(changed, getattr(found, "st_birthtime", changed)) if path.is_dir() else changed


def drop_old_copies(layout: HostLayout, data_dir: Path, now: float) -> tuple[int, int]:
    """#647: nothing else removes those copies in time: OpenClaw's own cleanup waits for an update by its own updater,
    which Core replaces, and Core keeps its last two upgrades' whatever their age. A conversation lives a week in the
    gateway, so a copy goes a week after it was made, once the state is migrated for the pinned version (until then it
    is the way back). How many went, and how many could not: each is tried on its own, and again the next night."""
    if not rt.state_ready(layout):
        return 0, 0
    dropped = failed = 0
    for root, patterns in ((layout.host_dir, OLD_COPIES), (data_dir, (OLD_ASIDES,))):
        for path in sorted(found for pattern in patterns for found in root.glob(pattern)):
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                if now - _made_at(path) < KEEP_SECONDS - SLACK_SECONDS:
                    continue
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                dropped += 1
            except OSError:
                failed += 1
    return dropped, failed


class SessionPruner:
    """People's sessions, forgotten in the gateway once a week at night: the model forgets the last few turns, and
    everything stays findable through Core. `members`: each person's Telegram id and session key."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        members: Mapping[str, tuple[int, str]],
        forget: Callable[[str], Awaitable[bool]],
        timezone: str,
        events: EventLog,
        *,
        ready: Callable[[], bool] = lambda: True,
        copies: Callable[[float], tuple[int, int]] = lambda now: (0, 0),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.tz = ZoneInfo(timezone)
        self.copies = copies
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
        for person, (telegram_id, key) in self.members.items():
            name = f"session_forgotten:{person}"
            row = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (name,)).fetchone()
            if row is not None and self.clock() - float(row[0]) < KEEP_SECONDS - SLACK_SECONDS:
                continue
            if self._live(telegram_id):
                continue  # the person is talking: the next night
            if await self.forget(key):
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (name, repr(self.clock())),
                )
            else:
                self.events.log("session_forget_failed", {"person": person})
        await self._drop_copies()

    async def _drop_copies(self) -> None:
        """Copies of the gateway's older state, a week old (#647)."""
        dropped, failed = await asyncio.to_thread(self.copies, self.clock())
        if dropped:
            self.events.log("old_copies_dropped", {"copies": dropped})
        if failed:
            self.events.log("old_copies_failed", {"copies": failed})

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
    `held`), at any hour: nobody is mid-conversation, since nothing was served yet."""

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

    def pending(self) -> bool:
        return self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (RESTORE_MARK,)).fetchone() is not None

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set() and self.pending():
            if not self.ready():
                await sleep_or_stop(stop, min(self.retry, 1.0))
                continue
            failed = []
            for person, (_, key) in self.members.items():
                if await self.forget(key):
                    self.conn.execute(
                        "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (f"session_forgotten:{person}", repr(self.clock())),
                    )
                else:
                    failed.append(person)
                    self.events.log("session_forget_failed", {"person": person, "after": "restore"})
            if not failed:
                self.conn.execute("DELETE FROM host_setting WHERE key = ?", (RESTORE_MARK,))
                self.events.log("restore_sessions_forgotten", {"people": len(self.members)})
                return
            await sleep_or_stop(stop, self.retry)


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

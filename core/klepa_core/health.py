"""What the owner sees: the documents folder probe and the status card (docs/architecture.md: The status card).

The card carries counts, times and hashes only: no file names, captions or other family data.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .alerts import DENIED, FULL
from .blocked import blocked_people
from .config import Config
from .documents import DocumentsFolder, DocumentsTimeout
from .durable import write_exclusive
from .journal import InboundJournal
from .privacy import privacy_head
from .selfcheck import STALE_SECONDS, WAITED_RUNS_ATTENTION, last_result
from .watchdog import STATE_NAME

PROBE_PREFIX = ".klepa-probe-"
STALE_PROBE_SECONDS = 600.0
SNAPSHOT_MAX_AGE_SECONDS = 48 * 3600
INBOX_LATE_SECONDS = 3600.0  # an update not handled an hour after it arrived
JOB_RUNNING_LATE_SECONDS = 6 * 3600.0
JOB_QUEUED_LATE_SECONDS = 24 * 3600.0
DISK_LOW_BYTES = 5 * 10**9
PMSET_TIMEOUT_SECONDS = 5.0
WATCHDOG_LATE_SECONDS = 900.0  # three missed rounds of five minutes: the watchdog itself is not running
UNKNOWN_WINDOW_SECONDS = 48 * 3600  # an unconfirmed send is shown for two days


@dataclass(frozen=True)
class Probe:
    ok: bool
    error: str | None = None
    code: int | None = None  # errno

    @property
    def label(self) -> str:
        """What failed, with its errno's name: a full disk reads "OSError: ENOSPC" (stage 1b's deferred minor)."""
        error = self.error or "OSError"
        return error if self.code is None else f"{error}: {errno.errorcode.get(self.code, self.code)}"


def probe_documents(documents_dir: Path) -> Probe:
    """Write, read back, list and remove a probe file with a name of its own; never create the documents root.

    Listing matters: macOS lets a background process without permission write a known path in a protected
    folder but refuses to list it. Blocking: Core runs it on the documents folder's worker.
    """
    name = PROBE_PREFIX + secrets.token_hex(8)
    data = secrets.token_bytes(16)
    try:
        if not documents_dir.is_dir():
            raise FileNotFoundError(errno.ENOENT, "documents folder is missing")
        write_exclusive(documents_dir, name, data)
        try:
            if (documents_dir / name).read_bytes() != data:
                return Probe(False, "ProbeMismatch")
            names = os.listdir(documents_dir)
            if name not in names:
                return Probe(False, "ProbeNotListed")
            _remove_stale_probes(documents_dir, names)
        finally:
            with contextlib.suppress(OSError):
                (documents_dir / name).unlink()
    except OSError as exc:
        return Probe(False, type(exc).__name__, exc.errno)
    return Probe(True)


def _remove_stale_probes(documents_dir: Path, names: list[str]) -> None:
    """Remove probe files left by a Core that was stopped while its probe hung; never anything else."""
    now = time.time()
    for name in names:
        if not name.startswith(PROBE_PREFIX):
            continue
        path = documents_dir / name
        with contextlib.suppress(OSError):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime > STALE_PROBE_SECONDS:
                path.unlink()


async def check_documents(documents: DocumentsFolder) -> Probe:
    """The probe on the documents folder's worker; a folder that does not answer in time is unavailable."""
    try:
        return await documents.call(probe_documents, documents.root)
    except DocumentsTimeout as exc:
        return Probe(False, type(exc).__name__, exc.errno)


def disk_free(path: Path) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def parse_sleep_disabled(text: str) -> bool | None:
    """`pmset -g`'s SleepDisabled line: True for 1, False for 0, None when it has none."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "SleepDisabled":
            return parts[1] == "1"
    return None


def sleep_disabled() -> bool | None:
    """Whether the Mac never sleeps (spec 9.3: SleepDisabled 1); None where it cannot be read."""
    try:
        result = subprocess.run(
            ["pmset", "-g"], capture_output=True, text=True, check=False, timeout=PMSET_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_sleep_disabled(result.stdout) if result.returncode == 0 else None


def watchdog_seen(data_dir: Path, now: float) -> float | None:
    """Seconds since the watchdog's last round, or None when it has not left a readable state."""
    try:
        last = json.loads((data_dir / STATE_NAME).read_text()).get("last_run")
    except (OSError, ValueError, AttributeError):
        return None
    return now - float(last) if isinstance(last, (int, float)) else None


@dataclass(frozen=True)
class Environment:
    """What the card reports about the Mac: free bytes where Core keeps its data, and whether sleep is disabled."""

    disk_free: int | None
    sleep_disabled: bool | None


# A family message Core itself failed to send (#398). Not an edit or an unbutton (nothing was lost), not the host's
# answers (a refusal has its own alert, and a held answer was asked again of the person), not a block (its own alert),
# a withdrawal, or a mark a restore or a snapshot left.
UNDELIVERED = (
    "state = 'FAILED' AND bot = 'family' AND origin = 'core' "
    "AND method IN ('sendMessage', 'sendDocument', 'sendPhoto') "
    "AND COALESCE(last_error, '') NOT IN ('blocked', 'withdrawn', 'restore', 'snapshot') AND updated_at >= ?"
)
# A send nobody confirmed. An edit or a pin loses nothing, and a status that was lost comes again (#858).
UNCONFIRMED = (
    "state = 'UNKNOWN' AND method NOT IN ('editMessageText', 'editMessageReplyMarkup', 'pinChatMessage', "
    "'unpinChatMessage') AND updated_at >= ? "
    "AND NOT (bot = 'service' AND (idempotency_key LIKE 'card:%' OR idempotency_key LIKE 'status:%'))"
)
TROUBLE_CUT = 400  # and all of them, so that the card with its restore numbers fits one message of 4096
TROUBLES_CUT = 2800
NAME_CUT = 80  # a long file name is cut, so a full list still fits one message


@dataclass(frozen=True)
class Trouble:
    text: str  # what is wrong and what to do
    told: bool  # the morning's message tells it; the rest is only on the card
    restart: bool  # it asks for a restart: how is said once, under them all


@dataclass(frozen=True)
class Check:
    """One look at everything (#858): the status card's text, and what to write to the owner, if anything."""

    card: str
    message: str | None
    ok: bool


class Health:
    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        journal: InboundJournal,
        clock: Callable[[], float] = time.time,
        *,
        host_state: Callable[[], str] | None = None,
        disk_free: Callable[[Path], int | None] = disk_free,
        sleep_disabled: Callable[[], bool | None] = sleep_disabled,
    ) -> None:
        self.disk_free = disk_free
        self.sleep_disabled = sleep_disabled
        self.cfg = cfg
        self.conn = conn
        self.journal = journal
        self.clock = clock
        self.telegram_slow: Callable[[], bool] = lambda: False  # #999 (slowsends.py)
        self.host_state = host_state  # the gateway's state, by its name in the texts, when a host is set up
        self.tz = ZoneInfo(cfg.timezone)

    def _local(self, iso: str) -> str:
        try:
            return datetime.fromisoformat(iso).astimezone(self.tz).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):  # a time not as Core writes it must not stop the list (#401)
            return "?"

    def _count(self, sql: str, *args: object) -> int:
        return int(self.conn.execute(sql, args).fetchone()[0])

    def _snapshot(self, now: float) -> tuple[sqlite3.Row | None, Trouble | None]:
        """The newest good snapshot, the one a restore can use, and what is wrong with snapshots."""
        good: sqlite3.Row | None = self.conn.execute(
            "SELECT generation, created_at FROM snapshot WHERE sha256 IS NOT NULL AND integrity = 'ok' "
            "ORDER BY generation DESC LIMIT 1"
        ).fetchone()
        newest = self.conn.execute(
            "SELECT integrity FROM snapshot WHERE sha256 IS NOT NULL ORDER BY generation DESC LIMIT 1"
        ).fetchone()
        if newest is not None and newest["integrity"] != "ok":
            return good, self._trouble("snapshot_broken")
        if self.cfg.snapshot_at is None:
            return good, None  # snapshots are off
        first_start = self.conn.execute("SELECT MIN(at) FROM event_log WHERE kind='core_started'").fetchone()[0]
        since = first_start if good is None else good["created_at"]
        if since is None or now - datetime.fromisoformat(since).timestamp() <= SNAPSHOT_MAX_AGE_SECONDS:
            return good, None
        return good, self._trouble("snapshot_old", restart=True)

    def _trouble(self, key: str, *, told: bool = True, restart: bool = False, **fields: object) -> Trouble:
        return Trouble(self.cfg.locale.service_text(f"trouble_{key}", **fields), told, restart)

    def _moment(self, at: str | float) -> str:
        """A date in words and never "today": the card stands as it is when Core does not run."""
        try:
            moment = datetime.fromtimestamp(at, self.tz) if isinstance(at, float) else datetime.fromisoformat(at)
        except (TypeError, ValueError):
            return "?"
        return self.cfg.locale.moment(moment.astimezone(self.tz))

    def environment(self) -> Environment:
        """Probe the Mac. It runs programs and touches the disk, so the service bot calls it in a thread."""
        return Environment(self.disk_free(self.cfg.data_dir), self.sleep_disabled())

    def check(self, probe: Probe, env: Environment | None = None) -> Check:
        """What the owner is shown: the status card, and the message for when something is wrong."""
        now = self.clock()
        env = self.environment() if env is None else env
        good, snapshot = self._snapshot(now)
        troubles = [
            *self._host(),
            # the card alone says it: a message would only wait with the others
            *([self._trouble("telegram_slow", told=False)] if self.telegram_slow() else []),
            *([] if probe.ok else [self._documents(probe)]),
            *([] if snapshot is None else [snapshot]),
            *self._machine(now, env),
            *self._counted(now),
            *self._full_path(),
        ]
        names = {m.person_id: m.name for m in self.cfg.members}
        if blocked := [names.get(person, person) for person in blocked_people(self.conn)]:
            troubles.append(self._trouble("blocked", people=", ".join(blocked)))
        loc = self.cfg.locale
        head = loc.service_text("attention" if troubles else "all_good")
        parts = [f"{head}\n{loc.service_text('card_checked', at=self._moment(now))}"]
        if troubles:
            parts.append(self._listed(troubles))
        if facts := self._facts(good, env):
            parts.append("\n".join(facts))
        if good is not None:
            privacy = privacy_head(self.conn)  # the owner types it at a restore (stage 4c part 4A)
            parts.append(
                loc.service_text(
                    "card_restore", generation=good["generation"], seq=privacy["seq"], hash=str(privacy["hash"])[:8]
                )
            )
        told = [trouble for trouble in troubles if trouble.told]
        message = f"{head}\n\n{self._listed(told)}" if told else None
        return Check("\n\n".join(parts), message, not troubles)

    def _listed(self, troubles: list[Trouble]) -> str:
        """The troubles, each on a line of its own, and how to restart once when one of them asks for it."""
        lines: list[str] = []
        for trouble in troubles:
            line = trouble.text if len(trouble.text) <= TROUBLE_CUT else trouble.text[: TROUBLE_CUT - 1] + "…"
            if sum(map(len, lines)) + len(line) > TROUBLES_CUT:
                lines.append(self.cfg.locale.service_text("card_more", count=len(troubles) - len(lines)))
                break
            lines.append(f"• {line}")
        text = "\n".join(lines)
        if any(trouble.restart for trouble in troubles):
            text += "\n\n" + self.cfg.locale.service_text("card_restart")
        return text

    def _facts(self, good: sqlite3.Row | None, env: Environment) -> list[str]:
        """What the owner may want to know when all is well; what is zero or not known is left out."""
        loc = self.cfg.locale
        facts: list[str] = []
        if last := self.journal.last_message_at():
            facts.append(loc.service_text("card_last_message", at=self._moment(last)))
        if good is not None:
            facts.append(loc.service_text("card_copy", at=self._moment(str(good["created_at"]))))
        if env.disk_free is not None and env.disk_free >= DISK_LOW_BYTES:
            facts.append(loc.service_text("card_disk", gb=env.disk_free // 10**9))
        if pending := self._count("SELECT COUNT(*) FROM evidence WHERE copy_state='pending'"):
            facts.append(loc.service_text("card_pending", count=pending))
        # #627: told, no trouble of the system: each is tried again at night or stands in too many lines
        if forgets := self._count("SELECT COUNT(*) FROM note_forget WHERE state = 'failed'"):
            facts.append(loc.service_text("card_forgets", count=forgets))
        return facts

    def _documents(self, probe: Probe) -> Trouble:
        """In words, as the alerts say it (Alerts.documents_failed): the code is in the log (#865)."""
        if probe.code in DENIED:
            interpreter = str(Path(sys.executable).resolve())  # the binary macOS asks about
            return self._trouble("documents_denied", restart=True, interpreter=interpreter)
        if probe.code == errno.ETIMEDOUT:
            return self._trouble("documents_timeout")
        return self._trouble("documents_full" if probe.code in FULL else "documents")

    def _host(self) -> list[Trouble]:
        state = "host_off" if self.host_state is None else self.host_state()
        if state in ("host_off", "host_running"):
            return []
        # a start needs nobody, and a slow one has an alert of its own
        restart = state in ("host_hold", "host_stopped")
        return [self._trouble(state, told=state != "host_starting", restart=restart)]

    def _machine(self, now: float, env: Environment) -> list[Trouble]:
        found: list[Trouble] = []
        seen = watchdog_seen(self.cfg.data_dir, now)
        if seen is not None and seen > WATCHDOG_LATE_SECONDS:
            found.append(self._trouble("watchdog", at=self._moment(now - seen)))
        if env.disk_free is not None and env.disk_free < DISK_LOW_BYTES:
            found.append(self._trouble("disk", gb=env.disk_free // 10**9, need=DISK_LOW_BYTES // 10**9))
        if env.sleep_disabled is False:
            found.append(self._trouble("sleep"))
        return found

    def _counted(self, now: float) -> list[Trouble]:
        """What is counted, never named: the owner's "needs attention" list tells undelivered messages and unread
        files one by one, so the morning's message leaves them out."""
        window = datetime.fromtimestamp(now - UNKNOWN_WINDOW_SECONDS, UTC).isoformat(timespec="milliseconds")
        late = datetime.fromtimestamp(now - INBOX_LATE_SECONDS, UTC).isoformat(timespec="milliseconds")
        stuck = self._count(
            "SELECT COUNT(*) FROM job "
            "WHERE (state='running' AND started_at < ?) OR (state='queued' AND created_at < ?)",
            now - JOB_RUNNING_LATE_SECONDS,
            now - JOB_QUEUED_LATE_SECONDS,
        )
        counts = (
            ("copies", self._count("SELECT COUNT(*) FROM evidence WHERE copy_state='failed'"), True, True),
            ("unknown", self._count(f"SELECT COUNT(*) FROM outbound WHERE {UNCONFIRMED}", window), True, False),
            ("undelivered", self._count(f"SELECT COUNT(*) FROM outbound WHERE {UNDELIVERED}", window), False, False),
            ("inbox", self.journal.pending_older_than(late), True, True),
            ("stuck", stuck, True, True),
            ("unread", self.unread(), False, False),
        )
        return [
            self._trouble(key, told=told, restart=restart, count=count) for key, count, told, restart in counts if count
        ]

    def unread(self) -> int:
        """Originals whose reading failed: stored, but nothing they say is searchable (#398)."""
        return self._count(
            "SELECT COUNT(*) FROM evidence e JOIN space s ON s.space_id = e.space_id "
            "WHERE e.state = 'failed' AND e.unread_set_aside_at IS NULL AND s.kind != 'test'"
        )

    def unread_ids(self) -> list[str]:
        """The records of attention()'s unread files, in its order (#401: the list's button sets aside those shown)."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT e.id FROM evidence e JOIN space s ON s.space_id = e.space_id "
                "WHERE e.state = 'failed' AND e.unread_set_aside_at IS NULL AND s.kind != 'test' "
                "ORDER BY e.received_at DESC, e.id DESC"
            )
        ]

    def attention(self) -> list[str]:
        """The items of the owner's "needs attention" message (#398), newest first and messages before files, so a
        new item shows above a long list: family messages Core failed to send in the last 48 hours, told by whom and
        when, never by their text; then originals whose reading failed, by name, except another member's private file.
        """
        loc = self.cfg.locale
        owner = next((m.person_id for m in self.cfg.members if m.role == "owner"), None)
        names = {m.person_id: m.name for m in self.cfg.members}
        by_chat = {m.telegram_id: m.name for m in self.cfg.members}
        items: list[str] = []
        window = datetime.fromtimestamp(self.clock() - UNKNOWN_WINDOW_SECONDS, UTC).isoformat(timespec="milliseconds")
        for row in self.conn.execute(
            f"SELECT chat_id, updated_at FROM outbound WHERE {UNDELIVERED} ORDER BY updated_at DESC, id DESC",
            (window,),
        ):
            person = by_chat.get(int(row[0]), loc.service_text("attention_somebody"))
            items.append(loc.service_text("attention_undelivered", person=person, when=self._local(row[1])))
        for row in self.conn.execute(
            "SELECT e.original_name, e.received_at, e.authenticated_subject, s.kind, s.owner_person_id "
            "FROM evidence e JOIN space s ON s.space_id = e.space_id "
            "WHERE e.state = 'failed' AND e.unread_set_aside_at IS NULL AND s.kind != 'test' "
            "ORDER BY e.received_at DESC, e.id DESC"
        ):
            when = self._local(row[1])
            if row[3] == "personal" and row[4] != owner:
                person = names.get(row[4] or row[2], row[4] or row[2])
                items.append(loc.service_text("attention_unread_private", person=person, when=when))
            else:
                name = row[0] or loc.service_text("attention_unnamed")
                name = name if len(name) <= NAME_CUT else name[: NAME_CUT - 1] + "…"
                items.append(loc.service_text("attention_unread", name=name, when=when))
        return items

    def _full_path(self) -> list[Trouble]:
        """What is wrong with the daily full path's last result (stage 4c)."""
        result = None if self.cfg.full_path_at is None else last_result(self.conn)
        if result is None:
            return []
        if self.clock() - float(result["at"]) > STALE_SECONDS:
            return [self._trouble("full_path_stale", restart=True, at=self._moment(float(result["at"])))]
        if result["result"] == "failed":
            step = self.cfg.locale.service_text(f"full_path_step_{result['step']}")
            return [self._trouble("full_path_failed", restart=True, step=step)]
        runs = int(result.get("waited_runs", 1))
        if result["result"] == "waited" and runs >= WAITED_RUNS_ATTENTION:
            return [self._trouble("full_path_waited", restart=True, runs=runs)]
        return []

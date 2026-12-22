"""What the owner sees: the documents folder probe and the status line (docs/architecture.md: Service bot).

The line carries counts, times and hashes only: no file names, captions or other family data.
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
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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
UNKNOWN_WINDOW_SECONDS = 48 * 3600  # an unconfirmed send is reported in the daily lines of two days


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
    """What the line reports about the Mac: free bytes where Core keeps its data, and whether sleep is disabled."""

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
NAME_CUT = 80  # a long file name is cut, so a full list still fits one message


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
        self.host_state = host_state  # the service text key of the gateway's state, when a host is set up
        self.tz = ZoneInfo(cfg.timezone)

    def _local(self, iso: str) -> str:
        try:
            return datetime.fromisoformat(iso).astimezone(self.tz).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError):  # a time not as Core writes it must not stop the list (#401)
            return "?"

    def _count(self, sql: str, *args: object) -> int:
        return int(self.conn.execute(sql, args).fetchone()[0])

    def _snapshot(self, now: float) -> tuple[str, bool]:
        """The newest snapshot as the line shows it, and whether snapshots are healthy."""
        loc = self.cfg.locale
        row = self.conn.execute(
            "SELECT generation, sha256, integrity FROM snapshot WHERE sha256 IS NOT NULL "
            "ORDER BY generation DESC LIMIT 1"
        ).fetchone()
        if row is None:
            text = loc.service_text("no_snapshot")
        else:
            integrity = loc.service_text("ok") if row["integrity"] == "ok" else str(row["integrity"])
            text = loc.service_text(
                "snapshot", generation=row["generation"], hash=str(row["sha256"])[:8], integrity=integrity
            )
            if row["integrity"] != "ok":
                return text, False
        if self.cfg.snapshot_at is None:
            return text, True  # snapshots are off
        newest_good = self.conn.execute("SELECT MAX(created_at) FROM snapshot WHERE integrity='ok'").fetchone()[0]
        first_start = self.conn.execute("SELECT MIN(at) FROM event_log WHERE kind='core_started'").fetchone()[0]
        since = newest_good or first_start
        return text, since is None or now - datetime.fromisoformat(since).timestamp() <= SNAPSHOT_MAX_AGE_SECONDS

    def environment(self) -> Environment:
        """Probe the Mac. It runs programs and touches the disk, so the service bot calls it in a thread."""
        return Environment(self.disk_free(self.cfg.data_dir), self.sleep_disabled())

    def line(self, probe: Probe, env: Environment | None = None) -> tuple[str, bool]:
        """The status line, and whether everything checked is fine."""
        loc = self.cfg.locale
        now = self.clock()
        last = self.journal.last_received_at()
        pending = self._count("SELECT COUNT(*) FROM evidence WHERE copy_state='pending'")
        failed = self._count("SELECT COUNT(*) FROM evidence WHERE copy_state='failed'")
        window = datetime.fromtimestamp(now - UNKNOWN_WINDOW_SECONDS, UTC).isoformat(timespec="milliseconds")
        unknown = self._count("SELECT COUNT(*) FROM outbound WHERE state='UNKNOWN' AND updated_at >= ?", window)
        snapshot, snapshot_ok = self._snapshot(now)
        host = "host_off" if self.host_state is None else self.host_state()
        host_ok = host in ("host_off", "host_running")
        seen = watchdog_seen(self.cfg.data_dir, now)
        watchdog_ok = seen is None or seen <= WATCHDOG_LATE_SECONDS
        if seen is None:
            watchdog = loc.service_text("watchdog_never")
        else:
            watchdog = loc.service_text("watchdog_seen", minutes=max(0, round(seen / 60)))
        inbox = self.journal.pending_older_than(
            datetime.fromtimestamp(now - INBOX_LATE_SECONDS, UTC).isoformat(timespec="milliseconds")
        )
        stuck = self._count(
            "SELECT COUNT(*) FROM job "
            "WHERE (state='running' AND started_at < ?) OR (state='queued' AND created_at < ?)",
            now - JOB_RUNNING_LATE_SECONDS,
            now - JOB_QUEUED_LATE_SECONDS,
        )
        unread = self.unread()
        undelivered = self._count(  # a family message Core failed to send (UNDELIVERED)
            f"SELECT COUNT(*) FROM outbound WHERE {UNDELIVERED}",
            window,
        )
        env = self.environment() if env is None else env
        privacy = privacy_head(self.conn)  # the owner types it at a restore (stage 4c part 4A)
        free = env.disk_free
        disk = loc.service_text("disk_unknown") if free is None else loc.service_text("disk_free", gb=free // 10**9)
        asleep = env.sleep_disabled
        sleep = loc.service_text({True: "sleep_off", False: "sleep_on", None: "sleep_unknown"}[asleep])
        checks_ok = (
            inbox == 0
            and stuck == 0
            and unread == 0
            and undelivered == 0
            and (free is None or free >= DISK_LOW_BYTES)
            and asleep is not False
        )
        full_path, full_path_ok = self._full_path()
        names = {m.person_id: m.name for m in self.cfg.members}
        blocked = [names.get(person, person) for person in blocked_people(self.conn)]
        checks_ok = checks_ok and full_path_ok and not blocked
        fine = probe.ok and failed == 0 and unknown == 0 and snapshot_ok and host_ok and watchdog_ok and checks_ok
        documents = loc.service_text("ok") if probe.ok else loc.service_text("unavailable", error=probe.label)
        text = loc.service_text(
            "line",
            headline=loc.service_text("all_good" if fine else "attention"),
            host=loc.service_text(host),
            last_intake=self._local(last) if last else loc.service_text("never"),
            snapshot=snapshot,
            documents=documents,
            pending_copies=pending,
            failed_copies=failed,
            unknown_sends=unknown,
            inbox=inbox,
            stuck=stuck,
            unread=unread,
            undelivered=undelivered,
            disk=disk,
            sleep=sleep,
            privacy=loc.service_text("privacy_head", seq=privacy["seq"], hash=str(privacy["hash"])[:8]),
            watchdog=watchdog,
            full_path=full_path,
            blocked=", ".join(blocked) if blocked else loc.service_text("blocked_none"),
        )
        forgets = self._count("SELECT COUNT(*) FROM note_forget WHERE state = 'failed'")
        if forgets:  # #627: told, no trouble of the system: each is tried again at night or stands in too many lines
            text += " · " + loc.service_text("daily_forget_failed", count=forgets)
        return text, fine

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
            f"SELECT chat_id, last_error, updated_at FROM outbound WHERE {UNDELIVERED} "
            "ORDER BY updated_at DESC, id DESC",
            (window,),
        ):
            person = by_chat.get(int(row[0]), loc.service_text("attention_somebody"))
            items.append(
                loc.service_text("attention_undelivered", person=person, when=self._local(row[2]), error=row[1] or "?")
            )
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

    def _full_path(self) -> tuple[str, bool]:
        """The daily full path's last result (stage 4c), and whether it is not a failure."""
        loc = self.cfg.locale
        if self.cfg.full_path_at is None:
            return loc.service_text("full_path_off"), True
        result = last_result(self.conn)
        if result is None:
            return loc.service_text("never"), True
        at = datetime.fromtimestamp(float(result["at"]), self.tz).strftime("%Y-%m-%d %H:%M")
        if self.clock() - float(result["at"]) > STALE_SECONDS:
            return loc.service_text("full_path_stale", at=at), False
        if result["result"] == "ok":
            return loc.service_text("full_path_ok", at=at), True
        if result["result"] == "waited":
            runs = int(result.get("waited_runs", 1))
            if runs >= WAITED_RUNS_ATTENTION:
                return loc.service_text("full_path_waited_runs", runs=runs), False
            return loc.service_text("full_path_waited"), True
        step = loc.service_text(f"full_path_step_{result['step']}")
        return loc.service_text("full_path_failed", step=step), False

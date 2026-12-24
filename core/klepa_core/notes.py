"""What each member's agent noted (#494, part E): OpenClaw's memory files, kept in the snapshot of core.db they belong
to (docs/architecture.md: Storage, Snapshots).

OpenClaw writes a member's notes into their agent's workspace, `MEMORY.md` and `memory/*.md`. They are in no other
backup: the gateway's folder stays out of Time Machine and of the documents folder, as it holds the model's sign-in. The
notes hold none, so a snapshot takes them, as a table of the copy of core.db: under its checksum and signature, and no
easier to open than the rest of what Klepa knows. The live core.db never has the table. The search index is not taken,
since OpenClaw builds it again from the files, and neither are the sessions.
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

from .durable import write_exclusive
from .keys import KeyFileError, ensure_private_dir

TABLE = "agent_note"  # in a snapshot's copy only
MAX_BYTES = 4 * 1024 * 1024  # of one note: OpenClaw's own are a few kilobytes
MAX_TOTAL = 64 * 1024 * 1024
_PATH = re.compile(r"(m[1-9]\d*)/(MEMORY\.md|memory/[^/\x00]+\.md)")


@dataclass(frozen=True)
class Taken:
    """How many notes were taken or put back, how many were there and stayed, and what went wrong with the others."""

    done: int = 0
    stayed: int = 0
    failed: int = 0
    why: str = ""  # the first failure's kind: never a name, which may carry a person's words


def _agents(conn: sqlite3.Connection) -> set[str]:
    """The agents of everyone who is or was a member: the notes of one who left stay (#703, the owner's decision)."""
    return {f"m{int(row[0])}" for row in conn.execute("SELECT k FROM member_mask")}


def is_folder(path: Path) -> bool:
    """A folder of its own, no link to one."""
    return path.is_dir() and not path.is_symlink()


def names(workspace: Path) -> list[str]:
    """The notes in an agent's workspace, in order; a link among them is refused when it is read."""
    if not is_folder(workspace):
        return []
    found = ["MEMORY.md"] if os.path.lexists(workspace / "MEMORY.md") else []
    if is_folder(workspace / "memory"):
        found += [f"memory/{path.name}" for path in sorted((workspace / "memory").glob("*.md"))]
    return found


def read(path: Path) -> bytes:
    """A note's bytes: a plain file with one name, opened without following a link or waiting for a pipe."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("not a plain file")
        if info.st_size > MAX_BYTES:
            raise ValueError("too large")
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:  # it grew meanwhile
        raise ValueError("too large")
    return data


def save(host_dir: Path, copy: sqlite3.Connection) -> Taken:
    """Put every member agent's notes into the snapshot's copy of core.db. One that cannot be read is passed over."""
    forget(copy)
    copy.execute(f"CREATE TABLE {TABLE} (path TEXT PRIMARY KEY, data BLOB NOT NULL)")
    done = failed = total = 0
    why = ""
    for agent in sorted(_agents(copy)):
        workspace = host_dir / f"workspace-{agent}"
        for name in names(workspace):
            try:
                data = read(workspace / name)
                if total + len(data) > MAX_TOTAL:
                    raise ValueError("too large together")
                copy.execute(f"INSERT INTO {TABLE}(path, data) VALUES (?, ?)", (f"{agent}/{name}", data))
            except (OSError, ValueError, sqlite3.Error) as exc:
                failed, why = failed + 1, why or type(exc).__name__
                continue
            done, total = done + 1, total + len(data)
    return Taken(done, failed=failed, why=why)


def forget(conn: sqlite3.Connection) -> None:
    """The live core.db keeps no notes: after a restore, and at Core's start, as an older Klepa's restore, or one cut
    short, leaves the snapshot's table. secure_delete, set outside a transaction, overwrites what goes."""
    conn.execute(f"DROP TABLE IF EXISTS {TABLE}")


def bring_back(host_dir: Path, snapshot_db: Path) -> Taken:
    """After a restore: put back each note of the snapshot that is not there now, for the members it knows. A note that
    is there stays as it is, since it is at least as new; nothing is overwritten or removed."""
    uri = snapshot_db.resolve().as_uri() + "?mode=ro&immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)).fetchone() is None:
            return Taken()  # a snapshot from before the notes were taken
        known = _agents(conn)
        rows = conn.execute(f"SELECT path, data FROM {TABLE} ORDER BY path").fetchall()
    done = stayed = failed = 0
    why = ""
    for path, data in rows:
        match = _PATH.fullmatch(str(path))
        if match is None or match[1] not in known:
            continue
        target = host_dir / f"workspace-{match[1]}" / match[2]
        try:
            if os.path.lexists(target):
                stayed += 1
                continue
            ensure_private_dir(host_dir)
            for folder in (host_dir / f"workspace-{match[1]}", target.parent):
                folder.mkdir(mode=0o700, exist_ok=True)
                if not is_folder(folder):
                    raise OSError("a link stands where a folder was")
            write_exclusive(target.parent, target.name, bytes(data))
        except (OSError, KeyFileError) as exc:
            failed, why = failed + 1, why or type(exc).__name__
            continue
        done += 1
    return Taken(done, stayed, failed, why)

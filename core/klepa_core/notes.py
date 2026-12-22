"""What each member's agent noted (#494, part E): OpenClaw's memory files, kept with the snapshot of core.db they
belong to (docs/architecture.md: Storage, Snapshots).

OpenClaw writes a member's notes into their agent's workspace, `MEMORY.md` and `memory/*.md`, with stand-ins for ids,
usernames and last names. They are in no other backup: the gateway's folder stays out of Time Machine and of the
documents folder, as it holds the model's sign-in. The notes hold none, so a snapshot takes them. The search index is
not taken, since OpenClaw builds it again from the files, and neither are the sessions.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from .durable import fsync_dir, write_exclusive
from .keys import ensure_private_dir

SUBDIR = "notes"  # in a snapshot's folder: notes/m<k>/MEMORY.md, notes/m<k>/memory/<name>.md
MAX_BYTES = 4 * 1024 * 1024  # of one file: OpenClaw's own notes are a few kilobytes
_WORKSPACE = re.compile(r"^workspace-(m[1-9]\d*)$")
_PATH = re.compile(r"^(m[1-9]\d*)/(MEMORY\.md|memory/[^/\x00]+\.md)$")


class NotesError(Exception):
    """The notes in a snapshot are not what its manifest says."""


def _own(workspace: Path) -> list[Path]:
    """The note files of one workspace, relative to it: plain files only, never a link."""
    found = [Path("MEMORY.md")]
    folder = workspace / "memory"
    if folder.is_dir() and not folder.is_symlink():
        found += [Path("memory") / path.name for path in sorted(folder.glob("*.md")) if not path.name.startswith(".")]
    return [path for path in found if (workspace / path).is_file() and not (workspace / path).is_symlink()]


def save(host_dir: Path, into: Path) -> list[dict[str, Any]]:
    """Copy every member agent's notes into the snapshot folder `into`; what the manifest says of them."""
    entries: list[dict[str, Any]] = []
    workspaces = sorted(host_dir.iterdir()) if host_dir.is_dir() else []
    for workspace in workspaces:
        match = _WORKSPACE.match(workspace.name)
        if match is None or workspace.is_symlink() or not workspace.is_dir():
            continue
        for note in _own(workspace):
            data = (workspace / note).read_bytes()
            if len(data) > MAX_BYTES:
                raise NotesError("a note is too large")
            put(into, f"{match[1]}/{note.as_posix()}", data)
            entries.append(_entry(f"{match[1]}/{note.as_posix()}", data))
    return entries


def _entry(path: str, data: bytes) -> dict[str, Any]:
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def put(folder: Path, path: str, data: bytes) -> None:
    """One note into a snapshot folder, flushed, its folders made as needed."""
    target = folder / SUBDIR / path
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_exclusive(target.parent, target.name, data)
    for parent in (target.parent.parent, folder / SUBDIR, folder):
        fsync_dir(parent)


def read(folder: Path, manifest: dict[str, Any]) -> dict[str, bytes]:
    """The notes of a snapshot whose signature holds, each checked against the manifest. A snapshot from before the
    notes were taken has none."""
    notes: dict[str, bytes] = {}
    entries = manifest.get("notes", [])
    for entry in entries if isinstance(entries, list) else ():
        path = str(entry.get("path"))
        if _PATH.match(path) is None:
            raise NotesError("a note's path is not one of a member's agent")
        try:
            data = (folder / SUBDIR / path).read_bytes()
        except OSError as exc:
            raise NotesError(f"a note is missing: {type(exc).__name__}") from None
        if _entry(path, data) != entry:
            raise NotesError("a note does not match the manifest")
        notes[path] = data
    return notes


def bring_back(host_dir: Path, core_db: Path, notes: dict[str, bytes]) -> tuple[int, int]:
    """After a restore: put back each note that is not there now, for the agents the restored core.db knows. A note that
    is there stays as it is, since it is at least as new, and nothing is ever overwritten or removed. How many came
    back, and how many stayed."""
    conn = sqlite3.connect(f"{core_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        known = {f"m{int(row[0])}" for row in conn.execute("SELECT k FROM member_mask")}
    finally:
        conn.close()
    back = stayed = 0
    for path, data in sorted(notes.items()):
        agent, _, rest = path.partition("/")
        if agent not in known:
            continue
        target = host_dir / f"workspace-{agent}" / rest
        if os.path.lexists(target):
            stayed += 1
            continue
        ensure_private_dir(host_dir)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_exclusive(target.parent, target.name, data)
        back += 1
    return back, stayed
